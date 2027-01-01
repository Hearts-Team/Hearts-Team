"""구독 중 공개되는 사건과 현재 화면. 저장용 RunEvent와 독립된 형식이다."""

from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, NonNegativeInt, PositiveInt, model_validator

from app.contracts import ApprovalPreview, ClarificationPreview

from .common import Id, Record, Subscription, Text, Timestamp

type Terminal = Literal["completed", "partial_failed", "failed", "cancelled"]
type Status = (
    Terminal
    | Literal[
        "pending",
        "running",
        "waiting_approval",
        "waiting_clarification",
        "verifying",
        "verification_pending",
    ]
)
type ControlAction = Literal[
    "cancel",
    "revise",
    "voice.stop",
    "voice.takeover",
    "browser.takeover",
    "browser.release",
]
type Action = ControlAction | Literal["answer", "decision", "cost_continue"]


class ResultFields(Record):
    result_id: Text | None = None
    result_version: PositiveInt | None = None
    result_status: Literal["available", "unavailable"] | None = None
    message: Text | None = None

    @model_validator(mode="after")
    def check_result(self) -> Self:
        if self.result_status == "available":
            if self.result_id is None or self.result_version is None:
                raise ValueError("incomplete result reference")
        elif self.result_id is not None or self.result_version is not None:
            raise ValueError("result reference without available result")
        if self.result_status == "unavailable" and self.message is not None:
            raise ValueError("unavailable result body")
        return self


class Progress(ResultFields):
    sequence: PositiveInt | None = None  # 기존 AgentEvent 추적 번호
    status: Status | None = None
    tool_outcome: Literal["succeeded", "partial", "failed", "unknown"] | None = None

    @model_validator(mode="after")
    def nonempty(self) -> Self:
        if not any(v is not None for v in vars(self).values()):
            raise ValueError("empty progress")
        return self


class Source(Record):
    title: Text
    url: Text


class Search(Record):
    query: Text
    status: Literal["searching", "ready", "empty", "failed"]
    sources: list[Source]
    acknowledgement: Text | None = None


class ApprovalTitle(Record):
    """전체 승인 카드 대신 제목만 공개할 수 있는 화면."""

    kind: Literal["text"]
    title: Text


class Wait(Record):
    status: Literal["pending"] | None = None
    expires_at: Timestamp | None = None


class Question(Wait):
    question_id: Id
    preview: ClarificationPreview | None = None


class Approval(Wait):
    approval_id: Id
    preview: ApprovalTitle | ApprovalPreview | None = None


class CostWait(Record):
    wait_id: Id
    expires_at: Timestamp


class Actions(Record):
    allowed_actions: list[Action] | None = None
    target_ref: Text | None = None


class PendingQuestion(Question, Actions):
    expires_at: Timestamp
    allowed_actions: list[ControlAction | Literal["answer"]] | None = None


class PendingApproval(Approval, Actions):
    expires_at: Timestamp
    allowed_actions: list[ControlAction | Literal["decision"]] | None = None


class PendingCost(CostWait, Actions):
    allowed_actions: list[ControlAction | Literal["cost_continue"]]


class Resolution(Record):
    # 해소된 대기에 새 버튼을 남기지 않는다.
    allowed_actions: list[Action] = Field(default_factory=list, max_length=0)


class QuestionResolved(Resolution):
    question_id: Id
    status: Literal["answered", "cancelled", "expired"]


class ApprovalResolved(Resolution):
    approval_id: Id
    status: Literal["approved", "rejected", "edited", "cancelled", "expired"]


class CostResolved(Resolution):
    wait_id: Id
    status: Literal["continued", "cancelled", "expired"]


class Final(ResultFields):
    status: Terminal
    result_status: Literal["available", "unavailable"]
    replaced_by: Id | None = None


class PlaygroundTimeline(Record):
    """웹에서만 협상하는 공개 RunView와 이번에 추가된 AgentEvent 목록."""

    view: dict[str, JsonValue]
    events: list[dict[str, JsonValue]]


class TimelineFrame(Subscription):
    timeline: PlaygroundTimeline | None = None

    @model_validator(mode="after")
    def same_run(self) -> Self:
        if self.timeline is None:
            return self
        view = self.timeline.view
        if view.get("run_id") != self.run_id or not isinstance(view.get("status"), str):
            raise ValueError("invalid timeline view")
        previous = 0
        for event in self.timeline.events:
            sequence = event.get("sequence")
            if (
                event.get("run_id") != self.run_id
                or not isinstance(event.get("event_type"), str)
                or type(sequence) is not int
                or sequence <= previous
            ):
                raise ValueError("invalid timeline event")
            previous = sequence
        return self


class EventBase(TimelineFrame):
    type: Literal["event"]
    seq: PositiveInt
    revision: PositiveInt


class AgentEvent(EventBase):
    kind: Literal["agent"]
    data: Progress


class SearchEvent(EventBase):
    kind: Literal["search"]
    data: Search


class QuestionEvent(EventBase):
    kind: Literal["clarification"]
    data: PendingQuestion


class ApprovalEvent(EventBase):
    kind: Literal["approval"]
    data: PendingApproval


class CostEvent(EventBase):
    kind: Literal["cost_wait"]
    data: PendingCost


class WaitResolved(EventBase):
    kind: Literal["wait_resolved"]
    data: QuestionResolved | ApprovalResolved | CostResolved


class ResultEvent(EventBase):
    kind: Literal["result"]
    data: Final


type Event = Annotated[
    AgentEvent
    | SearchEvent
    | QuestionEvent
    | ApprovalEvent
    | CostEvent
    | WaitResolved
    | ResultEvent,
    Field(discriminator="kind"),
]


class View(ResultFields, Actions):
    status: Status
    clarification: Question | None = None
    approval: Approval | None = None
    cost_wait: CostWait | None = None
    replaces: Id | None = None
    replaced_by: Id | None = None
    search: Search | None = None

    @model_validator(mode="after")
    def check_wait(self) -> Self:
        # 조회 전용 기기에서는 대기 자체가 보이지 않을 수 있다.
        waits = {
            "answer": (self.clarification, "waiting_clarification"),
            "decision": (self.approval, "waiting_approval"),
            "cost_continue": (self.cost_wait, "running"),
        }
        for action, (target, status) in waits.items():
            if target is not None and self.status != status:
                raise ValueError("wait does not match view")
            if action in (self.allowed_actions or []) and target is None:
                raise ValueError("action without wait")
        return self


class Sync(TimelineFrame):
    type: Literal["sync"]
    view_id: Text
    through: NonNegativeInt
    mode: Literal["snapshot", "replay"]
    revision: PositiveInt
    view: View
