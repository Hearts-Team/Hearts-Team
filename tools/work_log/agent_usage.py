"""한 작업·한 에이전트의 OMP 표준 출력에서 사용량만 고른다."""

from collections import Counter
from collections.abc import Iterable

from tools.work_log import capture, inputs
from tools.work_log.signals import AGENT_ROLES


def _projection(message: dict) -> tuple[dict, bool]:
    # 오류·취소로 사용량이 비어 있어도 메시지를 빼거나 무료로 세지 않는다.
    usage = message.get("usage")
    usage = {} if usage is None else inputs._object(usage)
    cost = usage.get("cost")
    attempt = {
        **{key: usage.get(key) for key in capture._ATTEMPT_REQUIRED},
        "tokensMissing": usage.get("tokensMissing", False),
        "cost_usd": None if cost is None else inputs._object(cost).get("total"),
    }
    return attempt, capture._bool(usage.get("cacheReadMissing", False))


def omp(rows: Iterable[dict], run: int, role: str, ledger: dict | None = None) -> dict:
    """메시지 수는 관측한 사용량의 단위다. 실제 전송·재시도는 별도 근거가 필요하다."""
    if not isinstance(role, str) or role not in AGENT_ROLES:
        raise ValueError("invalid_agent_role")
    if ledger is None:
        ledger = {}
    if not inputs._object(ledger).keys() <= set(capture._OBSERVED):
        raise ValueError("invalid_ledger")
    if not isinstance(rows, Iterable):
        raise ValueError("invalid_rows")
    attempts = []
    seen = {}
    counters = Counter()
    extra = 0
    response_us = 0
    cache_missing = False
    for row in rows:
        if inputs._object(row).get("type") != "message_end":
            continue
        message = inputs._object(row.get("message"))
        if message.get("role") != "assistant":
            continue
        attempt, missing = _projection(message)
        stop = message.get("stopReason")
        outcome = "failures" if stop == "error" else "cancelled" if stop == "aborted" else None
        duration = inputs._scaled(message.get("duration"), 1000)
        retries = message.get("providerRetries", [])
        if not isinstance(retries, list) or not all(isinstance(r, dict) for r in retries):
            raise ValueError("invalid_provider_retries")
        identifier = message.get("responseId")
        if identifier is not None:
            if not isinstance(identifier, str) or not identifier:
                raise ValueError("invalid_response_id")
            facts = (attempt, missing, outcome, duration, len(retries))
            if identifier in seen:
                # bool과 정수의 동등 비교로 잘못된 중복 행이 검사를 우회하지 않게 한다.
                capture._attempt(attempt)
                if seen[identifier] != facts:
                    raise ValueError("conflicting_response")
                counters["duplicate_logs"] += 1
                continue
            seen[identifier] = facts
        attempts.append(attempt)
        cache_missing |= missing
        extra += len(retries)
        response_us = inputs._total((response_us, duration))
        if outcome:
            counters[outcome] += 1
    usage = capture.omp({"attempts": attempts, **ledger})
    # 응답 경과는 대기열 지연이나 작업 전체의 경과 시간이 아니다.
    if response_us is not None:
        counters["response_us"] = response_us
    if extra:
        # 마지막 응답의 사용량만으로 앞서 실패한 전송의 토큰·비용을 알 수 없다.
        usage["total_requests"] += extra
        for field in (*capture._TOKENS.values(), "estimated_nano_usd"):
            usage[field] = None
        if usage["retries"] is not None and usage["retries"] < extra:
            usage["retries"] = None
    event = inputs.agent(usage, run)
    if cache_missing:
        # 입력 총량은 확인했어도 캐시로 처리한 비중과 그에 따른 요금은 모른다.
        event["estimated_nano_usd"] = None
    event["signals"] = {
        "roles": {
            role: {
                "requests": event["total_requests"],
                "retries": event["retries"] if event["retries"] is not None else extra or None,
                "input_tokens": event["input_tokens"],
                "output_tokens": event["output_tokens"],
                "cache_read_tokens": None if cache_missing else usage["cache_read_tokens"],
                "cache_write_tokens": usage["cache_write_tokens"],
                "wait_us": None,
                "sdk_us": None,
            }
        },
        "stages": {},
        "counters": dict(counters),
    }
    return event
