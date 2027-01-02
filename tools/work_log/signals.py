"""검증한 실행과 PR의 진단 수치를 모은다. 활동 분류는 공수나 성공 판정이 아니다."""

from itertools import chain

from tools.memory_lab.efficiency import _count
from tools.work_log.focus import ACTIVITIES, PHASE_ACTIVITY
from tools.work_log.inputs import _object, _required, _total

# python -S에서는 app.core.config.ModelRole과 app.core.logging.Stage를 가져올 수 없다.
PRODUCT_ROLES = {
    "agent",
    "chat",
    "tool_select",
    "answer",
    "reason",
    "synthesize",
    "memory_select",
    "memory_extract",
    "browser_plan",
    "mobile_plan",
    "mail_classify",
    "mail_group",
    "mail_compare",
    "mail_summary",
    "phone_draft",
    "propose",
    "notice_read",
    "other",
}
PRODUCT_STAGES = {
    "task",
    "model",
    "tool",
    "llm",
    "approval",
    "clarification",
    "plan",
    "action",
    "verify",
    "checkpoint",
    "cleanup",
    "activity",
    "settlement",
    "budget",
    "memory",
    "memory_load",
    "memory_write",
    "public_select",
    "speech",
    "phone_dial",
    "phone_result_wait",
    "device_response_wait",
    "search_api_wait",
    "public_api_wait",
    "calendar_api_wait",
    "slot_reacquire_wait",
    "scheduler",
    "collect",
    "mail_classify",
    "mail_group",
    "mail_compare",
    "check_time",
    "decision_7c",
}
AGENT_ROLES = {"main", "child", "reviewer"}
_AGENT_COUNTS = {"duplicate_logs", "failures", "cancelled"}
_PRODUCT_COUNTS = _AGENT_COUNTS | {
    "questions",
    "approvals",
    "rejections",
    "resumptions",
    "interruptions",
    "unverified",
    "memory_reads",
    "memory_writes",
    "completed",
    "recovery_us",
    "recoveries",
    "parallel_us",
    "serial_us",
}
_PR_COUNTS = {
    "reruns",
    "review_changes",
    "review_approvals",
    "commits",
    "touched_modules",
    "repeated_files",
    "dependency_changes",
    "first_pass",
    "observed_prs",
}
_ROLE_FIELDS = {
    "requests",
    "retries",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "wait_us",
    "sdk_us",
}


def validate(group: str, event: dict) -> None:
    """수집 경로마다 허용한 분류와 수치만 원장에 받는다."""
    kind = _object(event).get("kind")
    if group == "product" and kind == "run":
        roles, stages, counters = PRODUCT_ROLES, PRODUCT_STAGES, _PRODUCT_COUNTS
    elif group == "development" and kind == "run":
        roles, stages, counters = AGENT_ROLES, set(), _AGENT_COUNTS | {"response_us"}
    elif group == "development" and kind == "pr":
        roles, stages, counters = set(), {"ci"}, _PR_COUNTS
    else:
        raise ValueError("invalid_signal_scope")
    data = _object(event.get("signals"))
    if (
        data.keys() != {"roles", "stages", "counters"}
        or not _object(data["roles"]).keys() <= roles
        or not _object(data["stages"]).keys() <= stages
        or not _object(data["counters"]).keys() <= counters
    ):
        raise ValueError("invalid_signals")
    for role in data["roles"].values():
        if _object(role).keys() != _ROLE_FIELDS:
            raise ValueError("invalid_role")
        for value in role.values():
            _count(value)
        requests = _required(role["requests"])
        if role["retries"] is not None and role["retries"] > requests:
            raise ValueError("invalid_retries")
    for stage in data["stages"].values():
        if _object(stage).keys() != {"count", "failed", "duration_us"}:
            raise ValueError("invalid_stage")
        if _required(stage["failed"]) > _required(stage["count"]):
            raise ValueError("invalid_failures")
        _count(stage["duration_us"])
    counts = data["counters"]
    for value in counts.values():
        _required(value)
    if kind == "pr" and (
        counts.get("observed_prs", 0) > 1
        or counts.get("first_pass", 0) > counts.get("observed_prs", 0)
        or (counts.get("first_pass") and (event.get("ci") != "pass" or counts.get("reruns")))
    ):
        raise ValueError("invalid_first_pass")


def latest(events: list[dict]) -> tuple[dict[int, dict], dict[int, dict], set[int]]:
    """실행별·PR별 마지막 기록과 한 번이라도 검사가 실패한 PR 번호를 구분한다."""
    runs = {}
    prs = {}
    failed = set()
    for event in events:
        if event["kind"] == "run":
            runs[event["run"]] = event
        elif event["kind"] == "pr":
            prs[event["pr"]] = event
            if event["ci"] == "fail":
                failed.add(event["pr"])
    return runs, prs, failed


def _add(target: dict, fields: dict) -> None:
    for key, value in fields.items():
        target[key] = _total((target[key], value)) if key in target else value


def summarize(item: dict) -> dict:
    """최신 관측값만 더한다. 알 수 없는 토큰과 시간을 부분합으로 대체하지 않는다."""
    runs, prs, failed = latest(item["events"])
    result = {}
    for event in chain(runs.values(), prs.values()):
        if "signals" not in event:
            continue
        if not result:
            result = {"roles": {}, "stages": {}, "counters": {}}
        data = event["signals"]
        for section in ("roles", "stages"):
            for name, values in data[section].items():
                _add(result[section].setdefault(name, {}), values)
        counts = data["counters"]
        if event.get("pr") in failed and counts.get("first_pass"):
            # 같은 head의 앞선 실패는 뒤의 통과로 지울 수 없다.
            counts = dict(counts, first_pass=0)
        _add(result["counters"], counts)
    return result


_MACHINE = {
    "retry": "unknown",
    "clarification": "verification",
    "approval": "verification",
    "check": "verification",
    "memory_read": "feature",
    "memory_write": "feature",
    "model": "feature",
    "tool": "feature",
    "ci_failed": "verification",
    "ci_passed": "verification",
    "ci_pending": "verification",
    "changes_requested": "verification",
    "interrupted": "unknown",
    "recovered": "recovery",
    "unknown": "unknown",
}
_REASON_ACTIVITY = {
    (phase, reason): name for name, (phase, reason, _) in ACTIVITIES.items() if reason
}


def classify(activity: str) -> str:
    if not isinstance(activity, str):
        raise ValueError("invalid_activity")
    if activity in ACTIVITIES:
        return ACTIVITIES[activity][2]
    if activity not in _MACHINE:
        raise ValueError("invalid_activity")
    return _MACHINE[activity]


def _activity(event: dict, failed: set[int]) -> str:
    kind = event["kind"]
    if kind == "focus":
        return event["activity"]
    if kind == "time":
        phase, reason = event["phase"], event.get("reason")
        if reason == "measurement":
            return "measure"
        return _REASON_ACTIVITY.get((phase, reason), PHASE_ACTIVITY[phase])
    if kind == "check":
        return "check"
    if kind in ("benchmark", "memory"):
        return "test"
    if kind == "run":
        return "interrupted" if event.get("outcome") in ("cancelled", "failed") else "model"
    if kind == "pr":
        if event["pr"] in failed:
            return "ci_failed"
        if event.get("signals", {}).get("counters", {}).get("review_changes"):
            return "changes_requested"
        return "ci_pending" if event["ci"] == "pending" else "ci_passed"
    return "unknown"


def observations(items: list[dict]) -> list[dict]:
    """각 실행·PR의 마지막 이벤트와 개별 활동을 기록 순으로 한 번씩 분류한다."""
    rows = []
    for item in items:
        runs, prs, failed = latest(item["events"])
        for event in item["events"]:
            kind = event["kind"]
            if kind in ("pause", "confirm"):
                continue
            if kind == "run" and runs[event["run"]] is not event:
                continue
            if kind == "pr" and prs[event["pr"]] is not event:
                continue
            activity = _activity(event, failed)
            rows.append(
                {
                    "work": item["work"],
                    "event": event["event"],
                    "activity": activity,
                    "category": classify(activity),
                }
            )
    return rows
