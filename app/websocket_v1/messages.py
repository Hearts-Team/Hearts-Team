"""hearts.v1 발신 방향별 제어 메시지와 명령·이벤트 연결."""

from typing import Annotated, Literal, Self

from pydantic import Field, NonNegativeInt, PositiveInt, model_validator

from .commands import Command
from .common import Id, Invalidation, Record, ScopedCommand, Subscription, Text
from .events import Event, Sync
from .media import (
    BrowserClosed,
    BrowserInput,
    BrowserOwner,
    BrowserProgress,
    BrowserSubscription,
    FrameInvalidation,
    FrameReady,
    InputResult,
    VoiceError,
    VoiceOwner,
    VoicePending,
    VoicePlayback,
    VoiceReady,
    VoiceReleased,
    VoiceSelection,
)


class Features(Record):
    features: list[Text]  # 새 기능 이름은 해석하지 못해도 읽을 수 있다.


class Hello(Features):
    type: Literal["hello"]
    connection_id: Text
    feature_negotiation: bool = False
    limits: dict[Text, PositiveInt] = Field(json_schema_extra={"additionalProperties": False})


class ClientFeatures(Features):
    type: Literal["client.features"]


class AcceptedFeatures(Features):
    type: Literal["features.accepted"]
    features_id: Text


class Cursor(Record):
    run_id: Id
    view_id: Text
    seq: NonNegativeInt


class Subscribe(Subscription):
    type: Literal["subscribe"]
    features_id: Text | None = None
    after: Cursor | None = None

    @model_validator(mode="after")
    def same_run(self) -> Self:
        if self.after and self.after.run_id != self.run_id:
            raise ValueError("cursor belongs to another run")
        return self


class Unsubscribe(Subscription):
    type: Literal["unsubscribe"]


class Applied(Subscription):
    type: Literal["applied"]
    seq: NonNegativeInt


class CommandStatus(ScopedCommand):
    type: Literal["command.status"]


class Ack(ScopedCommand):
    type: Literal["ack"]
    status: Literal["accepted", "already_ended"]
    committed_seq: PositiveInt | None = None

    @model_validator(mode="after")
    def conversation_ack(self) -> Self:
        if self.conversation_id and (
            "committed_seq" in self.model_fields_set or self.status != "accepted"
        ):
            raise ValueError("conversation has no run sequence or end status")
        return self


class StopStatus(Subscription):
    type: Literal["stop_status"]
    command_id: Id
    version: PositiveInt
    new_starts: Literal["blocked", "unconfirmed"]
    enforcement: Literal["confirmed", "unconfirmed"]
    provider_end: Literal["confirmed", "unknown", "not_applicable"]


class Invalidate(Invalidation):
    type: Literal["invalidate"]


class Discarded(Invalidation):
    type: Literal["discarded"]


class Draining(Record):
    type: Literal["draining"]
    retry_after_ms: NonNegativeInt


class Error(Record):
    type: Literal["error"]
    code: Text
    retryable: bool
    run_id: Id | None = None
    sub_id: Text | None = None
    conversation_id: Text | None = None
    command_id: Id | None = None

    @model_validator(mode="after")
    def error_target(self) -> Self:
        if (self.run_id is None) != (self.sub_id is None):
            raise ValueError("incomplete subscription")
        if self.run_id and self.conversation_id:
            raise ValueError("mixed targets")
        if self.command_id and not (self.conversation_id or self.run_id):
            raise ValueError("missing command target")
        if self.code in ("unknown_outcome", "conflict") and (not self.command_id or self.retryable):
            raise ValueError("command outcome requires the original ID and forbids retry")
        if self.code in ("invalid_cursor", "resync_required") and not self.run_id:
            raise ValueError("missing subscription")
        return self


type AppMessage = Annotated[
    ClientFeatures
    | Subscribe
    | Unsubscribe
    | Applied
    | Command
    | CommandStatus
    | Discarded
    | VoiceReleased
    | VoicePlayback
    | BrowserSubscription
    | BrowserInput,
    Field(discriminator="type"),
]
type ServerMessage = Annotated[
    Hello
    | AcceptedFeatures
    | Event
    | Sync
    | Ack
    | StopStatus
    | Invalidate
    | Error
    | Draining
    | VoiceSelection
    | VoiceOwner
    | VoicePending
    | VoiceReady
    | VoiceError
    | BrowserOwner
    | BrowserProgress
    | FrameReady
    | FrameInvalidation
    | BrowserClosed
    | InputResult,
    Field(discriminator="type"),
]
