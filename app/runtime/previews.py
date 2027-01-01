"""실행 중 확인된 사실만 표시한다. 사용자 입력, 도구 인자, 모델 응답은 읽지 않는다."""

from pydantic import BaseModel, Field, PrivateAttr

from app.contracts import (
    AgentEvent,
    AgentEventType,
    ApprovalStatus,
    PreviewField,
    ProgressPreview,
    ResultPreview,
    TaskPreview,
    TaskSource,
    TaskStatus,
    ToolOutcome,
    ToolResultField,
)
from app.contracts.interfaces import ToolSpec

from .planner import OUTCOMES, step_status
from .state import GoalStep

SOURCES = {
    TaskSource.USER: "사용자 요청",
    TaskSource.PROACTIVE: "선제 제안",
    TaskSource.SCHEDULED: "예약 업무",
}
RESULTS = {
    TaskStatus.COMPLETED: "답변 완료",
    TaskStatus.PARTIAL_FAILED: "일부 작업 실패",
    TaskStatus.FAILED: "실행 실패",
    TaskStatus.CANCELLED: "실행 취소",
}


class RunPreviews(BaseModel):
    """실행마다 하나씩 둔다. 저장할 때에는 현재 워커에만 유효한 진행 상태를 제외한다."""

    labels: list[str] = Field(default_factory=list)
    steps: list[PreviewField] = Field(
        default_factory=list, max_length=12, exclude_if=lambda v: not v
    )
    calls: dict[int, ToolResultField] = Field(default_factory=dict)
    # 승인안 하나에는 외부 작업 하나만 연결된다. 재시작 시 복구 호출의 순번은 달라진다.
    approval_call: int | None = None
    _names: dict[str, str] = PrivateAttr(default_factory=dict)
    _active: dict[int, str] = PrivateAttr(default_factory=dict)
    _model: bool = False

    def register(self, tools: list[ToolSpec]) -> None:
        self._names = {spec.tool.name: spec.display_name for spec in tools if spec.display_name}

    def restore(self, saved: dict) -> None:
        """완료된 호출은 당시의 표시명을 사용하고 새 호출에는 현재 등록을 유지한다."""
        previous = RunPreviews.model_validate(saved)
        self.labels = previous.labels
        self.steps = previous.steps
        self.calls = previous.calls
        self.approval_call = previous.approval_call

    def show_plan(self, plan: list[GoalStep]) -> None:
        # 계획 원문에는 모델이 인용한 개인정보가 있을 수 있다. 등록된 표시명만 쓴다.
        self.steps = []
        for i, step in enumerate(plan, 1):
            label = self._names.get(step["tool"], "도구")
            status = step_status(plan, step)
            self.steps.append(PreviewField(label=f"{i}단계", value=f"{label} · {status}"))

    def _label(self, name: str) -> str:
        label = self._names.get(name, "도구")
        if label not in self.labels:
            self.labels.append(label)
        return label

    def propose(self, name: str) -> None:
        self.approval_call = None
        self._label(name)

    def record(self, event: AgentEvent, *, approved_tool: str | None) -> None:
        self._model = event.event_type == AgentEventType.MODEL_STARTED
        index = event.call_index
        if event.tool_name is None or index is None:
            return
        label = self._label(event.tool_name)
        if event.event_type == AgentEventType.TOOL_STARTED:
            if event.tool_name == approved_tool:
                if self.approval_call is not None:
                    # 추적에는 두 호출을 남기고, 결과에는 같은 승인안의 마지막 확인만 표시한다.
                    self.calls.pop(self.approval_call, None)
                self.approval_call = index
            self._active[index] = label
        else:
            self._active.pop(index, None)
        # 중단 후 종료 기록을 받지 못한 호출도 성공으로 가정하지 않는다.
        outcome = event.tool_outcome or ToolOutcome.UNKNOWN
        self.calls[index] = ToolResultField(
            call_index=index, label=label, value=OUTCOMES[outcome], outcome=outcome
        )

    def task(self, source: TaskSource) -> TaskPreview:
        return TaskPreview(
            source=source,
            title=SOURCES[source],
            fields=tuple(self.steps)
            or tuple(PreviewField(label="업무", value=label) for label in self.labels),
        )

    def progress(self, *, status: TaskStatus, active: bool, resuming: bool) -> ProgressPreview:
        if status == TaskStatus.WAITING_CLARIFICATION:
            return ProgressPreview(stage="waiting_clarification", title="답변을 기다리고 있어요")
        if status == TaskStatus.WAITING_APPROVAL:
            return ProgressPreview(stage="waiting_approval", title="사용자 승인을 기다리고 있어요")
        if not active:
            return ProgressPreview(stage="queued", title="실행 순서를 기다리고 있어요")
        if self._active:
            return ProgressPreview(
                stage="tool",
                title="도구를 실행하고 있어요",
                fields=tuple(
                    PreviewField(label=f"도구 {index}", value=name)
                    for index, name in self._active.items()
                ),
            )
        if self._model:
            return ProgressPreview(stage="model", title="모델이 응답을 생성하고 있어요")
        if resuming:
            return ProgressPreview(stage="resuming", title="이전 작업을 이어가고 있어요")
        return ProgressPreview(stage="preparing", title="요청을 처리하고 있어요")

    def result(
        self, status: TaskStatus, decision: ApprovalStatus | None, *, unknown: bool = False
    ) -> ResultPreview:
        fields = tuple(self.calls[i] for i in sorted(self.calls))
        notice = None
        if unknown and decision != ApprovalStatus.APPROVED:
            notice = "추가 실행을 중단했습니다. 이전 요청의 처리 여부는 확인되지 않았습니다."
        elif decision == ApprovalStatus.REJECTED:
            notice = "마지막 승인 요청을 거절해 해당 작업을 실행하지 않았습니다."
        elif decision == ApprovalStatus.EXPIRED:
            notice = "마지막 승인 요청이 만료돼 해당 작업을 실행하지 않았습니다."
        elif any(field.outcome != ToolOutcome.SUCCEEDED for field in fields):
            notice = "도구별 처리 결과를 확인해 주세요."
        return ResultPreview(title=RESULTS[status], status=status, fields=fields, notice=notice)

    @staticmethod
    def check_result(status: TaskStatus, message: str) -> ResultPreview:
        """예약 결과는 발신 성공이나 도구 호출 횟수 대신 검증된 업무 판정으로 표시한다."""
        completed = status == TaskStatus.COMPLETED
        return ResultPreview(
            title="확인 완료" if completed else RESULTS[status],
            status=status,
            notice=None if completed else message,
        )
