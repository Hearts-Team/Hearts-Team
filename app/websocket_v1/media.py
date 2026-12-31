"""미디어 제어 메시지. 실제 음성·화면 바이트는 전달하지 않는다."""

import re
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, PositiveInt, model_validator

from .common import Id, Record, Stream, Subscription, Text, Timestamp

type OwnerState = Literal["active", "inactive", "transferring", "held"]
MediaRef = Annotated[str, Field(pattern=r"^[A-Za-z0-9_~-][A-Za-z0-9._~-]*$")]


def _instant(value: str) -> tuple[datetime, str]:
    # 시간대는 정수 초 단위로 비교하고, 소수부는 마이크로초 이하까지 보존한다.
    fraction = re.search(r"\.(\d+)", value)
    seconds = datetime.fromisoformat(value).replace(microsecond=0)
    return seconds, fraction[1].rstrip("0") if fraction else ""


class VoiceSelection(Record):
    type: Literal["voice.selection"]
    conversation_id: Text
    selection_epoch: PositiveInt
    enabled: bool


class VoiceReleased(Subscription):
    type: Literal["voice.released"]
    selection_epoch: PositiveInt
    control_epoch: PositiveInt


class VoiceOwner(Subscription):
    type: Literal["voice.owner"]
    selection_epoch: PositiveInt
    control_epoch: PositiveInt
    state: OwnerState


class Control(Stream):
    control_epoch: PositiveInt


class Voice(Control):
    generation: PositiveInt


class VoicePending(Voice):
    type: Literal["voice.pending"]
    revision: PositiveInt
    request_id: Id | None = None
    command_id: Id | None = None

    @model_validator(mode="after")
    def check_origin(self) -> Self:
        if (self.request_id is None) == (self.command_id is None):
            raise ValueError("expected one voice origin")
        return self


class VoiceReady(Voice):
    type: Literal["voice.ready"]
    revision: PositiveInt
    result_id: Text
    result_version: PositiveInt
    media_ref: MediaRef
    expires_at: Timestamp | None = None
    download_expires_at: Timestamp | None = None
    playback_expires_at: Timestamp | None = None

    @model_validator(mode="after")
    def check_deadlines(self) -> Self:
        if self.expires_at is not None:
            if self.download_expires_at or self.playback_expires_at:
                raise ValueError("mixed deadlines")
        elif not self.download_expires_at or not self.playback_expires_at:
            raise ValueError("missing deadline")
        elif _instant(self.download_expires_at) > _instant(self.playback_expires_at):
            raise ValueError("download after playback")
        return self


class VoiceError(Voice):
    type: Literal["voice.error"]
    code: Text


class VoicePlayback(Voice):
    type: Literal["voice.playback"]
    state: Literal["started", "finished", "stopped", "cleared"]
    result_id: Text | None = None
    result_version: PositiveInt | None = None

    @model_validator(mode="after")
    def check_output(self) -> Self:
        if (self.result_id is None) != (self.result_version is None):
            raise ValueError("partial playback reference")
        if self.result_id is None and self.state != "cleared":
            raise ValueError("playback without a result")
        return self


class BrowserSubscription(Stream):
    type: Literal["browser.observe", "browser.unobserve"]


class BrowserClosed(Stream):
    type: Literal["browser.closed"]


class BrowserOwner(Control):
    type: Literal["browser.owner"]
    state: OwnerState


class Observation(Control):
    observation_version: PositiveInt


class BrowserProgress(Observation):
    type: Literal["browser.progress"]
    message: Text
    frame_state: Literal["none"] | None = None


class Frame(Observation):
    frame_id: PositiveInt


class FrameReady(Frame):
    type: Literal["browser.frame_ready"]
    media_ref: MediaRef
    expires_at: Timestamp


class FrameInvalidation(Frame):
    type: Literal["browser.invalidate"]


class BrowserInput(Frame):
    type: Literal["browser.input"]
    input_id: Text
    input_seq: PositiveInt
    action: Literal["click"]
    target_ref: Text


class InputResult(Control):
    type: Literal["browser.input_result"]
    input_id: Text
    input_seq: PositiveInt
    status: Literal["applied", "discarded", "unknown"]
