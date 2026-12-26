"""개발 서버의 실행 단위. 한 프로세스에서 실행하며, 저장된 실행은 재시작 후 이어 간다."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary

from pydantic import BaseModel, Field

from app.contracts import (
    AgentEvent,
    Approval,
    ApprovalStatus,
    Clarification,
    ClarificationAnswer,
    ProgressPreview,
    ResultPreview,
    Scope,
    Task,
    TaskPreview,
    TaskResult,
    TaskStatus,
)
from app.contracts.interfaces import ToolSpec
from app.core import gateway
from app.core.config import (
    APPROVAL_TTL,
    BEDROCK_THROTTLE_DELAYS,
    MEMORY_ANSWER_MAX_TOKENS,
    BedrockConfigError,
    BedrockPreset,
    ModelRole,
    ModelRoutes,
    OpenAIConfigError,
    bedrock_preset,
)
from app.core.logging import RunLog
from app.core.quota import QuotaSubject
from app.core.throttling import failure_code
from app.core.usage import UsageTracker, active_usage, using
from app.integration import public_tools
from app.integration.connectors import search as search_provider
from app.interaction import web_search
from app.interaction.computer_use import transport
from app.interaction.computer_use.agent import WEB_RULES, browser_spec, build_browser_model
from app.interaction.phone import PHONE_RULES, PhoneService, phone_tool
from app.interaction.voice import VoiceCharacter, VoiceOutput
from app.memory import conversation
from app.memory.store import MemoryStore

from .checkpoint import RUNS, RuntimeStore, Storage, memory_storage
from .demo import DemoModel, schedule_answer, schedule_day, schedule_tool
from .graph import AgentRuntime, model_failure
from .previews import RunPreviews
from .routing import calculate
from .state import RunProgress
from .trace import RunTrace

logger = logging.getLogger(__name__)
Mode = Literal["mock", "openai", "bedrock"]
MAX_ACTIVE = 8
END_RETRY_SECONDS = 15
ANSWER_RECHECK_SECONDS = 2


class AnswerSaveError(Exception):
    """답변 저장을 확인하기 전에 실행이 중단되거나 저장소 응답을 잃었다."""


async def _cleanup(storage: Storage, key: str, log: RunLog | None = None) -> None:
    """그래프 삭제가 끝나야 종료 표시를 지운다. 실패하면 다음 기동 때 정리만 재시도한다."""
    try:
        await storage.saver.adelete_thread(key)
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
    run_id: UUID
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
    events: list[str]
    lookups: list[Lookup]
    trace: dict[str, Any] | None
    log_key_id: UUID | None = None
    usage_key_id: UUID | None = None
    # 이번 말의 기억 처리 결과. None이면 아직 처리하지 않았다.
    memory_note: str | None = None
    # 기억을 바꾸기 직전에 저장한다. 처리 결과가 나오면 비운다.
    memory_plan: conversation.MemoryPlan | None = None
    search: web_search.SearchPreview | None = None
    # 기존 승인 대기 기록에는 표시 정보가 없다.
    previews: RunPreviews = Field(default_factory=RunPreviews)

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
        if str(record.run_id) != key:
            raise ValueError("실행 ID 불일치")
        approval = record.approval
        question = record.clarification
        awaiting_approval = approval is not None and approval.status == ApprovalStatus.PENDING
        awaiting_answer = question is not None and question.status == "pending"
        if awaiting_approval + awaiting_answer != int(record.waiting):
            raise ValueError("실행 대기 상태 불일치")

        # 구버전 승인도 마지막 저장 후 30분까지만 허용한다. 재시작으로 기한을 늘리지 않는다.
        if awaiting_approval:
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
    ):
        task = Task(task_id=uuid4(), scope=scope, source="user", goal=message)
        # 응답과 재조회가 모두 끊긴 시도는 모델 호출 전이다. 다시 써도 한 행만 남긴다.
        prior = storage.unconfirmed.get((scope, request_id)) if storage and request_id else None
        run_id = prior[0] if prior else uuid4()
        self._setup(run_id, task, mode, voice_character if voice else None, phone, storage)
        self.request_id = request_id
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
        self.id = run_id
        self.task = task
        self.phone = phone
        self.storage = storage or memory_storage()
        self.mode = mode
        self.events: list[str] = []
        self._event_offset = 0
        self.summary: AgentEvent | None = None
        self.previews = RunPreviews()
        self.trace: RunTrace | None = None
        self.memory_note: str | None = None
        self.memory_plan: conversation.MemoryPlan | None = None
        self.voice_character = voice_character
        self.lookups: list[Lookup] = []
        self.approval: Approval | None = None
        self.clarification: Clarification | None = None
        self.answer: ClarificationAnswer | None = None
        self._submitting: ClarificationAnswer | None = None
        self.waiting = False
        self.restored = False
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
    def from_record(cls, record: RunRecord, phone: PhoneService | None, storage: Storage) -> "Run":
        """저장된 값만 읽는다. 모든 복원 정보가 유효할 때까지 작업을 예약하지 않는다."""
        run = cls.__new__(cls)
        run._setup(record.run_id, record.task, record.mode, record.voice_character, phone, storage)
        run.request_id = record.request_id
        run.accepted = True
        run.log_key_id = record.log_key_id
        run.usage_key_id = record.usage_key_id
        run.bedrock_preset = record.bedrock_preset
        run.routes = record.routes or ModelRoutes.load(
            record.bedrock_preset or record.mode, legacy=True
        )
        run.restored = True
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
        )

    def _launch(self, *, restoring: bool = False) -> None:
        previous = self.worker
        slot = self._slot = run_capacity().reserve()
        self._saved: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        async def execute():
            # 승인안 저장이 결정보다 늦게 덮어쓰지 않도록 이전 작업을 먼저 끝낸다.
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
                if self._ending is not None or self._cancellation is not None:
                    return
            await slot.wait()
            self.trace = self.trace or self._trace()
            self.trace.restoring_decision = restoring
            tracker = self.trace.usage or UsageTracker(log=self.trace.log)
            tracker.routes = self.routes
            tracker.quotas = self.storage.quotas
            if self.usage_key_id is not None:
                tracker.quota_subject = QuotaSubject.key(self.usage_key_id)
                tracker.meter = partial(self.storage.usage.record, self.usage_key_id)
            with using(tracker):
                await self._execute()

        def release_slot(worker: asyncio.Task) -> None:
            # 최초 예약과 DB 재조회 후 다시 얻은 자리를 같은 순서로 반환한다.
            # 다음 worker가 이미 시작됐으면 그 worker의 자리는 반환하지 않는다.
            if self.worker is worker and self._slot is not None:
                self._release(self._slot)

        self.worker = asyncio.create_task(execute())
        self.worker.add_done_callback(release_slot)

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
        store = self.storage.store
        if not self.accepted or self._ending is not None or not isinstance(store, RuntimeStore):
            return True
        try:
            present = await store.has_live_run(self.id)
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
    def active(self) -> bool:
        """동시 실행 한도에 포함되는지. 승인을 기다리는 실행은 자리를 차지하지 않는다."""
        return self._slot is not None and self._slot.is_set()

    @property
    def pending_question(self) -> Clarification | None:
        if self.waiting and self.clarification and self.clarification.status == "pending":
            return self.clarification
        return None

    def view(self, after: int | None = None) -> RunView:
        status = TaskStatus.RUNNING
        if self.waiting:
            status = (
                TaskStatus.WAITING_CLARIFICATION
                if self.pending_question
                else TaskStatus.WAITING_APPROVAL
            )
        progress = result = None
        if self.result is None:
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
            approval=self.approval,
            clarification=self.pending_question,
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
            message=self.result.message if self.result else None,
            lookups=self.lookups if self.result else [],
            summary=self.summary if self.result else None,
        )

    def _record(self, event: AgentEvent) -> None:
        approved = self.approval and self.approval.status == ApprovalStatus.APPROVED
        self.previews.record(
            event, approved_tool=self.approval.action.tool_name if approved else None
        )
        self.summary = event
        self.events.append(f"data: {event.model_dump_json(exclude_none=True)}")
        self.changed.set()

    def _output(self, name: str, **fields) -> None:
        # 검색 미리보기, 답변과 음성은 실행 추적(AgentEvent)에 넣지 않는다.
        data = json.dumps({"run_id": str(self.id), **fields}, ensure_ascii=False)
        self.events.append(f"event: {name}\ndata: {data}")
        self.changed.set()

    def _lookup(self, day: str, result: str) -> None:
        self.lookups.append(Lookup(input={"day": day}, output=result))

    def capture_progress(self) -> RunProgress:
        # 마지막 실행 기록 이후의 추적·검색 이벤트만 남긴다. 음성·화면은 제외한다.
        return RunProgress(
            trace=self.trace.snapshot(),
            event_offset=self._event_offset,
            events=self._saved_events(self._event_offset),
            previews=self.previews.model_dump(mode="json"),
            lookups=[item.model_dump(mode="json") for item in self.lookups],
            search=self.search.model_dump(mode="json") if self.search else None,
        )

    def restore_progress(self, progress: RunProgress) -> None:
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
            saved = await self.storage.store.aget(RUNS, str(self.id))
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling():
                raise
            return None
        return saved is not None and saved.value == expected

    async def _save(self, record: RunRecord | None = None) -> None:
        async with self._save_lock:
            if self.expired or self._ending is not None or self._cancellation is not None:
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
                        self.storage.remember_unconfirmed(self.task.scope, self.request_id, self.id)
                if self.trace:
                    self.trace.log.event("checkpoint", "failed", error_code="SAVE_FAILED")
                raise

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
            memory_note=self.memory_note,
            memory_plan=self.memory_plan,
        )

    async def _save_memory(self, plan: conversation.MemoryPlan | None, note: str | None) -> None:
        self.memory_plan, self.memory_note = plan, note
        await self._save()

    async def _finish_memory_plan(self) -> None:
        """중단되기 전에 고른 대로 마저 지우고 저장한다. 다른 준비가 실패해도 남지 않게 먼저 한다."""
        plan = self.memory_plan
        if plan is None:
            return
        if not conversation.enabled():
            # 기억을 껐으면 새로 저장하지 않는다. 잊어 달라는 부탁은 지킨다.
            plan = plan.model_copy(update={"remember": []})
        memories = MemoryStore(self.storage.store, self.task.scope)
        note, _ = await conversation.apply_plan(plan, self.id, memories)
        await self._save_memory(None, note)

    async def _memory_failed(self, exc: Exception) -> None:
        self.trace.log.event("memory", "failed", error_code=failure_code(exc))
        error = "기억을 확인하지 못해 답변을 멈췄어요. 다시 시도해 주세요."
        await self._finish(TaskStatus.FAILED, model_failure(exc, error), code=failure_code(exc))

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
        if result.status != TaskStatus.COMPLETED:
            notice = conversation.retry_notice(self.memory_note, self.memory_plan)
            result = result.model_copy(update={"message": result.message + notice})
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
                await self.storage.store.aput(RUNS, key, marker)
            except Exception:
                if not await self._stored(marker):
                    logger.warning("실행 종료 저장 미확정")
                    # DB 복구 뒤에는 종료 저장만 다시 시도한다. 작업을 다시 시작하지 않는다.
                    if not self.suspending:
                        self._retry = asyncio.get_running_loop().call_later(
                            END_RETRY_SECONDS, self._start_commit
                        )
                    return

        # 이벤트와 결과는 같은 이벤트 루프 차례에 공개한다.
        self.trace = self.trace or self._trace()
        self.trace.suspended = False
        self.trace.finish(
            cancelled=result.status == TaskStatus.CANCELLED,
            failure=result.message if result.status == TaskStatus.FAILED else None,
        )
        self.result = result
        if self.search and self.search.status == "searching":
            self.search = None  # 검색 도중 취소되면 마지막 조회에서 진행 중으로 보이지 않게 한다.
        self.changed.set()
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

    def _can_answer_directly(self) -> bool:
        return (
            self.routes.automatic
            and not self.restored
            and self.voice_character is None
            and not conversation.enabled()
            and not self.memory_note
            and not self.task.constraints
            and self.approval is None
            and self.clarification is None
            and self.answer is None
        )

    def _tools(self) -> tuple[list[ToolSpec], list[str]]:
        """이 실행에 등록할 도구와 모델에 전달할 사용 규칙."""
        tools = [
            ToolSpec(
                tool=schedule_tool(self._lookup),
                needs_approval=False,
                display_name="가상 일정 조회",
                direct_answer=schedule_answer if self._can_answer_directly() else None,
            )
        ]
        rules = []
        if self.mode != "mock" and self.phone:
            rules.append(PHONE_RULES)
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
                self._search_progress, numbered=self.voice_character is None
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

    def _search_answer_rules(self) -> str | None:
        # 검색어 거부나 승인 대기로 보류된 호출에는 실제 검색 결과가 없다.
        if self.search is None or self.search.status == "searching":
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
        if self.memory_note != conversation.UNKNOWN_NOTE:
            return None
        saved = await self.storage.saver.aget_tuple({"configurable": {"thread_id": str(self.id)}})
        values = saved.checkpoint["channel_values"] if saved else {}
        messages = values.get("messages")
        # 안내를 바꾼 뒤에 시작한 대화는 그대로 이어 간다.
        if not messages or self.memory_note in messages[1].text.splitlines():
            return None
        reason = "저장된 대화에 지운 기억이 남아 있을 수 있어 이어 가지 않았어요. "
        waiting = (values.get("approval") or {}).get("status") == ApprovalStatus.PENDING
        if len(values.get("requested", [])) > waiting:
            return reason + (
                "승인한 작업은 이미 실행됐을 수 있으니 결과를 먼저 확인한 뒤 다시 요청해 주세요."
            )
        return reason + "다시 요청해 주세요."

    async def _execute(self) -> None:
        try:
            if self.accepted and not await self._can_resume():
                return
            # 신규 실행과 승인 결정, 답변 모두 복원할 수 있는 상태에서만 접수를 알린다.
            if self._submitting is not None:
                if not await self._save_answer(self._submitting):
                    return
            else:
                await self._save()
            if self._cancellation is not None or self._ending is not None:
                return
            if not self._saved.done():
                self._saved.set_result(True)
            if not self.accepted and self.request_id is not None:
                self.storage.forget_unconfirmed(self.task.scope, self.request_id)
            self.accepted = True
            if self.suspending:
                return
            if reason := await self._unsafe_checkpoint():
                await self._finish(TaskStatus.FAILED, reason)
                return
            self.trace.raise_if_stopped()
            try:
                await self._finish_memory_plan()
            except Exception as exc:
                await self._memory_failed(exc)
                return
            self.trace.raise_if_stopped()
            # 외부 도구나 맥락이 전혀 필요 없는 새 계산식만 로컬에서 완료한다.
            if self._can_answer_directly():
                value = calculate(self.task.goal)
                if value is not None:
                    await self._finish(TaskStatus.COMPLETED, value)
                    return
            # SDK 인증 확인 중에도 다른 요청과 취소를 처리할 수 있게 한다.
            model = await asyncio.to_thread(build_model, self.bedrock_preset or self.mode)
            tools, rules = self._tools()
            # 단일 가상 일정에는 공공데이터 후보 검색용 임베딩도 필요하지 않다.
            if (
                self.mode != "mock"
                and self.task.scope.account_id is None
                and not (self._can_answer_directly() and schedule_day(self.task.goal))
            ):
                public = await public_tools.select(self.task.goal)
                self.trace.raise_if_stopped()
                if public:
                    tools.extend(public)
                    rules.append(public_tools.RULES)
            self.previews.register(tools)
            context = None
            # 사용자 입력으로 재개할 때는 고른 기억이 저장된 대화에 이미 들어 있다.
            if (
                self.mode != "mock"
                and conversation.enabled()
                and self.approval is None
                and self.clarification is None
            ):
                try:
                    context, _ = await conversation.use_memory(
                        self.task,
                        self.id,
                        model,
                        self.storage.store,
                        note=self.memory_note,
                        save=self._save_memory,
                        throttle_delays=BEDROCK_THROTTLE_DELAYS,
                    )
                except Exception as exc:
                    await self._memory_failed(exc)
                    return
                self.trace.raise_if_stopped()
                model.max_tokens = MEMORY_ANSWER_MAX_TOKENS
            if self.memory_note:
                rules.append(self.memory_note)
            agent = AgentRuntime(
                model,
                tools=tools,
                routes=self.routes,
                answer_rules=self._search_answer_rules,
                checkpointer=self.storage.saver,
                allow_clarification=True,
                throttle_delays=BEDROCK_THROTTLE_DELAYS if self.mode != "mock" else (),
            )
            output = (
                VoiceOutput(
                    self._output, synthesize=self.mode != "mock", character=self.voice_character
                )
                if self.voice_character is not None
                else None
            )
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
                )
                if output and self.mode == "mock" and result.status == TaskStatus.COMPLETED:
                    output.feed(result.message)
                    await output.finish()
            finally:
                # 결과를 공개하고 DB를 정리하는 동안 늦은 음성이 SSE에 추가되지 않게 한다.
                if output:
                    await output.cancel()
            self.trace.raise_if_stopped()
            self.answer = None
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
            await self._complete(result)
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
            logger.warning("Agent 실행 실패 (%s)", type(exc).__name__)
            error = "Agent 실행에 실패했습니다."
            if self.mode == "openai" and not self.trace.model_calls:
                error = "OpenAI를 시작할 수 없습니다. 서버 설정을 확인하세요."
            elif self.mode == "bedrock" and not self.trace.model_calls:
                error = "Bedrock을 시작할 수 없습니다. 서버의 AWS 인증 설정을 확인하세요."
            await self._finish(TaskStatus.FAILED, error)

        finally:
            self.jpeg = None

    def _wait_for_input(self) -> None:
        self.waiting = True
        if self._slot is not None:
            self._release(self._slot)
        if question := self.pending_question:
            seconds = (question.expires_at - datetime.now(UTC)).total_seconds()
            self.expiry = asyncio.get_running_loop().call_later(
                max(0, seconds), self._expire_question
            )
            return
        seconds = (self.approval.expires_at - datetime.now(UTC)).total_seconds()
        self.expiry = asyncio.get_running_loop().call_later(
            max(0, seconds), self.decide, ApprovalStatus.EXPIRED
        )

    def _expire_question(self) -> None:
        if not (question := self.pending_question):
            return
        self.waiting = False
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
        try:
            await self._save(record)
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling():
                raise
            if not await self._check_answer_write(record):
                self._submitting = None
                if self._cancellation is None and not self.suspending:
                    self._wait_for_input()  # 원래 expires_at이 지났으면 즉시 만료된다.
                return False

        if self._cancellation is not None or self.suspending:
            return False
        self.waiting = False
        self.clarification = answered
        self.answer = answer
        self._submitting = None
        if self._slot is None:
            # 재조회 중 양보한 실행 자리를 다시 확보한 뒤에만 모델을 호출한다.
            await self._reacquire()
            return await self._can_resume()
        return True

    async def submit_answer(self, answer: ClarificationAnswer) -> bool:
        question = self.pending_question
        if not question or question.question_id != answer.question_id or self.submitting_answer:
            return False
        if datetime.now(UTC) >= question.expires_at:
            self._expire_question()
            return False
        question.resolve(answer)
        self.expiry.cancel()
        self._submitting = answer
        self._launch()
        if not await self.wait_saved():
            raise AnswerSaveError
        return True

    def decide(self, status: ApprovalStatus, edits: dict[str, str] | None = None) -> bool:
        """기다리던 승인안에 결정을 한 번만 적용하고 실행을 이어 간다."""
        if not self.waiting or self.pending_question or self.approval is None:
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
            action = action.model_copy(update={"arguments": arguments})
            if preview:
                preview.check_inputs(action)
        self.expiry.cancel()
        self.waiting = False
        self.approval = self.approval.model_copy(update={"status": status, "action": action})
        self._launch()
        return True

    async def cancel(self) -> None:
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
        await stopped
        await self._finish(TaskStatus.CANCELLED, "실행을 중지했습니다.")

    async def suspend(self) -> None:
        """서버를 종료할 때 결과를 확정하지 않고 멈춘다. 다음 시작 때 restore로 이어 간다."""
        self.suspending = True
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
        if self._submitting is not None or not await self.retained():
            # 저장 응답을 받기 전 종료하면 기존 DB 행으로 복원한다. 질문으로 덮어쓰지 않는다.
            return
        if self.trace:
            self.trace.log.event("task", "suspended")
        try:
            await self._save()
        except Exception as exc:
            logger.warning("실행 상태를 저장하지 못함 (%s)", type(exc).__name__)

    async def stream(self, offset: int) -> AsyncIterator[str]:
        while not self.expired:
            while offset < len(self.events):
                event = self.events[offset]
                offset += 1
                yield f"id: {offset}\n{event}\n\n"
            if self.result is not None:
                yield f"event: result\ndata: {self.view().model_dump_json()}\n\n"
                return
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=15)
            except TimeoutError:
                yield ": keep-alive\n\n"


async def restore_runs(storage: Storage, phone: PhoneService | None) -> dict[UUID, Run]:
    runs = {}
    # 삭제 중에는 조회 순서가 바뀐다. 정리 대상까지 모두 수집한 다음에 처리한다.
    items = []
    while True:
        page = await storage.store.asearch(RUNS, limit=1000, offset=len(items))
        items.extend(page)
        if len(page) < 1000:
            break
    for item in sorted(items, key=lambda item: item.created_at):
        try:
            run_id = UUID(item.key)
            if str(run_id) != item.key:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            logger.warning("실행 ID 형식 오류로 복원에서 제외했습니다.")
            continue
        # 저장소 조회와 실행 예약 오류는 행 오류로 삼키지 않는다. 읽을 수 없는 행은
        # 원본과 보관 기한을 유지하고, 로그에 키 이외의 저장 내용이나 예외를 싣지 않는다.
        try:
            record = RunRecord.for_restore(item.key, item.value, item.updated_at)
            run = Run.from_record(record, phone, storage) if record is not None else None
        except ValueError:
            RunLog(run_id, run_id).event("checkpoint", "stopped")
            continue
        if run is None:
            await _cleanup(storage, item.key)
            continue
        if run.trace is not None:
            run.trace.log.event("task", "restored")
        if run.waiting:
            run._wait_for_input()
        else:
            run._launch(restoring=True)
        runs[run.id] = run
    return runs
