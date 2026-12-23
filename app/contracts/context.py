"""현재 업무에 사용할 기억과 선호 및 그 출처."""

from pydantic import AwareDatetime, Field, JsonValue

from ._base import Contract, NonBlank
from .task import Scope


class Memory(Contract):
    text: NonBlank
    source: NonBlank
    expires_at: AwareDatetime | None = None
    # 사용자 본인에 관한 내용으로 확인됐을 때만 True. 다른 사람 이야기, 일반 사실, 불명은 False다.
    about_user: bool = False


class Context(Contract):
    scope: Scope
    memories: list[Memory] = Field(default_factory=list)
    preferences: dict[str, JsonValue] = Field(default_factory=dict)
    recent_messages: list[dict[str, JsonValue]] = Field(default_factory=list)
