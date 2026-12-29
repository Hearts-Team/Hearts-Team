"""사전 계획에 따라 제품·유지보수 또는 개발 작업의 전후 짝을 비교한다. 원문이나 식별자는 출력하지 않는다."""

import json
import re
from fractions import Fraction
from itertools import chain
from pathlib import Path
from random import Random

_BILL = {"setup", "migration", "model", "other"}
_WORK = {"setup", "migration", "implementation", "review", "rework", "recovery", "operations"}
_BASE_GROUPS = ("product", "maintenance")
_RUNS = {"product": "bedrock", "development": "runs"}
_COMMON = {"quality", "safe", "complete"}
_USAGE_FIELDS = _COMMON | {
    "request_ledger",
    "no_requests",
    "wall_us",
    "billed_nano_usd",
    "estimated_cost_usd",
}
_FIELDS = {
    **{group: _USAGE_FIELDS | {field} for group, field in _RUNS.items()},
    "maintenance": _COMMON | {"person_minutes"},
}
_COUNTERS = {"run_key", "input_tokens", "output_tokens", "total_requests", "retries"}
_CACHE = {"cache_read_tokens", "cache_write_tokens"}
_RUN_FIELDS = {
    "development": _COUNTERS,
    "product": _COUNTERS
    | _CACHE
    | {"agent_calls", "browser_calls", "memory_calls", "estimated_cost_usd"},
}


def _unique(items: list[tuple]) -> dict:
    data = dict(items)
    if len(data) != len(items):
        raise ValueError("duplicate_key")
    return data


def _invalid_number(_: str):
    raise ValueError("invalid_number")


def _read(path: Path) -> dict:
    data = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_number
    )
    if not isinstance(data, dict):
        raise ValueError("invalid_bundle")
    return data


def _count(value) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value < 2**63):
        raise ValueError("invalid_count")
    return value


def _sum(values) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _components(values, fields: set[str]) -> int | None:
    if not isinstance(values, dict) or values.keys() != fields:
        return None
    return _sum(_count(value) for value in values.values())


def _reconciled(row: dict, group: str, seen: set[str]) -> bool:
    # 전송 기록은 최종 요약과 별도로 집계한다. 실패한 Run이 통째로 빠져도 잡는다.
    runs = row.get(_RUNS[group])
    if runs is None:
        return False
    if not isinstance(runs, list):
        raise ValueError("invalid_runs")
    actual = {}
    for run in runs:
        if not isinstance(run, dict) or not run.keys() <= _RUN_FIELDS[group]:
            raise ValueError("invalid_run")
        key = run.get("run_key")
        if not isinstance(key, str) or not key or key != key.strip() or key in seen:
            raise ValueError("invalid_run_key")
        seen.add(key)
        actual[key] = _count(run.get("total_requests"))
        for field in _CACHE:
            _count(run.get(field))
    expected = row.get("request_ledger")
    if not isinstance(expected, dict) or any(_count(n) is None for n in expected.values()):
        return False
    return actual == expected


def _usage(row: dict, runs: list | None) -> tuple[int | None, int | None, int | None]:
    # 입력·출력 합계에는 캐시, 실패, 재시도까지 포함하므로 다시 더하지 않는다.
    if row.get("no_requests") is True and runs == [] and row.get("request_ledger") == {}:
        bill = row.get("billed_nano_usd")
        if isinstance(bill, dict) and _count(bill.get("model")) == 0:
            return 0, 0, 0
    if not runs or row.get("no_requests", False) is not False:
        return None, None, None
    tokens, requests, retries = 0, 0, 0
    for run in runs:
        count = _count(run.get("total_requests"))
        retry = _count(run.get("retries"))
        if count is None or retry is None or retry >= count:
            return None, None, None
        if any(k in run for k in ("agent_calls", "browser_calls", "memory_calls")):
            calls = (
                _count(run.get("agent_calls")),
                _count(run.get("browser_calls")),
                _count(run.get("memory_calls", 0)),
            )
            if _sum(calls) != count - retry:
                return None, None, None
        inputs, outputs = _count(run.get("input_tokens")), _count(run.get("output_tokens"))
        cached = sum(run.get(field) or 0 for field in _CACHE)
        # 캐시는 입력의 일부이고 전송에는 토큰이 든다. 어긋나면 토큰만 모르는 값으로 둔다.
        if (inputs is not None and cached > inputs) or inputs == outputs == 0:
            tokens = None
        tokens = _sum((tokens, inputs, outputs))
        requests += count
        retries += retry
    return tokens, requests, retries


def _measure(row: dict, group: str) -> dict:
    if group == "maintenance":
        return {"person_minutes": _components(row.get("person_minutes"), _WORK)}
    tokens, requests, retries = _usage(row, row.get(_RUNS[group]))
    return {
        "tokens": tokens,
        "total_requests": requests,
        "retries": retries,
        "wall_p95_us": _count(row.get("wall_us")),
        "billed_usd": _components(row.get("billed_nano_usd"), _BILL),
    }


def _p95(values) -> int:
    return sorted(values)[(95 * len(values) - 1) // 100]


def _interval(clusters: list, aggregate, seed: int) -> tuple[Fraction, Fraction] | None:
    # 각 인물(공수는 담당자·문제 묶음)의 반복을 함께 뽑고, 뽑힌 전체에서 p95를 다시 구한다.
    if aggregate is sum:
        clusters = [tuple(map(sum, zip(*cluster))) for cluster in clusters]
    rng = Random(seed)
    ratios = []
    for _ in range(2000):
        draw = rng.choices(clusters, k=len(clusters))
        left, right = zip(*(draw if aggregate is sum else chain.from_iterable(draw)))
        baseline = aggregate(left)
        if not baseline:
            return None
        ratios.append(Fraction(aggregate(right), baseline))
    ratios.sort()
    return ratios[49], ratios[1949]


def _metric(name: str, planned: dict, sides: list[dict], reasons: set[str], seed: int) -> dict:
    reasons = reasons.copy()
    aggregate = _p95 if name == "wall_p95_us" else sum
    totals = []
    for side in sides:
        values = [row[name] for row in side.values()]
        known = side.keys() == planned.keys() and None not in values
        totals.append(aggregate(values) if known else None)
    before, after = totals
    interval = ratio = None
    if None in totals:
        reasons.add("missing_measurement")
    if before == 0:
        reasons.add("zero_baseline")
    if (
        before
        and after is not None
        and not reasons.intersection({"conditions_mismatch", "unpaired"})
    ):
        ratio = Fraction(after, before)
        if not reasons:
            clusters = {}
            for key, cluster in sorted(planned.items()):
                pair = (sides[0][key][name], sides[1][key][name])
                clusters.setdefault(cluster, []).append(pair)
            interval = _interval(list(clusters.values()), aggregate, seed)
            if interval is None:
                reasons.add("zero_resampled_baseline")
    if "unsafe" in reasons or "quality_failed" in reasons:
        verdict = "rejected"
    elif reasons or ratio is None or interval is None:
        verdict = "inconclusive"
    elif ratio * 10 > 1:
        verdict = "missed"
        reasons.add("above_target")
    elif interval[1] * 10 > 1:
        verdict = "inconclusive"
        reasons.add("uncertain_reduction")
    else:
        verdict = "met"
    if name == "billed_usd":
        before, after = [None if n is None else f"{n // 10**9}.{n % 10**9:09d}" for n in totals]
    return {
        "before": before,
        "after": after,
        "ratio": None if ratio is None else float(ratio),
        "ci95": None if interval is None else list(map(float, interval)),
        "verdict": verdict,
        "reasons": sorted(reasons),
    }


def _group(group: str, plan: dict, before: dict, after: dict, matched: bool) -> dict:
    planned = plan[group]
    if not planned or not all(
        key.strip() and isinstance(unit, str) and unit.strip() and unit == unit.strip()
        for key, unit in planned.items()
    ):
        raise ValueError("invalid_plan")
    clusters = len(set(planned.values()))
    report: dict = {"planned": len(planned), "clusters": clusters}
    reasons = set()
    if not matched:
        reasons.add("conditions_mismatch")
    if clusters < 20 or plan.get("sample_validated") is not True:
        reasons.add("insufficient_sample")
    sides = []
    for label, rows in (("before", before[group]), ("after", after[group])):
        if rows.keys() != planned.keys():
            reasons.add("unpaired")
        complete = {}
        seen: set[str] = set()
        for key, row in rows.items():
            if not isinstance(row, dict) or row.keys() - _FIELDS[group]:
                raise ValueError("invalid_row")
            if group in _RUNS and not _reconciled(row, group, seen):
                reasons.add("unreconciled_requests")
            if row.get("safe") is not True:
                reasons.add("unsafe" if row.get("safe") is False else "safety_unknown")
            if row.get("quality") != "pass":
                reasons.add("quality_failed" if row.get("quality") == "fail" else "unjudged")
            if row.get("complete") is not True:
                reasons.add("incomplete")
            elif key in planned:
                complete[key] = _measure(row, group)
        sides.append(complete)
        report[f"{label}_completed"] = len(complete)
    report["paired"] = len(sides[0].keys() & sides[1].keys()) if matched else 0
    if group in _RUNS:
        metrics = ("tokens", "wall_p95_us", "billed_usd")
        for field in ("total_requests", "retries"):
            report[field] = {
                label: _sum(row[field] for row in side.values())
                if len(side) == len(planned)
                else None
                for label, side in zip(("before", "after"), sides)
            }
    else:
        metrics = ("person_minutes",)
    report["metrics"] = {
        name: _metric(name, planned, sides, reasons, plan["seed"]) for name in metrics
    }
    return report


def compare_efficiency(plan_path: Path, before_path: Path, after_path: Path) -> dict:
    return compare_records(_read(plan_path), _read(before_path), _read(after_path))


def plan_groups(plan: dict) -> tuple[str, ...]:
    return ("development",) if "development" in plan else _BASE_GROUPS


def compare_records(plan: dict, before: dict, after: dict) -> dict:
    """파일과 작업 기록에 같은 짝짓기·판정 기준을 적용한다."""
    groups = plan_groups(plan)
    plan_fields = {"conditions_hash", "before", "after", "seed", "sample_validated", *groups}
    side_fields = {"conditions_hash", "revision", *groups}
    for data, fields in ((plan, plan_fields), (before, side_fields), (after, side_fields)):
        if not data.keys() <= fields or not all(isinstance(data.get(k), dict) for k in groups):
            raise ValueError("invalid_bundle")
    fingerprint = plan.get("conditions_hash")
    if (
        not isinstance(fingerprint, str)
        or not re.fullmatch("[0-9a-f]{64}", fingerprint)
        or not all(isinstance(plan.get(k), str) and plan[k].strip() for k in ("before", "after"))
        or plan["before"] == plan["after"]
        or _count(plan.get("seed")) is None
    ):
        raise ValueError("invalid_plan")
    matched = all(
        side.get("conditions_hash") == fingerprint and side.get("revision") == plan[label]
        for label, side in (("before", before), ("after", after))
    )
    report: dict = {group: _group(group, plan, before, after, matched) for group in groups}
    verdicts = {m["verdict"] for g in report.values() for m in g["metrics"].values()}
    priority = ("rejected", "inconclusive", "missed", "met")
    report["scope"] = "product_and_person_minutes" if groups == _BASE_GROUPS else "development"
    report["verdict"] = next(v for v in priority if v in verdicts)
    return report
