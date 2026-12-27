"""각 모듈이 다른 모듈에 제공하는 인터페이스."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from langchain_core.tools import BaseTool
from pydantic import JsonValue

from .action import Action
from .approval import ApprovalPreview
from .event import Event
from .notification import (
    BookingApproval,
    BookingDecision,
    CalendarSnapshot,
    DeviceRegistration,
    IncomingNotification,
    PreferenceAnswer,
    Proposal,
    ProposalCheck,
    PushNotification,
    TimeWindow,
)
from .result import ToolOutcome, ToolResult
from .task import Scope, Task
from .verification import Verification

Arguments = dict[str, JsonValue]


@dataclass(frozen=True, kw_only=True)
class PreparedChange:
    """서버가 조회한 대상의 계정과 버전. 모델이 생성한 인자와 구분한다."""

    arguments: Arguments
    scope: Scope
    expected_revision: str


class StepStop(Exception):
    """단계 실행을 마치고 도구가 알아볼 수 있는 중단 사유를 finish에 전달한다."""


class StepDriver(Protocol):
    """호출 하나의 임시 자원. 실제 명령과 관찰 자료는 이 객체에만 둔다."""

    @property
    def model_calls(self) -> int: ...

    async def plan_one(self) -> str | None:
        """명령 하나를 준비하고 공개 가능한 동작 종류만 반환한다. None이면 종료."""
        ...

    async def act_one(self) -> None:
        """준비한 명령을 한 번만 보내고 관찰 결과를 보관한다."""
        ...

    def verify_one(self) -> bool:
        """방금 받은 관찰을 검증한다. 더 실행할 필요가 없으면 True."""
        ...

    async def finish(self, reason: str | None) -> tuple[str, ToolOutcome] | str:
        """모델에 보낼 내용과 확인된 결과를 반환한다. 문자열만 반환하면 결과는 미확인이다."""
        ...

    async def close(self) -> None: ...


@dataclass(frozen=True, kw_only=True)
class StepSpec:
    """create(검증된 인자, 사용한 행동 수, 사용한 모델 호출 수)는 I/O 없이 생성한다."""

    create: Callable[[Arguments, int, int], StepDriver]
    max_steps: int
    timeout: float
    # 세션 유실 후 처음부터 재관찰해도 안전한 공개 조회만 허용한다.
    allow_reopen: bool = False

    def __post_init__(self):
        if self.max_steps < 1 or self.timeout <= 0:
            raise ValueError("단계 수와 제한 시간은 양수여야 합니다.")


@dataclass(frozen=True, kw_only=True)
class ToolSpec:
    """runtime에 도구를 등록하는 규격. runtime은 도구 이름 대신 이 값만 보고 처리한다.

    needs_approval에는 기본값이 없다. 승인 여부를 적지 않은 도구는 등록할 수 없다.

    일반 조회는 content_and_artifact 형식으로 (내용, ToolOutcome)을 반환할 수 있다.
    승인이 필요한 도구는 `action: Annotated[Action, InjectedToolArg]` 인자를 받고 ToolResult를
    반환한다. 이 인자는 모델에 보이지 않으며, 사용자가 승인한 값과 operation_id가 담긴다.
    """

    tool: BaseTool
    needs_approval: bool
    # 승인안을 만들기 전에 인자를 검사하고 정리한다. ValueError의 문구는 모델에 전달된다.
    prepare: Callable[[Arguments], Arguments | PreparedChange] | None = None
    # 검사가 끝난 실행안의 복사본과 미리 조회한 자료로 카드만 만든다. 외부 호출 금지.
    preview: Callable[[Action], ApprovalPreview] | None = None
    # 승인 시 사용자 수정이 허용되는 도구만 등록한다. 허용 항목과 최종 값을 함께 검사한다.
    revise: Callable[[Arguments, dict[str, str]], Arguments] | None = None
    # 재시작·응답 유실·재시도 승인 시 기존 결과만 조회한다. 외부 변경은 수행하지 않는다.
    recover: Callable[[Action], Awaitable[ToolResult]] | None = None
    # False면 전송 여부가 불명확해 재승인해도 기존 결과만 조회한다.
    retry_on_unknown: bool = True
    stepper: StepSpec | None = None
    # 단일 일반 조회가 업무 전체를 충족할 때만 정형 답변을 반환한다. 외부 호출 금지.
    direct_answer: Callable[[Task, Arguments, str], str | None] | None = None
    # 실행 미리보기에서만 쓰는 고정 문구. 인자나 도구 설명을 표시명으로 쓰지 않는다.
    display_name: str | None = None

    def __post_init__(self):
        if not self.retry_on_unknown and (not self.needs_approval or self.recover is None):
            raise ValueError("재승인 시 조회만 하는 도구는 승인과 결과 조회가 필요합니다.")
        if self.display_name is not None and (
            not isinstance(self.display_name, str)
            or not self.display_name.strip()
            or len(self.display_name) > 80
        ):
            raise ValueError("도구 표시명은 공백이 아닌 80자 이내의 문자열이어야 합니다.")
        if self.direct_answer is not None and (self.needs_approval or self.stepper is not None):
            raise ValueError(
                "승인이나 단계 실행이 없는 일반 조회에만 정형 답변을 지정할 수 있습니다."
            )
        if self.stepper is not None and self.needs_approval:
            raise ValueError("단계 실행은 승인 없이 가능한 조회 도구에만 지원합니다.")
        if self.preview is not None and not self.needs_approval:
            raise ValueError("승인 도구에만 미리보기를 지정할 수 있습니다.")

    def build_preview(self, action: Action) -> ApprovalPreview | None:
        if self.preview is None:
            return None
        preview = ApprovalPreview.model_validate(self.preview(action.model_copy(deep=True)))
        if preview.inputs and self.revise is None:
            raise ValueError("수정 가능한 승인안에는 revise가 필요합니다.")
        preview.check_inputs(action)
        return preview


class ActionConflict(ValueError):
    """이미 저장한 작업과 범위·대상·변경 내용이 다르거나 실행권이 일치하지 않는다."""


@dataclass(frozen=True, kw_only=True)
class ExecutionClaim:
    """최초 선점자만 받는다. 모델, 승인 화면, 로그에 노출하지 않는다."""

    operation_id: UUID
    claim_id: UUID


type StoredOperation = Literal["in_progress"] | ToolResult | Verification


class OperationStore(Protocol):
    """Memory가 제공한다. 같은 ID에 다른 Action이면 기존 상태를 노출하지 않는다."""

    async def try_claim(self, action: Action) -> ExecutionClaim | StoredOperation:
        """한 번의 원자적 연산으로 최초 호출만 선점하고 나머지는 기존 상태를 받는다."""
        ...

    async def lookup(self, action: Action) -> StoredOperation | None:
        """선점 없이 조회한다. 미등록만 None, 충돌은 ActionConflict, 장애는 예외다."""
        ...

    async def record_result(self, claim: ExecutionClaim, result: ToolResult) -> None:
        """작업 ID와 선점자를 확인한다. 응답이 유실돼도 실행권을 다시 발급하지 않는다."""
        ...

    async def record_verification(self, action: Action, verification: Verification) -> None:
        """같은 작업의 미확정 기록만 갱신한다. 확정 결과는 덮어쓰지 않는다."""
        ...


class CalendarIntegration(Protocol):
    """Integration이 제공한다. 계정은 승인된 Action.scope에서 가져온다."""

    async def update(self, action: Action) -> ToolResult:
        """쓰기 권한 확인 후 expected_revision을 조건으로 변경한다. 자동 재전송 금지."""
        ...

    async def verify(self, action: Action) -> Verification:
        """같은 계정의 원본을 읽고 승인 내용과 비교한다. 변경은 요청하지 않는다."""
        ...


# 알림 기반 예약 제안. 현재 Runtime이 사용하는 CalendarIntegration은 변경하지 않는다.
class BookingCalendar(CalendarIntegration, Protocol):
    async def list_events(self, scope: Scope, period: TimeWindow) -> CalendarSnapshot:
        """지정한 계정에서 기간과 겹치는 일정과 동기화 시각을 반환한다."""
        ...

    async def create(self, action: Action) -> ToolResult:
        """승인된 신규 일정만 추가한다. 응답이 유실되면 verify로 조회한다."""
        ...


class NotificationIngestion(Protocol):
    async def ingest(self, scope: Scope, notice: IncomingNotification) -> Event:
        """같은 기기에서 같은 요청을 다시 받으면 기존 Event를 반환한다."""
        ...


class ProposalService(Protocol):
    async def evaluate(self, event: Event, calendar: CalendarSnapshot) -> Proposal | None:
        """사용자에게 알릴 일이 없으면 None을 반환한다."""
        ...

    async def get_proposal(self, scope: Scope, proposal_id: UUID) -> Proposal: ...

    async def resolve(self, scope: Scope, proposal_id: UUID) -> None:
        """이미 해결된 문제를 다음 제안에서 제외한다."""
        ...


class NotificationService(Protocol):
    async def register_device(
        self, scope: Scope, device_id: UUID, registration: DeviceRegistration
    ) -> None: ...

    async def unregister_device(self, scope: Scope, device_id: UUID) -> None: ...

    async def send(self, scope: Scope, push: PushNotification) -> None: ...


class PreferenceStore(Protocol):
    async def record_preference(self, scope: Scope, answer: PreferenceAnswer) -> None: ...


class BookingRuntime(Protocol):
    async def check_proposal(self, scope: Scope, proposal_id: UUID, check: ProposalCheck) -> UUID:
        """외부 변경 없이 가능 여부를 확인하는 실행의 run_id를 반환한다."""
        ...

    async def pending(self, scope: Scope) -> list[BookingApproval]: ...

    async def decide(self, scope: Scope, run_id: UUID, decision: BookingDecision) -> None:
        """서버에 보관한 승인안에 결정을 한 번만 기록한다. 완료를 뜻하지 않는다."""
        ...
