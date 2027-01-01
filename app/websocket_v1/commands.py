"""앱의 의사 표현. Runtime 명령이나 실행 티켓으로 변환하지 않는다."""

from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, PositiveInt, model_validator

from .common import Id, Record, Subscription, Text


class RunCommand(Subscription):
    type: Literal["command"]
    command_id: Id
    expected_revision: PositiveInt


class TextAnswer(Record):
    question_id: Id
    text: Text = Field(max_length=500)


class ChoiceAnswer(Record):
    question_id: Id
    option_id: Text = Field(max_length=64)


class Answer(RunCommand):
    action: Literal["answer"]
    data: TextAnswer | ChoiceAnswer


class Edit(Record):
    approval_id: Id
    intent: Literal["edit"]
    edits: dict[Text, str] = Field(min_length=1, json_schema_extra={"additionalProperties": False})


class ApproveWithEdits(Record):
    """웹의 명시적인 수정 후 승인. edit만으로는 실행하지 않는다."""

    approval_id: Id
    intent: Literal["approve_with_edits"]
    edits: dict[Text, str] = Field(
        min_length=1, max_length=16, json_schema_extra={"additionalProperties": False}
    )


class Approve(Record):
    approval_id: Id
    intent: Literal["approve"]
    option_id: Text | None = None


class Reject(Record):
    approval_id: Id
    intent: Literal["reject"]


class Decision(RunCommand):
    action: Literal["decision"]
    data: Edit | Approve | ApproveWithEdits | Reject = Field(discriminator="intent")


class Cancel(RunCommand):
    action: Literal["cancel"]
    data: Record  # 빈 객체만 허용한다.


class Revision(Record):
    message: Text
    seen_operations: dict[Text, JsonValue] = Field(
        json_schema_extra={"additionalProperties": False}
    )
    target_ref: Text | None = None
    hold_unstarted: bool = False

    @model_validator(mode="after")
    def hold_target(self) -> Self:
        if self.hold_unstarted and not self.target_ref:
            raise ValueError("a hold needs its original target")
        return self


class Revise(RunCommand):
    action: Literal["revise"]
    data: Revision


class CostWaitRef(Record):
    wait_id: Id


class ContinueCost(RunCommand):
    action: Literal["cost_continue"]
    data: CostWaitRef


class VoiceRef(Record):
    stream_id: Text
    generation: PositiveInt


class StopVoice(RunCommand):
    action: Literal["voice.stop"]
    data: VoiceRef


class Selection(Record):
    selection_epoch: PositiveInt


class EndVoice(Record):
    type: Literal["command"]
    action: Literal["voice.end"]
    conversation_id: Text
    command_id: Id
    data: Selection


class SelectionControl(Selection):
    control_epoch: PositiveInt


class TakeVoice(RunCommand):
    action: Literal["voice.takeover"]
    data: SelectionControl


class BrowserRef(Record):
    stream_id: Text
    control_epoch: PositiveInt


class BrowserControl(RunCommand):
    action: Literal["browser.takeover", "browser.release"]
    data: BrowserRef


type Command = Annotated[
    Answer
    | Decision
    | Cancel
    | Revise
    | ContinueCost
    | StopVoice
    | EndVoice
    | TakeVoice
    | BrowserControl,
    Field(discriminator="action"),
]
