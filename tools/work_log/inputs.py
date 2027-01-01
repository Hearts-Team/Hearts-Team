"""제품 로그, 개발 도구 사용량, PR 조회 결과를 작업 기록의 이벤트로 바꾼다.

필요한 수치만 새 dict로 만든다. 원본 식별자나 입력값은 결과와 오류에 넣지 않는다.
"""

import re
from collections.abc import Iterable
from hashlib import sha256
from uuid import UUID

from tools.ci_reuse import CHECKS, SELECTIVE_CHECKS, SHA
from tools.memory_lab.efficiency import _count, _sum

# app.core.logging은 외부 패키지가 필요하다. python -S로 실행하므로 값을 따로 둔다.
_SCHEMA = "hearts.run.v1"
_NANO = 1_000_000_000
_LIMIT = 2**63
_OUTCOMES = {
    "task_completed": "completed",
    "task_failed": "failed",
    "task_cancelled": "cancelled",
}
_SEND_STATUSES = {
    "completed",
    "failed",
    "cancelled",
    "interrupted",
    "throttled",
    "deferred",
    "queue_timeout",
}
_AGENT_COUNTS = {
    "retries",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "estimated_nano_usd",
    "duration_us",
    "ledger_requests",
}
_REQUIRED_CHECKS = {("Backend CI", name) for name in CHECKS} | {("PR body", "Door")}
_SELECTIVE_CHECKS = {("Backend CI", name) for name in SELECTIVE_CHECKS.values()}
_FAILED = {"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"}


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError("invalid_object")
    return value


def _required(value, minimum: int = 0) -> int:
    if _count(value) is None or value < minimum:
        raise ValueError("invalid_count")
    return value


def _scaled(value, scale: int) -> int | None:
    """실수로 받은 시간과 금액을 정수 단위로 바꾼다. NaN과 무한대도 거부한다."""
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value < _LIMIT:
        raise ValueError("invalid_number")
    return _count(round(value * scale))


def _uuid(value) -> UUID:
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    raise ValueError("invalid_id")


def _total(values: Iterable[int | None]) -> int | None:
    """각 수치가 정상이어도 합계가 저장 범위를 넘으면 거부한다."""
    return _count(_sum(values))


def _input_with_cache(inputs: int | None, cache: tuple[int | None, int | None]) -> int | None:
    """캐시는 입력의 일부여야 한다. 어긋난 입력 합계는 확인한 값으로 쓰지 않는다."""
    if inputs is not None and sum(value or 0 for value in cache) > inputs:
        return None
    return inputs


def _agreed(reported: int | None, observed: int | None) -> int | None:
    return reported if reported == observed else None


def _measured(
    inputs: int | None, outputs: int | None, cost: int | None
) -> tuple[int | None, int | None, int | None]:
    """전송이 있는데 입력과 출력이 모두 0이면 측정하지 못한 것이다. 한쪽만 0이면 그대로 둔다."""
    if cost == 0 and not inputs and not outputs:
        # 사용량을 측정하지 못한 0원은 확인한 추정액이 아니다.
        cost = None
    if inputs == outputs == 0:
        inputs = outputs = None
    return inputs, outputs, cost


def _sends(logs: Iterable[dict], run_id: UUID) -> tuple[dict, set[str]]:
    """실제 전송과 종료 상태를 모은다. 재시작 후 같은 전송이 다시 기록돼도 한 번만 센다."""
    sends, endings = {}, set()
    for row in logs:
        if _object(row).get("schema") != _SCHEMA:
            raise ValueError("invalid_log")
        if _uuid(row.get("run_id")) != run_id:
            continue
        stage, status = row.get("stage"), row.get("status")
        if not isinstance(stage, str) or not isinstance(status, str):
            raise ValueError("invalid_log")
        if stage == "task" and f"task_{status}" in _OUTCOMES:
            endings.add(status)
        if stage != "llm":
            continue
        if status not in _SEND_STATUSES:
            raise ValueError("invalid_log")
        attempt = _required(row.get("attempt"))
        if not attempt:
            # 한도나 대기열에서 멈춰 제공자에게 보내지 않았다.
            continue
        key = _uuid(row.get("call_id")), attempt
        send = {
            "status": status,
            "role": row.get("role"),
            "model_id": row.get("model_id"),
            **{
                name: _count(row.get(name))
                for name in ("input_tokens", "output_tokens", "cost_nano_usd")
            },
        }
        if sends.setdefault(key, send) != send:
            raise ValueError("conflicting_attempt")
    return sends, endings


def product(summary: dict, logs: Iterable[dict], run: int) -> dict:
    """종료 요약과 전송 로그를 대조한다. 서로 확인하지 못한 합계는 모르는 값으로 둔다."""
    _required(run, 1)
    event_type = _object(summary).get("event_type")
    if not isinstance(event_type, str) or event_type not in _OUTCOMES:
        raise ValueError("run_not_finished")
    outcome = _OUTCOMES[event_type]
    run_id = _uuid(summary.get("run_id"))
    duration_us = _scaled(summary.get("duration_ms"), 1000)

    usage = summary.get("bedrock")
    reported = retries = inputs = outputs = estimate = None
    if usage is not None:
        reported = _required(_object(usage).get("total_requests"))
        retries = _required(usage.get("retries"))
        cache = _count(usage.get("cache_read_tokens")), _count(usage.get("cache_write_tokens"))
        inputs = _input_with_cache(_count(usage.get("input_tokens")), cache)
        outputs = _count(usage.get("output_tokens"))
        estimate = _scaled(usage.get("estimated_cost_usd"), _NANO)
        # 제품 계약에서 생략할 수 있는 호출 수는 memory_calls뿐이다.
        first = (
            _required(usage.get("agent_calls"))
            + _required(usage.get("browser_calls"))
            + _required(usage.get("memory_calls", 0))
        )
        if retries >= reported or first + retries != reported:
            retries = None

    sends, endings = _sends(logs, run_id)
    last = {}
    for call_id, attempt in sends:
        last[call_id] = max(attempt, last.get(call_id, 0))
    # 시도 번호는 전송마다 1씩 늘어난다. 두 번째 시도만 남아도 전송은 두 번 이상이다.
    minimum = _count(sum(last.values()))
    # 전송이 없다는 요약은 실행으로 기록하지 않는다. 로그와 어긋나도 건수를 추측해 고치지 않는다.
    if reported == 0 or (reported is None and not minimum):
        raise ValueError("no_requests")
    # 종료 기록이 없거나 앞선 시도가 빠졌으면 로그 일부만 받은 것이다.
    covered = endings == {outcome} and minimum == len(sends)
    # 요약이 없으면 총 건수는 모르고 로그로 확인한 최소 건수만 남긴다.
    # 요약보다 많은 전송은 로그가 일부여도 이미 확인한 불일치다. 모르는 값으로 숨기지 않는다.
    ledger = minimum if reported is None or covered or minimum > reported else None

    cost = None
    if ledger == reported:
        rows = sends.values()
        retries = _agreed(retries, len(sends) - len(last))
        inputs = _agreed(inputs, _total(row["input_tokens"] for row in rows))
        outputs = _agreed(outputs, _total(row["output_tokens"] for row in rows))
        cost = _total(row["cost_nano_usd"] for row in rows)
        if estimate is not None:
            cost = _agreed(cost, estimate)
        inputs, outputs, cost = _measured(inputs, outputs, cost)
    else:
        retries = inputs = outputs = None

    return {
        "kind": "run",
        "run": run,
        "total_requests": reported,
        "retries": retries,
        "input_tokens": inputs,
        "output_tokens": outputs,
        "ledger_requests": ledger,
        "estimated_nano_usd": cost,
        "duration_us": duration_us,
        "source_hash": sha256(str(run_id).encode()).hexdigest(),
        "outcome": outcome,
    }


def agent(source: dict, run: int) -> dict:
    """개발 도구의 합계를 옮긴다. 생략하거나 null인 수치는 0이 아니라 모르는 값이다."""
    _required(run, 1)
    if not _object(source).keys() <= _AGENT_COUNTS | {"total_requests", "cache_in_input"}:
        raise ValueError("invalid_fields")
    total = _required(source.get("total_requests"), 1)
    included = source.get("cache_in_input")
    if type(included) is not bool:
        raise ValueError("invalid_cache_in_input")
    counts = {name: _count(source.get(name)) for name in _AGENT_COUNTS}

    retries = counts["retries"]
    if retries is not None and retries >= total:
        retries = None
    inputs = counts["input_tokens"]
    cache = counts["cache_read_tokens"], counts["cache_write_tokens"]
    if not included:
        inputs = _total((inputs, *cache))
    else:
        inputs = _input_with_cache(inputs, cache)
    inputs, outputs, cost = _measured(inputs, counts["output_tokens"], counts["estimated_nano_usd"])

    return {
        "kind": "run",
        "run": run,
        "total_requests": total,
        "retries": retries,
        "input_tokens": inputs,
        "output_tokens": outputs,
        "ledger_requests": counts["ledger_requests"],
        "estimated_nano_usd": cost,
        "duration_us": counts["duration_us"],
    }


def _worst(states: Iterable[str]) -> str:
    return min(states, key=("fail", "pending", "pass").index)


def _check_state(run: dict) -> str:
    conclusion = run.get("conclusion")
    if run.get("status") != "COMPLETED" or not isinstance(conclusion, str):
        return "pending"
    if conclusion == "SUCCESS":
        return "pass"
    # 건너뛴 검사와 처음 보는 결과는 통과도 실패도 증명하지 않는다.
    return "fail" if conclusion in _FAILED else "pending"


def _selective_state(run: dict) -> str:
    conclusion = run.get("conclusion")
    if run.get("status") != "COMPLETED" or not isinstance(conclusion, str):
        return "pending"
    if conclusion in ("SUCCESS", "SKIPPED"):
        return "pass"
    return "fail" if conclusion in _FAILED else "pending"


def pull_request(source: dict) -> dict:
    """현재 head의 변경량과 필수·선택 검사 결과만 남긴다. 빠진 필수 검사는 통과로 보지 않는다."""
    head = _object(source).get("headRefOid")
    if not isinstance(head, str) or not re.fullmatch(SHA, head):
        raise ValueError("invalid_head")
    rollup = source.get("statusCheckRollup")
    if rollup is None:
        rollup = []
    if not isinstance(rollup, list):
        raise ValueError("invalid_checks")
    checks = {}
    for check in rollup:
        workflow, name = _object(check).get("workflowName"), check.get("name")
        if not isinstance(workflow, str) or not isinstance(name, str):
            continue
        key = workflow, name
        if key in _REQUIRED_CHECKS:
            # 다시 실행해 통과하거나 대기 중이어도 같은 커밋에서 본 실패는 남긴다.
            state = _check_state(check)
            checks[key] = _worst((checks.get(key, state), state))
        elif key in _SELECTIVE_CHECKS:
            state = _selective_state(check)
            checks[key] = _worst((checks.get(key, state), state))
    states = [checks.get(key, "pending") for key in _REQUIRED_CHECKS] + [
        state for key, state in checks.items() if key in _SELECTIVE_CHECKS
    ]
    return {
        "kind": "pr",
        "pr": _required(source.get("number"), 1),
        "head": head,
        "changed_files": _required(source.get("changedFiles")),
        "additions": _required(source.get("additions")),
        "deletions": _required(source.get("deletions")),
        "ci": _worst(states),
    }
