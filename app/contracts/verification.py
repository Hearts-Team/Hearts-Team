"""응답을 잃은 외부 변경이 실제로 적용됐는지 원본을 다시 읽어 판정한 결과."""

from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue

from ._base import Contract


class Verdict(StrEnum):
    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"


class Verification(Contract):
    """runtime은 verdict로 재실행 여부를 정한다. evidence는 판정에 쓴 원본 값이다."""

    operation_id: UUID
    verdict: Verdict
    checked_at: AwareDatetime
    evidence: dict[str, JsonValue] = Field(default_factory=dict)
    reason: str | None = None
