"""각 모듈이 다른 모듈에 제공하는 인터페이스."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from langchain_core.tools import BaseTool
from pydantic import JsonValue

from .action import Action
from .approval import ApprovalPreview
from .booking import (
    AccountChoice,
    CalendarDispatch,
    CallRequirements,
    CallSupport,
    DialDestination,
    TargetInspection,
    TargetQuery,
)
from .booking import BookingReadError as BookingReadError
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
from .operations import ChangeDispatch
from .proactivity import HandoffKey, HandoffReceipt, HoldReason, HoldStatus, ProposalEvidence
from .proactivity import StaleProblem as StaleProblem
from .result import ToolOutcome, ToolResult
from .task import Scope, Task
from .verification import Verification
from .widget import WidgetAction, WidgetData

Arguments = dict[str, JsonValue]


class WidgetTransaction(Protocol):
    """같은 소유 범위에서 요청 중복과 원본 버전을 함께 확인하는 변경 단위."""

    data: WidgetData
    previous_digest: str | None

    async def commit(self, action: WidgetAction, digest: str) -> WidgetData:
        """권한·원본 버전을 재확인하고 변경 결과와 접수 기록을 확정한 뒤 반환한다."""
        ...


class WidgetProvider(Protocol):
    async def read(self, scope: Scope) -> WidgetData:
        """해당 범위에서 앱에 공개할 수 있는 후보만 한 버전으로 읽는다."""
        ...

    def transaction(
        self, scope: Scope, request_id: UUID
    ) -> AbstractAsyncContextManager[WidgetTransaction]:
        """같은 요청을 직렬화한다. 이미 처리했다면 previous_digest에 비교값을 담는다."""
        ...

    async def wait_for_change(self, scope: Scope, after: int) -> None:
        """더 높은 버전이 이미 있으면 즉시 반환한다. 대기는 취소될 수 있다."""
        ...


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
    # 승인 전 정규화된 인자에서 안정적인 대상 키를 얻는다. 목적 문구만 달라져도 같은 대상이다.
    target_key: Callable[[Arguments], str] | None = None
    # 접수는 확인됐지만 결과가 늦는 경우에만 사용한다. 외부 쓰기 금지.
    # True는 재조회할 준비가 됐다는 신호다. 판정은 반드시 recover로 다시 읽는다.
    wait_result: Callable[[Action, ToolResult], Awaitable[bool]] | None = None
    # 원래 접수의 최종 결과를 얼마나 기다릴지 정한다. 실행 자체의 보관 기한은 연장하지 않는다.
    result_wait_seconds: int | None = None
    stepper: StepSpec | None = None
    # 단일 일반 조회가 업무 전체를 충족할 때만 정형 답변을 반환한다. 외부 호출 금지.
    direct_answer: Callable[[Task, Arguments, str], str | None] | None = None
    # 실행 미리보기와 미완료 안내에서 쓰는 고정 문구. 인자나 도구 설명을 표시명으로 쓰지 않는다.
    display_name: str | None = None

    def __post_init__(self):
        if self.target_key is not None and not self.needs_approval:
            raise ValueError("승인 도구에만 대상 키를 지정할 수 있습니다.")
        if self.result_wait_seconds is not None and (
            type(self.result_wait_seconds) is not int or self.result_wait_seconds <= 0
        ):
            raise ValueError("결과 대기 시간은 양의 정수여야 합니다.")
        if (self.wait_result is not None or self.result_wait_seconds is not None) and (
            not self.needs_approval or not self.recover
        ):
            raise ValueError("결과 대기에는 승인과 원본 조회가 필요합니다.")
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
        """최초 선점자가 한 번만 제출한다. 미확정 검증이 먼저 와도 이 권리를 보존한다.

        unknown 결과도 제출 횟수를 소비한다. 확정 기록·두 번째 제출·다른 선점자는
        ActionConflict로 거부한다. 응답이 유실돼도 실행권을 다시 발급하지 않는다.
        """
        ...

    async def record_verification(self, action: Action, verification: Verification) -> None:
        """같은 작업의 미확정 기록만 갱신한다. 관찰 역전·동시각 모순·확정 덮어쓰기를 막는다.

        늦은 시도는 호출자가 먼저 배제한다. 경합 시 최초 Action으로 lookup한다.
        """
        ...


class ChangeVerifier(Protocol):
    async def verify(self, action: Action) -> Verification:
        """승인 당시 대상의 원본과 결과를 비교한다. 재전송하지 않는다."""
        ...


class VersionedChange(ChangeVerifier, Protocol):
    """원격 쓰기 자체가 버전 조건과 최종 결과를 보장하는 경우에 사용한다."""

    async def update(self, action: Action) -> ToolResult:
        """쓰기 권한 확인 후 expected_revision을 조건으로 변경한다. 자동 재전송 금지."""
        ...


class CalendarIntegration(VersionedChange, Protocol):
    """Integration이 제공한다. 계정은 승인된 Action.scope에서 가져온다."""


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

    async def unregister_device(
        self, scope: Scope, device_id: UUID, sequence: int | None = None
    ) -> None: ...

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


@dataclass(frozen=True, kw_only=True)
class DispatchGate:
    """외부 전송부에만 주입한다. 마지막 대기가 끝난 뒤 전송 직전에 검사한다."""

    send_before: datetime
    stopped: Callable[[], bool]

    def __post_init__(self):
        if self.send_before.utcoffset() is None:
            raise ValueError("전송 마감에는 시간대가 필요합니다.")

    def allows(self, now: datetime) -> bool:
        return now.utcoffset() is not None and now < self.send_before and self.stopped() is False


class GuardedAction[Requirements, Support](Protocol):
    """실행 방식별로 입력과 확인 근거를 구체화한다. 조회와 복구에는 전송 권한이 없다."""

    async def assess(self, scope: Scope, requirements: Requirements) -> Support: ...

    async def invoke(self, action: Action, *, gate: DispatchGate) -> ToolResult: ...

    async def recover(self, action: Action) -> ToolResult: ...


class TargetReader[Query, Snapshot](Protocol):
    async def inspect_target(self, scope: Scope, query: Query) -> Snapshot:
        """승인 전에 원본을 조회한다. 권한과 이력이 불충분하면 ResourceReadError다."""
        ...


class GuardedWriter(Protocol):
    async def update_guarded(
        self, action: Action, *, expected_target_ref: str, gate: DispatchGate
    ) -> ChangeDispatch:
        """승인한 대상·버전·권한·기한을 마지막 대기 뒤 쓰기 직전에 검사한다."""
        ...


class BookingPhone(GuardedAction[CallRequirements, CallSupport], Protocol):
    """Interaction이 제공한다. 발신과 원래 통화 조회는 같은 CallEvidence를 반환한다."""

    async def assess(self, scope: Scope, requirements: CallRequirements) -> CallSupport:
        """발신이나 신원값 조회 없이 한 선택에서 지킬 수 있는 제한과 보고 범위를 답한다."""
        ...

    async def invoke(self, action: Action, *, gate: DispatchGate) -> ToolResult:
        """승인과 결합한 P만 발신한다. 대기 후 수신처·정보 사용 근거·중단·마감을 대조한다.

        data.booking_call의 최종 보고는 제공자가 확인한 원래 P와 보고 버전을 담는다.
        """
        ...

    async def recover(self, action: Action) -> ToolResult:
        """Action 전체를 대조하여 원래 보고만 조회한다. 기록이 없어도 발신하지 않는다."""
        ...


class BookingResources(TargetReader[TargetQuery, TargetInspection], GuardedWriter, Protocol):
    """Integration의 추가 기능. 일정 목록과 원본 대조는 BookingCalendar를 사용한다."""

    async def list_accounts(self, scope: Scope) -> list[AccountChoice]: ...

    async def inspect_target(self, scope: Scope, query: TargetQuery) -> TargetInspection:
        """지점·연락처와 예약·일정 연결을 대조한다. 조회 실패는 BookingReadError다."""
        ...

    async def resolve_contact(
        self, scope: Scope, branch_ref: str, contact_ref: str, operation_id: UUID
    ) -> DialDestination:
        """승인된 전화 작업에 한해 전용 발신부가 수신처를 해석한다."""
        ...

    async def update_guarded(
        self, action: Action, *, expected_target_ref: str, gate: DispatchGate
    ) -> CalendarDispatch:
        """최초 선점자만 호출한다. 전송 직전에 승인 원본의 예약 키·중단·마감·권한을 검사한다."""
        ...


class ProposalSupport(Protocol):
    """Proactivity가 제공한다. 원래 문제의 해결 처리는 ProposalService.resolve를 쓴다."""

    async def inspect(self, scope: Scope, proposal_id: UUID) -> ProposalEvidence: ...

    async def hold(
        self, scope: Scope, proposal_id: UUID, problem_ref: str, reason: HoldReason
    ) -> HoldStatus:
        """동일 문제의 재안내만 보류한다. 접수 응답이 늦어도 미확인을 해제하지 않는다."""
        ...


class NotificationHandoff(Protocol):
    """승인과 결과 알림의 서버 간 인계. 결과 버전은 외부 푸시에 넣지 않는다."""

    @property
    def supports_updates(self) -> bool:
        """같은 실행의 결과를 버전별로 인계할 수 있는지 등록 시 확인한다."""
        ...

    @property
    def lookup_until(self) -> datetime:
        """첫 응답 유실에도 원래 접수를 확인할 수 있는 보장 기한이다."""
        ...

    async def submit(
        self, scope: Scope, push: PushNotification, *, result_version: int | None
    ) -> HandoffReceipt:
        """같은 소유자의 같은 키·내용을 한 번만 접수한다. 기기 도착과 구분한다."""
        ...

    async def lookup(self, scope: Scope, key: HandoffKey) -> HandoffReceipt:
        """재인계 없이 원래 접수를 조회한다. 기록 부재만으로 미접수를 확정하지 않는다."""
        ...
