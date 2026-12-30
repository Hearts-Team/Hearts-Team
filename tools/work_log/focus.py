"""사람이 직접 시작하고 멈춘 구간을 검증하고, 확인한 공수만 따로 돌려준다."""

from collections import Counter

from tools.memory_lab.efficiency import _WORK, _count
from tools.work_log.inputs import _required

PHASES = _WORK
CATEGORIES = {
    "feature",
    "verification",
    "prevention",
    "rework",
    "recovery",
    "waste",
    "measurement",
    "unknown",
}
ACTIVITIES = {
    "prepare": ("setup", None, "feature"),
    "migrate": ("migration", None, "feature"),
    "edit": ("implementation", None, "feature"),
    "design": ("implementation", "design", "feature"),
    "review": ("review", "review", "verification"),
    "test": ("review", None, "verification"),
    "refactor": ("implementation", None, "prevention"),
    "fix": ("rework", "defect", "rework"),
    "duplicate": ("rework", None, "waste"),
    "restore": ("recovery", "incident", "recovery"),
    "operate": ("operations", None, "feature"),
    "measure": ("review", "measurement", "measurement"),
    "other": (None, None, "unknown"),
}
PHASE_ACTIVITY = {
    "setup": "prepare",
    "migration": "migrate",
    "implementation": "edit",
    "review": "review",
    "rework": "fix",
    "recovery": "restore",
    "operations": "operate",
}
_MINUTE_US = 60_000_000
_FIELDS = {
    "focus": {"event", "kind", "activity", "at_us"},
    "pause": {"event", "kind", "span", "at_us"},
    "confirm": {"event", "kind", "span", "minutes", "phase"},
}


def _ceil_minutes(duration_us: int) -> int:
    return (duration_us + _MINUTE_US - 1) // _MINUTE_US


def _confirm(event: dict, suggestion: dict, accepted_us: Counter[str]) -> dict:
    phase, reason, predicted = ACTIVITIES[suggestion["activity"]]
    category = predicted
    if event["phase"] is not None and event["phase"] != phase:
        phase = event["phase"]
        if not isinstance(phase, str) or phase not in PHASES:
            raise ValueError("invalid_phase")
        category = ACTIVITIES[PHASE_ACTIVITY[phase]][2]
        reason = None
    if phase is None:
        raise ValueError("missing_phase")
    minutes = event["minutes"]
    if minutes is None:
        confirmed_us = suggestion["duration_us"]
        # 확정 분은 단계별 누계의 증가분이다. 같은 단계의 짧은 구간을 매번 올리지 않는다.
        before = accepted_us[phase]
        accepted_us[phase] += confirmed_us
        minutes = _ceil_minutes(accepted_us[phase]) - _ceil_minutes(before)
    else:
        confirmed_us = _required(minutes) * _MINUTE_US
    return {
        "span": event["span"],
        "phase": phase,
        "minutes": minutes,
        "confirmed_us": confirmed_us,
        "category": category,
        "reason": reason,
        "predicted": predicted,
    }


def _reduce(item: dict, intervals: list[tuple[int, int]] | None) -> dict:
    pending: dict[int, dict] = {}
    confirmed = []
    accepted_us: Counter[str] = Counter()
    active = None
    cursor = item["started_us"]
    finished = False
    for event in item["events"]:
        kind = event["kind"]
        if kind == "finish":
            if pending or event["ended_us"] < cursor:
                raise ValueError("invalid_finish")
            finished = True
        if kind not in _FIELDS:
            continue
        if finished or item["group"] != "maintenance" or event.keys() != _FIELDS[kind]:
            raise ValueError("invalid_focus")
        if kind == "focus":
            activity = event["activity"]
            if active is not None or not isinstance(activity, str) or activity not in ACTIVITIES:
                raise ValueError("invalid_focus")
            cursor = _required(event["at_us"], cursor)
            active = event["event"]
            phase, _, category = ACTIVITIES[activity]
            pending[active] = {
                "span": active,
                "activity": activity,
                "phase": phase,
                "category": category,
                "duration_us": None,
                "minutes": None,
            }
        elif kind == "pause":
            span = _required(event["span"], 1)
            if span != active:
                raise ValueError("invalid_pause")
            end = _required(event["at_us"], cursor)
            if intervals is not None:
                intervals.append((cursor, end))
            duration = end - cursor
            # 제안 분은 아직 확정할 단계와 순서를 모르므로 이 구간만 올려서 보여 준다.
            pending[span]["duration_us"] = duration
            pending[span]["minutes"] = _ceil_minutes(duration)
            active = None
            cursor = end
        else:
            span = _required(event["span"], 1)
            if span == active or span not in pending:
                raise ValueError("invalid_confirm")
            confirmed.append(_confirm(event, pending.pop(span), accepted_us))
    if active is not None and intervals is not None:
        intervals.append((cursor, 2**63))
    return {
        "pending": len(pending),
        "active": active,
        "suggestions": list(pending.values()),
        "confirmed": confirmed,
    }


def validate(items: list[dict]) -> None:
    """기본 형식과 이벤트 번호를 검사한 원장에서 작업을 넘어선 중복 공수도 막는다."""
    intervals = []
    for item in items:
        confirmed = _reduce(item, intervals)["confirmed"]
        if confirmed:
            minutes: Counter[str] = Counter()
            for event in item["events"]:
                if event["kind"] == "time":
                    minutes[event["phase"]] += event["minutes"]
            for entry in confirmed:
                minutes[entry["phase"]] += entry["minutes"]
                _count(minutes[entry["phase"]])
    intervals.sort()
    previous_end = 0
    for start, end in intervals:
        if start < previous_end:
            raise ValueError("overlapping_focus")
        previous_end = end


def summary(item: dict) -> dict:
    """검증된 작업의 미확인 제안과 확정 공수를 시각 없이 분리한다."""
    return _reduce(item, None)
