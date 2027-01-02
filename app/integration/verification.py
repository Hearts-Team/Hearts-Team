"""실제 결과와 사용자가 승인한 목표의 일치 여부 판정."""

from collections.abc import Callable
from datetime import UTC, datetime

from app.contracts import Action, Verdict, Verification

from .connectors.calendar import ReadEvent


def verify(
    read_event: ReadEvent,
    action: Action,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Verification:
    """응답을 잃은 일정 변경이 실제로 적용됐는지 원본을 다시 읽어 판정한다.

    - 원본 값이 승인한 변경과 같으면 applied
    - 다르고, 원본 revision이 승인 당시(expected_revision) 그대로면 not_applied
    - 그 밖에는 unknown: 승인 뒤 다른 변경이 끼어들었거나 원본을 읽지 못한 경우
    """
    event_id = str(action.arguments["event_id"])
    expected = action.arguments["changes"]
    assert isinstance(expected, dict)

    def result(verdict: Verdict, reason: str | None = None, evidence=None) -> Verification:
        return Verification(
            operation_id=action.operation_id,
            verdict=verdict,
            checked_at=now(),
            evidence=evidence or {},
            reason=reason,
        )

    try:
        current = read_event(event_id)
    except KeyError:
        return result(Verdict.UNKNOWN, "원본 일정이 없음")
    except OSError:
        return result(Verdict.UNKNOWN, "원본 조회 실패")

    observed = {field: current.get(field) for field in expected} | {
        "revision": current.get("revision")
    }
    if all(current.get(field) == value for field, value in expected.items()):
        return result(Verdict.APPLIED, evidence=observed)
    if action.expected_revision is not None and current.get("revision") == action.expected_revision:
        return result(Verdict.NOT_APPLIED, evidence=observed)
    return result(Verdict.UNKNOWN, "승인 이후 다른 변경이 있어 판정할 수 없음", observed)
