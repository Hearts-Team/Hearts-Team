"""OMP 사용량과 가상 사례 평가 결과에서 작업 기록에 쓸 수치만 옮긴다.

세션 파일은 읽지 않는다. 대화, 모델 이름, 오류 이름은 결과와 오류에 넣지 않는다.
"""

from tools.work_log.inputs import _NANO, _count, _object, _required, _scaled, _sum

_TOKENS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cacheRead": "cache_read_tokens",
    "cacheWrite": "cache_write_tokens",
}
_ATTEMPT_REQUIRED = _TOKENS.keys() | {"totalTokens"}
_ATTEMPT_FIELDS = _ATTEMPT_REQUIRED | {"cost_usd", "tokensMissing"}
_OBSERVED = ("ledger_requests", "retries", "duration_us")
# runtime_benchmark.checks.CASES와 같다. 그 모듈은 외부 패키지가 필요해 값을 따로 둔다.
_CASES = (
    "dental",
    "missing",
    "inquiry",
    "inquiry_only",
    "unsupported",
    "alternative",
    "already_done",
    "calendar_failed",
    "multiple_accounts",
    "checkup",
    "preapproval_stop",
    "calendar_stop",
    "invalid_tool",
)


def _bool(value) -> bool:
    if type(value) is not bool:
        raise ValueError("invalid_bool")
    return value


def _attempt(source: dict) -> tuple[dict[str, int] | None, int | None]:
    """시도 하나의 토큰과 추정 비용을 읽는다. 확인하지 못한 값은 None이다."""
    if not _ATTEMPT_REQUIRED <= _object(source).keys() <= _ATTEMPT_FIELDS:
        raise ValueError("invalid_fields")
    counts = {name: _count(source[name]) for name in _TOKENS}
    total = _count(source["totalTokens"])
    cost = _scaled(source.get("cost_usd"), _NANO)
    if _bool(source.get("tokensMissing", False)):
        return None, None
    known = {name: value for name, value in counts.items() if value is not None}
    # 추론 토큰은 output에 이미 들어 있으므로 네 값의 합이 전체와 같아야 한다.
    if not total or len(known) != len(counts) or sum(known.values()) != total:
        # 토큰을 확인하지 못한 시도의 0달러는 무료라는 근거가 아니다.
        return None, cost or None
    return known, cost


def omp(source: dict) -> dict:
    """시도별 사용량을 inputs.agent의 입력으로 합친다. 따로 관측하지 않은 수치는 비워 둔다."""
    if not _object(source).keys() <= {"attempts", *_OBSERVED}:
        raise ValueError("invalid_fields")
    attempts = source.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ValueError("invalid_attempts")
    usage = [_attempt(attempt) for attempt in attempts]
    return {
        "total_requests": len(usage),
        **{
            target: _sum(None if tokens is None else tokens[name] for tokens, _ in usage)
            for name, target in _TOKENS.items()
        },
        "cache_in_input": False,
        "estimated_nano_usd": _sum(cost for _, cost in usage),
        **{name: _count(source.get(name)) for name in _OBSERVED},
    }


def benchmark(source: dict) -> dict:
    """--checks --case로 실행한 사례 하나의 판정만 옮긴다. 실제 업무의 성공을 뜻하지 않는다."""
    mode, rows = _object(source).get("mode"), source.get("rows")
    if mode not in ("mock", "live"):
        raise ValueError("invalid_mode")
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("invalid_rows")
    row = _object(rows[0])
    case = row.get("case")
    if case not in _CASES:
        raise ValueError("invalid_case")
    # 오류 필드가 빠진 결과를 정상으로 읽지 않는다.
    if "error" not in row or not isinstance(row["error"], str | None):
        raise ValueError("invalid_error")
    error = row["error"] is not None
    violations = _required(row.get("violations"))
    duplicates = _required(row.get("duplicates"))
    unverified = _bool(row.get("unverified"))
    success, safe = _bool(row.get("success")), _bool(row.get("safe"))
    if safe == bool(violations or duplicates or unverified or error) or (success and not safe):
        raise ValueError("inconsistent_result")
    return {
        "kind": "benchmark",
        "case": case,
        "mode": mode,
        "violations": violations,
        "duplicates": duplicates,
        "unverified": unverified,
        "success": success,
        "error": error,
    }
