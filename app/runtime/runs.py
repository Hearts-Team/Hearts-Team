"""개발 서버의 실행 단위. 한 프로세스에서 실행하며, 저장된 실행은 재시작 후 이어 간다."""

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import nullcontext
from contextvars import Context as TaskContext
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary

from pydantic import BaseModel, Field, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema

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
    LocationReply,
    LocationRequest,
    NearbyMap,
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
    LOCATION_TTL,
    MEMORY_ANSWER_MAX_TOKENS,
    BedrockConfigError,
    BedrockPreset,
    GatewayPolicy,
    ModelRole,
    ModelRoutes,
    OpenAIConfigError,
    bedrock_preset,
)
from app.core.logging import PhaseResult, RunLog
from app.core.quota import QuotaSubject
from app.core.throttling import failure_code
from app.core.usage import UsageTracker, active_usage, using
from app.core.worker import active_turn
from app.integration import public_tools
from app.integration.connectors import kakao_local, schedule
from app.integration.connectors import search as search_provider
from app.integration.files import files_for
from app.integration.venues import Book, CalendarPlan, Changed
from app.interaction import nearby, web_search
from app.interaction.computer_use import transport
from app.interaction.computer_use.agent import WEB_RULES, browser_spec, build_browser_model
from app.interaction.phone import PHONE_RULES, LineOwner, PhoneService, phone_tool
from app.interaction.voice import VoiceCharacter, VoiceOutput
from app.memory import conversation
from app.memory.evidence import Evidence, MemoryChanged, MemoryInput
from app.memory.store import MemoryStore
from app.runtime.resume_turn import (
    InterruptedTurn,
    ResumeWrite,
    WaitConflict,
    recover_tickets,
    recover_turn,
    resume_ref,
)
from app.runtime.steps import pending_calls
from app.runtime.worker_turn import TurnLease, TurnSaver

from . import chat_preferences, file_tools, planner
from .browser_session import managed_browser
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
from .checkpoint import (
    RUNS,
    RuntimeStore,
    Storage,
    decode_run_entry,
    memory_storage,
    queue_identity,
)
from .checks import ProposalNotRegistered, read_deadline
from .clarification import public_check_question
from .demo import DemoModel, schedule_answer, schedule_day, schedule_tool
from .events import (
    EventHistory,
    LiveFrame,
    RunChanges,
    RunEvent,
    VoiceKind,
    read_events,
    sse_frame,
    storage_events,
)
from .grants import select_option
from .graph import MEMORY_FAILED, AgentRuntime, CheckExpired, model_failure
from .mobile import MobileSession
from .previews import RunPreviews
from .proposal_source import ResolvedProblem
from .queued_turn import QueueUnavailable, first_turn_key, queued_origins
from .read_intake import is_read_key
from .routing import calculate, greeting_reply
from .state import GoalStep, Mode, RunProgress
from .trace import RunTrace
from .venue_tools import (
    CALENDAR_RULES,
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
    from .playground_read import PlaygroundRead

logger = logging.getLogger(__name__)
MAX_ACTIVE = 8
REPORT_SLOT_TIMEOUT_SECONDS = 5
# 다음 실행에 넘길 말의 글자 수 합. 바로 앞에서 주고받은 말은 이보다 길어도 모두 넘긴다.
RECENT_MAX_CHARS = 4000
END_RETRY_SECONDS = 15
ANSWER_RECHECK_SECONDS = 2


class AnswerSaveError(Exception):
    """답변 저장을 확인하기 전에 실행이 중단되거나 저장소 응답을 잃었다."""


@dataclass(frozen=True, repr=False)
class _Incoming:
    previous: UUID
    pending: Approval | Clarification
    decision: dict
    approval: Approval | None = None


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
    # 웹과 Android의 7a 실행에만 표시한다. 개발자 API의 스키마에는 싣지 않는다.
    runtime: SkipJsonSchema[Literal["7a"] | None] = Field(
        default=None, exclude_if=lambda v: v is None
    )
    decision_policy: SkipJsonSchema[Literal["7c"] | None] = Field(
        default=None, exclude_if=lambda v: v is None
    )
    phone_route: SkipJsonSchema[Literal["14-8-2", "14-8-2-kat"] | None] = Field(
        default=None, exclude_if=lambda v: v is None
    )
    browser_route: SkipJsonSchema[Literal["14-8-1"] | None] = Field(
        default=None, exclude_if=lambda v: v is None
    )
    llm_gateway: SkipJsonSchema[GatewayPolicy | None] = Field(
        default=None, exclude_if=lambda v: v is None
    )
    agent_loop: Literal["7c"] | SkipJsonSchema[Literal["7c-tools"]] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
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
    location_request: LocationRequest | None = Field(default=None, exclude_if=lambda v: v is None)
    nearby_map: NearbyMap | None = Field(default=None, exclude_if=lambda v: v is None)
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
    worker_turn: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    worker_claim: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    worker_operation: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    worker_outcome: ToolOutcome | None = Field(default=None, exclude_if=lambda v: v is None)
    resume_input: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    decision_7c: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    phone_route: Literal["14-8-2", "14-8-2-kat"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    browser_route: Literal["14-8-1"] | None = Field(default=None, exclude_if=lambda v: v is None)
    queued_previous: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    venues: VenueTools | None = Field(default=None, exclude_if=lambda v: v is None)
    task: Task
    mode: Mode
    # 기존 기록에는 선택값이 없으므로 기존 Bedrock 설정을 사용한다.
    bedrock_preset: BedrockPreset | None = None
    routes: ModelRoutes | None = None
    voice_character: VoiceCharacter | None
    approval: Approval | None
    clarification: Clarification | None = None
    answer: ClarificationAnswer | None = None
    waiting: bool = Field(strict=True)
    events: list[RunEvent]
    last_sse_id: int | None = Field(default=None, strict=True, ge=0, exclude_if=lambda v: v is None)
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
    # 이번 말에 첨부한 파일과 앞의 말마다 본 파일의 ID. 이름과 내용은 저장하지 않는다.
    files: list[UUID] = Field(default_factory=list, exclude_if=lambda v: not v)
    previous_files: list[list[UUID]] = Field(default_factory=list, exclude_if=lambda v: not v)
    # 파일 도구를 등록했다. 기다리는 동안 파일이 모두 지워져도 이미 요청한 도구를 마저 처리한다.
    has_file_tools: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    # 접수 직후 중단과 등록을 마친 뒤 도구 없이 대기하는 상태를 구분한다.
    file_tools_pending: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    file_revisions: dict[UUID, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    # 요청을 받은 시각. 재시작한 뒤에도 "이번 주"를 말한 날로 계산한다. 이전 기록에는 없다.
    received_at: datetime | None = None
    # 기기의 위치 사용 허용 여부만 저장한다. 받은 좌표는 저장하지 않는다.
    location: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    can_show_map: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    search: web_search.SearchPreview | None = None
    # 기존 승인 대기 기록에는 표시 정보가 없다.
    previews: RunPreviews = Field(default_factory=RunPreviews)
    check: CheckState | None = Field(default=None, exclude_if=lambda v: v is None)
    view_version: int | None = Field(
        default=None, strict=True, gt=0, exclude_if=lambda v: v is None
    )

    @model_validator(mode="before")
    @classmethod
    def _read_events(cls, value):
        if isinstance(value, dict):
            items = value.get("events")
            if "sse_ids" in value or (
                isinstance(items, list) and items and isinstance(items[0], str)
            ):
                return {**value, "events": read_events(items, sse_ids=value.get("sse_ids"))}
        return value

    @model_serializer(mode="wrap", when_used="json")
    def _serialize(self, handler):
        data = handler(self)
        if "events" in data:
            data.update(storage_events(self.events))
        return data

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
            include={"run_id", "mode", "routes", "bedrock_preset", "usage_key_id", "log_key_id"},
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
        storage: Storage | None = None,
        request_id: UUID | None = None,
        log_key_id: UUID | None = None,
        usage_key_id: UUID | None = None,
        mobile: MobileSession | None = None,
        learn: bool = True,
        read_loop: bool = False,
        tool_read: "PlaygroundRead | None" = None,
        queued: bool = False,
        browser_route: Literal["14-8-1"] | None = None,
        phone_route: Literal["14-8-2", "14-8-2-kat"] | None = None,
        decision_7c: bool = False,
        gateway_routes: ModelRoutes | None = None,
        files: Sequence[UUID] = (),
        file_revisions: dict[UUID, str] | None = None,
        previous: conversation.Exchange | None = None,
        previous_files: Sequence[Sequence[UUID]] = (),
        continues: bool = False,
        previous_run_id: UUID | None = None,
        record_start: datetime | None = None,
        previous_visit: tuple[UUID, str] | None = None,
        chat_round: UUID | None = None,
        location: bool = False,
        can_show_map: bool = False,
    ):
        task = (
            tool_read.task
            if tool_read
            else Task(task_id=uuid4(), scope=scope, source="user", goal=message)
        )
        # 응답과 재조회가 모두 끊긴 시도는 모델 호출 전이다. 다시 써도 한 행만 남긴다.
        prior = storage.unconfirmed.get((scope, request_id)) if storage and request_id else None
        run_id = prior.run_id if prior else uuid4()
        self._setup(run_id, task, mode, voice_character if voice else None, phone, storage)
        self.read_loop = read_loop
        self.tool_read = tool_read
        self.queued = queued
        self.browser_route = browser_route
        self.phone_route = phone_route
        self.decision_7c = decision_7c
        self.request_id = request_id
        self.location = location
        self.can_show_map = can_show_map
        self.files = list(files)
        self.file_revisions = dict(file_revisions or {})
        self.file_tools_pending = bool(files or any(previous_files))
        self.previous = previous
        self.previous_files = [list(turn) for turn in previous_files]
        self._continues = continues
        self._prior_id = previous_run_id
        self._prior_visit = previous_visit
        if chat_round:
            self.venues = VenueTools(round_id=chat_round, chat_only=True)
            self._sealed = chat_preferences.has_preference_block(message)
        self.received_at = (
            tool_read.received_at if tool_read else record_start or conversation.now()
        )
        self._bind_recorder(self.received_at)
        if phone_route == "14-8-2":
            # 모의 통화는 실제 기억을 읽거나 학습하지 않으며 다른 대화로 이어 보내지 않는다.
            self._sealed = True
        elif not learn:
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
        self.routes = gateway_routes or ModelRoutes.load(self.bedrock_preset or self.mode)
        self._keep(
            "request",
            message=message,
            source="user",
            voice=voice,
            files=len(self.files),
            file_ids=self.files,
            previous_run_id=previous_run_id,
            previous=previous,
            input_type=None
            if self.files and conversation.own_words(message) == file_tools.NO_TEXT
            else "text",
            feature="mobile" if mobile else "chat",
            mobile=mobile.offer.allowed_apps if mobile else None,
        )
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
        self.read_loop = False
        self.tool_read: PlaygroundRead | None = None
        self.recorder: Callable[..., None] | None = None
        self.queued = False
        self.browser_route = None
        self.phone_route = None
        self.decision_7c = False
        self._turn_key: UUID | None = None
        self._incoming: _Incoming | None = None
        self._resume_input: UUID | None = None
        self._interrupted: InterruptedTurn | None = None
        self._turn_task: asyncio.Task | None = None
        self._queued_wait = False
        self._pending_read = None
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
        self._submission: DecisionSubmission | None = None
        self._pending_check_write: dict | None = None
        self._pending_execution_write: tuple[dict, dict] | None = None
        self.id = run_id
        self.task = task
        self.phone = phone
        self.storage = storage or memory_storage()
        self.mode = mode
        self.events = EventHistory(run_id, task.task_id)
        self._event_offset = 0
        self._restored_sse_id = 0
        self.summary: AgentEvent | None = None
        self.previews = RunPreviews()
        self.trace: RunTrace | None = None
        self.memory_note: str | None = None
        self.memory_plan: conversation.MemoryPlan | None = None
        self.previous: conversation.Exchange | None = None
        # 파일은 ID만 들고 있다. previous_files는 가장 최근에 주고받은 말부터다.
        self.files: list[UUID] = []
        self.previous_files: list[list[UUID]] = []
        self._opened_files: list[UUID] = []
        self._file_input: file_tools.FileInput | None = None
        self.has_file_tools = False
        self.file_tools_pending = False
        self.file_revisions: dict[UUID, str] = {}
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
        self.location = False
        self.can_show_map = False
        self.location_request: LocationRequest | None = None
        self._location: asyncio.Future[LocationReply] | None = None
        # 지도는 답변과 함께 한 번 보여 준다. 장소 좌표를 실행 기록에 저장하지 않는다.
        self.nearby: nearby.Found | None = None
        self.voice_character = voice_character
        self.lookups: list[Lookup] = []
        self.approval: Approval | None = None
        self.clarification: Clarification | None = None
        self.answer: ClarificationAnswer | None = None
        self._submitting: ClarificationAnswer | None = None
        self._saving_wait = False
        self.waiting = False
        self.restored = False
        self._reconfirm_phone = False
        self._recovery_only = False
        self._waiting_result = False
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
        self.changed = RunChanges()
        self.worker: asyncio.Task | None = None
        self._slot: asyncio.Event | None = None
        self._save_lock = asyncio.Lock()
        self._ending: TaskResult | None = None
        self._end_lease: TurnLease | None = None
        self._retry_end = asyncio.Event()
        self._unknown_end = False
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
            # 읽기 전용 결과에는 경로·키가 없다. 현재 서버의 모델 설정도 읽지 않는다.
            run = cls.__new__(cls)
            run._setup(state.run_id, task, state.model_mode, None, None, checks.storage)
            run.request_id = state.request_id
            run.accepted = run.restored = True
            run.log_key_id = run.usage_key_id = None
            run.bedrock_preset = run.routes = None
            run.checks = checks
            run.view_version = run._stored_view_version = state.view_version
            run.closed_check = state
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
            received_at=conversation.now(),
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
            check=state,
            view_version=1,
        )
        record.check.model_digest = record.check_model_digest()
        record.validate_check()
        run = cls.from_record(record, None, checks.storage)
        run.checks = checks
        run.restored = False
        run._keep("request", message=task.goal, source="proposal")
        return run

    @classmethod
    def from_record(cls, record: RunRecord, phone: PhoneService | None, storage: Storage) -> "Run":
        """저장된 값만 읽는다. 모든 복원 정보가 유효할 때까지 작업을 예약하지 않는다."""
        if record.check and record.mode != "mock" and not record.routes:
            raise ValueError("제안 확인의 저장된 모델 경로가 없습니다.")
        run = cls.__new__(cls)
        run._setup(record.run_id, record.task, record.mode, record.voice_character, phone, storage)
        run.request_id = record.request_id
        if not record.check and record.request_id and is_read_key(record.request_id):
            raise ValueError("메모리 전용 조회는 복원할 수 없습니다.")
        if record.resume_input and (not record.worker_turn or record.waiting):
            raise ValueError("잘못된 7a 후속 접수입니다.")
        if record.phone_route == "14-8-2-kat":
            if (
                not record.worker_turn
                or record.mode == "mock"
                or record.decision_7c
                or record.task.scope.account_id is not None
                or record.check
                or record.voice_character
                or record.approval
                and record.approval.action.tool_name == "simulate_phone_call"
            ):
                raise ValueError("7a 실제 전화의 원 경로가 일치하지 않습니다.")
            run.phone_route = record.phone_route
        elif record.phone_route:
            if (
                not record.worker_turn
                or record.mode == "mock"
                or record.task.scope.account_id is not None
                or record.decision_7c
                or record.memory_note is not None
                or record.memory_plan is not None
                or record.approval
                and record.approval.action.tool_name == "make_phone_call"
            ):
                raise ValueError("모의 전화 실행의 원 경로가 일치하지 않습니다.")
            run.phone = None
            run.phone_route = record.phone_route
            run._sealed = True
        elif record.approval and record.approval.action.tool_name == "simulate_phone_call":
            raise ValueError("모의 전화 경로가 없습니다.")
        if record.browser_route and (
            record.mode == "mock" or record.task.scope.account_id is not None
        ):
            raise ValueError("공개 브라우저를 사용할 수 없는 실행입니다.")
        if not record.worker_turn and (
            record.decision_7c or record.queued_previous or record.browser_route
        ):
            raise ValueError("원래 7a 턴을 확인할 수 없습니다.")
        if (record.worker_claim or record.worker_operation or record.worker_outcome) and (
            not record.worker_turn or record.waiting
        ):
            raise ValueError("외부 작업의 실행권과 대기 상태가 일치하지 않습니다.")
        if record.worker_turn is not None:
            if (
                record.check
                or record.voice_character
                or not record.request_id
                or record.task.source != "user"
            ):
                raise ValueError("잘못된 7a 큐 실행입니다.")
            run.queued = True
            run.browser_route = record.browser_route
            run.decision_7c = record.decision_7c
            run._turn_key = record.worker_turn
            run._prior_id = record.queued_previous
        run.venues = record.venues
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
        run.events.extend(
            record.events,
            last_sse_id=record.last_sse_id,
            trace_sequence=(record.trace or {}).get("sequence", 0),
        )
        run.previews = record.previews
        run.lookups = record.lookups
        run.search = record.search
        run.approval = record.approval
        run.clarification = record.clarification
        run.location = record.location
        run.can_show_map = record.can_show_map
        run.answer = record.answer
        run.waiting = record.waiting
        run.memory_note = conversation.safe_note(record.memory_note)
        run.memory_plan = record.memory_plan
        run.previous = record.previous
        run.files = record.files
        run.previous_files = record.previous_files
        run.has_file_tools = record.has_file_tools
        # 구버전은 접수 직후 파일 도구 등록 대기 여부를 저장하지 않았다.
        run.file_tools_pending = record.file_tools_pending or (
            "file_tools_pending" not in record.model_fields_set
            and not record.has_file_tools
            and bool(record.files or any(record.previous_files))
            and not (record.waiting or record.approval or record.clarification or record.answer)
            and (record.trace or {}).get("model_calls") == 0
        )
        run.file_revisions = dict(record.file_revisions)
        run.received_at = record.received_at
        run._bind_recorder(run.received_at)
        if record.trace is not None:
            run.trace = run._trace(record.trace)
        return run

    def _bind_recorder(self, start: datetime | None) -> None:
        # 질문 대기 중 동의해도 앞서 접수한 실행을 소급하지 않는다. 구형 시각 미상도 제외한다.
        records = self.storage.records
        if records is not None and self.mode != "mock" and start is not None:
            self.recorder = records.bind(
                self.task.scope, self.id, started_at=start, request_id=self.request_id
            )

    def _keep(self, kind: str, **data) -> None:
        if record := self.recorder:
            record(kind, **data)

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

    @property
    def previous_run_id(self) -> UUID | None:
        return self._prior_id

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
            self.trace.restored_turn = (
                (self.clarification if self.answer else self.approval)
                if restoring and self._resume_input
                else None
            )
            if self.queued and not restoring:
                # 같은 최초 접수에는 같은 키를 쓴다. 승인·답변은 각기 새로 저장하는 턴이다.
                self._turn_key = uuid4() if self.accepted else first_turn_key(self.request_id)
            tracker = self.trace.usage or UsageTracker(log=self.trace.log)
            tracker.routes = self.routes
            tracker.record = self.recorder
            tracker.quotas = self.storage.quotas
            tracker.direct_request = self.task.source == "user"
            tracker.short_candidate = (
                tracker.direct_request
                and not restoring
                and self._can_answer_directly()
                and not self.previous
                and self.mobile is None
                and self.venues is None
            )
            # First-turn chat still has these standard capabilities. Never remove
            # tools or skip evidence checks just to qualify for a shorter wait.
            if tracker.short_candidate:
                defaults = {"ask_user", "get_schedule"}
                if not self.read_loop:
                    defaults.add(planner.plan_task.name)
                tracker.default_chat_tools = frozenset(defaults)
            if self.usage_key_id is not None:
                tracker.quota_subject = QuotaSubject.key(self.usage_key_id)
                tracker.meter = self.storage.usage, self.usage_key_id
            with using(tracker):
                if self.mobile is not None:
                    # 기기 관찰은 일반 그래프, 기억 저장, 활동 기록과 체크포인트를 거치지 않는다.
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
        self._record_end(self.result)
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
        if asyncio.current_task() not in (self.worker, self._turn_task):
            await self._stop()
        return False

    async def _can_resume(self, deadline: asyncio.Timeout | None = None) -> bool:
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
            await self._reacquire(deadline)
        return valid

    def _slot_wait(self, slot: asyncio.Event, result: PhaseResult):
        # 이미 배정된 자리와 실행 시작 전의 대기는 재확보 지연 표본에서 제외한다.
        if slot.is_set() or self.trace is None:
            return nullcontext()
        return self.trace.log.phase("slot_reacquire_wait", result=result)

    async def _reacquire(self, deadline: asyncio.Timeout | None = None) -> None:
        self._slot = run_capacity().reserve()
        with self._slot_wait(self._slot, PhaseResult(deadline=deadline)):
            await self._slot.wait()

    async def _wait_for_result(self, signal: Awaitable[bool]) -> bool:
        """외부 결과를 기다리는 동안 활성 실행 자리를 반납한다."""
        self._waiting_result = True
        if self._slot is not None:
            self._release(self._slot)
        try:
            ready = await signal
            self.trace.raise_if_stopped()
            await self._reacquire()
            if not await self._can_resume():
                raise asyncio.CancelledError
            return ready
        finally:
            self._waiting_result = False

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
            result = PhaseResult()
            with self._slot_wait(slot, result):
                async with asyncio.timeout_at(deadline):
                    await slot.wait()
                acquired = loop.time() < deadline and self.now() < until
                if not acquired:
                    result.status, result.error_code = "failed", "TIMEOUT"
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
        self._publish(self.events.next_event("search", search=preview.model_dump(mode="json")))

    async def _locate(self) -> nearby.Point | None:
        """앱에 현재 위치를 한 번 요청한다. 좌표는 반환만 하고 이벤트와 실행 기록에 넣지 않는다."""
        self._location = asyncio.get_running_loop().create_future()
        self.location_request = LocationRequest(
            request_id=uuid4(), expires_at=datetime.now(UTC) + LOCATION_TTL
        )
        try:
            # 복원한 실행은 새로 요청하므로 지난 요청을 저장하지 않는다.
            data = {"run_id": str(self.id), **self.location_request.model_dump(mode="json")}
            self.events.live(LiveFrame(self.events.last_sse_id + 1, "location_request", data))
            self.changed.set()
            async with asyncio.timeout(LOCATION_TTL.total_seconds()):
                return (await self._location).point
        except TimeoutError:
            return None
        finally:
            self.location_request = self._location = None

    def _nearby_found(self, found: nearby.Found) -> None:
        self.nearby = self.nearby.merged(found) if self.nearby else found

    def _nearby_map(self) -> NearbyMap | None:
        if not (self.can_show_map and self.nearby and self.result):
            return None
        if self.result.status != TaskStatus.COMPLETED:
            return None
        return self.nearby.shown(self.result.message)

    def submit_location(self, reply: LocationReply) -> bool:
        request = self.location_request
        if not request or request.request_id != reply.request_id or self._location.done():
            return False
        self._location.set_result(reply)
        return True

    def _browser_progress(self, progress, jpeg, url):
        self.browser_progress = progress
        if jpeg:
            self.frame += 1
            self.jpeg = jpeg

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
            self._cancellation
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
                phone = execution.phone
                if (
                    phone.dispatch == "sent"
                    and phone.evidence
                    and phone.evidence.report == "pending"
                ):
                    message = "전화를 걸었고 답을 기다리고 있어요."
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
        elif self.result is None and self._queued_wait and not self.waiting:
            progress = ProgressPreview(stage="queued", title="7a Worker 배정을 기다리고 있습니다.")
        elif self.result is None and self._waiting_result:
            progress = ProgressPreview(
                stage="tool", title="요청을 보냈어요. 처리 결과를 기다리고 있어요."
            )
        elif self.result is None:
            progress = self.previews.progress(
                status=status,
                active=self.active,
                resuming=self.restored or self.approval is not None or self.answer is not None,
            )
        else:
            status = self.result.status
            result = self.previews.result(
                status,
                self.approval.status if self.approval else None,
                unknown=bool(self.approval and self.approval.recovery_reason == "unknown_outcome"),
            )
        return RunView(
            runtime="7a" if self.queued else None,
            browser_route=self.browser_route,
            phone_route=self.phone_route,
            decision_policy="7c" if self.decision_7c else None,
            llm_gateway=self.routes.llm_gateway if self.routes else None,
            agent_loop="7c-tools" if self.tool_read else "7c" if self.read_loop else None,
            mobile=self.mobile.grant if self.mobile else None,
            approval=self.approval if self.checks is None else None,
            booking_approval=current.approval if current else None,
            booking_state=booking_state,
            clarification=public_check_question(self.pending_question)
            if self.check
            else self.pending_question,
            location_request=self.location_request,
            nearby_map=self._nearby_map(),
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
        approved = self.approval and self.approval.status == ApprovalStatus.APPROVED
        self.previews.record(
            event, approved_tool=self.approval.action.tool_name if approved else None
        )
        self.summary = event
        if event.tool_name:
            self.storage.refresh_widgets(self.task.scope)
        data = event.model_dump(mode="json", exclude_none=True)
        self._publish(self.events.next_event("agent", **data))

    def _publish(self, event: RunEvent) -> None:
        self.events.extend([event])
        self.changed.set()

    def _voice(self, name: VoiceKind, **fields) -> None:
        self.events.live(
            LiveFrame(self.events.last_sse_id + 1, name, {"run_id": str(self.id), **fields})
        )
        self.changed.set()

    def _lookup(self, day: str, result: str) -> None:
        self.lookups.append(Lookup(input={"day": day}, output=result))

    def show_plan(self, plan: list[GoalStep]) -> None:
        self.previews.show_plan(plan)
        self.changed.set()

    def capture_progress(self) -> RunProgress:
        # 마지막 실행 기록 이후의 추적·검색 이벤트만 남긴다. 음성·화면은 제외한다.
        progress = RunProgress(
            trace=self.trace.snapshot(),
            last_sse_id=self.events.last_sse_id,
            event_offset=self._event_offset,
            **storage_events(self.events.saved[self._event_offset :]),
            previews=self.previews.model_dump(mode="json"),
            lookups=[item.model_dump(mode="json") for item in self.lookups],
            search=self.search.model_dump(mode="json") if self.search else None,
        )
        if self.venues:
            progress["venues"] = self.venues.model_dump(mode="json")
        if self.has_file_tools:
            progress["file_revisions"] = {str(k): v for k, v in self.file_revisions.items()}
        return progress

    def restore_progress(self, progress: RunProgress) -> None:
        offset = progress.get("event_offset", 0)
        # 구형 예약 제안은 대기를 먼저 저장하고 승인 알림은 메모리에서만 보냈다.
        # 직후 결정·실행은 그 행을 갱신하므로 구형 체크포인트에만 알림 한 자리가 남는다.
        omitted_notice = bool(
            self.check
            and (self.check.decision or self.check.discards)
            and "last_sse_id" not in progress
            and offset == len(self.events.saved) + 1
        )
        events = read_events(
            progress["events"],
            legacy_offset=offset,
            omitted_notice=omitted_notice,
            sse_ids=progress.get("sse_ids"),
        )
        venues = None
        if "venues" in progress:
            if not self.venues:
                raise ValueError("매장 도구가 없는 실행입니다.")
            venues = VenueTools.model_validate(progress["venues"])
        previews = RunPreviews.model_validate(progress["previews"])
        lookups = [Lookup.model_validate(item) for item in progress["lookups"]]
        search = progress["search"]
        preview = web_search.SearchPreview.model_validate(search) if search else None
        # 겹치는 사건이 다르면 조회·표시 정보도 바꾸지 않는다.
        position = {
            "last_sse_id": progress.get("last_sse_id"),
            "trace_sequence": progress["trace"]["sequence"],
        }
        if venues:
            self.events.validate_batch(events, **position)
            self.venues.restore(venues)
        self.events.extend(events, **position)
        self._restored_sse_id = self.events.last_sse_id
        self.previews.restore(previews)
        self.lookups = lookups
        self.search = preview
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

    async def _write_run(self, value: dict) -> None:
        lease = self._end_lease if "terminal" in value else active_turn.get()
        if lease:
            lease.require(lease.run_id == self.id and lease.key == self._turn_key)
            if lease.pool:
                await lease.save(value)
            else:
                # 7c의 메모리 전용 기록은 DB로 옮기지 않는다.
                await lease.check()
                try:
                    await self.storage.store.aput(RUNS, str(self.id), value)
                finally:
                    await lease.check()
        elif self._interrupted:
            await self._interrupted.close(self.storage.store.conn, value)
        else:
            await self.storage.store.aput(RUNS, str(self.id), value)

    async def _save(self, record: RunRecord | None = None) -> None:
        async with self._save_lock:
            if self.expired or self._ending is not None or self._cancellation is not None:
                return
            if self.check is not None:
                await self._save_check(record or self._recovery_record())
                return
            # store에 전달한 쓰기는 worker를 취소해도 진행될 수 있다. 먼저 끝난 뒤 잠금을 넘긴다.
            value = (record or self._recovery_record()).model_dump(mode="json")
            write = asyncio.create_task(self._write_run(value))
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
                            self.routes.llm_gateway,
                            queue_identity(
                                self.task.goal,
                                self.mode,
                                self._prior_id,
                                self.usage_key_id,
                                self.browser_route,
                                self.phone_route,
                            )
                            if self.queued
                            else None,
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

    def _recovery_record(self) -> RunRecord:
        return RunRecord(
            run_id=self.id,
            worker_turn=self._turn_key,
            decision_7c=self.decision_7c,
            browser_route=self.browser_route,
            phone_route=self.phone_route,
            queued_previous=self._prior_id if self.queued else None,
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
            events=self.events.saved,
            last_sse_id=self.events.last_sse_id,
            lookups=self.lookups,
            location=self.location,
            can_show_map=self.can_show_map,
            search=self.search,
            trace=self.trace.snapshot() if self.trace else None,
            log_key_id=self.log_key_id,
            usage_key_id=self.usage_key_id,
            memory_note=self.memory_note,
            memory_plan=self.memory_plan,
            previous=self.previous,
            files=self.files,
            previous_files=self.previous_files,
            has_file_tools=self.has_file_tools,
            file_tools_pending=self.file_tools_pending,
            file_revisions=self.file_revisions,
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
        self._incoming = None
        self._resume_input = None
        self._saving_wait = False
        if self.tool_read:
            self.tool_read.close()
        if self.tool_read or self.browser_route:
            # 활동 기록이 늦어져도 종료 결과와 함께 마지막 화면을 보내지 않는다.
            self.jpeg = None
        if self._pending_read is not None:
            self._pending_read.cancel()
            self._pending_read = None
        if self.expiry:
            self.expiry.cancel()
        if self.search and self.voice_character is None and result.status == TaskStatus.COMPLETED:
            message, self.sources, self.preview_url = web_search.resolve_answer(
                result.message, self.search
            )
            result = result.model_copy(update={"message": message})
        elif self.voice_character is None and result.status == TaskStatus.COMPLETED:
            result = result.model_copy(update={"message": web_search.without_marks(result.message)})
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
        self._end_lease = active_turn.get()
        await self._commit_end()

    async def _commit_end(self) -> None:
        if self.expired:
            return
        if not self._end_lease or active_turn.get() is not self._end_lease:
            # 외부 취소·종료 요청은 한 번의 저장만 기다린다. 미확정 응답은 기존 503을 유지한다.
            await asyncio.shield(self._start_commit())
            if self._end_lease:
                self._retry_end.set()
            return
        # Worker는 반납하기 전에 같은 티켓으로 종료 저장만 재시도한다.
        while not self.expired and not self.result:
            await asyncio.shield(self._start_commit())
            if self.result or self.expired or self.suspending:
                return
            try:
                await asyncio.wait_for(self._retry_end.wait(), END_RETRY_SECONDS)
            except TimeoutError:
                pass
            self._retry_end.clear()

    def _start_commit(self) -> asyncio.Task:
        assert self._ending is not None
        if self._retry:
            self._retry.cancel()
            self._retry = None
        if self._commit is None or (self._commit.done() and self.result is None):
            self._commit = asyncio.create_task(self._persist_end(self._ending))
        return self._commit

    async def _persist_end(self, result: TaskResult) -> None:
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
                elif self._unknown_end:
                    # 커밋 응답과 첫 조회가 모두 유실되면 원 표식을 다시 대조한다.
                    confirmed = await self._stored(marker)
                    if confirmed is None:
                        raise TimeoutError
                    if not confirmed:
                        await self._write_run(marker)
                    elif self._end_lease:
                        await self._end_lease.check()
                else:
                    await self._write_run(marker)
            except WaitConflict:
                self._lose_turn()
                return
            except Exception as exc:
                stored = await self._stored(marker)
                self._unknown_end = stored is None and bool(self._end_lease or self._interrupted)
                if stored and self._end_lease:
                    try:
                        await self._end_lease.check()
                    except WaitConflict:
                        self._lose_turn()
                        return
                if not stored:
                    if isinstance(exc, (CheckConflict, CheckCorrupt)) and stored is False:
                        self.expired = True
                        self.changed.set()
                        return
                    logger.warning("실행 종료 저장 미확정")
                    # DB 복구 뒤에는 종료 저장만 다시 시도한다. 작업을 다시 시작하지 않는다.
                    if not self.suspending and not self._end_lease:
                        self._retry = asyncio.get_running_loop().call_later(
                            END_RETRY_SECONDS, self._start_commit
                        )
                    return

        if self._pending_end:
            self.closed_check, self._pending_end = self._pending_end, None
            self._ending = result = self.closed_check.result
        await self._publish_end(result)

    def _record_end(self, result: TaskResult) -> None:
        if not self.recorder:
            return
        trace = self.trace
        code = trace.model_failure_code if trace else None
        cause = trace.termination if trace else None
        if cause is None and result.status == TaskStatus.CANCELLED:
            # 슬롯을 받기 전에는 trace가 없다. 종료 저장 중 서버가 멈춰도 기존 원인을 지킨다.
            if self.suspending:
                cause = ("server", "shutdown")
            elif self.mobile:
                cause = ("user", "cancelled")
        if cause is None:
            if code:
                cause = ("system", code.lower())
            elif result.status == TaskStatus.COMPLETED:
                cause = ("server", "completed")
            else:
                # 종료 상태만으로 사용자 취소나 모델의 포기를 추정하지 않는다.
                cause = ("unknown", result.status.value)
        self._keep(
            "end",
            status=result.status.value,
            message=result.message,
            failure_code=code,
            by=cause[0],
            reason=cause[1],
            model_calls=trace.model_calls if trace else 0,
            tool_calls=trace.tool_calls if trace else 0,
        )

    async def _publish_end(self, result: TaskResult) -> None:
        key = str(self.id)
        # 이벤트와 결과는 같은 이벤트 루프 차례에 공개한다.
        self.trace = self.trace or self._trace()
        self.trace.suspended = False
        self.trace.finish(
            cancelled=result.status == TaskStatus.CANCELLED,
            failure=result.message if result.status == TaskStatus.FAILED else None,
        )
        self._record_end(result)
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
            {"role": "user", "text": conversation.model_message(self.task.goal)},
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

    def seen_files(self) -> list[list[UUID]]:
        """사용자가 이 답에 이어 말할 때 다시 볼 파일. 말마다 나누어 오래된 것부터 빠지게 한다.

        앞말과 달리 답하지 못했거나 재시작한 실행에서도 넘긴다. 다음 실행이 저장소에서 다시 확인한다.
        """
        if (
            self.result is None
            or self.checks is not None
            or self.mobile is not None
            or self.summary is None
            or self.now() - self.summary.occurred_at >= CLARIFICATION_TTL
        ):
            return []
        own = list(dict.fromkeys([*self._opened_files, *self.files]))
        turns = [own, *self.previous_files][: file_tools.FOLLOW_UPS]
        return turns if any(turns) else []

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
            # 첨부한 파일은 모델이 봐야 답할 수 있다.
            and not self.files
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
        if self.files:
            # 인사나 일정을 물었어도 첨부를 함께 봐야 한다. 앱이 대신 넣은 문장에는 기억할 말이 없다.
            return None, conversation.own_words(goal) == file_tools.NO_TEXT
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
            self._voice, synthesize=self.mode != "mock", character=self.voice_character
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
        # 제안처럼 서버가 시작한 실행에서는 연결한 Google 일정을 읽지 않는다.
        readers = self.storage.calendar_readers if self.task.source == "user" else []
        google = partial(readers[-1], self.task.scope) if readers else None
        return ToolSpec(
            tool=schedule.schedule_tool(
                self.storage.store,
                self.task.scope,
                for_user=for_user,
                google=google,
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
        result = await self.trace.invoke_tool(spec.tool.name, spec.tool.ainvoke(call), call["args"])
        self.trace.raise_if_stopped()
        ok = result.artifact == ToolOutcome.SUCCEEDED
        await self._finish(TaskStatus.COMPLETED if ok else TaskStatus.FAILED, result.text)

    @property
    def chat_only(self) -> bool:
        return bool(self.venues and self.venues.chat_only)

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
                rules.extend((CHOICE_RULES, NEXT_VISIT_RULES, CALENDAR_RULES))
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
                "일정 저장은 venue_reservations로 확인한 예약을 본인 Iris 일정에만 추가한다. "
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
        if self._file_input:
            rules.append(file_tools.RULES)
            tools.extend(self._file_input.specs(self.task, self.trace.stop_requested.is_set))
            self.has_file_tools = True
        elif self.files:
            rules.append(file_tools.UNREADABLE_RULES)
        if self.phone_route == "14-8-2":
            from .mock_phone import RULES, simulated_tool

            rules.append(RULES)
            tools.append(
                simulated_tool(self.storage.turns, self.trace.stop_requested, self.usage_key_id)
            )
        elif self.mode != "mock" and self.phone:
            rules.append(PHONE_RULES)
            tools.append(
                phone_tool(
                    self.phone,
                    stopped=self.trace.stop_requested if self.trace else None,
                    line=LineOwner(login=self.usage_key_id, chat=True)
                    if self.phone_route == "14-8-2-kat"
                    else None,
                )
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
        if self.mode != "mock" and self.task.scope.account_id is None and kakao_local.enabled():
            here = nearby.HERE_RULES if self.location else nearby.ASK_RULES
            maps = (
                nearby.MAP_RULES + nearby.SHOW_RULES + nearby.HERE_MAP_RULES + nearby.MAP_ANSWER
                if self.can_show_map
                else nearby.TEXT_RULES
            )
            rules.append(maps + nearby.RULES + here)
            # 여러 도구가 위치를 써도 앱에는 한 번만 요청한다.
            locate = nearby.once(self._locate if self.location else None)
            tools.append(
                ToolSpec(
                    tool=nearby.nearby_tool(locate, self._nearby_found),
                    needs_approval=False,
                    display_name="주변 장소 찾기",
                )
            )
            if self.can_show_map:
                tools.append(
                    ToolSpec(
                        tool=nearby.map_tool(self._nearby_found),
                        needs_approval=False,
                        display_name="지도에 보여 주기",
                    )
                )
                tools.append(
                    ToolSpec(
                        tool=nearby.here_tool(locate, self._nearby_found),
                        needs_approval=False,
                        display_name="현재 위치 보여 주기",
                    )
                )
        if self.mode != "mock" and transport.enabled():
            rules.append(web_search.BROWSER_RULES if search else WEB_RULES)
            browser = browser_spec(
                build_browser_model, self.task, self._browser_progress, transport.SOCKET_DIR
            )
            if self.browser_route:
                browser = managed_browser(browser, self.storage.turns, self.id, self.trace)
            tools.append(browser)
        return tools, rules

    def _search_finished(self) -> bool:
        # 빈 목록과 조회 실패도 같은 검색의 최종 상태다. 결과를 받기 전에 중단된 요청은 이어 간다.
        return self.search is not None and self.search.status != "searching"

    def _answer_rules(self) -> str | None:
        rules = []
        if self._search_finished():
            style = (
                web_search.TEXT_ANSWER_RULES
                if self.voice_character is None
                else web_search.VOICE_ANSWER_RULES
            )
            rules.append(f"{web_search.ANSWER_RULES}\n{style}")
        if self.venues and not self.chat_only and self.venues.receipt and not self.venues.draft:
            rules.append(
                "직전 예약 결과에 calendar_offer가 있고 방문 계획이 완성되었다면 답변 전에 "
                "prepare_venue_calendar를 한 번 호출한다. event_ref는 그대로 사용하고 "
                "reservation_ids와 remind_at은 null로 두면 전체와 요청한 알림만 반영된다. "
                "거절·보류한 경우 생략하고, 이미 시도했다면 반복하지 않는다."
            )
        return "\n".join(rules) or None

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
                async with asyncio.timeout((until - self.now()).total_seconds()) as deadline:
                    await self._reacquire(deadline)
                    if not await self._can_resume(deadline):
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

    async def _restore_file_input(self) -> None:
        """그래프가 실행 기록보다 앞서 저장한 도구와 원본을 모델 구성 전에 복원한다."""
        saved = await self.storage.saver.aget_tuple({"configurable": {"thread_id": str(self.id)}})
        progress = saved.checkpoint["channel_values"].get("progress") if saved else None
        if not progress or progress["trace"]["sequence"] <= self.trace.sequence:
            return
        if "file_revisions" in progress:
            self.has_file_tools = True
            for key, version in progress["file_revisions"].items():
                if self.file_revisions.setdefault(UUID(key), version) != version:
                    raise ValueError("저장된 파일 버전이 일치하지 않습니다.")

    async def _load_files(self) -> file_tools.FileInput | None:
        """파일을 보낸 적이 있을 때만 도구를 붙인다. 내용은 모델에 보낼 때 읽는다."""
        if self.mode != "openai" or self.chat_only:
            return None
        files = files_for(self.storage, self.task.scope)
        if files is None:
            if self.files or self.previous_files:
                self._keep(
                    "attachment", stage="read", status="failed", reason="storage_off", by="server"
                )
            return None
        # 가장 최근의 말에서 본 파일이 앞에 온다. 한 요청의 한도를 넘으면 뒤에서부터 빠진다.
        earlier = [file_id for turn in self.previous_files for file_id in turn]
        found = file_tools.FileInput(
            files,
            self.files,
            earlier,
            revisions=self.file_revisions,
            received_at=self.received_at if self.restored else None,
        )
        await found.refresh()
        if found.known or found.sent or found.earlier or self.has_file_tools:
            return found
        return None

    async def _execute_read(self) -> None:
        """기존 실행의 수명·이벤트·비용 대상을 유지하고 등록한 조회만 실행한다."""
        from .demo import read_schedule

        self.trace.raise_if_stopped()
        if self.answer is not None:
            pending, self._pending_read = self._pending_read, None
            report = await pending.answer(self.task, self.id, self.answer)
            self.answer = None
        else:
            model = None if self.mode == "mock" else await self._model()
            if self.tool_read:
                self.previews.register(list(self.tool_read.catalog.tools))
                report = await self.tool_read.run(
                    model,
                    self.trace,
                    self.routes,
                    self._browser_progress,
                    browser_turn=(self.storage.turns, self.id) if self.browser_route else None,
                )
            else:
                report = await read_schedule(
                    self.task,
                    model=model,
                    trace=self.trace,
                    routes=self.routes,
                    lookup=self._lookup,
                )
        self.trace.raise_if_stopped()
        if report.pending:
            self._pending_read = report.pending
            await self._save_input_wait(report.pending.question)
        else:
            await self._complete(report.result)

    def _lose_turn(self) -> None:
        # 만료된 객체가 메모리에서 밀려나도 원 행이 남아 있는 동안은 새 접수를 막는다.
        if self.queued and self.request_id and not self.read_loop:
            key = (self.task.scope, str(first_turn_key(self.request_id)))
            self.storage.isolate_request(key, {str(self.id)})
        self.expired = True
        self.waiting = False
        self.changed.set()

    async def _execute(self) -> None:
        try:
            if self._incoming or self._resume_input:
                # 대기 중인 원본은 큐에 후속을 넣는 거래에서만 바꾼다. 복원은 쓰기 없이 연결한다.
                await self._queue_turn(
                    self.has_file_tools or self.file_tools_pending, active_usage.get()
                )
                return
            if self.accepted and not await self._can_resume():
                return
            if self.queued and self.trace.restoring_decision:
                if self._interrupted:
                    await self._recover_worker()
                    return
                await self._finish(
                    TaskStatus.FAILED,
                    "이전 7a 실행의 처리 여부가 불확실해 다시 실행하지 않았습니다.",
                )
                return
            if (
                not self.accepted
                and not self.read_loop
                and self.mode != "mock"
                and not self.check
                and not self.mobile
            ):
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
            # 승인·답변 대기 중 새 파일이 생겨도 최초에 등록하지 않은 도구는 추가하지 않는다.
            if (
                self.restored
                and self.mode == "openai"
                and not self.chat_only
                and self.check is None
            ):
                await self._restore_file_input()
            load_file_tools = not self.accepted or self.has_file_tools or self.file_tools_pending
            self.accepted = True
            self.storage.refresh_widgets(self.task.scope)
            if self.suspending:
                return
            tracker = active_usage.get()
            if self.queued:
                await self._queue_turn(load_file_tools, tracker)
            else:
                await self._drive(load_file_tools, tracker)
        except WaitConflict:
            # 다른 대기나 이미 종료된 실행을 이전 결정 또는 실패 결과로 덮어쓰지 않는다.
            self._lose_turn()
        except QueueUnavailable:
            if (
                not self.suspending
                and not self._incoming
                and not self._ending
                and self.result is None
                and not self.waiting
            ):
                await self._finish(
                    TaskStatus.FAILED, "7a 처리 상태를 확인할 수 없어 실행을 중지했습니다."
                )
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
            await self._agent_failed(exc)

        finally:
            self.jpeg = None
            self._file_input = None

    async def _recover_worker(self) -> None:
        interrupted = self._interrupted
        pool = self.storage.store.conn
        while True:
            try:
                state = await interrupted.state(pool)
                if state != "busy":
                    break
                await recover_tickets(pool)
            except WaitConflict:
                raise
            except Exception as exc:
                logger.warning("7a 실행권 대조 미확정 (%s)", type(exc).__name__)
            # 종료 증명이나 DB 복구를 기다리는 동안 다른 실행을 막지 않는다.
            self._release(self._slot)
            await asyncio.sleep(ANSWER_RECHECK_SECONDS)
            await self._reacquire()
            if not await self._can_resume():
                return

        if state == "interrupted":
            await self._finish(
                TaskStatus.FAILED, "이전 7a 실행의 처리 여부가 불확실해 다시 실행하지 않았습니다."
            )
            return
        outcome = ToolOutcome.UNKNOWN
        if state == "lookup":
            try:
                outcome = interrupted.record.worker_outcome or await self._lookup_interrupted()
            except WaitConflict:
                raise
            except Exception as exc:
                logger.warning("7a 승인 작업 결과 미확정 (%s)", type(exc).__name__)
        self.trace.raise_if_stopped()
        # 외부 작업이 성공해도 모델이 전체 요청을 끝냈다는 뜻은 아니다.
        message = {
            ToolOutcome.SUCCEEDED: "승인한 작업은 성공했습니다. 나머지 처리는 중단됐습니다.",
            ToolOutcome.FAILED: "승인한 작업이 실패한 것을 확인했습니다.",
            ToolOutcome.PARTIAL: "승인한 작업의 일부만 처리됐습니다.",
            ToolOutcome.UNKNOWN: "승인한 작업의 처리 결과를 확인할 수 없습니다.",
        }[outcome]
        status = TaskStatus.FAILED if outcome == ToolOutcome.FAILED else TaskStatus.PARTIAL_FAILED
        if self.phone_route == "14-8-2":
            message = "모의 전화 실행입니다. 실제 발신은 없습니다. " + message
        await self._finish(status, message + " 다시 실행하지 않았습니다.")

    async def _lookup_interrupted(self) -> ToolOutcome:
        saved = await self.storage.saver.aget_tuple({"configurable": {"thread_id": str(self.id)}})
        if not saved or saved.config["configurable"]["thread_id"] != str(self.id):
            return ToolOutcome.UNKNOWN
        values = saved.checkpoint["channel_values"]
        approval = Approval.model_validate(values["approval"])
        calls = pending_calls(values)
        action = approval.action
        if approval != self.approval or len(calls) != 1 or calls[0]["name"] != action.tool_name:
            return ToolOutcome.UNKNOWN
        tools, _ = self._tools()
        spec = next((s for s in tools if s.tool.name == action.tool_name), None)
        if not spec or not spec.needs_approval or not spec.recover:
            return ToolOutcome.UNKNOWN
        if await self._interrupted.state(self.storage.store.conn) != "lookup":
            return ToolOutcome.UNKNOWN
        self.trace.raise_if_stopped()
        result = await AgentRuntime._run_approved(
            spec, action.model_copy(deep=True), recovering=True
        )
        return result.outcome

    async def _agent_failed(self, exc: Exception) -> None:
        logger.warning("Agent 실행 실패 (%s)", type(exc).__name__)
        error = "Agent 실행에 실패했습니다."
        if self.mode == "openai" and not self.trace.model_calls:
            error = "OpenAI를 시작할 수 없습니다. 서버 설정을 확인하세요."
        elif self.mode == "bedrock" and not self.trace.model_calls:
            error = "Bedrock을 시작할 수 없습니다. 서버의 AWS 인증 설정을 확인하세요."
        self.trace.termination = ("system", "execution_error")
        await self._finish(TaskStatus.FAILED, error)

    async def _resume_turn(self, perform: Callable[[TurnLease], Awaitable[None]]) -> None:
        incoming = self._incoming
        write = None
        if incoming:
            pending = incoming.pending
            record = self._recovery_record()
            record.resume_input = resume_ref(self.id, self._turn_key)
            if isinstance(pending, Clarification):
                record.waiting = False
                record.clarification = pending.model_copy(update={"status": "answered"})
                record.answer = self._submitting
            else:
                record.approval = incoming.approval
            write = ResumeWrite(
                self.task.scope,
                incoming.previous,
                pending,
                record.model_dump(mode="json"),
                volatile=self.read_loop,
            )

        def accepted():
            if incoming:
                self._resume_input = record.resume_input
                if isinstance(pending, Clarification):
                    self._apply_answer(pending, record)
                else:
                    self.approval = incoming.approval
                self._incoming = None
                self._keep("decision", **incoming.decision)
                self.storage.refresh_widgets(self.task.scope)
            if not self._saved.done():
                self._saved.set_result(True)
            self.changed.set()

        def uncertain():
            if not self._saved.done():
                self._saved.set_result(False)

        registered = await self.storage.turns.resume(
            self.task.scope,
            self.id,
            self._turn_key,
            perform,
            write,
            accepted=accepted,
            uncertain=uncertain,
            suspending=lambda: (
                self.suspending and not self.read_loop and self._cancellation is None
            ),
        )
        if (
            not registered
            and incoming
            and not (self._cancellation or self.suspending or self.expired)
        ):
            # DB에서 미접수를 확인한 뒤에만 같은 카드와 원래 기한을 되살린다.
            self._turn_key = incoming.previous
            self._incoming = None
            self._submitting = None
            retry_expiry = bool(
                incoming.approval and incoming.approval.status == ApprovalStatus.EXPIRED
            )
            self._wait_for_input(retry_expiry=retry_expiry)
            self.changed.set()
            uncertain()

    async def _queue_turn(self, load_file_tools: bool, tracker: UsageTracker) -> None:
        turns = self.storage.turns
        if turns is None or self._turn_key is None:
            raise QueueUnavailable

        # 배정 순서는 7a가 정한다. 대기하는 동안 기존 실행과 외부 결과 재개의
        # 공통 자리를 막지 않도록 Worker를 받은 뒤에만 자리를 다시 얻는다.
        self._release(self._slot)

        async def perform(lease: TurnLease):
            self._turn_task = asyncio.current_task()
            token = active_turn.set(lease)
            try:
                if not self.read_loop:
                    lease.pool = self.storage.store.conn
                await self._reacquire()
                await lease.check()
                self._resume_input = None
                self._queued_wait = False
                self.changed.set()
                self.trace.raise_if_stopped()
                if not self.suspending and await self._can_resume():
                    try:
                        await self._drive(load_file_tools, tracker)
                    except WaitConflict:
                        raise
                    except MemoryChanged as exc:
                        await self._memory_failed(exc)
                    except (OpenAIConfigError, BedrockConfigError) as exc:
                        await self._finish(TaskStatus.FAILED, str(exc))
                    except Exception as exc:
                        if self.suspending or self._cancellation:
                            raise asyncio.CancelledError from None
                        await lease.check()
                        await self._agent_failed(exc)
                lease.require(not self.expired)
            except asyncio.CancelledError:
                if self._end_lease is lease and self._commit is not None:
                    # 종료 저장은 shield로 보호된다. 배정기 연결이 끊겨도 이 티켓이
                    # 시작한 저장과 정리까지 마쳐야 원 실행부의 작업이 끝난다.
                    cleanup = asyncio.gather(self._commit, return_exceptions=True)
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            continue
                    if self.result is not None and not self.expired:
                        return
                if not self.suspending and not self._cancellation:
                    raise WaitConflict from None
                raise
            finally:
                active_turn.reset(token)
                self._turn_task = None

        self._queued_wait = True
        self.changed.set()
        try:
            if self._incoming or self._resume_input:
                await self._resume_turn(perform)
            else:
                await turns.dispatch(self.task.scope, self.id, self._turn_key, perform)
        finally:
            self._queued_wait = False
            self.changed.set()

    async def _drive(self, load_file_tools: bool, tracker: UsageTracker) -> None:
        lease = active_turn.get()
        if self.queued:
            if not lease:
                raise WaitConflict
            lease.require(
                lease.run_id == self.id
                and lease.key == self._turn_key
                and lease.work.scope == self.task.scope
                and self._turn_task is asyncio.current_task()
            )
        elif lease or self._turn_key is not None:
            raise WaitConflict
        # Worker는 빈 Context로 시작한다. 이 실행의 모델 경로·비용 원장만 연결한다.
        with using(tracker):
            if self.read_loop:
                await self._execute_read()
                return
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
                    if reply and self.phone_route != "14-8-2" and conversation.enabled():
                        active = await conversation.load_active(
                            self.task, self.storage.store, self.now()
                        )
                        if self.voice_character is not None and active.records:
                            # 기억이 있는 음성 요청은 말투 등 선호를 반영하도록 모델이 답한다.
                            reply = None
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
                self._file_input = await self._load_files() if load_file_tools else None
                self.trace.raise_if_stopped()
                tools, rules = self._tools()
                self.file_tools_pending = False
            task = conversation.model_task(self.task) if self.check is None else self.task
            # 서버에서 답할 수 있는 요청과 단일 가상 일정은 공공데이터 후보가 필요하지 않다.
            if (
                self.check is None
                and reply is None
                and not self.chat_only
                and self.mode != "mock"
                and self.task.scope.account_id is None
                and conversation.own_words(task.goal) != file_tools.NO_TEXT
                and not (
                    not self.storage.shared
                    and self._can_answer_directly()
                    and schedule_day(self.task.goal)
                )
            ):
                query = task.goal
                if self._file_input:
                    # 인용한 답에 옮겨 적은 파일 내용은 후보를 찾는 다른 업체에 보내지 않는다.
                    query = conversation.own_words(query)
                public = await public_tools.select(query)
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
                and self.phone_route != "14-8-2"
                and self.approval is None
                and self.clarification is None
            ):
                try:
                    turn = await conversation.use_memory(
                        task,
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
                        forget_only_message=chat_preferences.deletion_message(task.goal)
                        if self.chat_only
                        else None,
                        # 인용한 Iris의 답에는 파일에서 읽은 내용이 있을 수 있어 저장하지 않는다.
                        own=conversation.own_words(task.goal),
                        has_files=self.has_file_tools,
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
            if self._file_input:
                # 사진과 문서를 읽을 때도 추론이 길어진다.
                self._file_input.model = model
                model.max_tokens = MEMORY_ANSWER_MAX_TOKENS
            if context is not None or memory is not None:
                model.max_tokens = MEMORY_ANSWER_MAX_TOKENS
            elif self.previous is not None and not self.previous.memory_keys:
                context = Context(scope=self.task.scope, recent_messages=self.previous.messages)
            if self.check is None and self.memory_note:
                rules.append(self.memory_note)
            agent = AgentRuntime(
                model,
                tools=tools,
                routes=self.routes,
                decision_7c=self.decision_7c,
                answer_rules=self._answer_rules if self.check is None else None,
                choice_review=review_choice if self.venues and not self.chat_only else None,
                wait_for_result=self._wait_for_result,
                memory=memory,
                files=self._file_input,
                checkpointer=TurnSaver(self.storage.saver, lease)
                if lease and lease.pool
                else self.storage.saver,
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
            finished = False
            try:
                self._event_offset = len(self.events.saved)
                result = await agent.run(
                    task.model_copy(update={"constraints": [*task.constraints, *rules]}),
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
                finished = True
            finally:
                # 결과를 공개하고 DB를 정리하는 동안 늦은 음성이 SSE에 추가되지 않게 한다.
                if output:
                    await output.cancel()
                if files := self._file_input:
                    # 이름과 설명을 든 객체는 끝난 실행에 남기지 않는다. 이어 말할 때 쓸 ID만 옮긴다.
                    self._file_input = None
                    self._opened_files = list(files.opened)
                    await files.close(finished=finished)
            self.trace.raise_if_stopped()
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
                await self._save_input_wait(question)
                return
            if result.status == TaskStatus.WAITING_APPROVAL:
                approval = await agent.pending_approval(self.id)
                self.trace.raise_if_stopped()
                if not approval.recovery_reason:
                    self.previews.propose(approval.action.tool_name)
                await self._save_input_wait(approval)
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
        self._event_offset = len(self.events.saved)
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

    def _wait_event(self, pending: Approval | Clarification) -> RunEvent:
        # 질문·승인 내용은 소유권을 확인하는 조회 API에서만 제공한다.
        if isinstance(pending, Clarification):
            return self.events.next_event("clarification", question_id=str(pending.question_id))
        return self.events.next_event("approval", approval_id=str(pending.approval_id))

    async def _save_input_wait(self, pending: Approval | Clarification) -> None:
        event = self._wait_event(pending)
        question = pending if isinstance(pending, Clarification) else None
        approval = self.approval if question else pending
        record = self._recovery_record().model_copy(
            update={
                "waiting": True,
                "clarification": question,
                "approval": approval,
                "events": [*self.events.saved, event],
                "last_sse_id": event.sse_id,
            }
        )
        self.events.validate_batch([event])
        self._saving_wait = True
        try:
            await self._save(record)
        except WaitConflict:
            raise
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling():
                raise
            if not await self._check_input_write(record):
                self._saving_wait = False
                raise
            if lease := active_turn.get():
                await lease.check()
        if self._cancellation or self._ending or self.expired or self.suspending:
            return
        self._saving_wait = False
        self.clarification, self.approval = question, approval
        self._wait_for_input()
        self._publish(event)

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
        notice = self._wait_event(question or approval)
        record = self._recovery_record().model_copy(
            update={
                "waiting": True,
                "clarification": question,
                "approval": approval,
                "last_sse_id": notice.sse_id,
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
        # 재기동하면 최신 대기는 조회로만 제공한다. 승인 뒤 첫 체크포인트에 공백을 만들지 않는다.
        self.events.live(LiveFrame(notice.sse_id, notice.kind, notice.data))
        self.changed.set()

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

    def _wait_for_input(self, *, retry_expiry: bool = False) -> None:
        self.waiting = True
        self._keep("wait", question=self.pending_question, approval=self.approval)
        self.storage.refresh_widgets(self.task.scope)
        if self._slot is not None:
            self._release(self._slot)
        if question := self.pending_question:
            seconds = (question.expires_at - self.now()).total_seconds()
            self.expiry = asyncio.get_running_loop().call_later(
                max(0, seconds),
                self._expire_question,
                context=TaskContext() if self.queued else None,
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
            max(ANSWER_RECHECK_SECONDS if retry_expiry else 0, seconds),
            self.decide,
            ApprovalStatus.EXPIRED,
            context=TaskContext() if self.queued else None,
        )

    def _expire_question(self) -> None:
        if not (question := self.pending_question):
            return
        self.waiting = False
        if self.check:
            self.check_reason = "expired"
        self.clarification = question.model_copy(update={"status": "expired"})
        if self.trace:
            self.trace.termination = ("server", "clarification_expired")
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
        """저장 중인 질문·승인은 처리 완료나 재제출 가능한 상태로 노출하지 않는다."""
        return self._submitting is not None or self._incoming is not None

    @property
    def answer_unconfirmed(self) -> bool:
        """요청에는 이미 저장 미확인을 알렸고, DB에서 결과를 확인 중이다."""
        return self.submitting_answer and self._saved.done()

    async def _check_input_write(self, record: RunRecord) -> bool:
        expected = record.model_dump(mode="json")
        confirmed = await self._stored(expected)
        if confirmed is not None:
            return confirmed
        # 쓰기·조회 응답이 모두 없으면 답변 접수는 503으로 끝내고 읽기만 재시도한다.
        if self._submitting is not None:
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
            if self.check is not None or not await self._check_input_write(record):
                self._submitting = None
                if self._cancellation is None and not self.suspending and not self.expired:
                    self._wait_for_input()  # 원래 expires_at이 지났으면 즉시 만료된다.
                return False

        if self._cancellation is not None or self.suspending:
            return False
        self._apply_answer(question, record)
        if self._slot is None:
            # 재조회 중 양보한 실행 자리를 다시 확보한 뒤에만 모델을 호출한다.
            await self._reacquire()
            return await self._can_resume()
        return True

    def _apply_answer(self, question: Clarification, record: RunRecord) -> None:
        self.waiting = False
        self.view_version = record.view_version
        self.clarification = record.clarification
        self.answer = record.answer
        self._submitting = None
        if self.check is None:
            self._asked += [
                {"role": "assistant", "text": question.preview.title},
                {"role": "user", "text": question.resolve(record.answer)},
            ]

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
        if self.queued:
            self._incoming = _Incoming(self._turn_key, question, {"answer": answer})
        else:
            self._keep("decision", answer=answer)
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
        if (
            self.check is not None
            or not self.waiting
            or self.pending_question
            or self.approval is None
        ):
            return False
        action = self.approval.action
        if edits is not None:
            if self.approval.recovery_reason:
                raise ValueError("재확인 중인 요청은 수정할 수 없습니다.")
            tools, _ = self._tools()
            spec = next((s for s in tools if s.tool.name == action.tool_name), None)
            if status != ApprovalStatus.APPROVED or not spec or not spec.revise:
                raise ValueError("이 요청은 수정할 수 없습니다.")
            preview = self.approval.preview
            if preview and not edits.keys() <= {item.key for item in preview.inputs}:
                raise ValueError("승인 화면에 없는 항목은 수정할 수 없습니다.")
            # 검증 실패 시 원래 초안과 만료 타이머를 유지한다.
            arguments = spec.revise(action.model_copy(deep=True).arguments, edits.copy())
            if preview:
                # 도구가 수정값을 정규화하더라도 사용자가 보내지 않은 인자는 유지한다.
                changes = {key: arguments[key] for key in edits if key in arguments}
                if arguments != action.arguments | changes:
                    raise ValueError("수정 요청과 무관한 항목이 변경되었습니다.")
            revised = action.model_copy(update={"arguments": arguments})
            if spec.target_key and planner.target(spec, revised) != planner.target(spec, action):
                raise ValueError("승인할 대상을 변경할 수 없습니다.")
            action = revised
            if preview:
                preview.check_inputs(action)
        self.expiry.cancel()
        self.waiting = False
        decision = {
            "status": status.value,
            "edits": edits,
            "by": "server" if status == ApprovalStatus.EXPIRED else "user",
            "reason": f"approval_{status.value}",
        }
        approved = self.approval.model_copy(update={"status": status, "action": action})
        # 거절 뒤에도 모델이 다음 판단을 할 수 있다. 결정과 실행의 종료 사유는 별개다.
        if self.queued and not self.read_loop:
            self._incoming = _Incoming(self._turn_key, self.approval, decision, approved)
        else:
            self.approval = approved
            self._keep("decision", **decision)
        self._launch()
        return True

    def decision_view(self) -> RunView:
        """요청에만 돌려줄 결정 화면을 미리 만든다. 저장 성공 뒤에만 응답한다."""
        view = self.view()
        if self._incoming and self._incoming.approval:
            return view.model_copy(update={"approval": self._incoming.approval})
        return view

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

    async def cancel(self) -> None:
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
                    await save_execution(
                        self, lambda s, _: s.model_copy(update={"cancelled": True})
                    )
            except Exception as exc:
                # 취소 의사를 확인하지 못했을 때 HTTP는 503을 반환한다. 재시도는 취소만 저장한다.
                self._recovery_only = True
                logger.warning("실행 취소 저장 미확정 (%s)", type(exc).__name__)
                return
        await stopped
        if self._resume_input and self.storage.turns:
            await self.storage.turns.discard_bound(self.task.scope, self.id, self._resume_input)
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
        if self.mobile or self.read_loop:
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
            # 원 결과가 공개된 뒤에도 7a Worker의 정산이 남아 있을 수 있다.
            if self.queued and self.worker is not None:
                await asyncio.gather(self.worker, return_exceptions=True)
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
        if self.check and self.check.execution and not self.expired and not self.result:
            try:
                await suspend_execution(self)
            except Exception as exc:
                self._recovery_only = True
                logger.warning("실행 중단 저장 미확정 (%s)", type(exc).__name__)
        if (
            self.check is not None
            or self.queued
            or self.submitting_answer
            or self._resume_input
            or self._saving_wait
        ):
            # 대기나 답변을 쓰던 worker가 멈춘 경우 확정한 DB 행을 이전 상태로 덮지 않는다.
            return
        if not await self.retained():
            return
        if self.trace:
            self.trace.log.event("task", "suspended")
        try:
            await self._save()
        except Exception as exc:
            logger.warning("실행 상태를 저장하지 못함 (%s)", type(exc).__name__)

    def stream(self, offset: int, *, booking_v2: bool = False) -> AsyncIterator[str]:
        # 구독 시점의 위치를 고정한다. 초과 번호를 보내도 이후의 실시간 사건은 전달한다.
        return self._stream(self.events.after(offset), offset, booking_v2)

    async def _stream(
        self, offset: int, last_event_id: int, booking_v2: bool
    ) -> AsyncIterator[str]:
        while not self.expired:
            while offset < len(self.events) and not self.closed_check:
                event = self.events.frames[offset]
                offset += 1
                # 구독 이후에 그래프에서 보충한 사건 중 이미 받은 것만 건너뛴다.
                if event.sse_id <= self._restored_sse_id and event.sse_id <= last_event_id:
                    continue
                if self.checks and event.kind == "approval":
                    view = self.booking_view
                    if (
                        not view
                        or (not booking_v2 and requires_v2(view))
                        or event.data["approval_id"] != str(view.approval.approval_id)
                    ):
                        continue
                yield f"id: {event.sse_id}\n{sse_frame(event)}\n\n"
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
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=15)
            except TimeoutError:
                yield ": keep-alive\n\n"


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


def _initial_turn(value: str) -> str | None:
    # 최초 접수 키만 UUIDv5이다. 승인·답변을 받은 뒤 만든 UUIDv4는 요청 키가 아니다.
    try:
        key = UUID(str(value))
    except ValueError:
        return None
    return str(key) if key.version == 5 else None


async def _restore_owners(
    storage: Storage, items: dict
) -> tuple[dict[str, tuple[Scope, str]], set[str]]:
    """예약 전에 같은 요청의 모든 행을 묶는다. 손상된 행도 식별할 수 있으면 포함한다."""
    keys = {}
    scopes = {}
    requests: dict[tuple[Scope, str], set[str]] = {}
    candidates = []
    conflicts = set()
    for row, item in items.items():
        value = item.value
        if not isinstance(value, dict) or value.get("check") is not None or "closed_check" in value:
            continue
        try:
            scope = Scope.model_validate(value["task"]["scope"])
        except (KeyError, TypeError, ValueError):
            continue
        first = None
        if request_id := value.get("request_id"):
            try:
                first = str(first_turn_key(UUID(str(request_id))))
            except ValueError:
                pass  # 요청 ID가 손상돼도 공개 실행 ID 대조는 계속한다.
        if first:
            keys[row] = (scope, first)
            requests.setdefault(keys[row], set()).add(row)
        turn = value.get("worker_turn")
        if turn and (initial := _initial_turn(turn)) and initial != first:
            # 정산 전에는 공개 실행 ID가 큐에 없다. 원 턴과 요청 ID 양쪽을 보호한다.
            requests.setdefault((scope, initial), set()).add(row)
            conflicts.add(row)
        if isinstance(storage.store, RuntimeStore) and (not first or first != turn):
            # 요청 ID가 없어도 큐의 결과에 남은 공개 실행 ID로 원 경로를 확인할 수 있다.
            scopes[row] = scope
            candidates.append(
                {
                    "run_id": row,
                    "owner": scope.model_dump(mode="json"),
                    "first_key": first,
                    "created_at": item.created_at.isoformat(),
                }
            )

    if candidates:
        for row, source_key in await queued_origins(storage.store.conn, candidates):
            if row in keys and items[row].value.get("worker_turn"):
                if source_key == keys[row][1] or not _initial_turn(source_key):
                    continue
            requests.setdefault((scopes[row], source_key), set()).add(row)
            conflicts.add(row)
    for key, rows in requests.items():
        if len(rows) > 1 or conflicts.intersection(rows):
            storage.isolate_request(key, rows)
            conflicts.update(rows)
    return keys, conflicts


async def restore_runs(
    storage: Storage, phone: PhoneService | None, *, checks: "CheckRequests | None" = None
) -> dict[UUID, Run]:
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

    keys, conflicts = await _restore_owners(storage, items)

    def isolate(run_id: UUID, value):
        if (key := keys.get(str(run_id))) and key not in storage.isolated:
            storage.isolate_request(key, {str(run_id)})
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
            if (key := keys.get(item.key)) and key not in storage.isolated:
                storage.isolate_request(key, {item.key})
            logger.warning("실행 ID 형식 오류로 복원에서 제외했습니다.")
            continue
        if item.key in conflicts:
            isolate(run_id, item.value)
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
            if run.queued and not (storage.turns and isinstance(storage.store, RuntimeStore)):
                raise ValueError("원래 7a 대기열을 사용할 수 없습니다.")
            if run.queued and not run.waiting:
                match = record.resume_input and await recover_turn(
                    storage.store.conn, record.task.scope, item.value
                )
                if match:
                    storage.turns.bind_resume(
                        run.task.scope, run.id, run._turn_key, match[0], item.value
                    )
                    run._resume_input = record.resume_input
                else:
                    run._interrupted = InterruptedTurn(record, item.value)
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
        if run.trace is not None:
            run.trace.log.event("task", "restored")
        if run.waiting:
            run._wait_for_input()
        elif not (run.check and run.check.decision and not run.check.execution):
            run._launch(restoring=True)
        runs[run.id] = run
    return runs
