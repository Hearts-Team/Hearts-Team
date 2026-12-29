"""개발 서버의 실행 단위. 한 프로세스에서 실행하며, 저장된 실행은 재시작 후 이어 간다."""

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary

from pydantic import BaseModel, Field

from app.contracts import (
    AgentEvent,
    Approval,
    ApprovalStatus,
    BookingApproval,
    BookingApprovalView,
    BookingDecision,
    BookingResult,
    BookingViewState,
    Clarification,
    ClarificationAnswer,
    Context,
    ProgressPreview,
    ResultPreview,
    Scope,
    Task,
    TaskPreview,
    TaskResult,
    TaskStatus,
    ToolOutcome,
)
from app.contracts.interfaces import ToolSpec
from app.contracts.mobile_use import MobileGrant
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem
from app.core import gateway
from app.core.config import (
    APPROVAL_TTL,
    BEDROCK_PRESETS,
    BEDROCK_THROTTLE_DELAYS,
    CLARIFICATION_TTL,
    MEMORY_ANSWER_MAX_TOKENS,
    BedrockConfigError,
    BedrockPreset,
    ModelRole,
    ModelRoutes,
    OpenAIConfigError,
    bedrock_preset,
)
from app.core.logging import RunLog
from app.core.policy_access import same_arguments
from app.core.quota import QuotaSubject
from app.core.run_access import (
    AccessRevoked,
    AccessUnavailable,
    AccessVerifier,
    RunAccess,
    bind_access,
    check_access,
)
from app.core.throttling import failure_code
from app.core.usage import UsageTracker, active_usage, using
from app.integration import public_tools
from app.integration.connectors import schedule
from app.integration.connectors import search as search_provider
from app.integration.venues import Book, CalendarPlan, Changed
from app.interaction import web_search
from app.interaction.computer_use import transport
from app.interaction.computer_use.agent import WEB_RULES, browser_spec, build_browser_model
from app.interaction.phone import (
    PHONE_RULES,
    PhoneService,
    normalize_call_edits,
    phone_tool,
    revise_call,
)
from app.interaction.voice import VoiceCharacter, VoiceOutput
from app.memory import conversation
from app.memory.evidence import Evidence, MemoryChanged, MemoryInput
from app.memory.store import MemoryStore

from . import chat_preferences
from .check_end import build_closed_check, confirmed_close
from .check_execution import (
    CheckExecution,
    execution_tools,
    restore_execution,
    save_execution,
    suspend_execution,
)
from .check_interrupt import (
    CheckDiscard,
    CheckInterrupt,
    CheckReply,
    approval_reference,
    discard_consumed,
    read_interrupt,
    reply_consumed,
)
from .check_selection import CheckSelection
from .check_state import (
    ApprovalNotice,
    CheckReason,
    CheckRef,
    CheckState,
    ClosedCheck,
    DiscardRecord,
    RevokedProblem,
    check_message,
    check_review_reason,
    check_task,
    requires_v2,
)
from .check_store import CheckConflict, CheckCorrupt
from .check_tools import CheckFindings, read_issue
from .checkpoint import RUNS, RuntimeStore, Storage, decode_run_entry, memory_storage
from .checks import ProposalNotRegistered, read_deadline
from .clarification import public_check_question
from .demo import DemoModel, schedule_answer, schedule_day, schedule_tool
from .grants import select_option
from .graph import MEMORY_FAILED, AgentRuntime, CheckExpired, model_failure
from .mobile import MobileSession
from .previews import RunPreviews
from .proposal_source import ResolvedProblem
from .routing import calculate, greeting_reply
from .state import Mode, RunProgress
from .trace import RunTrace
from .venue_tools import (
    CHAT_ACTIONS,
    CHOICE_RULES,
    NEXT_VISIT_RULES,
    VenueTools,
    event_ref,
    review_choice,
)
from .venue_tools import RULES as VENUE_RULES

if TYPE_CHECKING:
    from .check_decision import DecisionSubmission
    from .check_requests import CheckInputs, CheckRequests

logger = logging.getLogger(__name__)
MAX_ACTIVE = 8
REPORT_SLOT_TIMEOUT_SECONDS = 5
# 다음 실행에 넘길 말의 글자 수 합. 바로 앞에서 주고받은 말은 이보다 길어도 모두 넘긴다.
RECENT_MAX_CHARS = 4000
END_RETRY_SECONDS = 15
ANSWER_RECHECK_SECONDS = 2
ACCESS_RECHECK_SECONDS = 2


class AnswerSaveError(Exception):
    """답변 저장을 확인하기 전에 실행이 중단되거나 저장소 응답을 잃었다."""


async def _cleanup(
    storage: Storage, key: str, log: RunLog | None = None, *, keep_result: bool = False
) -> None:
    """그래프 삭제가 끝나야 종료 표시를 지운다. 실패하면 다음 기동 때 정리만 재시도한다."""
    try:
        await storage.saver.adelete_thread(key)
        if not keep_result:
            await storage.store.adelete(RUNS, key)
    except Exception:
        if log is None:
            # 재기동 시 종료 표시에는 원래 task_id가 없다. 실행 ID로 정리 작업을 연결한다.
            try:
                run_id = UUID(key)
            except ValueError:
                logger.warning("종료 표시의 실행 ID 형식 오류 (CLEANUP_FAILED)")
                return
            log = RunLog(run_id, run_id)
        log.event("cleanup", "failed", error_code="CLEANUP_FAILED")


async def _cleanup_check(checks: "CheckRequests", closed: ClosedCheck, log: RunLog | None = None):
    if not closed.cleanup_pending:
        return
    if closed.format_version == 1:
        await _cleanup(checks.storage, str(closed.run_id), log, keep_result=True)
        return
    try:
        await checks.storage.saver.adelete_thread(str(closed.run_id))
        await checks.ledger.update_closed(
            closed, lambda old, _: old.model_copy(update={"cleanup_pending": False})
        )
    except Exception:
        # 종료 행과 알림 요청을 유지한다. 재기동 시 그래프 정리만 다시 시도한다.
        logger.warning("제안 확인 그래프 정리 미확정")


class RunCapacity:
    """단일 이벤트 루프에서 예약 순서대로 실행한다. 한도 확인과 예약 사이에는 양보하지 않는다."""

    def __init__(self) -> None:
        self._order: list[asyncio.Event] = []

    @property
    def full(self) -> bool:
        return len(self._order) >= MAX_ACTIVE

    def reserve(self) -> asyncio.Event:
        slot = asyncio.Event()
        if not self.full:
            slot.set()
        self._order.append(slot)
        return slot

    def release(self, slot: asyncio.Event) -> None:
        self._order.remove(slot)
        if slot.is_set() and self.full:
            self._order[MAX_ACTIVE - 1].set()


_capacities: WeakKeyDictionary[asyncio.AbstractEventLoop, RunCapacity] = WeakKeyDictionary()


def run_capacity() -> RunCapacity:
    loop = asyncio.get_running_loop()
    if loop not in _capacities:
        _capacities[loop] = RunCapacity()
    return _capacities[loop]


class Lookup(BaseModel):
    input: dict[str, str]
    output: str


class RunView(BaseModel):
    venue_calendar: CalendarPlan | None = Field(default=None, exclude_if=lambda v: v is None)
    venue_follow_up: bool = Field(default=False, exclude_if=lambda v: not v)
    run_id: UUID
    mobile: MobileGrant | None = Field(default=None, exclude_if=lambda value: value is None)
    task_id: UUID
    mode: Mode
    status: TaskStatus
    message: str | None
    lookups: list[Lookup]
    summary: AgentEvent | None
    task_preview: TaskPreview
    progress_preview: ProgressPreview | None = None
    result_preview: ResultPreview | None = None
    approval: Approval | None = None
    booking_approval: BookingApproval | None = Field(default=None, exclude_if=lambda v: v is None)
    booking_state: BookingViewState | None = Field(default=None, exclude_if=lambda v: v is None)
    booking_result: BookingResult | None = Field(default=None, exclude_if=lambda v: v is None)
    result_version: int | None = Field(default=None, exclude_if=lambda v: v is None)
    clarification: Clarification | None = None
    frame: int = 0
    jpeg: str | None = None
    browser_progress: str | None = None
    search: web_search.SearchPreview | None = None
    sources: list[web_search.SearchSource] | None = None
    preview_url: str | None = None


class RunRecord(BaseModel):
    """재시작 후 실행을 이어 가는 데 필요한 값. 대화와 도구 결과는 checkpointer가 저장한다."""

    run_id: UUID
    request_id: UUID | None = None
    venues: VenueTools | None = Field(default=None, exclude_if=lambda v: v is None)
    task: Task
    mode: Mode
    allow_phone_draft: bool = Field(default=False, strict=True)
    access: RunAccess | None = None
    # 기존 기록에는 선택값이 없으므로 기존 Bedrock 설정을 사용한다.
    bedrock_preset: BedrockPreset | None = None
    routes: ModelRoutes | None = None
    voice_character: VoiceCharacter | None
    approval: Approval | None
    clarification: Clarification | None = None
    answer: ClarificationAnswer | None = None
    waiting: bool = Field(strict=True)
    events: list[str]
    lookups: list[Lookup]
    trace: dict[str, Any] | None
    log_key_id: UUID | None = None
    usage_key_id: UUID | None = None
    # 이번 말의 기억 처리 결과. None이면 아직 처리하지 않았다.
    memory_note: str | None = None
    # 기억을 바꾸기 직전에 저장한다. 처리 결과가 나오면 비운다.
    memory_plan: conversation.MemoryPlan | None = None
    # 앞 실행에서 넘겨받은 말. 그래프를 시작한 뒤에는 체크포인트의 사본을 쓴다.
    previous: conversation.Exchange | None = None
    # 요청을 받은 시각. 재시작한 뒤에도 "이번 주"를 말한 날로 계산한다. 이전 기록에는 없다.
    received_at: datetime | None = None
    search: web_search.SearchPreview | None = None
    # 기존 승인 대기 기록에는 표시 정보가 없다.
    previews: RunPreviews = Field(default_factory=RunPreviews)
    check: CheckState | None = Field(default=None, exclude_if=lambda v: v is None)
    view_version: int | None = Field(
        default=None, strict=True, gt=0, exclude_if=lambda v: v is None
    )

    def check_model_digest(self) -> str | None:
        """접수 때 고른 모델과 비용 주체를 한 묶음으로 대조한다. 환경은 다시 읽지 않는다."""
        routes, preset = self.routes, self.bedrock_preset
        if self.mode == "mock":
            if preset or (
                routes
                and (
                    routes.main != "mock"
                    or routes.main_openai
                    or routes.overrides
                    or routes.automatic
                )
            ):
                raise ValueError("모의 확인에 외부 모델 경로가 있습니다.")
            return None
        if (
            not routes
            or not routes.main.strip()
            or routes.main == "mock"
            or routes.main_openai != (self.mode == "openai")
            or (routes.automatic and not routes.main_openai)
            or ModelRole.AGENT in routes.overrides
            or (preset and (self.mode != "bedrock" or routes.main != BEDROCK_PRESETS[preset]))
        ):
            raise ValueError("제안 확인의 모델 설정을 복원할 수 없습니다.")
        policy = self.model_dump(
            mode="json",
            include={"run_id", "mode", "routes", "bedrock_preset", "usage_key_id", "log_key_id"}
            | ({"access"} if self.access else set()),
        )
        return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()

    def validate_check(self) -> None:
        state = self.check
        if state is None:
            if self.task.source == "proactive" or self.view_version is not None:
                raise ValueError("확인 실행의 근거가 없습니다.")
            return
        if (
            not self.view_version
            or self.run_id != state.run_id
            or self.request_id != state.request_id
            or self.task != check_task(state.scope, state.task_id)
            or self.mode != state.model_mode
            or self.access != state.access
            or state.model_digest != self.check_model_digest()
            or self.voice_character is not None
            or self.memory_plan is not None
            or self.memory_note is not None
            or self.search is not None
        ):
            raise ValueError("확인 실행의 소유자나 실행 범위가 다릅니다.")
        question = self.clarification
        selection = state.selection
        binding = selection.binding
        if state.hold_ready and (state.version != 1 or selection != CheckSelection()):
            raise ValueError("최초 접수에만 보류 미전송 표식을 허용합니다.")
        if state.hold_pending and (state.version != 2 or selection != CheckSelection()):
            raise ValueError("재안내 보류를 기다리는 실행에 조회나 모델 진행 기록이 있습니다.")
        if binding is None:
            if (
                (state.version != 1 and not state.hold_pending)
                or self.waiting
                or question
                or self.answer
                or self.approval
            ):
                raise ValueError("확인 실행의 조회 근거가 없습니다.")
        elif (
            binding.run_id != state.run_id
            or binding.task_id != state.task_id
            or binding.owner != state.scope
            or binding.digest != state.basis_digest
        ):
            raise ValueError("확인 실행의 조회 근거가 다릅니다.")
        if question and question.status == "pending":
            if not selection.matches(question) or self.answer is not None:
                raise ValueError("확인 질문과 선택지가 다릅니다.")
        elif selection.question_id or selection.option_ids:
            raise ValueError("질문이 없는 대기 기록입니다.")
        if self.answer and (
            not question
            or question.status != "answered"
            or self.answer.question_id != question.question_id
        ):
            raise ValueError("답변과 질문이 다릅니다.")
        state.check_history()
        if state.execution:
            state.execution.validate_for(state)
            if state.decision and self.approval != state.execution.approval:
                raise ValueError("발신 권한과 실행 원본이 다릅니다.")
        decision = state.decision
        if bool(state.interrupt_id) != bool(state.call_id) or bool(state.call_id) != bool(
            self.waiting or self.answer or decision
        ):
            raise ValueError("응답할 중단과 호출을 확인할 수 없습니다.")
        if any(item.reason != "changed" or not item.responded for item in state.discards[:-1]):
            raise ValueError("처리되지 않은 과거 폐기가 남았습니다.")
        if old := state.pending_discard:
            if (
                old.reason != "changed"
                or old.transition_id != state.transition_id
                or self.waiting
                or self.approval
                or question
                or self.answer
                or not binding
            ):
                raise ValueError("폐기 이후 재판단 위치가 다릅니다.")
        if self.approval:
            candidate = state.candidate
            if (
                self.waiting == bool(decision)
                or question
                or self.answer
                or not candidate
                or candidate.proposal_id != state.proposal_id
                or (
                    not state.execution
                    and (
                        candidate.view.reason not in ("initial", "changed")
                        or candidate.previous_approval_id
                        != (state.discards[-1].approval_id if state.discards else None)
                    )
                )
                or self.approval.approval_id in {item.approval_id for item in state.discards}
                or (requires_v2(candidate.view) and not state.supports_v2)
            ):
                raise ValueError("확인한 후보와 승인 대기가 다릅니다.")
            if decision:
                if (
                    not decision.decision.approve
                    or decision.status != self.approval.status
                    or (not state.execution and decision.transition_id != state.transition_id)
                    or decision.candidate_version != candidate.candidate_version
                    or state.approval_notice
                    or not state.grant
                    or state.grant
                    != select_option(candidate, decision.decision, decision.decided_at)
                ):
                    raise ValueError("승인 당시의 선택과 저장된 권한이 다릅니다.")
                original = self.approval.model_copy(update={"status": ApprovalStatus.PENDING})
                candidate.validate_for(original, selection, self.view_version - 1)
            else:
                if state.grant or state.approval_notice != ApprovalNotice.for_approval(
                    state.scope, self.approval
                ):
                    raise ValueError("결정 전 권한이나 알림 기록이 올바르지 않습니다.")
                candidate.validate_for(self.approval, selection, self.view_version)
        elif (
            selection.candidate_id
            or selection.target_key
            or state.candidate
            or state.approval_notice
            or decision
            or state.grant
        ):
            raise ValueError("승인 대기가 없는 후보입니다.")

    @classmethod
    def for_restore(cls, key: str, value: dict, updated_at: datetime) -> "RunRecord | None":
        """정상 종료 표시만 정리 대상으로 돌려준다. 손상된 행은 덮어쓰지 않는다."""
        if isinstance(value, dict) and "terminal" in value:
            if len(value) != 1 or value["terminal"] not in (
                TaskStatus.COMPLETED,
                TaskStatus.PARTIAL_FAILED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            ):
                raise ValueError("잘못된 종료 표시")
            return None

        record = cls.model_validate(value)
        record.validate_check()
        if str(record.run_id) != key:
            raise ValueError("실행 ID 불일치")
        approval = record.approval
        question = record.clarification
        awaiting_approval = approval is not None and approval.status == ApprovalStatus.PENDING
        awaiting_answer = question is not None and question.status == "pending"
        if awaiting_approval + awaiting_answer != int(record.waiting):
            raise ValueError("실행 대기 상태 불일치")

        # 구버전 승인도 마지막 저장 후 30분까지만 허용한다. 재시작으로 기한을 늘리지 않는다.
        if awaiting_approval and record.check is None:
            deadline = updated_at + APPROVAL_TTL
            if approval.expires_at > deadline:
                record.approval = approval.model_copy(update={"expires_at": deadline})
        return record


def build_model(mode: Mode | BedrockPreset):
    if mode == "mock":
        return DemoModel()

    tracker = active_usage.get()
    return gateway.build(ModelRole.AGENT, (tracker and tracker.routes) or ModelRoutes.load(mode))


class Run:
    """실행을 먼저 시작하고 늦게 연결된 SSE 구독자에게도 처음부터 전달한다.

    승인이 필요하면 worker를 끝내고 waiting 상태가 된다. 결정을 받으면 새 worker가 이어 간다.
    """

    def __init__(
        self,
        message: str,
        mode: Mode,
        scope: Scope,
        *,
        voice: bool = False,
        voice_character: VoiceCharacter = "woman",
        phone: PhoneService | None = None,
        allow_phone_draft: bool = False,
        access: RunAccess | None = None,
        verify_access: AccessVerifier | None = None,
        storage: Storage | None = None,
        request_id: UUID | None = None,
        log_key_id: UUID | None = None,
        usage_key_id: UUID | None = None,
        mobile: MobileSession | None = None,
        learn: bool = True,
        previous: conversation.Exchange | None = None,
        continues: bool = False,
        previous_run_id: UUID | None = None,
        previous_visit: tuple[UUID, str] | None = None,
        chat_round: UUID | None = None,
    ):
        task = Task(task_id=uuid4(), scope=scope, source="user", goal=message)
        # 응답과 재조회가 모두 끊긴 시도는 모델 호출 전이다. 다시 써도 한 행만 남긴다.
        prior = storage.unconfirmed.get((scope, request_id)) if storage and request_id else None
        if prior and (prior.access != access or prior.allow_phone_draft != allow_phone_draft):
            # 저장 응답을 잃은 실행을 다른 키로 덮어쓸 수 없다.
            raise AccessRevoked
        run_id = prior.run_id if prior else uuid4()
        self._setup(run_id, task, mode, voice_character if voice else None, phone, storage)
        self.request_id = request_id
        self.allow_phone_draft = allow_phone_draft
        self.access = access
        if verify_access:
            self.verify_access = verify_access
        self.previous = previous
        self._continues = continues
        self._prior_id = previous_run_id
        self._prior_visit = previous_visit
        if chat_round:
            self.venues = VenueTools(round_id=chat_round, chat_only=True)
            self._sealed = chat_preferences.has_preference_block(message)
        self.received_at = conversation.now()
        if not learn:
            # 서버가 쓴 문장을 사용자의 말로 기억하지 않는다. 기억을 골라 쓰는 일은 그대로 한다.
            self.memory_note = ""
            # 서버가 어떤 기억을 보고 쓴 문장인지 이 실행은 모른다.
            self._sealed = True
        self.mobile = mobile
        if mobile:
            mobile.publish = self._mobile_result
        self.accepted = False
        self.log_key_id = log_key_id
        self.usage_key_id = usage_key_id
        self.bedrock_preset = bedrock_preset() if mode == "bedrock" else None
        self.routes = ModelRoutes.load(self.bedrock_preset or self.mode)
        self._launch()

    def _setup(
        self,
        run_id: UUID,
        task: Task,
        mode: Mode,
        voice_character: VoiceCharacter | None,
        phone: PhoneService | None,
        storage: Storage | None,
    ) -> None:
        self.mobile: MobileSession | None = None
        self.check: CheckState | None = None
        self.checks: CheckRequests | None = None
        self.closed_check: ClosedCheck | None = None
        self._pending_end: ClosedCheck | None = None
        self.view_version: int | None = None
        self._stored_view_version: int | None = None
        self.check_reason: CheckReason | None = None
        self._restored_stop: CheckInterrupt | None = None
        self._graph_ended = False
        self._checking_wait = False
        # 저장 검증을 통과했지만 시작 자격을 확인하지 못한 제안이다.
        # 원 자격이 돌아오면 감시자·조회 중 한 곳에서만 복원을 마친다.
        self._access_hold: asyncio.Lock | None = None
        self._submission: DecisionSubmission | None = None
        self._pending_check_write: dict | None = None
        self._pending_execution_write: tuple[dict, dict] | None = None
        self.id = run_id
        self.task = task
        self.phone = phone
        self.storage = storage or memory_storage()
        self.access: RunAccess | None = None
        self.verify_access = self.storage.verify_access
        self.allow_phone_draft = False
        self._unknown_origin = False
        self.mode = mode
        self.events: list[str] = []
        self._event_offset = 0
        self.summary: AgentEvent | None = None
        self.previews = RunPreviews()
        self.trace: RunTrace | None = None
        self.memory_note: str | None = None
        self.memory_plan: conversation.MemoryPlan | None = None
        self.previous: conversation.Exchange | None = None
        # 앱이 앞의 답에 이어 보낸 말이다. 앞말을 넘기지 못했어도 참이다.
        self._continues = False
        # 다음 실행에 넘길 추가 질문과 답, 이 대화에 들어 있을 수 있는 기억의 키
        self._asked: list[dict[str, str]] = []
        self._memory_keys: set[str] = set()
        # 지운 기억의 글이 남았을 수 있어 다음 실행에 넘기지 않는다.
        self._sealed = False
        self._prior_id: UUID | None = None
        self._prior_visit: tuple[UUID, str] | None = None
        self.venues: VenueTools | None = None
        # 1.5의 답장에는 대상 ID가 없다. 재시작 후에는 대기를 다시 표시해야 답할 수 있다.
        self.chat_shown: UUID | None = None
        self.chat_last_reply: tuple[UUID, int] | None = None
        self.chat_repeated: UUID | None = None
        self.venue_calendar: CalendarPlan | None = None
        self.venue_follow_up = False
        self.received_at: datetime | None = None
        self.voice_character = voice_character
        self.lookups: list[Lookup] = []
        self._approval: Approval | None = None
        self.clarification: Clarification | None = None
        self.answer: ClarificationAnswer | None = None
        self._submitting: ClarificationAnswer | None = None
        self.waiting = False
        self.restored = False
        self._reconfirm_phone = False
        self._recovery_only = False
        self.expired = False
        self.suspending = False
        self.expiry: asyncio.TimerHandle | None = None
        self.result: TaskResult | None = None
        self.frame = 0
        self.jpeg: str | None = None
        self.browser_progress: str | None = None
        self.search: web_search.SearchPreview | None = None
        self.sources: list[web_search.SearchSource] | None = None
        self.preview_url: str | None = None
        self.changed = asyncio.Event()
        self.worker: asyncio.Task | None = None
        self._slot: asyncio.Event | None = None
        self._save_lock = asyncio.Lock()
        self._ending: TaskResult | None = None
        self._commit: asyncio.Task | None = None
        self._retry: asyncio.TimerHandle | None = None
        self._cancellation: asyncio.Task | None = None

    @classmethod
    def from_proposal(
        cls,
        state: CheckState | ClosedCheck,
        checks: "CheckRequests",
        log_key_id: UUID | None = None,
        usage_key_id: UUID | None = None,
    ) -> "Run":
        task = check_task(state.scope, state.task_id)
        if isinstance(state, ClosedCheck):
            # 읽기 전용 결과의 권한 참조만 복원하고 모델 설정은 읽지 않는다.
            run = cls.__new__(cls)
            run._setup(state.run_id, task, state.model_mode, None, None, checks.storage)
            run.request_id = state.request_id
            run.accepted = run.restored = True
            run.log_key_id = run.usage_key_id = None
            run.bedrock_preset = run.routes = None
            run.checks = checks
            run.view_version = run._stored_view_version = state.view_version
            run.closed_check = state
            run.access = state.access
            run.result = state.result or TaskResult(
                task_id=state.task_id,
                status=state.status,
                message=check_message(state.status, state.reason, state.execution),
            )
            return run

        preset = bedrock_preset() if state.model_mode == "bedrock" else None
        record = RunRecord(
            run_id=state.run_id,
            request_id=state.request_id,
            task=task,
            mode=state.model_mode,
            bedrock_preset=preset,
            routes=ModelRoutes.load(preset or state.model_mode),
            voice_character=None,
            approval=None,
            waiting=False,
            events=[],
            lookups=[],
            trace=None,
            log_key_id=log_key_id,
            usage_key_id=usage_key_id,
            access=state.access,
            check=state,
            view_version=1,
        )
        record.check.model_digest = record.check_model_digest()
        record.validate_check()
        run = cls.from_record(record, None, checks.storage)
        run.checks = checks
        run.restored = False
        return run

    @classmethod
    def from_record(cls, record: RunRecord, phone: PhoneService | None, storage: Storage) -> "Run":
        """저장된 값만 읽는다. 모든 복원 정보가 유효할 때까지 작업을 예약하지 않는다."""
        if record.check and record.mode != "mock" and not record.routes:
            raise ValueError("제안 확인의 저장된 모델 경로가 없습니다.")
        run = cls.__new__(cls)
        run._setup(record.run_id, record.task, record.mode, record.voice_character, phone, storage)
        run.request_id = record.request_id
        run.venues = record.venues
        run.access = record.access
        run.allow_phone_draft = record.allow_phone_draft
        # 공용 실행에서 원 자격이 없으면 사용량 가명이나 새 로그인으로 대신하지 않는다.
        run._unknown_origin = (
            "access" not in record.model_fields_set and storage.verify_access is not None
        )
        if (
            record.approval
            and not record.check
            and record.approval.action.tool_name not in run.selected_actions()
        ):
            run._unknown_origin = True
        run.check = record.check
        run.view_version = run._stored_view_version = record.view_version
        run.accepted = True
        run.log_key_id = record.log_key_id
        run.usage_key_id = record.usage_key_id
        run.bedrock_preset = record.bedrock_preset
        run.routes = record.routes or ModelRoutes.load(
            record.bedrock_preset or record.mode, legacy=True
        )
        run.restored = True
        if run._unknown_origin and not record.check:
            return run
        run.events = record.events
        run.previews = record.previews
        run.lookups = record.lookups
        run.search = record.search
        run.approval = record.approval
        run.clarification = record.clarification
        run.answer = record.answer
        run.waiting = record.waiting
        run.memory_note = conversation.safe_note(record.memory_note)
        run.memory_plan = record.memory_plan
        run.previous = record.previous
        run.received_at = record.received_at
        if record.trace is not None:
            run.trace = run._trace(record.trace)
        return run

    def _trace(self, saved=None) -> RunTrace:
        return RunTrace(
            self.task,
            self._record,
            run_id=self.id,
            saved=saved,
            key_id=self.log_key_id,
            progress=self,
            mock=self.mode == "mock",
        )

    def _launch(
        self, *, restoring: bool = False, slot: asyncio.Event | None = None, reconcile: bool = False
    ) -> None:
        previous = self.worker
        slot = self._slot = slot or run_capacity().reserve()
        self._saved: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        async def execute():
            # 승인안 저장이 결정보다 늦게 덮어쓰지 않도록 이전 작업을 먼저 끝낸다.
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
                if self._ending is not None or self._cancellation is not None:
                    return
            await slot.wait()
            if reconcile:
                if await self._can_resume():
                    await self._close_interrupted_execution()
                return
            self.trace = self.trace or self._trace()
            self.trace.restoring_decision = restoring
            tracker = self.trace.usage or UsageTracker(log=self.trace.log)
            tracker.routes = self.routes
            tracker.quotas = self.storage.quotas
            if self.usage_key_id is not None:
                tracker.quota_subject = QuotaSubject.key(self.usage_key_id)
                tracker.meter = self.storage.usage, self.usage_key_id
            with using(tracker), bind_access(self.access, self.verify_access):
                if self.mobile is not None:
                    # 기기 관찰은 일반 그래프, 기억 저장, 활동 기록과 체크포인트를 거치지 않는다.
                    await self.authorize()
                    self.mobile.trace = self.trace
                    self.accepted = True
                    self._saved.set_result(True)
                    await self.mobile.serve()
                else:
                    await self._execute()

        def release_slot(worker: asyncio.Task) -> None:
            # 최초 예약과 DB 재조회 후 다시 얻은 자리를 같은 순서로 반환한다.
            # 다음 worker가 이미 시작됐으면 그 worker의 자리는 반환하지 않는다.
            if self.worker is worker and self._slot is not None:
                self._release(self._slot)

        self.worker = asyncio.create_task(execute())
        self.worker.add_done_callback(release_slot)

    def _mobile_result(self, status: TaskStatus, message: str) -> None:
        self.result = TaskResult(task_id=self.task.task_id, status=status, message=message)
        if self.trace:
            self.trace.finish(
                cancelled=status == TaskStatus.CANCELLED,
                failure="모바일 탐색 중단" if status == TaskStatus.FAILED else None,
            )
            # 취소나 만료 직후 도착한 모델 이벤트가 최종 실행 요약을 덮지 않도록 한다.
            self.trace.on_event = None
        self.changed.set()

    async def wait_saved(self) -> bool:
        """이번 worker의 첫 저장을 기다린다. 저장 전에 실패하거나 취소되면 False다."""
        saved = self._saved
        # 요청이 끊겨도 실행을 취소하지 않고, 다음 승인안의 저장과 섞지 않는다.
        await asyncio.wait((saved, self.worker), return_when=asyncio.FIRST_COMPLETED)
        if not saved.done() or saved.cancelled() or saved.exception() is not None:
            return False
        return saved.result()

    def _release(self, slot: asyncio.Event) -> None:
        # 승인 대기 직후 재개됐다면 이전 worker가 새 자리를 반환하면 안 된다.
        if self._slot is slot:
            self._slot = None
            run_capacity().release(slot)

    async def retained(self) -> bool | None:
        """미완료 실행만 확인한다. 조회 실패는 만료와 구분한다."""
        if self.expired:
            return False
        if self.mobile is not None:
            return True
        store = self.storage.store
        if not self.accepted or self._ending is not None:
            return True
        try:
            if self.checks is not None:
                body = await self.checks.ledger.body(self.id)
                present = body is not None and ("closed_check" in body) == (
                    self.closed_check is not None
                )
            elif isinstance(store, RuntimeStore):
                present = await store.has_live_run(self.id)
            else:
                return True
        except Exception:
            return None
        if present or self._ending is not None or self._cancellation is not None:
            return True
        self.expired = True
        self.waiting = False
        if self.expiry:
            self.expiry.cancel()
        self.changed.set()
        if self.worker is not asyncio.current_task():
            await self._stop()
        return False

    def _check_origin(self) -> None:
        if self._unknown_origin or (
            self.verify_access and self.access is None and (self.usage_key_id or self.log_key_id)
        ):
            raise AccessRevoked
        if self.access and self.access.scope and self.access.scope != self.task.scope:
            raise AccessRevoked

    async def authorize(self) -> None:
        self._check_origin()
        await check_access(self.access, self.verify_access)

    async def authorize_reader(self, subscriber: RunAccess | None) -> None:
        # 별도 허용된 종료 요약에는 대기 카드나 대화 원문이 없다.
        if self.closed_check and self.access is None:
            await check_access(subscriber, self.verify_access)
            return
        if self.access != subscriber:
            raise AccessRevoked
        await self.authorize()

    async def _can_resume(self) -> bool:
        # 복원 목록에 담은 뒤 실행 자리를 기다리던 사이에도 만료될 수 있다.
        # 저장부터 하면 보관 기한이 연장되므로 먼저 유효성을 확인한다.
        while (valid := await self.retained()) is None:
            if self.submitting_answer:
                # 답변을 아직 쓰지 않았다. 같은 질문에 다시 답할 수 있게 한다.
                self._submitting = None
                self._wait_for_input()
                return False
            if not self._saved.done():
                self._saved.set_result(False)
            self._release(self._slot)
            await asyncio.sleep(ANSWER_RECHECK_SECONDS)
            await self._reacquire()
        return valid

    async def _reacquire(self) -> None:
        self._slot = run_capacity().reserve()
        await self._slot.wait()

    async def resume_after_report(self, until: datetime) -> bool:
        """이미 발신한 실행은 자리 대기가 끝나도 미발신으로 만료시키지 않는다."""
        seconds = min(REPORT_SLOT_TIMEOUT_SECONDS, (until - self.now()).total_seconds())
        if seconds <= 0:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        slot = self._slot = run_capacity().reserve()
        acquired = False
        try:
            async with asyncio.timeout_at(deadline):
                await slot.wait()
            acquired = loop.time() < deadline and self.now() < until
            return acquired
        except TimeoutError:
            return False
        finally:
            # 시간 초과와 취소가 자리 배정과 겹쳐도 다음 대기자에게 넘긴다.
            if not acquired:
                self._release(slot)

    def _search_progress(self, preview: web_search.SearchPreview) -> None:
        if self.voice_character is None:
            preview = preview.model_copy(update={"acknowledgement": "찾아볼게요"})
        self.search = preview
        self._output("search", search=preview.model_dump())

    def _browser_progress(self, progress, jpeg, url):
        self.browser_progress = progress
        if jpeg:
            self.frame += 1
            self.jpeg = jpeg

    @property
    def approval(self) -> Approval | None:
        """화면이나 호출부에서 중첩 인자를 바꿔도 대기 중인 승인 원본을 보존한다."""
        return self._approval.model_copy(deep=True) if self._approval is not None else None

    @approval.setter
    def approval(self, value: Approval | None) -> None:
        self._approval = value.model_copy(deep=True) if value is not None else None

    @property
    def active(self) -> bool:
        """동시 실행 한도에 포함되는지. 승인을 기다리는 실행은 자리를 차지하지 않는다."""
        return self._slot is not None and self._slot.is_set()

    @property
    def pending_question(self) -> Clarification | None:
        if self.waiting and self.clarification and self.clarification.status == "pending":
            return self.clarification
        return None

    def now(self) -> datetime:
        return self.checks.providers.now() if self.checks else datetime.now(UTC)

    @property
    def check_unavailable(self) -> bool:
        return self.result is None and bool(
            self._access_hold
            or self._cancellation
            or self._ending
            or self._checking_wait
            or self._submission
            or self._pending_execution_write
        )

    @property
    def saving_approval(self) -> bool:
        return bool(self._pending_check_write and self._pending_check_write.get("approval"))

    @property
    def booking_view(self) -> BookingApprovalView | None:
        if (
            self.check
            and self.waiting
            and self.approval
            and self.check.candidate
            and not self._access_hold
            and not self._checking_wait
            and not self._submission
            and not self._cancellation
            and not self._ending
            and not self.expired
            and not self.suspending
            and self.now() < self.approval.expires_at
            and self.checks.providers.can_approve(self.check.scope, self.check.proposal_id)
        ):
            return self.check.candidate.view
        return None

    def view(self, after: int | None = None, *, booking_v2: bool = False) -> RunView:
        current = self.booking_view
        message = self.result.message if self.result else None
        if current and not booking_v2 and requires_v2(current):
            current = None
            message = "승인 조건을 모두 표시할 수 있는 앱에서 다시 확인해 주세요."
        state = self.closed_check or self.check
        decision = state.decision.decision if state and state.decision else None
        execution = state.execution if state else None
        if execution:
            decision = decision or execution.decision.decision
            if not self.waiting and not self.result:
                message = "실행 기록을 확인하고 있습니다. 아직 최종 결과를 안내할 수 없습니다."
        elif decision and not self.result:
            message = "선택한 승인을 저장했습니다. 아직 전화하거나 일정을 바꾸지 않았습니다."
        booking_state = (
            BookingViewState(
                view_version=self.view_version, current=current, latest_decision=decision
            )
            if booking_v2 and self.view_version
            else None
        )
        if self.closed_check and self.result:
            # 첫 종료 응답과 재시작 뒤 조회에 동일한 최소 결과를 표시한다.
            previews = RunPreviews()
            return RunView(
                run_id=self.id,
                task_id=self.task.task_id,
                mode=self.mode,
                status=self.result.status,
                message=self.result.message,
                lookups=[],
                summary=None,
                task_preview=previews.task(self.task.source),
                result_preview=self.closed_check.result_preview
                or previews.result(self.result.status, None),
                booking_state=booking_state,
                booking_result=self.closed_check.booking_result,
                result_version=self.closed_check.result_version
                if self.closed_check.result
                else None,
            )
        status = TaskStatus.RUNNING
        if self.waiting:
            status = (
                TaskStatus.WAITING_CLARIFICATION
                if self.pending_question
                else TaskStatus.WAITING_APPROVAL
            )
        approval = self.approval
        progress = result = None
        if self.result is None and execution and not self.waiting:
            status = (
                TaskStatus.VERIFICATION_PENDING
                if execution.finished or (self._recovery_only and not self.active)
                else TaskStatus.RUNNING
            )
        elif self.result is None and decision and not self.waiting:
            status = TaskStatus.PENDING
            progress = ProgressPreview(
                stage="queued", title="승인을 저장했습니다. 아직 실행하지 않았습니다."
            )
        elif self.result is None:
            progress = self.previews.progress(
                status=status,
                active=self.active,
                resuming=self.restored or approval is not None or self.answer is not None,
            )
        else:
            status = self.result.status
            result = self.previews.result(
                status,
                approval.status if approval else None,
                unknown=bool(approval and approval.recovery_reason == "unknown_outcome"),
            )
        return RunView(
            mobile=self.mobile.grant if self.mobile else None,
            approval=approval if self.checks is None else None,
            booking_approval=current.approval if current else None,
            booking_state=booking_state,
            clarification=public_check_question(self.pending_question)
            if self.check
            else self.pending_question,
            task_preview=self.previews.task(self.task.source),
            progress_preview=progress,
            result_preview=result,
            run_id=self.id,
            task_id=self.task.task_id,
            mode=self.mode,
            frame=self.frame,
            jpeg=self.jpeg if after is not None and after < self.frame else None,
            browser_progress=self.browser_progress,
            search=self.search,
            sources=self.sources,
            preview_url=self.preview_url,
            status=status,
            message=message,
            lookups=self.lookups if self.result else [],
            summary=self.summary if self.result else None,
            venue_calendar=self.venue_calendar if self.result else None,
            venue_follow_up=bool(self.result and self.venue_follow_up),
        )

    def _record(self, event: AgentEvent) -> None:
        approval = self._approval
        approved = approval and approval.status == ApprovalStatus.APPROVED
        self.previews.record(event, approved_tool=approval.action.tool_name if approved else None)
        self.summary = event
        if event.tool_name:
            self.storage.refresh_widgets(self.task.scope)
        self.events.append(f"data: {event.model_dump_json(exclude_none=True)}")
        self.changed.set()

    def _event(self, name: str, **fields) -> str:
        data = json.dumps({"run_id": str(self.id), **fields}, ensure_ascii=False)
        return f"event: {name}\ndata: {data}"

    def _output(self, name: str, **fields) -> None:
        # 검색 미리보기, 답변과 음성은 실행 추적(AgentEvent)에 넣지 않는다.
        self.events.append(self._event(name, **fields))
        self.changed.set()

    def _lookup(self, day: str, result: str) -> None:
        self.lookups.append(Lookup(input={"day": day}, output=result))

    def capture_progress(self) -> RunProgress:
        # 마지막 실행 기록 이후의 추적·검색 이벤트만 남긴다. 음성·화면은 제외한다.
        progress = RunProgress(
            trace=self.trace.snapshot(),
            event_offset=self._event_offset,
            events=self._saved_events(self._event_offset),
            previews=self.previews.model_dump(mode="json"),
            lookups=[item.model_dump(mode="json") for item in self.lookups],
            search=self.search.model_dump(mode="json") if self.search else None,
        )
        if self.venues:
            progress["venues"] = self.venues.model_dump(mode="json")
        return progress

    def restore_progress(self, progress: RunProgress) -> None:
        if "venues" in progress:
            if not self.venues:
                raise ValueError("매장 도구가 없는 실행입니다.")
            self.venues.restore(VenueTools.model_validate(progress["venues"]))
        # 이미 기록한 이벤트는 다시 보내지 않는다. 화면 정보는 같은 시점의 값으로 교체한다.
        offset = max(0, len(self.events) - progress["event_offset"])
        self.events.extend(progress["events"][offset:])
        self.previews.restore(progress["previews"])
        self.lookups = [Lookup.model_validate(item) for item in progress["lookups"]]
        search = progress["search"]
        self.search = web_search.SearchPreview.model_validate(search) if search else None
        self.changed.set()

    async def _stored(self, expected: dict) -> bool | None:
        """쓰기 응답만 유실됐을 수 있다. 같은 ID의 다른 단계는 성공으로 보지 않는다."""
        try:
            if self.checks is not None:
                body = await self.checks.ledger.body(self.id)
                if "closed_check" in expected and self._pending_end:
                    if latest := confirmed_close(self._pending_end, body):
                        self._pending_end = latest
                        return True
                    return False
                return body == expected
            saved = await self.storage.store.aget(RUNS, str(self.id))
        except CheckCorrupt:
            return False
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling():
                raise
            return None
        return saved is not None and saved.value == expected

    async def _save(self, record: RunRecord | None = None) -> None:
        async with self._save_lock:
            if self.expired or self._ending is not None or self._cancellation is not None:
                return
            if self.check is not None:
                await self._save_check(record or self._recovery_record())
                return
            # store에 전달한 쓰기는 worker를 취소해도 진행될 수 있다. 먼저 끝난 뒤 잠금을 넘긴다.
            value = (record or self._recovery_record()).model_dump(mode="json")
            write = asyncio.create_task(self.storage.store.aput(RUNS, str(self.id), value))
            try:
                await asyncio.shield(write)
            except (Exception, asyncio.CancelledError):
                if asyncio.current_task().cancelling():
                    await asyncio.gather(write, return_exceptions=True)
                    raise
                if not self.accepted:
                    confirmed = await self._stored(value)
                    if confirmed:
                        return
                    if confirmed is None and self.request_id is not None:
                        self.storage.remember_unconfirmed(
                            self.task.scope,
                            self.request_id,
                            self.id,
                            self.access,
                            self.allow_phone_draft,
                        )
                if self.trace:
                    self.trace.log.event("checkpoint", "failed", error_code="SAVE_FAILED")
                raise

    async def _save_check(self, record: RunRecord) -> None:
        # 답변과 대기 상태도 첫 저장과 같은 행에 기록한다. 쓰기 응답만 잃으면 전이를 재실행하지 않는다.
        version = self.check.version
        record.check = record.check.model_copy(
            update={"version": version + 1, "transition_id": uuid4()}
        )
        record.validate_check()
        value = record.model_dump(mode="json")
        self._pending_check_write = value
        while True:
            if (
                record.waiting
                and self.now() >= (record.clarification or record.approval).expires_at
            ):
                self._pending_check_write = None
                return
            write = asyncio.create_task(self.checks.ledger.save(self.id, value, version))
            try:
                await asyncio.shield(write)
                break
            except (Exception, asyncio.CancelledError) as exc:
                if asyncio.current_task().cancelling():
                    await asyncio.gather(write, return_exceptions=True)
                    raise
                confirmed = await self._stored(value)
                if confirmed is None or record.waiting:
                    if not self._saved.done():
                        self._saved.set_result(False)
                    if self._slot is not None:
                        self._release(self._slot)
                    while confirmed is None:
                        await asyncio.sleep(ANSWER_RECHECK_SECONDS)
                        confirmed = await self._stored(value)
                if confirmed:
                    break
                if isinstance(exc, (CheckConflict, CheckCorrupt)):
                    self._pending_check_write = None
                    self.expired = True
                    self.waiting = False
                    self.changed.set()
                    raise
                if not record.waiting:
                    self._pending_check_write = None
                    raise
                # 그래프 중단은 이미 기록됐다. 모델을 재호출하지 않고 같은 대기만 저장한다.
                await asyncio.sleep(ANSWER_RECHECK_SECONDS)
        self.check = record.check
        self._stored_view_version = record.view_version
        self._pending_check_write = None

    def _saved_events(self, start: int = 0) -> list[str]:
        # 재시작하면 최종 답변을 처음부터 다시 만들므로 전송하던 음성은 저장하지 않는다.
        voice = (
            i
            for i in range(start, len(self.events))
            if self.events[i].startswith("event: sentence\n")
        )
        return self.events[start : next(voice, None)]

    def _recovery_record(self) -> RunRecord:
        return RunRecord(
            run_id=self.id,
            check=self.check,
            view_version=self.view_version,
            request_id=self.request_id,
            task=self.task,
            mode=self.mode,
            bedrock_preset=self.bedrock_preset,
            routes=self.routes,
            voice_character=self.voice_character,
            approval=self.approval,
            clarification=self.clarification,
            answer=self.answer,
            waiting=self.waiting,
            previews=self.previews,
            events=self._saved_events(),
            lookups=self.lookups,
            search=self.search,
            trace=self.trace.snapshot() if self.trace else None,
            log_key_id=self.log_key_id,
            usage_key_id=self.usage_key_id,
            access=self.access,
            allow_phone_draft=self.allow_phone_draft,
            memory_note=self.memory_note,
            memory_plan=self.memory_plan,
            previous=self.previous,
            venues=self.venues,
            received_at=self.received_at,
        )

    async def _save_memory(self, plan: conversation.MemoryPlan | None, note: str | None) -> None:
        self.memory_plan, self.memory_note = plan, note
        if plan is not None:
            self._sealed = self._sealed or bool(plan.forget)
            self._memory_keys |= plan.saved_keys(self.id)
        await self._save()
        if plan is None:
            self.storage.evidence_changed(self.task.scope)

    async def _finish_memory_plan(self) -> None:
        """중단되기 전에 고른 대로 마저 지우고 저장한다. 다른 준비가 실패해도 남지 않게 먼저 한다."""
        plan = self.memory_plan
        if plan is None:
            return
        legacy = not plan.checks_deletions and bool(plan.remember or plan.sensitive)
        if not conversation.enabled() or legacy:
            # 구버전의 미완료 저장은 삭제와 구별할 수 없다. 요청한 삭제만 끝낸다.
            plan = plan.model_copy(update={"remember": [], "sensitive": []})
        memories = MemoryStore(self.storage.store, self.task.scope)
        said_at = self.received_at or self.trace.started_at
        if self.request_id:
            # 다시 받은 실행이 중단됐을 수 있다. 처음 받은 시각을 쓴다.
            said_at = (await memories.receive(self.request_id, said_at)).said_at
        note, _ = await conversation.apply_plan(plan, self.id, memories, self.request_id, said_at)
        if legacy and not plan.forget:
            note = conversation.UNKNOWN_NOTE
        await self._save_memory(None, note)

    async def _memory_failed(self, exc: Exception) -> None:
        self.trace.log.event("memory", "failed", error_code=failure_code(exc))
        message = model_failure(exc, MEMORY_FAILED)
        await self._finish(TaskStatus.FAILED, message, code=failure_code(exc))

    async def _finish(self, status: TaskStatus, message: str, *, code: str | None = None) -> None:
        if code and self.trace:
            self.trace.model_failure_code = code
        await self._complete(TaskResult(task_id=self.task.task_id, status=status, message=message))

    async def _complete(self, result: TaskResult) -> None:
        if self.expired:
            return
        # 첫 종료 원인만 채택한다. 저장 중 접속이 끊기거나 뒤늦게 취소해도 같은 결과를 쓴다.
        if self._ending is not None:
            await self._commit_end()
            return
        if self._cancellation is not None and result.status != TaskStatus.CANCELLED:
            return
        self.waiting = False
        self.answer = None
        self._submitting = None
        if self.expiry:
            self.expiry.cancel()
        if self.search and self.voice_character is None and result.status == TaskStatus.COMPLETED:
            message, self.sources, self.preview_url = web_search.resolve_answer(
                result.message, self.search
            )
            result = result.model_copy(update={"message": message})
        if self.check is None and result.status != TaskStatus.COMPLETED:
            notice = conversation.retry_notice(self.memory_note, self.memory_plan)
            result = result.model_copy(update={"message": result.message + notice})
        if self.check is not None:
            result = result.model_copy(
                update={
                    "message": check_message(result.status, self.check_reason, self.check.execution)
                }
            )
        self._ending = result
        await self._commit_end()

    async def _commit_end(self) -> None:
        await asyncio.shield(self._start_commit())

    def _start_commit(self) -> asyncio.Task:
        assert self._ending is not None
        if self._retry:
            self._retry.cancel()
            self._retry = None
        if self._commit is None or (self._commit.done() and self.result is None):
            self._commit = asyncio.create_task(self._persist_end(self._ending))
        return self._commit

    async def _persist_end(self, result: TaskResult) -> None:
        key = str(self.id)
        marker = {"terminal": result.status.value}
        async with self._save_lock:
            try:
                if self._submission and self._submission.uncertain:
                    await self._submission.resolve_before_cancel()
                if self.result is not None:
                    return
                if self.check is not None:
                    # 취소가 먼저 도착해도 이 실행이 보낸 쓰기만 대조한 뒤 그 버전에서 닫는다.
                    if pending := self._pending_check_write:
                        if await self.checks.ledger.body(self.id) == pending:
                            self.check = CheckState.model_validate(pending["check"])
                            self._stored_view_version = pending["view_version"]
                        self._pending_check_write = None
                    if self._pending_end is None:
                        ref = self.check.model_dump(include=set(CheckRef.model_fields))
                        ref.update(version=self.check.version + 1, transition_id=uuid4())
                        if (
                            self.check_reason in ("stale", "access_revoked", "followup_revoked")
                            and self.check.candidate
                            and not self.check.decision
                        ):
                            old = DiscardRecord(
                                approval_id=self.check.candidate.view.approval.approval_id,
                                candidate_version=self.check.candidate.candidate_version,
                                interrupt_id=self.check.interrupt_id,
                                call_id=self.check.call_id,
                                reason=self.check_reason,
                                transition_id=ref["transition_id"],
                            )
                            ref["discards"] = (*self.check.discards, old)
                        self._pending_end = build_closed_check(
                            CheckRef.model_validate(ref),
                            result.status,
                            self.check_reason,
                            view_version=self._stored_view_version + 1,
                            expires_at=await self.checks.ledger.expires_at(self.id),
                            closed_at=self.now(),
                        )
                    marker = {"closed_check": self._pending_end.model_dump(mode="json")}
                    await self.checks.ledger.save(self.id, marker, self.check.version)
                else:
                    await self.storage.store.aput(RUNS, key, marker)
            except Exception as exc:
                stored = await self._stored(marker)
                if not stored:
                    if isinstance(exc, (CheckConflict, CheckCorrupt)) and stored is False:
                        self.expired = True
                        self.changed.set()
                        return
                    logger.warning("실행 종료 저장 미확정")
                    # DB 복구 뒤에는 종료 저장만 다시 시도한다. 작업을 다시 시작하지 않는다.
                    if not self.suspending:
                        self._retry = asyncio.get_running_loop().call_later(
                            END_RETRY_SECONDS, self._start_commit
                        )
                    return

        if self._pending_end:
            self.closed_check, self._pending_end = self._pending_end, None
            self._ending = result = self.closed_check.result
        await self._publish_end(result)

    async def _publish_end(self, result: TaskResult) -> None:
        key = str(self.id)
        # 이벤트와 결과는 같은 이벤트 루프 차례에 공개한다.
        self.trace = self.trace or self._trace()
        self.trace.suspended = False
        self.trace.finish(
            cancelled=result.status == TaskStatus.CANCELLED,
            failure=result.message if result.status == TaskStatus.FAILED else None,
        )
        if self.closed_check:
            self.view_version = self.closed_check.view_version
            self.approval = self.clarification = None
            self.check = None
        self.result = result
        if self.search and self.search.status == "searching":
            self.search = None  # 검색 도중 취소되면 마지막 조회에서 진행 중으로 보이지 않게 한다.
        self.changed.set()
        if self.closed_check is not None:
            self.checks.runs.pop(self.id, None)
            self.checks.on_result(self.closed_check)
            await _cleanup_check(self.checks, self.closed_check, self.trace.log)
        else:
            await _cleanup(self.storage, key, self.trace.log)
        # 복원 대상에서 빠진 뒤 한 번만 남긴다. 내역 저장 실패로 실행을 재시도하지 않는다.
        try:
            await self.storage.activities.record(
                self.task.scope,
                self.task.source,
                result.status,
                self.previews,
                self.approval.status if self.approval else None,
            )
        except Exception:
            if self.trace:
                self.trace.log.event("activity", "failed", error_code="SAVE_FAILED")
        self.storage.refresh_widgets(self.task.scope)

    def suggested_visit(self) -> tuple[UUID, str] | None:
        if (
            self.result
            and self.result.status == TaskStatus.COMPLETED
            and self.venue_follow_up
            and self.venues
            and not self.chat_only
        ):
            return self.venues.suggested_visit(self.result.message)
        return None

    def exchange(self) -> conversation.Exchange | None:
        """사용자가 이 답에 이어 말할 때 다음 실행에 넘길 말. 넘기면 안 되면 None이다."""
        if (
            self.result is None
            or self.result.status != TaskStatus.COMPLETED
            or self.checks is not None
            or self.mobile is not None
            # 재시작 전에 저장하거나 지운 기억과 주고받은 질문은 기록에 남지 않는다.
            or self.restored
            or self._sealed
            or self.memory_note == conversation.UNKNOWN_NOTE
            # 서버가 바로 답한 일정은 모델에 보내지 않는다.
            or not self.trace.model_calls
            or self.now() - self.summary.occurred_at >= CLARIFICATION_TTL
        ):
            return None
        said = [
            {"role": "user", "text": self.task.goal},
            *self._asked,
            {"role": "assistant", "text": self.result.message},
        ]
        # "응" 다음에 번호만 보내도 처음 부탁을 알 수 있게 더 앞의 말도 한도까지 넘긴다.
        older = self.previous.messages if self.previous else []
        while older and (
            older[0]["role"] != "user"
            or sum(len(m["text"]) for m in (*older, *said)) > RECENT_MAX_CHARS
        ):
            older = older[1:]
        return conversation.Exchange(
            messages=[*older, *said], memory_keys=sorted(self._memory_keys)
        )

    def _unconstrained_start(self) -> bool:
        return (
            self.check is None
            and not self.restored
            and not self.task.constraints
            and self.approval is None
            and self.clarification is None
            and self.answer is None
        )

    def _can_answer_directly(self) -> bool:
        return (
            self.voice_character is None
            and self.routes.automatic
            and not self._continues
            and self._unconstrained_start()
            and not conversation.enabled()
            and not self.memory_note
        )

    def _reply_options(self) -> tuple[Callable[[], Awaitable[None]] | None, bool]:
        """직접 답할 후보와 모델로 답할 때 기억 추출만 생략할지를 구분한다."""
        if (
            not self._unconstrained_start()
            or self.task.source != "user"
            or self.memory_note is not None
        ):
            return None, False

        goal = self.task.goal
        text = greeting_reply(goal)
        if self._continues:
            # 앞말이 만료됐어도 답은 모델이 한다. 숫자는 앞에서 물어본 전화번호일 수 있다.
            return None, text is not None

        skip_voice_extraction = text is not None
        if text is None and (calculation := calculate(goal)):
            text, op = calculation
            # "1588-1234"처럼 번호일 수 있는 식은 음성 모델이 답할 때 평소처럼 판단한다.
            skip_voice_extraction = op in ("+", "*", "×")
        if text is not None:
            reply = partial(self._finish_local_answer, text) if self.routes.automatic else None
            if self.voice_character is not None:
                return reply, skip_voice_extraction
            return reply, reply is None
        if self.voice_character is not None:
            return None, False
        if goal in ("뭐라고 했지?", "내가 뭐라고 했지?"):
            return None, True
        if day := schedule.requested_day(goal):
            if self.routes.automatic and self.storage.shared:
                return partial(self._read_schedule, day), False
            return None, True
        return None, schedule.is_bare_day_query(goal)

    def _voice_output(self) -> VoiceOutput | None:
        if self.voice_character is None:
            return None
        return VoiceOutput(
            self._output, synthesize=self.mode != "mock", character=self.voice_character
        )

    async def _finish_local_answer(self, text: str) -> None:
        if output := self._voice_output():
            try:
                output.feed(text)
                await output.finish()
            finally:
                await output.cancel()
            self.trace.raise_if_stopped()
        await self._finish(TaskStatus.COMPLETED, text)

    def _agenda(self, *, for_user: bool = False) -> ToolSpec:
        return ToolSpec(
            tool=schedule.schedule_tool(
                self.storage.store,
                self.task.scope,
                for_user=for_user,
                **({"reference": self.venues.bind} if self.venues and not for_user else {}),
            ),
            needs_approval=False,
            display_name="일정 조회",
        )

    async def _read_schedule(self, day: str) -> None:
        assert self.trace is not None
        spec = self._agenda(for_user=True)
        self.previews.register([spec])
        call = {
            "name": spec.tool.name,
            "args": {"day": day},
            "type": "tool_call",
            "id": str(self.id),
        }
        result = await self.trace.invoke_tool(spec.tool.name, spec.tool.ainvoke(call))
        self.trace.raise_if_stopped()
        ok = result.artifact == ToolOutcome.SUCCEEDED
        await self._finish(TaskStatus.COMPLETED if ok else TaskStatus.FAILED, result.text)

    @property
    def chat_only(self) -> bool:
        return bool(self.venues and self.venues.chat_only)

    def selected_actions(self) -> frozenset[str]:
        # 별도 시연 장부의 승인은 그 장부와 연결한 실행에서만 사용한다.
        actions = set()
        if self.venues:
            actions.update(CHAT_ACTIONS if self.chat_only else {"reserve_venue"})
        if (
            self.allow_phone_draft
            and self.mode != "mock"
            and self.phone
            and not self.chat_only
            and getattr(self.phone.client, "outbound_available", True)
        ):
            actions.add("make_phone_call")
        return frozenset(actions)

    def _tools(self) -> tuple[list[ToolSpec], list[str]]:
        """이 실행에 등록할 도구와 모델에 전달할 사용 규칙."""
        rules = []
        if (self.storage.shared or self.venues) and self.mode != "mock":
            agenda = self._agenda()
            rules.append(schedule.model_guidance(self.received_at or self.now()))
        else:
            # 독립 로컬 Playground와 사용자가 명시한 오프라인 실행에서만 예시를 사용한다.
            agenda = ToolSpec(
                tool=schedule_tool(self._lookup),
                needs_approval=False,
                display_name="가상 일정 조회",
                direct_answer=schedule_answer if self._can_answer_directly() else None,
            )
        tools = [agenda]
        if self.venues:
            rules.append(VENUE_RULES)
            if self.chat_only:
                rules.append(
                    "요청한 계획에 다음 방문이 남아 있다면 확정한 종료 시각과 이동 시간을 "
                    "반영해 제안하고 다음 대화에서 이어간다. 새 방문을 임의로 추가하지 않는다."
                )
            else:
                rules.extend((CHOICE_RULES, NEXT_VISIT_RULES))
                rules.append(
                    "사용자가 기기 일정 저장을 원하면 장부에서 확인한 예약 번호로 "
                    "prepare_venue_calendar 미리보기를 요청한다. 알림은 요청이 있을 때만 "
                    "요청 시각 기준으로 계산해 한국 시간대가 있는 remind_at으로 전달한다. "
                    "저장과 알림 등록은 사용자가 기기에서 별도 승인하고 확인한다."
                )
            if self.venues.previous:
                ref = event_ref(self.venues.previous)
                rules.append(
                    f"직전 예약에 대한 후속 요청이면 venue_reservations(event_ref='{ref}')로 "
                    "확정 내역을 확인한다. 앞 대화가 생략돼도 여기서 날짜와 인원을 알 수 있다."
                )
                if self._prior_visit:
                    rules.append(
                        f"직전 답변에서 언급한 미예약 후보는 {self._prior_visit[1]}이다. "
                        "이 제안에 이용 시간 등 조건만 답했다면 장부 확인 후 새 조건으로 "
                        "venue_availability를 다시 조회하고 선택과 별도 승인을 받는다. "
                        "사용자의 새 요청을 우선하며 의도가 모호하면 먼저 묻는다."
                    )
                elif not self.chat_only:
                    rules.append(
                        "조건만 답했을 때 대상 장소를 확인할 수 없으면 추측하지 말고 묻는다."
                    )
            tools.extend(
                self.venues.specs(
                    Book(self.storage, self.task.scope),
                    self.task,
                    self.id,
                    self.mode,
                    self.now,
                    self.trace.stop_requested.is_set,
                    self.clarification,
                    self.answer,
                )
            )
        if self.chat_only:
            rules.append(
                "텍스트 채팅이다. 사용자의 추가 정보는 ask_user로 요청한다. 서버가 질문과 승인안을 표시하고 자연어 답변을 받는다. 선택을 승인으로 간주하거나 별도 승인 문구를 만들지 않는다. "
                "일정 저장은 venue_reservations로 확인한 예약을 본인 Hearts 일정에만 추가한다. "
                "휴대폰 캘린더 동기화와 알림은 지원하지 않으며 처리했다고 말하지 않는다."
            )
            if conversation.enabled():
                preferences = chat_preferences.preference_specs(
                    self.storage,
                    self.task,
                    self.now,
                    self.trace.stop_requested.is_set,
                    self.clarification,
                    self.answer,
                )
                if preferences:
                    tools.extend(preferences)
                    rules.append(chat_preferences.RULES)
            return tools, rules
        if self.mode != "mock" and self.phone:
            if "make_phone_call" in self.selected_actions():
                rules.append(PHONE_RULES)
            elif not getattr(self.phone.client, "outbound_available", True):
                rules.append("실제 전화 발신은 보류 중이다. 전화나 발신 준비를 제안하지 않는다.")
            else:
                rules.append(
                    "전화 요청은 새 요청에서 전화 초안 허용을 선택하도록 안내한다. 임의로 검색하지 않는다."
                )
            tools.append(
                phone_tool(self.phone, stopped=self.trace.stop_requested if self.trace else None)
            )
        search = (
            self.mode != "mock"
            and self.task.scope.account_id is None
            and search_provider.provider() is not None
        )
        if search:
            rules.append(web_search.RULES)
            tool = web_search.search_tool(
                self._search_progress,
                numbered=self.voice_character is None,
                already_searched=self._search_finished,
            )
            tools.append(ToolSpec(tool=tool, needs_approval=False, display_name="웹 검색"))
        if self.mode != "mock" and transport.enabled():
            rules.append(web_search.BROWSER_RULES if search else WEB_RULES)
            tools.append(
                browser_spec(
                    build_browser_model, self.task, self._browser_progress, transport.SOCKET_DIR
                )
            )
        return tools, rules

    def _search_finished(self) -> bool:
        # 빈 목록과 조회 실패도 같은 검색의 최종 상태다. 결과를 받기 전에 중단된 요청은 이어 간다.
        return self.search is not None and self.search.status != "searching"

    def _search_answer_rules(self) -> str | None:
        if not self._search_finished():
            return None
        style = (
            web_search.TEXT_ANSWER_RULES
            if self.voice_character is None
            else web_search.VOICE_ANSWER_RULES
        )
        return f"{web_search.ANSWER_RULES}\n{style}"

    async def _unsafe_checkpoint(self) -> str | None:
        """지운 기억의 글이 저장된 대화에 남았을 수 있으면 이어 가지 않는 이유를 반환한다.

        이전 버전의 안내는 요청에 섞여 저장됐고, 이를 읽은 모델의 응답과 도구 인자에도 남을 수 있어
        그 부분만 떼어 낼 수 없다.
        """
        if self.memory_note is None:
            return None
        saved = await self.storage.saver.aget_tuple({"configurable": {"thread_id": str(self.id)}})
        values = saved.checkpoint["channel_values"] if saved else {}
        messages = values.get("messages")
        # 기억의 출처를 검증할 수 없는 옛 대화는 모델이나 도구에 넘기지 않는다.
        if not messages:
            return None
        if conversation.enabled() and "memory_evidence" in values:
            return None
        reason = "저장된 대화에 지운 기억이 남아 있을 수 있어 이어 가지 않았어요. "
        waiting = (values.get("approval") or {}).get("status") == ApprovalStatus.PENDING
        if len(values.get("requested", [])) > waiting:
            return reason + (
                "승인한 작업은 이미 실행됐을 수 있으니 결과를 먼저 확인한 뒤 다시 요청해 주세요."
            )
        return reason + "다시 요청해 주세요."

    async def _model(self):
        """확인과 승인 후 재개 모두 최초 실행의 경로·사용량 추적기를 쓴다."""
        if self.check is not None:
            if self.mode == "mock":
                if self.checks.providers.mock_model is None:
                    raise ValueError("모의 실행 제공자가 없습니다.")
                return self.checks.providers.mock_model()
            tracker = active_usage.get()
            if not tracker or not self.routes or tracker.routes != self.routes:
                raise ValueError("제안 확인의 모델 경로가 일치하지 않습니다.")
        model = await asyncio.to_thread(build_model, self.bedrock_preset or self.mode)
        self.trace.raise_if_stopped()
        return model

    async def resume_check_before(self, until: datetime) -> bool:
        """승인 전의 자리 대기와 재확인도 원래 확인 기한 안에서만 허용한다."""
        if self._slot is None and self.now() < until:
            try:
                async with asyncio.timeout((until - self.now()).total_seconds()):
                    await self._reacquire()
                    if not await self._can_resume():
                        return False
            except TimeoutError:
                await self.expire_unsent()
                return False
        if (
            self.checks._closing
            or self.suspending
            or self._cancellation
            or self.expired
            or self._ending
        ):
            return False
        if self.now() >= until:
            await self.expire_unsent()
            return False
        return True

    async def _registered_inputs(self) -> "CheckInputs | None":
        """접수한 실행만 원래 입력의 재등록을 기다린다. 진입한 발신은 결과 조회로만 복구한다."""
        state = self.check
        deadline = state.check_until
        if self._reconfirm_phone:
            deadline = min(
                state.execution.approval.expires_at,
                state.execution.grant.phone.requirements.dial_before,
            )
        while not (self.expired or self.suspending or self._cancellation or self._ending):
            if self.checks._closing:
                return None
            if deadline and self.now() >= deadline:
                break
            try:
                inputs = await self.checks.providers.prepared(
                    state.scope, state.proposal_id, restoring=True
                )
            except ProposalNotRegistered:
                if self._slot is not None:
                    self._release(self._slot)
                    if deadline and not self._reconfirm_phone:
                        deadline = await self.checks.retained_until(self, deadline)
                        if deadline is None:
                            return None
                    else:
                        # 이전 형식에는 확인 기한이 없다. 어느 경우에도 보관 기한은 늘리지 않는다.
                        until = await self.checks.ledger.expires_at(self.id)
                        deadline = min(deadline, until) if deadline else until
                remaining = (deadline - self.now()).total_seconds()
                if remaining > 0:
                    await asyncio.sleep(min(ANSWER_RECHECK_SECONDS, remaining))
                continue
            if self._slot is None:
                if deadline and not self._reconfirm_phone:
                    return inputs if await self.resume_check_before(deadline) else None
                await self._reacquire()
                if not await self._can_resume():
                    return None
                if deadline and self.now() >= deadline:
                    break
            return inputs
        else:
            return None
        # 등록 대기는 실행 자리를 쓰지 않는다. 만료 때도 재발신이나 재접수는 없다.
        await self.expire_unsent()
        return None

    async def _load_venues(self) -> None:
        # 시연 자료가 있는 계정에만 도구를 추가한다. 이전 대화 내용은 기존 전달 정책을 따른다.
        book = Book(self.storage, self.task.scope)
        try:
            ledger = await book.read()
            if self.chat_only:
                if (
                    not ledger
                    or self.venues.round_id != ledger.round_id
                    or not ledger.source.chat_only
                    or self.usage_key_id != ledger.chat_key
                ):
                    raise ValueError("채팅 원본이 변경되었습니다.")
            elif not ledger or ledger.source.chat_only:
                return
            else:
                self.venues = VenueTools(round_id=ledger.round_id)
            if self._prior_id and self._prior_id in ledger.links:
                try:
                    link = await book.restore(self._prior_id, self.now())
                except (KeyError, Changed):
                    return
                except ResourceReadError as exc:
                    if exc.code == "not_found":
                        return
                    raise
                if (
                    link.mode == self.mode
                    and self.now() < link.until
                    and link.source.round_id == ledger.round_id
                ):
                    self.venues.previous = link.source
                    self.venues.previous_run_id = self._prior_id
                    self.venues.events[event_ref(link.source)] = link.source
                    if self._prior_visit and (
                        self.chat_only
                        or len(link.rows) != 1
                        or link.rows[0].reservation_id != self._prior_visit[0]
                    ):
                        self._prior_visit = None
        except Exception as exc:
            self.trace.log.event("checkpoint", "failed", error_code=failure_code(exc))
            if self.chat_only:
                raise

    async def _execute(self) -> None:
        try:
            if self.accepted and not await self._can_resume():
                return
            await self.authorize()
            if not self.accepted and self.mode != "mock" and not self.check and not self.mobile:
                await self._load_venues()
            # 신규 실행과 승인 결정, 답변 모두 복원할 수 있는 상태에서만 접수를 알린다.
            if self._submitting is not None:
                if not await self._save_answer(self._submitting):
                    return
            elif self.check is None:
                await self._save()
            if self._cancellation is not None or self._ending is not None:
                return
            if not self._saved.done():
                self._saved.set_result(True)
            if not self.accepted and self.request_id is not None:
                self.storage.forget_unconfirmed(self.task.scope, self.request_id)
            self.accepted = True
            self.storage.refresh_widgets(self.task.scope)
            if self.suspending:
                return
            await self.authorize()
            if self._restored_stop is not None:
                stop, self._restored_stop = self._restored_stop, None
                await self._save_wait(stop=stop, approval=stop.approval)
                return
            if self.check and (self.check.decision or self.check.execution):
                try:
                    await self._approved_checkpoint()
                except Exception as exc:
                    if self._pending_execution_write:
                        return
                    if not self.check or not self.check.execution:
                        raise
                    execution = self.check.execution
                    if (
                        self._reconfirm_phone
                        and not execution.phone.entered_at
                        and not self.suspending
                        and not self._pending_check_write
                        and isinstance(exc, ValueError)
                        and not isinstance(exc, CheckCorrupt)
                    ):
                        if self.now() >= execution.approval.expires_at:
                            await self.expire_unsent()
                        else:
                            self.check_reason = "unverified"
                            await self._finish(
                                TaskStatus.FAILED, "기존 발신 조건을 확인하지 못했습니다."
                            )
                        return
                    if (
                        not self.suspending
                        and not self._cancellation
                        and not self._ending
                        and not self._pending_check_write
                        and not self.waiting
                        and execution.phone.observed_at
                        and (not execution.calendar or execution.calendar.observed_at)
                        and not isinstance(exc, (CheckConflict, CheckCorrupt))
                    ):
                        # 이미 저장된 외부 결과가 있다면 그래프의 마지막 단계 오류로 지우지 않는다.
                        self.check_reason = "error"
                        await self._finish(TaskStatus.FAILED, "저장한 작업 근거를 확인했습니다.")
                        return
                    # 진입 뒤 저장 장애는 종료 근거가 아니다. 최신 R과 중단을 남겨
                    # 재시작 때 같은 작업을 조회한다. 정상 중단 표식을 발급하지 않는다.
                    self._recovery_only = True
                    logger.warning("승인 실행 기록 대조 필요 (%s)", type(exc).__name__)
                return
            self.trace.raise_if_stopped()
            reply = active = None
            skip_extraction = False
            if self.check is None:
                if reason := await self._unsafe_checkpoint():
                    await self._finish(TaskStatus.FAILED, reason)
                    return
                try:
                    await self._finish_memory_plan()
                    if (self.routes.automatic and not self._continues) or (
                        self.mode != "mock" and conversation.enabled()
                    ):
                        reply, skip_extraction = self._reply_options()
                    if reply and conversation.enabled():
                        active = await conversation.load_active(
                            self.task, self.storage.store, self.now()
                        )
                        if self.voice_character is not None and active.records:
                            # 기억이 있는 음성 요청은 말투 등 선호를 반영하도록 모델이 답한다.
                            reply = None
                except (AccessRevoked, AccessUnavailable):
                    raise
                except Exception as exc:
                    await self._memory_failed(exc)
                    return
                self.trace.raise_if_stopped()
                if reply and (active is None or not active.records):
                    await reply()
                    return
            # SDK 인증 확인 중에도 다른 요청과 취소를 처리할 수 있게 한다.
            if self.check is not None:
                findings = CheckFindings()
                try:
                    inputs = await self._registered_inputs()
                    if inputs is None:
                        return
                    tools = await self.checks.tools_for(self, findings, inputs)
                    if tools is None:
                        return
                except (ResourceReadError, TimeoutError, ConnectionError) as exc:
                    self.trace.raise_if_stopped()
                    self.check_reason = read_issue(exc) or "unverified"
                    await self._finish(
                        TaskStatus.FAILED, "접수한 제안의 근거를 확인하지 못했습니다."
                    )
                    return
                self.trace.raise_if_stopped()
                if self.check.version == 1 or self.check.hold_pending:
                    # 모델 진입 전에 조회 범위를 고정한다. 그래프가 유실돼도 최초 접수로 오인하지 않는다.
                    self.check.hold_ready = False
                    self.check.hold_pending = False
                    await self._save()
                if deadline := self.check.check_until:
                    findings.evidence_until = min(deadline, findings.evidence_until or deadline)
                if not findings.evidence_until:
                    raise ValueError("확인 근거의 기한이 없습니다.")
                if not await self.resume_check_before(findings.evidence_until):
                    return
                model, rules = await self._model(), []
            else:
                model = await self._model()
                tools, rules = self._tools()
            # 서버에서 답할 수 있는 요청과 단일 가상 일정은 공공데이터 후보가 필요하지 않다.
            if (
                self.check is None
                and reply is None
                and not self.chat_only
                and self.mode != "mock"
                and self.task.scope.account_id is None
                and not (
                    not self.storage.shared
                    and self._can_answer_directly()
                    and schedule_day(self.task.goal)
                )
            ):
                public = await public_tools.select(self.task.goal)
                self.trace.raise_if_stopped()
                if public:
                    tools.extend(public)
                    rules.append(public_tools.RULES)
            self.previews.register(tools)
            context = memory = None
            # 중단된 그래프는 체크포인트의 키와 버전만 복원한다. 다시 고르거나 학습하지 않는다.
            if (
                self.check is None
                and self.mode != "mock"
                and conversation.enabled()
                and self.approval is None
                and self.clarification is None
            ):
                try:
                    turn = await conversation.use_memory(
                        self.task,
                        self.id,
                        model,
                        self.storage.store,
                        note=self.memory_note,
                        request_id=self.request_id,
                        said_at=self.received_at or self.trace.started_at,
                        save=self._save_memory,
                        throttle_delays=BEDROCK_THROTTLE_DELAYS,
                        active=active,
                        read_only=reply is not None,
                        skip_extraction=skip_extraction,
                        forget_only_message=chat_preferences.deletion_message(self.task.goal)
                        if self.chat_only
                        else None,
                        previous=self.previous,
                        clock=self.now if active is not None else conversation.now,
                    )
                    context = turn.context
                    if not context.recent_messages:
                        self.previous = None
                    if turn.evidence is not None:
                        # 보내기 직전에 지워져 판단에서 빠진 기억도 앞말에는 남아 있을 수 있다.
                        self._memory_keys |= turn.evidence.versions.keys()
                        memory = MemoryInput(self.storage.store, turn.evidence, conversation.now)
                except (AccessRevoked, AccessUnavailable):
                    raise
                except Exception as exc:
                    await self._memory_failed(exc)
                    return
                self.trace.raise_if_stopped()
                if reply and not context.memories:
                    await reply()
                    return
            elif self.check is None and self.memory_note is not None and conversation.enabled():
                memory = MemoryInput(
                    self.storage.store,
                    Evidence(scope=self.task.scope, versions={}),
                    conversation.now,
                )
            if context is not None or memory is not None:
                model.max_tokens = MEMORY_ANSWER_MAX_TOKENS
            elif self.previous is not None and not self.previous.memory_keys:
                context = Context(scope=self.task.scope, recent_messages=self.previous.messages)
            if self.check is None and self.memory_note:
                rules.append(self.memory_note)
            agent = AgentRuntime(
                model,
                tools=tools,
                selected_actions=None if self.check else self.selected_actions(),
                routes=self.routes,
                answer_rules=self._search_answer_rules if self.check is None else None,
                choice_review=review_choice if self.venues and not self.chat_only else None,
                memory=memory,
                checkpointer=self.storage.saver,
                allow_clarification=True,
                check_selection=self.check.selection if self.check else None,
                check_findings=findings if self.check else None,
                check_version=self.check.version if self.check else 1,
                check_ready=(
                    lambda: self.checks.providers.can_approve(
                        self.check.scope, self.check.proposal_id
                    )
                )
                if self.check
                else None,
                check_now=self.now,
                check_view_version=(self.view_version or 1) + 1,
                throttle_delays=BEDROCK_THROTTLE_DELAYS if self.mode != "mock" else (),
            )
            output = self._voice_output()
            try:
                self._event_offset = len(self.events)
                result = await agent.run(
                    self.task.model_copy(update={"constraints": [*self.task.constraints, *rules]}),
                    trace=self.trace,
                    finish_trace=False,
                    context=context,
                    answer_stream=output if self.mode != "mock" else None,
                    decision=self.approval,
                    clarification_answer=self.answer,
                    check_reply=self._check_reply(),
                    check_discard=self._check_discard(),
                )
                if output and self.mode == "mock" and result.status == TaskStatus.COMPLETED:
                    output.feed(result.message)
                    await output.finish()
            finally:
                # 결과를 공개하고 DB를 정리하는 동안 늦은 음성이 SSE에 추가되지 않게 한다.
                if output:
                    await output.cancel()
            self.trace.raise_if_stopped()
            await self.authorize()
            self.answer = None
            if self.check and (discard := self._check_discard()):
                snapshot = await agent.graph.aget_state(agent._thread(self.id))
                if discard_consumed(snapshot, self.id, discard):
                    self.check.mark_responded()
            if self.check and result.status in (
                TaskStatus.WAITING_CLARIFICATION,
                TaskStatus.WAITING_APPROVAL,
            ):
                stop = await agent.pending_check(self.id)
                self.trace.raise_if_stopped()
                await self._save_wait(stop=stop, approval=stop.approval)
                return
            if result.status == TaskStatus.WAITING_CLARIFICATION:
                question = await agent.pending_clarification(self.id)
                self.trace.raise_if_stopped()
                self.clarification = question
                self._output("clarification", question_id=str(question.question_id))
                self._wait_for_input()
                await self._save()
                return
            if result.status == TaskStatus.WAITING_APPROVAL:
                approval = await agent.pending_approval(self.id)
                self.trace.raise_if_stopped()
                self.clarification = None
                self.approval = approval
                if not approval.recovery_reason:
                    self.previews.propose(approval.action.tool_name)
                # 승인 내용은 소유권을 검사하는 조회 API에서만 가져온다.
                self._output("approval", approval_id=str(approval.approval_id))
                self._wait_for_input()
                await self._save()
                return
            if self.check and result.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
                # 모델이 확인 여부나 실행 성공을 단정해도 검증된 후보가 없으면 완료로 알리지 않는다.
                self.check_reason = (
                    check_review_reason(
                        findings.reviewed, failed=result.status == TaskStatus.FAILED
                    )
                    if findings.reviewed
                    else "unverified"
                )
                if self.check_reason == "call_unsupported":
                    await self._finish(TaskStatus.COMPLETED, "지원 여부를 확인했습니다.")
                else:
                    await self._finish(TaskStatus.FAILED, "처리 근거가 부족합니다.")
                return
            if self.venues and result.status == TaskStatus.COMPLETED:
                self.venue_calendar, self.venue_follow_up = await self.venues.publish(
                    Book(self.storage, self.task.scope),
                    self.approval,
                    self.id,
                    self.mode,
                    self.now(),
                )
                if self.chat_only and (
                    receipt := self.venues.chat_receipt(self.approval, self.previews)
                ):
                    # 다음 대화에도 사용자가 본 검증 결과만 넘긴다.
                    result = result.model_copy(update={"message": receipt})
                self.trace.raise_if_stopped()
            await self._complete(result)
        except MemoryChanged as exc:
            await self._memory_failed(exc)
        except CheckExpired:
            await self.expire_unsent()
        except StaleProblem as exc:
            self.check_reason = self.invalid_wait_reason(exc)
            await self._finish(TaskStatus.CANCELLED, "검토한 조건이 달라졌습니다.")
        except asyncio.CancelledError:
            if self.accepted and not self.suspending and self._cancellation is None:
                await self._finish(TaskStatus.CANCELLED, "실행을 중지했습니다.")
        except (AccessRevoked, AccessUnavailable) as exc:
            revoked = isinstance(exc, AccessRevoked)
            self.trace.log.event(
                "task", "stopped", error_code="ACCESS_REVOKED" if revoked else "ACCESS_UNAVAILABLE"
            )
            if self.accepted:
                if revoked:
                    await self._finish(
                        TaskStatus.CANCELLED, "실행 권한이 만료되거나 회수되었습니다."
                    )
                else:
                    await self._finish(TaskStatus.FAILED, "실행 권한을 확인하지 못해 중지했습니다.")
        except (OpenAIConfigError, BedrockConfigError) as exc:
            await self._finish(TaskStatus.FAILED, str(exc))
        except Exception as exc:
            # 접수 전 실패는 실행 결과나 활동이 아니다. 종료 저장 재시도도 예약하지 않는다.
            if not self.accepted:
                logger.warning("실행 접수 저장 미확정 (%s)", type(exc).__name__)
                return
            # 그래프가 노드 중단을 일반 예외로 전달해도 서버 종료 중에는 복원 기록을 유지한다.
            if self.suspending and asyncio.current_task().cancelling():
                return
            logger.warning("Agent 실행 실패 (%s)", type(exc).__name__)
            error = "Agent 실행에 실패했습니다."
            if self.mode == "openai" and not self.trace.model_calls:
                error = "OpenAI를 시작할 수 없습니다. 서버 설정을 확인하세요."
            elif self.mode == "bedrock" and not self.trace.model_calls:
                error = "Bedrock을 시작할 수 없습니다. 서버의 AWS 인증 설정을 확인하세요."
            await self._finish(TaskStatus.FAILED, error)

        finally:
            self.jpeg = None

    @property
    def dial_expired(self) -> bool:
        return bool(
            self.check
            and self.check.grant
            and not (self.check.execution and self.check.execution.phone.entered_at)
            and self.now() >= self.check.grant.phone.requirements.dial_before
        )

    async def expire_unsent(self):
        if not (self._ending or self._cancellation or self.result):
            self.check_reason = "expired"
            await self._finish(TaskStatus.CANCELLED, "발신 시간이 지났습니다.")

    async def _stop_approved_check(self) -> None:
        # 실행 준비 실패 시 미진입 작업은 시작하지 않고, 기존 전송만 원래 결과로 대조한다.
        if self.check.execution.phone.entered_at:
            self._recovery_only = True
            await self._close_interrupted_execution()
        else:
            self.check_reason = "unverified"
            await self._finish(TaskStatus.FAILED, "발신 조건을 확인하지 못했습니다.")

    async def _approved_checkpoint(self) -> None:
        """승인된 중단에서 같은 그래프를 이어 간다. 최종 판정 전에는 결과를 공개하지 않는다."""
        self._recovery_record().validate_check()
        execution = self.check.execution
        if not execution:
            return
        if execution.finished:
            await self._finish(TaskStatus.COMPLETED, "처리 근거를 확인했습니다.")
            return
        if execution.cancelled:
            await self._finish(TaskStatus.CANCELLED, "실행을 중지했습니다.")
            return
        if self.dial_expired:
            await self.expire_unsent()
            return
        if self._reconfirm_phone and (
            not self.check.supports_v2 or self.now() >= execution.approval.expires_at
        ):
            self.check_reason = "expired" if self.check.supports_v2 else "display"
            await self._finish(TaskStatus.CANCELLED, "재확인하지 못했습니다.")
            return
        # 미진입 재확인은 이전 선택을 담은 중단만 만든다. 실행부가 돌아올 때까지
        # 다른 승인과 마찬가지로 _valid_wait에서 기한과 원본을 확인한 뒤에만 공개한다.
        if not self._reconfirm_phone and not self.checks.providers.can_approve(
            self.check.scope, self.check.proposal_id
        ):
            await self._stop_approved_check()
            return
        inputs = None
        if self._reconfirm_phone:
            try:
                inputs = await self._registered_inputs()
            except ResourceReadError:
                await self._stop_approved_check()
                return
            if inputs is None:
                return
        try:
            model = await self._model()
        except Exception as exc:
            logger.warning("승인 후 모델 준비 실패 (%s)", type(exc).__name__)
            await self._stop_approved_check()
            return
        engine = CheckExecution(self, inputs=inputs)
        tools = execution_tools(engine)
        self.previews.register(tools)
        agent = AgentRuntime(
            model,
            tools=tools,
            routes=self.routes,
            checkpointer=self.storage.saver,
            # 발신 후 계정과 대상은 고정된다. 새 조건은 대안 승인으로만 받고,
            # 구 버전에서 이미 열린 질문은 기존 중단 지점에서만 재개한다.
            allow_clarification=False,
            check_selection=self.check.selection,
            check_now=self.now,
            check_view_version=self.view_version + 1,
            check_execution=engine,
            throttle_delays=BEDROCK_THROTTLE_DELAYS if self.mode != "mock" else (),
        )
        self._event_offset = len(self.events)
        result = await agent.run(
            self.task,
            trace=self.trace,
            finish_trace=False,
            clarification_answer=self.answer,
            check_reply=self._check_reply(),
        )
        self.trace.raise_if_stopped()
        if result.status in (TaskStatus.WAITING_CLARIFICATION, TaskStatus.WAITING_APPROVAL):
            stop = await agent.pending_check(self.id)
            await self._save_wait(stop=stop, approval=stop.approval)
            return
        await engine.finish()
        if result.status == TaskStatus.FAILED:
            self.check_reason = "error"
        await self._finish(result.status, "저장한 작업 근거를 확인했습니다.")

    def _check_discard(self) -> CheckDiscard | None:
        if self.check and (old := self.check.pending_discard):
            return CheckDiscard(old.approval_id, old.interrupt_id, old.call_id, old.transition_id)
        return None

    def _check_reply(self) -> CheckReply | None:
        if self.check and self.answer:
            return CheckReply(self.check.interrupt_id, self.check.call_id, self.clarification)
        return None

    async def restore_check(self, reader: AgentRuntime) -> None:
        """실행 행과 그래프의 우선순위를 정한다. 확인 없이 모델·도구를 재호출하지 않는다."""
        snapshot = await reader.graph.aget_state(reader._thread(self.id))
        state = self.check
        if not snapshot.values:
            if self.waiting or self.answer or (state.version != 1 and not state.hold_pending):
                raise ValueError("확인 실행의 체크포인트가 사라졌습니다.")
            return
        if not state.selection.binding:
            raise ValueError("그래프를 시작한 확인 기록이 없습니다.")
        if "execute" in snapshot.next and not state.execution:
            raise ValueError("확인 단계에서 실행을 복원할 수 없습니다.")
        if state.discards:
            old = state.discards[-1]
            discard = CheckDiscard(
                old.approval_id, old.interrupt_id, old.call_id, old.transition_id
            )
            if not discard_consumed(snapshot, self.id, discard):
                if old.responded:
                    raise ValueError("폐기된 중단으로 되돌아갈 수 없습니다.")
                return
            if snapshot.interrupts:
                state.mark_responded()
        if reply := self._check_reply():
            if not reply_consumed(snapshot, self.id, self.answer, state.selection, reply):
                return
        if not snapshot.interrupts:
            if not snapshot.next and not self.waiting:
                review = snapshot.values.get("completion_review")
                selection = CheckSelection.model_validate(snapshot.values.get("check_selection"))
                if (
                    selection.binding != state.selection.binding
                    or snapshot.values.get("authorized_request_ref")
                    or snapshot.values.get("approval")
                    or snapshot.values.get("clarification")
                    or (
                        review
                        and (
                            not isinstance(review, dict)
                            or review.get("repair") is not False
                            or type(review.get("version")) is not int
                            or not 0 < review["version"] <= state.version
                            or not isinstance(review.get("unmet"), list)
                        )
                    )
                ):
                    raise ValueError("완료된 그래프와 저장한 실행의 범위가 다릅니다.")
                if not state.execution:
                    if (
                        not review
                        or review["version"] != state.version
                        or state.decision
                        or snapshot.values.get("check_approved")
                        or review["unmet"] not in ([], ["check"])
                    ):
                        raise ValueError("완료된 확인의 근거가 없습니다.")
                    self.check_reason = check_review_reason(
                        review, failed=bool(snapshot.values.get("failure"))
                    )
                    self._graph_ended = True
                    return
                execution = state.execution
                expected = approval_reference(
                    execution.approval,
                    execution.candidate,
                    execution.interrupt_id,
                    execution.phone.call_id,
                )
                if snapshot.values.get("check_approved") != expected or not (
                    execution.finished or review or snapshot.values.get("failure")
                ):
                    raise ValueError("완료된 그래프와 마지막 승인 근거가 다릅니다.")
                if snapshot.values.get("failure"):
                    self.check_reason = "error"
                self._graph_ended = True
            if self.waiting or (state.decision and not state.execution):
                raise ValueError("대기를 입증하는 그래프 중단이 없습니다.")
            return
        stop = read_interrupt(snapshot, self.id)
        binding = stop.selection.binding
        if (
            binding.task_id != self.task.task_id
            or binding.owner != self.task.scope
            or binding.digest != state.basis_digest
        ):
            raise ValueError("다른 확인 실행의 중단입니다.")
        if state.execution and not self.waiting and state.interrupt_id != stop.interrupt_id:
            if stop.candidate:
                state.execution.check_followup(stop.candidate)
            self._restored_stop = stop
            return
        if self.waiting or state.decision:
            original = self.approval
            if state.decision:
                original = original.model_copy(update={"status": ApprovalStatus.PENDING})
            if (
                stop.interrupt_id != state.interrupt_id
                or stop.call_id != state.call_id
                or stop.selection != state.selection
                or stop.candidate != state.candidate
                or stop.approval != original
                or stop.clarification != self.clarification
            ):
                raise ValueError("확인 대기와 그래프 중단이 다릅니다.")
            return
        if (
            self.answer
            and stop.clarification
            and self.answer.question_id == stop.clarification.question_id
        ):
            raise ValueError("답변을 저장한 질문의 중단 ID가 변경됐습니다.")
        # 그래프 저장 직후 실행 행을 쓰기 전에 멈췄다. 그래프를 재실행하지 않는다.
        self._restored_stop = stop
        self.answer = None

    async def _save_wait(self, *, stop: CheckInterrupt, approval: Approval | None) -> None:
        """그래프의 원래 중단만 저장하고 확인 뒤 한 번 공개한다."""
        question = stop.clarification
        if approval != stop.approval or stop.selection.binding.digest != self.check.basis_digest:
            raise ValueError("확인 대기와 접수 근거가 다릅니다.")
        if stop.candidate and requires_v2(stop.candidate.view) and not self.check.supports_v2:
            self.check_reason = "display"
            await self._finish(TaskStatus.FAILED, "승인 범위를 표시할 수 없습니다.")
            return
        state = self.check.model_copy(
            update={
                "selection": stop.selection,
                "decision": None,
                "grant": None,
                "interrupt_id": stop.interrupt_id,
                "call_id": stop.call_id,
                "candidate": stop.candidate,
                "approval_notice": ApprovalNotice.for_approval(self.task.scope, approval)
                if approval
                else None,
            }
        )
        record = self._recovery_record().model_copy(
            update={
                "waiting": True,
                "clarification": question,
                "approval": approval,
                "check": state,
                "answer": None,
                "view_version": self.view_version + 1,
            }
        )
        record.validate_check()
        if not await self._valid_wait(record):
            return
        await self._save(record)
        if self._cancellation or self._ending or self.expired or self.suspending:
            return
        if self.check.transition_id != record.check.transition_id:
            self.check_reason = "expired"
            await self._finish(TaskStatus.CANCELLED, "응답 시간이 지났습니다.")
            return
        if not await self._valid_wait(record):
            return
        self.view_version = record.view_version
        self.answer = None
        self.clarification, self.approval = question, approval
        self._wait_for_input()
        if approval and self.checks.delivery:
            self.checks.delivery.wake()
        if question:
            self._output("clarification", question_id=str(question.question_id))
        else:
            self._output("approval", approval_id=str(approval.approval_id))

    async def _valid_wait(self, record: RunRecord) -> bool:
        """외부 조회 중에는 저장 잠금을 잡지 않는다. 불명확하면 같은 후보만 재검사한다."""
        deadline = (record.clarification or record.approval).expires_at
        while not (self.expired or self.suspending or self._cancellation or self._ending):
            if self.now() >= deadline:
                self.check_reason = "expired"
                await self._finish(TaskStatus.CANCELLED, "응답 시간이 지났습니다.")
                return False
            if not record.approval:
                return True
            try:
                self.checks.providers.require_ready(record.check.scope, record.check.proposal_id)
                await self.checks.verify_candidate(self, record.check)
                self.checks.providers.require_ready(record.check.scope, record.check.proposal_id)
            except StaleProblem as exc:
                self.check_reason = self.invalid_wait_reason(exc)
                await self._finish(TaskStatus.CANCELLED, "검토한 조건이 달라졌습니다.")
                return False
            except (ResourceReadError, TimeoutError, ConnectionError):
                self._checking_wait = True
                if self._slot is not None:
                    self._release(self._slot)
                remaining = (deadline - self.now()).total_seconds()
                if remaining > 0:
                    await asyncio.sleep(min(ANSWER_RECHECK_SECONDS, remaining))
                continue
            self._checking_wait = False
            if self.now() < deadline:
                return not (self.expired or self.suspending or self._cancellation or self._ending)
        return False

    def invalid_wait_reason(self, exc: StaleProblem) -> CheckReason:
        if isinstance(exc, ResolvedProblem):
            return "resolved"
        # 재확인·대안은 이미 저장한 통화와 결정 근거를 승인 전 안내로 덮지 않는다.
        if isinstance(exc, RevokedProblem):
            if self.check.execution:
                return "followup_revoked"
            if not self.check.decision:
                return "access_revoked"
        return "stale"

    async def close_wait(self, reason: CheckReason, approval_id: UUID | None = None):
        # 저장 중에는 행 잠금 이후의 시각이 기준이다. 이전 타이머로 새 대기를 닫지 않는다.
        if approval_id and (not self.approval or self.approval.approval_id != approval_id):
            return
        if self._submission:
            if reason == "expired" and self.approval and self.now() >= self.approval.expires_at:
                self._submission.cancel_read()
            return
        if self.check and self.waiting and not self.submitting_answer:
            self.check_reason = reason
            await self.cancel()

    def _wait_for_input(self) -> None:
        self.waiting = True
        self.storage.refresh_widgets(self.task.scope)
        if self._slot is not None:
            self._release(self._slot)
        if question := self.pending_question:
            seconds = (question.expires_at - self.now()).total_seconds()
            self.expiry = asyncio.get_running_loop().call_later(
                max(0, seconds), self._expire_question
            )
            return
        seconds = (self.approval.expires_at - self.now()).total_seconds()
        if self.check is not None:
            self.expiry = asyncio.get_running_loop().call_later(
                max(0, seconds),
                lambda aid=self.approval.approval_id: asyncio.create_task(
                    self.close_wait("expired", aid)
                ),
            )
            return
        self.expiry = asyncio.get_running_loop().call_later(
            max(0, seconds), self.decide, ApprovalStatus.EXPIRED
        )

    def _expire_question(self) -> None:
        if not (question := self.pending_question):
            return
        self.waiting = False
        if self.check:
            self.check_reason = "expired"
        self.clarification = question.model_copy(update={"status": "expired"})
        if self.trace:
            self.trace.log.event("clarification", "expired", call_id=question.question_id)
        previous = self.worker

        async def expire():
            # 직전 대기 상태 저장이 끝난 후 정리한다. 모델과 실행 슬롯은 필요 없다.
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            if self.result is None:
                await self._finish(
                    TaskStatus.CANCELLED, "답변 시간이 만료되어 실행을 중지했습니다."
                )

        self.worker = asyncio.create_task(expire())

    @property
    def submitting_answer(self) -> bool:
        """저장 중인 질문은 재제출 가능한 대기 질문으로 노출하지 않는다."""
        return self._submitting is not None

    @property
    def answer_unconfirmed(self) -> bool:
        """요청에는 이미 저장 미확인을 알렸고, DB에서 결과를 확인 중이다."""
        return self.submitting_answer and self._saved.done()

    async def _check_answer_write(self, record: RunRecord) -> bool:
        expected = record.model_dump(mode="json")
        confirmed = await self._stored(expected)
        if confirmed is not None:
            return confirmed
        # 쓰기와 조회 모두 응답이 없으면 HTTP는 503으로 끝내고 읽기만 재시도한다.
        self._saved.set_result(False)
        self._release(self._slot)
        while confirmed is None:
            await asyncio.sleep(ANSWER_RECHECK_SECONDS)
            confirmed = await self._stored(expected)
        return confirmed

    async def _save_answer(self, answer: ClarificationAnswer) -> bool:
        # 공개 중인 질문을 바꾸지 않고 답변과 재개 상태를 한 행으로 저장한다.
        question = self.pending_question
        if question is None:
            return False
        answered = question.model_copy(update={"status": "answered"})
        record = self._recovery_record().model_copy(
            update={"waiting": False, "clarification": answered, "answer": answer}
        )
        if self.check is not None:
            selection = self.check.selection.answered(answer)
            record.check = self.check.model_copy(update={"selection": selection})
            record.view_version = self.view_version + 1
        try:
            await self._save(record)
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling():
                raise
            if self.check is not None or not await self._check_answer_write(record):
                self._submitting = None
                if self._cancellation is None and not self.suspending and not self.expired:
                    self._wait_for_input()  # 원래 expires_at이 지났으면 즉시 만료된다.
                return False

        if self._cancellation is not None or self.suspending:
            return False
        self.waiting = False
        self.view_version = record.view_version
        self.clarification = answered
        self.answer = answer
        self._submitting = None
        if self.check is None:
            self._asked += [
                {"role": "assistant", "text": question.preview.title},
                {"role": "user", "text": question.resolve(answer)},
            ]
        if self._slot is None:
            # 재조회 중 양보한 실행 자리를 다시 확보한 뒤에만 모델을 호출한다.
            await self._reacquire()
            return await self._can_resume()
        return True

    async def submit_answer(self, answer: ClarificationAnswer) -> bool:
        question = self.pending_question
        if not question or question.question_id != answer.question_id or self.submitting_answer:
            return False
        if self.now() >= question.expires_at:
            self._expire_question()
            return False
        question.resolve(answer)
        if self.check is not None:
            self.check.selection.answered(answer)
            if answer.text:
                answer = answer.model_copy(update={"text": "추가 정보 수신"})
        self.expiry.cancel()
        self._submitting = answer
        self._launch()
        if not await self.wait_saved():
            raise AnswerSaveError
        return True

    async def submit_check_decision(
        self, decision: BookingDecision, *, booking_v2: bool
    ) -> RunView:
        from .check_decision import DecisionSubmission

        return await DecisionSubmission(self, decision).submit(booking_v2=booking_v2)

    def decide(self, status: ApprovalStatus, edits: dict[str, str] | None = None) -> bool:
        """기다리던 승인안에 결정을 한 번만 적용하고 실행을 이어 간다."""
        approval = self.approval
        if self.check is not None or not self.waiting or self.pending_question or approval is None:
            return False
        action = approval.action
        if action.tool_name not in self.selected_actions():
            raise ValueError("이 요청에서 선택하지 않은 작업입니다.")
        if edits is not None:
            if approval.recovery_reason:
                raise ValueError("재확인 중인 요청은 수정할 수 없습니다.")
            tools, _ = self._tools()
            spec = next((s for s in tools if s.tool.name == action.tool_name), None)
            if status != ApprovalStatus.APPROVED or not spec or not spec.revise:
                raise ValueError("이 요청은 수정할 수 없습니다.")
            preview = approval.preview
            if preview and not edits.keys() <= {item.key for item in preview.inputs}:
                raise ValueError("승인 화면에 없는 항목은 수정할 수 없습니다.")
            # 검증 실패 시 원래 초안과 만료 타이머를 유지한다.
            if spec.revise is revise_call:
                edits = normalize_call_edits(edits)
            arguments = spec.revise(action.model_copy(deep=True).arguments, edits.copy())
            # 미리보기 유무와 관계없이 사용자가 지정한 인자만 바꾼다.
            if not same_arguments(arguments, action.arguments | edits):
                raise ValueError("수정 요청과 무관한 항목이 변경되었습니다.")
            action = action.model_copy(update={"arguments": arguments})
            if preview:
                preview.check_inputs(action)
        self.expiry.cancel()
        self.waiting = False
        self.approval = approval.model_copy(update={"status": status, "action": action})
        self._launch()
        return True

    def defer_execution_write(self, before: dict, written: dict) -> None:
        """저장 응답과 직후 조회를 모두 잃었다. 이 전이만 대조하고 새 전송은 금지한다."""
        self._recovery_only = True
        self._pending_execution_write = before, written
        self.checks._track(self._recover_execution_write())

    def _isolate_execution(self, expected: dict) -> None:
        self.checks.quarantine(self.id, expected)
        self._pending_execution_write = None
        self.expired = True
        self.changed.set()

    async def _recover_execution_write(self) -> None:
        # 원래 작업과 취소가 모두 잠금을 놓은 뒤 한 번만 복구한다. 대기 중에는 실행 자리를 쓰지 않는다.
        before, written = self._pending_execution_write
        while await self.checks._retry_due():
            if self.expired or self.suspending or self._ending or self.result:
                return
            if any(t and not t.done() for t in (self.worker, self._cancellation)):
                continue
            async with self._save_lock:
                try:
                    body = await self.checks.ledger.body(self.id)
                    # 버전만 맞는 다른 전이나 다른 작업을 이 실행의 결과로 채택하지 않는다.
                    if body is not None and body != written and body != before:
                        raise CheckCorrupt("실행 저장의 전이가 다릅니다.")
                    if not body or not await self.checks.ledger.verify_history(self.id, body):
                        self._pending_execution_write = None
                        self.expired = True
                        self.changed.set()
                        return
                    record = RunRecord.model_validate(body)
                    record.validate_check()
                except (ValueError, CheckConflict):
                    self._isolate_execution(written)
                    return
                except Exception:
                    continue
                if self.expired or self.suspending or self.checks._closing:
                    return
                self.check = record.check
                self._stored_view_version = record.view_version
                self._pending_execution_write = None
                self.changed.set()
            if self._cancellation or self.check.execution.cancelled:
                await self.cancel()
            else:
                self._launch(reconcile=True)
            return

    async def _close_interrupted_execution(self) -> None:
        """저장된 진입의 결과만 읽는다. 모델 재개나 미진입한 후속 작업은 허용하지 않는다."""
        if not self.check.execution.finished:
            try:
                engine = CheckExecution(self)
                await engine.reconcile_cancelled()
                await engine.finish()
            except Exception as exc:
                if self._pending_execution_write or self._cancellation:
                    return
                if isinstance(exc, (ValueError, CheckConflict)):
                    self._isolate_execution(self._recovery_record().model_dump(mode="json"))
                    return
                logger.warning("중단 작업의 종료 표식 미확인 (%s)", type(exc).__name__)
        await self._finish(TaskStatus.COMPLETED, "저장한 작업 근거를 확인했습니다.")

    async def cancel(self, *, revoked: bool = False) -> None:
        if self.mobile:
            self.mobile.end(TaskStatus.CANCELLED, "실행을 중지했습니다.")
            return
        if self.result is not None:
            # SSE에 공개한 결과를 바꾸거나 진행 중인 기록 정리를 중단하지 않는다.
            return
        if self._cancellation is not None and not self._cancellation.done():
            await asyncio.shield(self._cancellation)
            return
        if self._ending is not None:
            await self._commit_end()
            return
        # 중단을 기다리기 전에 승인·답변과 예약된 실행을 차단한다.
        if revoked and self.trace:
            self.trace.log.event("task", "stopped", error_code="ACCESS_REVOKED")
        if self._submission:
            self._submission.stop_check()
        if question := self.pending_question:
            self.clarification = question.model_copy(update={"status": "cancelled"})
        self.waiting = False
        if self.expiry:
            self.expiry.cancel()
        stopped = self._stop()
        self._cancellation = asyncio.create_task(self._cancel(stopped))
        await asyncio.shield(self._cancellation)

    def _stop(self) -> asyncio.Future:
        if self.trace:
            self.trace.stop_requested.set()
        if self.worker is None:
            return asyncio.gather()
        if not self.worker.done() and not self.worker.cancelling():
            self.worker.cancel()
        return asyncio.gather(self.worker, return_exceptions=True)

    async def _cancel(self, stopped: asyncio.Future) -> None:
        if self._pending_execution_write:
            return  # 저장 대조가 끝나면 이 취소 의사를 먼저 처리한다.
        if self.check and self.check.execution and self.check_reason is None:
            try:
                if self._submission and self._submission.uncertain:
                    async with self._save_lock:
                        if self._submission and self._submission.uncertain:
                            await self._submission.resolve_before_cancel()
                    if self.result is not None or self.expired:
                        return
                if not self.check.execution.cancelled:
                    if self._access_hold and self.check.execution.suspended_version:
                        # 복원 보류 중 중지해도 이전 정상 중단 표식은 새 진입 없이 소진한다.
                        await save_execution(
                            self,
                            lambda s, _: s.model_copy(update={"suspended_version": None}),
                            marker=True,
                        )
                    await save_execution(
                        self, lambda s, _: s.model_copy(update={"cancelled": True})
                    )
            except Exception as exc:
                # 취소 의사를 확인하지 못했을 때 HTTP는 503을 반환한다. 재시도는 취소만 저장한다.
                self._recovery_only = True
                logger.warning("실행 취소 저장 미확정 (%s)", type(exc).__name__)
                return
        await stopped
        if self.check and self.check.execution and self.check.execution.cancelled:
            await self._reconcile_cancelled()
            if self._pending_execution_write:
                return
        await self._finish(TaskStatus.CANCELLED, "실행을 중지했습니다.")

    async def _reconcile_cancelled(self) -> None:
        try:
            await CheckExecution(self).reconcile_cancelled()
        except Exception as exc:
            # 취소는 확정됐다. 대조할 수 없으면 진입 기록을 보존하고 변경 여부를 단정하지 않는다.
            logger.warning("취소한 작업의 결과 미확인 (%s)", type(exc).__name__)

    async def suspend(self) -> None:
        """서버를 종료할 때 결과를 확정하지 않고 멈춘다. 다음 시작 때 restore로 이어 간다."""
        self.suspending = True
        if self.mobile:
            await self.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            return
        if self._cancellation is not None:
            await asyncio.shield(self._cancellation)
        if not self.accepted and self._ending is None:
            # 최초 저장만 마치고 종료한다. 실패한 요청을 종료 시점에 새로 저장하지 않는다.
            await self.wait_saved()
            return
        if self._ending is not None:
            await self._commit_end()
            return
        if self.expiry:
            self.expiry.cancel()
        if self.trace:
            self.trace.suspended = True
        await self._stop()
        if self._cancellation is not None:
            await asyncio.shield(self._cancellation)
            return
        if self._ending is not None:
            return
        if self._access_hold:
            return  # 복원을 시작하지 않은 실행에 새 정상 중단 표식을 발급하지 않는다.
        if self.check and self.check.execution and not self.expired and not self.result:
            try:
                await suspend_execution(self)
            except Exception as exc:
                self._recovery_only = True
                logger.warning("실행 중단 저장 미확정 (%s)", type(exc).__name__)
        if self._unknown_origin:
            return
        if self.check is not None or self._submitting is not None or not await self.retained():
            # 저장 응답을 받기 전 종료하면 기존 DB 행으로 복원한다. 질문으로 덮어쓰지 않는다.
            return
        if self.trace:
            self.trace.log.event("task", "suspended")
        try:
            await self._save()
        except Exception as exc:
            logger.warning("실행 상태를 저장하지 못함 (%s)", type(exc).__name__)

    async def stream(
        self, offset: int, subscriber: RunAccess | None = None, *, booking_v2: bool = False
    ) -> AsyncIterator[str]:
        # 구독자가 느리면 이미 저장한 프레임도 회수 뒤에는 공개할 수 없다.
        try:
            async for frame in self._frames(offset, booking_v2=booking_v2):
                await self.authorize_reader(subscriber)
                if self.expired:
                    return
                yield frame
        except (AccessRevoked, AccessUnavailable):
            return

    async def _frames(self, offset: int, *, booking_v2: bool) -> AsyncIterator[str]:
        clock = asyncio.get_running_loop().time
        heartbeat = clock() + 15
        while not self.expired:
            while offset < len(self.events) and not self.closed_check:
                event = self.events[offset]
                offset += 1
                if self.checks and event.startswith("event: approval\n"):
                    view = self.booking_view
                    if (
                        not view
                        or (not booking_v2 and requires_v2(view))
                        or event
                        != self._event("approval", approval_id=str(view.approval.approval_id))
                    ):
                        continue
                heartbeat = clock() + 15
                yield f"id: {offset}\n{event}\n\n"
            if self.result is not None:
                latest = self
                if self.checks:
                    # 느린 구독자가 마지막 이벤트를 읽는 동안 판정이 갱신되거나 만료될 수 있다.
                    try:
                        latest = await self.checks.read_run(
                            self.task.scope, self.id, closed_only=True
                        )
                    except Exception as exc:
                        logger.warning("종료 이벤트 조회 미확인 (%s)", type(exc).__name__)
                        return
                    if latest is None:
                        return
                yield f"event: result\ndata: {latest.view(booking_v2=booking_v2).model_dump_json()}\n\n"
                return
            if self.chat_only and self.waiting:
                return
            remaining = heartbeat - clock()
            if remaining <= 0:
                heartbeat = clock() + 15
                yield ": keep-alive\n\n"
                continue
            self.changed.clear()
            try:
                await asyncio.wait_for(
                    self.changed.wait(),
                    timeout=min(remaining, ACCESS_RECHECK_SECONDS) if self.access else remaining,
                )
            except TimeoutError:
                await self.authorize()


async def _inspect_access_group(group: list[Run]) -> None:
    # 원래 범위·도구 선택이 불명확한 복원본은 해당 실행만 차단한다.
    invalid = []
    for run in group:
        try:
            run._check_origin()
        except AccessRevoked:
            invalid.append(run)
    try:
        await check_access(group[0].access, group[0].verify_access)
    except AccessUnavailable:
        pass  # 일시적 조회 실패를 폐기로 확정하지 않는다.
    except AccessRevoked:
        invalid = group
    else:
        for run in group:
            if run._access_hold and run not in invalid:
                try:
                    await _resume_authorized_proposal(run)
                except Exception as exc:
                    # 한 실행의 저장소 장애로 전체 회수 감시가 멈추지 않게 한다.
                    logger.warning("제안 복원 재확인 실패 (%s)", type(exc).__name__)
    await asyncio.gather(*(stop_proposal(run, revoked=True) for run in invalid))


async def watch_access(runs: dict[UUID, Run]) -> None:
    """구독자가 없는 실행과 질문·승인 대기도 회수한다. 실제 전송은 별도로 다시 검사한다."""

    while True:
        groups: dict[RunAccess | None, list[Run]] = {}
        for run in runs.values():
            if (
                run.accepted
                and not run.expired
                and run._ending is None
                and run.result is None
                and run.access is not None
            ):
                groups.setdefault(run.access, []).append(run)
        await asyncio.gather(*(_inspect_access_group(group) for group in groups.values()))
        await asyncio.sleep(ACCESS_RECHECK_SECONDS)


async def _restore_proposal(run: Run, checks: "CheckRequests", read_by: float) -> bool:
    """대기 저장·정상 재개만 실행 목록에 올린다. 취소나 종료가 먼저 확정되면 닫는다."""
    run.checks = checks
    if execution := run.check.execution:
        # 직전 기동의 정상 중단 증거는 이번 기동이 예약을 받기 전에 소진한다.
        await restore_execution(run)
        if not checks.providers.can_approve(run.check.scope, run.check.proposal_id):
            # 전송 중단은 저장 자료의 손상이 아니다. 거절과 진입한 작업의 대조는 유지한다.
            run._recovery_only = True
        if run.check_reason == "unverified":
            await run._finish(TaskStatus.FAILED, "원래 작업의 참조를 확인할 수 없습니다.")
            return False
        if execution.cancelled:
            await run._reconcile_cancelled()
            if not run._pending_execution_write:
                await run._finish(TaskStatus.CANCELLED, "실행을 중지했습니다.")
            return False
    if run.dial_expired:
        await run.expire_unsent()
        return False
    if run.waiting and (run.pending_question or run.approval).expires_at <= run.now():
        await run.close_wait("expired")
        return False

    await run.restore_check(checks.reader)
    if run._graph_ended or (execution and execution.finished):
        await run._finish(TaskStatus.COMPLETED, "처리 근거를 확인했습니다.")
        return False
    if run.waiting and run.approval:
        try:
            checks.providers.require_ready(run.check.scope, run.check.proposal_id)
            await checks.verify_candidate(run, run.check, read_by=read_by)
        except StaleProblem as exc:
            await run.close_wait(run.invalid_wait_reason(exc))
            return False
        except (ResourceReadError, TimeoutError, ConnectionError):
            # 일시적 장애는 이전 대기를 지우지 않는다. 인계 작업과 다음 조회가 다시 검사한다.
            run._checking_wait = True
        if run.approval.expires_at <= run.now():
            await run.close_wait("expired")
            return False
    if (
        execution
        and execution.phone.entered_at
        and run._recovery_only
        and not run.waiting
        and not run._restored_stop
    ):
        # 취소 저장 직전의 비정상 종료일 수 있다. 모델을 재개하면 미진입 C를 새로
        # 제안할 수 있으므로 저장한 작업의 읽기와 종료 처리로 제한한다.
        await run._close_interrupted_execution()
        return False
    return True


def _activate_restored(run: Run) -> None:
    if run.trace is not None:
        run.trace.log.event("task", "restored")
    if run.waiting:
        run._wait_for_input()
    elif not (run.check and run.check.decision and not run.check.execution):
        run._launch(restoring=True)


async def stop_proposal(run: Run, *, revoked: bool = False) -> None:
    """실제 복원과 중지는 직렬화한다. 원 자격 조회나 회복을 기다리지 않는다."""
    if lock := run._access_hold:
        async with lock:
            await run.cancel(revoked=revoked)
    else:
        await run.cancel(revoked=revoked)


async def resume_proposal(run: Run) -> bool:
    """자격 조회 장애로 보류한 한 건만 원 기한과 저장 버전으로 다시 검사한다."""
    try:
        await run.authorize()
    except AccessUnavailable:
        return False
    except AccessRevoked:
        await stop_proposal(run, revoked=True)
        return False
    return await _resume_authorized_proposal(run)


async def _resume_authorized_proposal(run: Run) -> bool:
    lock = run._access_hold
    if lock is None:
        return True
    async with lock:
        checks = run.checks
        if (
            run.suspending
            or run.expired
            or run._cancellation
            or run._ending
            or checks._closing
            or checks.runs.get(run.id) is not run
            or run.id in checks.ledger.quarantined
        ):
            return False
        if run._access_hold is None:
            return True
        body = await checks.ledger.body(run.id)
        if body is None:
            await run.retained()
            return False
        try:
            if not await checks.ledger.verify_history(run.id, body):
                await run.retained()
                return False
            saved = RunRecord.model_validate(body)
            saved.validate_check()
            if (
                saved.check != run.check
                or saved.view_version != run.view_version
                or saved.waiting != run.waiting
                or saved.approval != run.approval
                or saved.clarification != run.clarification
            ):
                raise CheckConflict
            if not await _restore_proposal(run, checks, read_deadline()):
                return False
        except (ValueError, CheckConflict):
            checks.quarantine(run.id, body)
            checks.runs.pop(run.id, None)
            return False
        if checks._closing or run.suspending:
            return False
        run._access_hold = None
        _activate_restored(run)
        return True


async def restore_runs(
    storage: Storage,
    phone: PhoneService | None,
    verify_access: AccessVerifier | None = None,
    *,
    checks: "CheckRequests | None" = None,
) -> dict[UUID, Run]:
    if verify_access:
        from dataclasses import replace

        storage = replace(storage, verify_access=verify_access)
    runs = checks.runs if checks else {}
    # 정리로 조회 순서가 바뀌기 전에 전부 수집한다. 같은 행이 겹쳐도 한 번만 예약한다.
    items = {}
    offset = 0
    while True:
        page = await storage.store.asearch(RUNS, limit=1000, offset=offset, refresh_ttl=False)
        for item in page:
            items[item.key] = item
        if len(page) < 1000:
            break
        offset += len(page)

    def isolate(run_id: UUID, value):
        if checks and isinstance(value, dict) and ("check" in value or "closed_check" in value):
            checks.quarantine(run_id, value)
        RunLog(run_id, run_id).event("checkpoint", "stopped")

    # 먼저 접수와 예약 이력을 대조한다. 본문 없이 남은 접수는 lookup에서만 사용한다.
    # 저장소 장애는 상위로 전달하고, 개별 행 오류만 격리한다.
    verified = []
    for item in sorted(items.values(), key=lambda item: item.created_at):
        try:
            run_id = UUID(item.key)
            if str(run_id) != item.key:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            logger.warning("실행 ID 형식 오류로 복원에서 제외했습니다.")
            continue
        try:
            record = decode_run_entry(item.key, item.value, item.updated_at)
            if isinstance(record, ClosedCheck) or (record and record.check):
                if not checks or not await checks.ledger.verify_history(run_id, item.value):
                    continue
            verified.append((item, run_id, record))
        except (ValueError, CheckConflict):
            isolate(run_id, item.value)

    ready = []
    read_by = read_deadline()
    for item, run_id, record in verified:
        if record is None:
            await _cleanup(storage, item.key)
            continue
        if isinstance(record, ClosedCheck):
            await _cleanup_check(checks, record)
            checks.on_result(record)
            continue
        try:
            run = Run.from_record(record, None if record.check else phone, storage)
            if record.check:
                run.checks = checks
                try:
                    await run.authorize()
                except AccessUnavailable:
                    run._access_hold = asyncio.Lock()
                    runs[run.id] = run
                    continue
                except AccessRevoked:
                    run._access_hold = asyncio.Lock()
                    runs[run.id] = run
                    await run.cancel(revoked=True)
                    continue
            if record.check and not await _restore_proposal(run, checks, read_by):
                if run._pending_execution_write or (
                    run._ending is not None and run.result is None and not run.expired
                ):
                    # 종료 저장 재시도도 원래 입력을 참조한다. 일반 그래프는 예약하지 않는다.
                    runs[run.id] = run
                continue
        except (ValueError, CheckConflict):
            isolate(run_id, item.value)
            continue
        ready.append(run)

    # 모든 표식을 소진한 다음에만 최초 실행 자리와 대기 타이머를 만든다.
    for run in ready:
        _activate_restored(run)
        runs[run.id] = run
    return runs
