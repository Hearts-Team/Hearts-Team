"""서버가 인증한 Scope와 제출 경로를 결합한다. 영속 입력은 범위가 확인된 참조뿐이다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, model_validator

from app.contracts import Action, ToolResult
from app.contracts._base import Contract
from app.contracts.interfaces import ExecutionClaim
from app.contracts.task import Scope
from app.runtime.events import RunEvent

if TYPE_CHECKING:
    from .features import Command, Lookup, Service
    from .model_wait import Adapter


class Producer(StrEnum):
    DIRECT = "direct"
    SCHEDULE = "schedule"
    READ = "read"


class Tool(StrEnum):
    BROWSER = "browser"
    PHONE = "phone"
    SEARCH = "search"


class Rejected(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


class JobFailure(Exception):
    """처리기가 업무 실패를 확정했을 때만 사용한다. 원격 실행 불명은 포함하지 않는다."""


class Record(Contract, frozen=True):
    pass


class Request(Record):
    name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    input_id: UUID
    after: tuple[UUID, ...] = Field(default=(), max_length=32)
    start_before: AwareDatetime | None = None
    voice: bool = False


class Decision(Record):
    command_id: UUID
    action: Literal["answer", "approve", "edit", "reject", "cancel"]
    wait_id: UUID | None = None
    value_id: UUID | None = None

    @model_validator(mode="after")
    def fields_match(self):
        if (self.action == "cancel") != (self.wait_id is None):
            raise ValueError("invalid wait")
        if (self.action in ("answer", "approve", "edit")) != (self.value_id is not None):
            raise ValueError("invalid choice")
        return self


class Ticket(Record):
    claim_id: UUID
    run_id: UUID
    job_id: UUID
    generation: int
    kind: Literal["think", "read", "change", "verify"]
    instance_id: UUID
    worker_id: int = Field(ge=0, lt=8)


class Work(Record):
    ticket: Ticket
    scope: Scope
    task_id: UUID
    input_id: UUID
    voice: bool
    checkpoint_id: UUID | None
    value_id: UUID | None
    operation_id: UUID | None
    tool: Tool | None
    origin: UUID | None = None
    retry_targets: tuple[UUID, ...] = ()
    model_result_id: UUID | None = None


class Effect(Record):
    target: UUID
    proof: UUID
    state: Literal["applied", "not_sent", "failed", "unknown"]


class Done(Record):
    result_id: UUID
    # 독립 조회의 원본 이벤트와 다음 커서는 함께 확정한다.
    event_id: UUID | None = None
    cursor_id: UUID | None = None
    effects: tuple[Effect, ...] = Field(default=(), max_length=100)


class Wait(Record):
    reason: Literal["question", "approval"]
    checkpoint_id: UUID
    # 질문에 빈 튜플을 명시하면 직접 입력형이다. 응답 본문은 별도 소유자가 검증한다.
    choices: tuple[UUID, ...] = Field(max_length=32)
    expires_at: AwareDatetime
    tool: Tool | None = None


class Next(Record):
    checkpoint_id: UUID
    tool: Tool | None = None
    start_before: AwareDatetime | None = None


class Failed(Record):
    pass


class Unconfirmed(Record):
    """원 작업의 적용 여부가 불명확하다. 변경 재시도는 허용하지 않는다."""


class External(Record):
    call_id: UUID
    receipt_id: UUID
    checkpoint_id: UUID


type Version = Annotated[int, Field(strict=True, ge=1)]


class Candidate(Record):
    number: Version
    item_id: UUID
    version: Version


class ModelPause(Record):
    role: Literal["memory_select"] = "memory_select"
    checkpoint_id: UUID
    checkpoint_version: Version
    graph_version: Version
    interrupt_id: UUID
    plan_id: UUID
    plan_version: Version
    decision_id: UUID
    model_call_id: UUID
    input_version: Version
    input_guard_id: UUID
    candidates: tuple[Candidate, ...] = Field(min_length=1)
    deadline: AwareDatetime
    use_until: AwareDatetime
    interval_seconds: int = Field(strict=True, ge=1, le=2**31 - 1)
    rechecks: int = Field(strict=True, ge=1, le=2**31 - 2)

    @model_validator(mode="after")
    def distinct(self):
        for key in ("number", "item_id"):
            if len({getattr(c, key) for c in self.candidates}) != len(self.candidates):
                raise ValueError("ambiguous candidate")
        return self


type Result = Done | Wait | Next | Failed | Unconfirmed | External | ModelPause


@dataclass(frozen=True)
class Recorded:
    """그래프 처리기가 원 체크포인트와 대조한 누적 이력. 큐에는 위치만 남긴다."""

    result: Result
    events: tuple[RunEvent, ...]


type Outcome = Result | Recorded
type Authorize = Callable[[Scope, Producer, str, str, UUID], bool]


@dataclass(frozen=True)
class Access:
    """각 Job에 허용된 능력만 연결한다. 자식 호출은 같은 Job 안에서 기다린다."""

    check: Callable[[], Awaitable[None]]
    start_tool: Callable[[], Awaitable[UUID]] | None = None
    model: Callable[[UUID], Awaitable[UUID]] | None = None
    start_change: Callable[[], Awaitable[ExecutionClaim]] | None = None
    record_tool_result: Callable[[ToolResult], Awaitable[None]] | None = None
    feature: "Callable[[UUID, Lookup | ModelPause], Awaitable[Command]] | None" = None


@dataclass(frozen=True)
class Handler:
    name: str
    version: int
    producers: frozenset[Producer]
    execute: Callable[[Work, Access], Awaitable[Outcome]]
    authorize: Authorize
    tools: frozenset[Tool] = frozenset()
    change: bool = False
    model: Callable[[Work, UUID], Awaitable[UUID]] | None = None
    authorize_answer: Callable[[Scope, UUID, UUID, UUID], bool] | None = None
    # 변경 처리기와 별도로 등록하며 외부 전송·모델·도구 권한을 전달하지 않는다.
    verify: Callable[[Work], Awaitable[Done | Failed | Unconfirmed | External]] | None = None
    action: Callable[[Scope, UUID, UUID, UUID], Action] | None = None
    targets: Callable[[Scope, UUID], frozenset[UUID]] | None = None
    retry_input: Callable[[Scope, UUID, tuple[UUID, ...]], UUID] | None = None
    memory_select: "Adapter | None" = None
    # 새 최종안의 소유 범위와 원 카드·버전 연결을 담당 기능에서 대조한다.
    authorize_edit: Callable[[Scope, UUID, UUID, UUID], bool] | None = None
    feature_read: "Service | None" = None
    browser: "Service | None" = None

    def __post_init__(self):
        if not self.producers or self.version < 1 or not self.tools <= set(Tool):
            raise ValueError("invalid registration")
        if Producer.READ in self.producers and (
            len(self.producers) != 1
            or self.change
            or self.model
            or self.memory_select
            or self.authorize_answer
            or Tool.PHONE in self.tools
        ):
            raise ValueError("read only")
        if Tool.PHONE in self.tools and not self.change:
            raise ValueError("approval required")
        if not self.change and (self.action or self.verify or self.targets or self.retry_input):
            raise ValueError("change handler required")
        if self.retry_input and not self.targets:
            raise ValueError("retry requires approved targets")
        if self.model and self.memory_select:
            raise ValueError("ambiguous model route")
        if self.authorize_edit and not self.change:
            raise ValueError("edit requires approval")

    @property
    def key(self):
        return f"{self.name}@{self.version}"

    def require(self, scope: Scope, producer: Producer, role: str, ref: UUID):
        if (
            not isinstance(ref, UUID)
            or producer not in self.producers
            or not self.authorize(scope, producer, self.name, role, ref)
        ):
            raise Rejected(403, "FORBIDDEN")

    def require_answer(self, scope, wait_id, checkpoint_id, value_id):
        if self.authorize_answer is None or not self.authorize_answer(
            scope, wait_id, checkpoint_id, value_id
        ):
            raise Rejected(422, "INVALID_ANSWER")

    def validate(self, work: Work, producer: Producer, result: Outcome):
        def require(role, ref):
            self.require(work.scope, producer, role, ref)

        if work.ticket.kind == "verify" and not isinstance(
            result, (Done, Failed, Unconfirmed, External)
        ):
            raise Rejected(403, "VERIFY_ONLY")
        if isinstance(result, (Failed, Unconfirmed)):
            return
        if isinstance(result, ModelPause):
            if work.ticket.kind != "think" or not self.memory_select:
                raise Rejected(403, "MODEL_WAIT_DENIED")
            return
        if isinstance(result, External):
            if work.ticket.kind not in ("verify", "change") or not work.operation_id:
                raise Rejected(403, "EXTERNAL_DENIED")
            require("checkpoint", result.checkpoint_id)
            return
        if isinstance(result, Done):
            require("result", result.result_id)
            if result.effects or (self.targets and work.operation_id):
                if not self.targets or not work.operation_id or not work.value_id:
                    raise Rejected(403, "EFFECT_DENIED")
                targets = {item.target for item in result.effects}
                if (
                    not targets
                    or len(targets) != len(result.effects)
                    or targets != self.targets(work.scope, work.value_id)
                ):
                    raise Rejected(422, "EFFECT_MISMATCH")
                for effect in result.effects:
                    require("proof", effect.proof)
            if producer == Producer.READ:
                if result.cursor_id is None or result.event_id is None:
                    raise Rejected(422, "MISSING_CURSOR")
                require("cursor", result.cursor_id)
                require("event", result.event_id)
            elif result.cursor_id or result.event_id:
                raise Rejected(422, "UNEXPECTED_CURSOR")
            return
        if producer == Producer.READ or not isinstance(result, (Wait, Next)):
            raise Rejected(403, "TRANSITION_DENIED")
        require("checkpoint", result.checkpoint_id)
        if result.tool and result.tool not in self.tools:
            raise Rejected(403, "TOOL_DENIED")
        if isinstance(result, Wait):
            if work.ticket.kind != "think":
                raise Rejected(403, "TRANSITION_DENIED")
            if result.reason == "approval":
                if not self.change or len(result.choices) != 1:
                    raise Rejected(403, "CHANGE_DENIED")
                if work.retry_targets and (
                    not self.targets
                    or self.targets(work.scope, result.choices[0]) != set(work.retry_targets)
                ):
                    raise Rejected(403, "RETRY_TARGETS")
            elif result.tool:
                raise Rejected(403, "UNAPPROVED_TOOL")
            if not result.choices and self.authorize_answer is None:
                raise Rejected(403, "TEXT_ANSWER_DISABLED")
            for choice in result.choices:
                require(result.reason, choice)
        elif result.tool == Tool.PHONE or (work.ticket.kind == "change" and result.tool):
            raise Rejected(403, "UNAPPROVED_TOOL")


class Registry:
    """배포별 등록 목록. 신규 접수는 최신 버전, 재개는 저장한 버전을 사용한다."""

    def __init__(self, *handlers: Handler):
        self._handlers = {h.key: h for h in handlers}
        if len(handlers) != len(self._handlers):
            raise ValueError("duplicate handler")

    def keys(self):
        return list(self._handlers)

    def lookup(self, key: str) -> Handler:
        if key not in self._handlers:
            raise Rejected(503, "UNSUPPORTED_VERSION")
        return self._handlers[key]

    def current(self, name: str, producer: Producer) -> Handler:
        handlers = [
            h for h in self._handlers.values() if h.name == name and producer in h.producers
        ]
        if not handlers:
            raise Rejected(403, "FORBIDDEN")
        return max(handlers, key=lambda h: h.version)


class Submissions:
    """서버 전용 어댑터. 외부 요청으로 인증 범위나 제출자를 받지 않는다."""

    async def direct(
        self, scope: Scope, request: Request, request_id: UUID | None = None, *, save=None
    ):
        if request_id is not None and not isinstance(request_id, UUID):
            raise Rejected(422, "INVALID_KEY")
        if save is not None:
            if request_id is None:
                raise Rejected(422, "INVALID_KEY")
            return await self._submit(
                scope, Producer.DIRECT, str(request_id), request, None, save=save
            )
        return await self._submit(scope, Producer.DIRECT, str(request_id or uuid4()), request, None)

    async def scheduled(self, scope: Scope, request: Request, schedule_id: UUID, due: datetime):
        if not isinstance(schedule_id, UUID):
            raise Rejected(422, "INVALID_KEY")
        if due.utcoffset() is None:
            raise Rejected(422, "TIMEZONE_REQUIRED")
        due = due.astimezone(UTC)
        self.registry.current(request.name, Producer.SCHEDULE).require(
            scope, Producer.SCHEDULE, "schedule", schedule_id
        )
        return await self._submit(
            scope, Producer.SCHEDULE, f"{schedule_id}/{due.isoformat()}", request, due
        )

    async def read(self, scope: Scope, request: Request, collection_id: UUID):
        if scope.account_id is None or request.voice or not isinstance(collection_id, UUID):
            raise Rejected(422, "INVALID_READ")
        return await self._submit(scope, Producer.READ, str(collection_id), request, None)
