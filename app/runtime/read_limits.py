"""한 조회 실행의 시간과 선택 탐색 한도. 금액 예약과 정산은 Gateway가 담당한다."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

from app.core.config import CLARIFICATION_TTL, MAX_THROTTLE_WAIT

from .read_review import ReadCause
from .trace import RunTrace


@dataclass(frozen=True)
class ReadLimits:
    """원 Runtime의 실행 조건. 모델 또는 기능 서버의 응답으로 변경하지 않는다."""

    max_replans: int = 1
    max_stalled: int = 2
    deadline: datetime | None = None

    def __post_init__(self):
        if type(self.max_replans) is not int or self.max_replans < 0:
            raise ValueError("재계획 횟수는 0 이상이어야 합니다.")
        if type(self.max_stalled) is not int or self.max_stalled < 1:
            raise ValueError("연속 정체 한도는 1 이상이어야 합니다.")
        if self.deadline is not None and (
            not isinstance(self.deadline, datetime) or self.deadline.utcoffset() is None
        ):
            raise ValueError("시간대를 포함한 실행 기한이 필요합니다.")


class ReadBudget:
    """질문 대기와 재계획도 같은 실행의 추적과 절대 기한을 사용한다."""

    def __init__(
        self, limits: ReadLimits, trace: RunTrace, *, current: Callable[[], bool] | None = None
    ):
        self.limits = limits
        self.current = current
        self.trace = trace
        self.run_id = trace.run_id
        self.usage = trace.usage
        self.deadline = limits.deadline or trace.started_at + CLARIFICATION_TTL
        self.end = trace.started + (self.deadline - trace.started_at).total_seconds()
        self.replans = 0
        self.stalled: dict[str, int] = {}

    def remaining(self) -> float:
        return min(self.end - monotonic(), (self.deadline - datetime.now(UTC)).total_seconds())

    def blocker(self, trace: RunTrace, *, admitted: int | None = None) -> ReadCause | None:
        if self.current is not None and not self.current():
            return ReadCause.SCOPE_CHANGED
        return self.consumption_blocker(trace, admitted=admitted)

    def consumption_blocker(
        self, trace: RunTrace, *, admitted: int | None = None
    ) -> ReadCause | None:
        """교체로 실행권이 닫힌 뒤에도 이전 사용량과 한도를 같은 원본에 대조한다."""
        if trace.run_id != self.run_id or trace.suspended or trace.usage is not self.usage:
            return ReadCause.SCOPE_CHANGED
        if self.remaining() <= 0:
            return ReadCause.DEADLINE
        if trace.throttle_wait >= MAX_THROTTLE_WAIT:
            return ReadCause.LIMIT
        usage = self.usage
        if usage is None or usage.run_id != self.run_id or usage.task_id != trace.task.task_id:
            return ReadCause.COST_UNKNOWN
        if any(alert.status != "warning" for alert in usage.budget_alerts):
            return ReadCause.LIMIT
        summary = usage.summary()
        if summary and summary.total_requests and summary.estimated_cost_usd is None:
            # 첫 송신 검사에서는 모든 이전 시도를 확인한다. 모델 판단 동안 다른 조회를
            # 병행하지 않으며 SDK의 재검사에서는 현재 한 건만 임시 미결일 수 있다.
            if admitted is None or summary.total_requests != admitted + 1:
                return ReadCause.COST_UNKNOWN
            rows = usage.snapshot()["models"]
            if sum(row["missing"] for row in rows) != 1 or any(
                row["unknown_cache"] or row["savings_nano"] is None for row in rows
            ):
                return ReadCause.COST_UNKNOWN
        return None

    def record_search(self, ref: str, cause: ReadCause) -> None:
        # 필수 조회, 업체 장애, 대기와 결과 불명은 선택 탐색의 정체가 아니다.
        if cause == ReadCause.MET:
            self.stalled.pop(ref, None)
        elif cause in (ReadCause.NO_MATCH, ReadCause.INSUFFICIENT_EVIDENCE):
            self.stalled[ref] = self.stalled.get(ref, 0) + 1

    def stalled_out(self, ref: str) -> bool:
        return self.stalled.get(ref, 0) >= self.limits.max_stalled
