"""도구와 무관한 원본 조회, 재확인 및 승인 작업 대조 규격."""

import json
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, field_validator, model_validator

from ._base import Contract
from .action import Action
from .result import ToolOutcome, ToolResult

DispatchState = Literal["not_sent", "sent", "unknown"]
BlockReason = Literal["stopped", "expired", "unsupported", "target_changed", "denied"]
ReadFailure = Literal["not_found", "unavailable", "incomplete", "revoked"]
Positive = Annotated[int, Field(strict=True, gt=0)]


class ResourceReadError(Exception):
    """조회 실패를 빈 결과와 구분한다. 외부 응답 본문을 담지 않는다."""

    def __init__(self, code: ReadFailure):
        super().__init__(code)
        self.code = code


class RecheckPolicy(Contract, frozen=True):
    available_until: AwareDatetime
    min_interval_seconds: Positive
    max_attempts: int = Field(strict=True, ge=0)


def same_action(original: Action, candidate: Action) -> bool:
    """소유 범위, 작업, 도구, 기준 버전과 중첩 JSON의 값 및 타입을 대조한다."""
    return original == candidate and json.dumps(
        original.arguments, sort_keys=True, allow_nan=False
    ) == json.dumps(candidate.arguments, sort_keys=True, allow_nan=False)


class ChangeResult(Contract, frozen=True):
    """전송 응답에서 원본 자료와 외부 오류를 제거한 불변 요약."""

    operation_id: UUID
    outcome: ToolOutcome
    execution_confirmed: StrictBool = False


class ChangeDispatch(Contract, frozen=True):
    dispatch: DispatchState
    result: ChangeResult
    reason: BlockReason | None = None

    @field_validator("result", mode="before")
    @classmethod
    def summarize(cls, result):
        if isinstance(result, ToolResult):
            return result.model_dump(include={"operation_id", "outcome", "execution_confirmed"})
        return result

    def for_record(self, action: Action) -> ToolResult:
        """실행권 최초 제출에 사용할 최소 결과만 만든다."""
        if self.result.operation_id != action.operation_id:
            raise ValueError("원래 작업과 변경 응답이 다릅니다.")
        return ToolResult(operation_id=action.operation_id, outcome=self.result.outcome)

    @model_validator(mode="after")
    def check_dispatch(self) -> Self:
        outcome = self.result.outcome
        if self.dispatch == "not_sent":
            if not self.reason or outcome != ToolOutcome.FAILED or self.result.execution_confirmed:
                raise ValueError("미전송에는 차단 사유와 실패 결과가 필요합니다.")
        elif self.reason:
            raise ValueError("전송 전 차단된 경우에만 차단 사유를 남깁니다.")
        elif self.dispatch == "unknown":
            if outcome != ToolOutcome.UNKNOWN or self.result.execution_confirmed:
                raise ValueError("전송이 불명확하면 실행과 결과를 확정할 수 없습니다.")
        elif outcome == ToolOutcome.PARTIAL:
            raise ValueError("하나의 원자적 작업은 부분 변경하지 않습니다.")
        return self
