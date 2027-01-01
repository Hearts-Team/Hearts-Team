"""JSON에 나타나는 값만 다룬다. 식별자 발급과 소유권 검사는 담당하지 않는다."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PositiveInt, model_validator

Text = Annotated[str, Field(pattern=r"\S")]
# 구버전 UUID와 새 UUID를 모두 읽는다. 접수 시각이나 발급 자격은 여기서 추정하지 않는다.
Id = Annotated[
    str,
    Field(
        pattern=r"^[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}$",
        json_schema_extra={"format": "uuid"},
    ),
]


def _timestamp(value: str) -> str:
    # 역직렬화 후 원래 오프셋과 표기를 그대로 보존한다.
    datetime.fromisoformat(value)
    return value


Timestamp = Annotated[
    str,
    Field(
        pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$",
        json_schema_extra={"format": "date-time"},
    ),
    AfterValidator(_timestamp),
]


class Record(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )


class Subscription(Record):
    run_id: Id
    sub_id: Text


class Stream(Subscription):
    stream_id: Text


class ScopedCommand(Record):
    """원 명령의 조회와 응답은 실행 또는 대화 한 곳에만 속한다."""

    command_id: Id
    run_id: Id | None = None
    sub_id: Text | None = None
    conversation_id: Text | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if self.conversation_id is not None:
            if "run_id" in self.model_fields_set or "sub_id" in self.model_fields_set:
                raise ValueError("mixed targets")
        elif not self.run_id or not self.sub_id or "conversation_id" in self.model_fields_set:
            raise ValueError("missing target")
        return self


class Invalidation(Subscription):
    view_id: Text
    result_id: Text
    result_version: PositiveInt
    invalidation_id: Text
    scope: list[Literal["text", "audio", "preview"]] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_scope(self) -> Self:
        if len(set(self.scope)) != len(self.scope):
            raise ValueError("duplicate scope")
        return self
