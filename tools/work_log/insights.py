"""관측한 작업량과 미확인 항목을 구분하고 검수를 마친 개선 후보만 비교한다."""

from collections import Counter, defaultdict
from fractions import Fraction

from tools.memory_lab.efficiency import _BILL, _p95
from tools.work_log.focus import CATEGORIES, PHASES
from tools.work_log.inputs import _required
from tools.work_log.records import required_checks
from tools.work_log.report import status
from tools.work_log.signals import observations

_UNITS = ("tokens", "wall_us", "nano_usd", "person_minutes")
_CANDIDATE = {
    "work",
    "unit",
    "frequency",
    "savings",
    "confidence_bp",
    "implementation_minutes",
    "maintenance_minutes",
}
_USAGE = ("runs", "requests", "retries", "tokens", "duration_us", "estimated_nano_usd")


def _milestones(entries: list[dict], rows: list[dict]) -> list[dict]:
    if not isinstance(entries, list) or not entries:
        raise ValueError("invalid_milestones")
    issues_by_id = {}
    owners = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"milestone", "issues"}:
            raise ValueError("invalid_milestone")
        number = _required(entry["milestone"], 1)
        issues = entry["issues"]
        if number in issues_by_id or not isinstance(issues, list) or not issues:
            raise ValueError("invalid_milestone")
        issues_by_id[number] = issues
        for issue in issues:
            if _required(issue, 1) in owners:
                raise ValueError("duplicate_issue")
            owners[issue] = number

    grouped = defaultdict(list)
    observed = set()
    for row in rows:
        issue = row["issue"]
        observed.add(issue)
        grouped[owners.get(issue)].append(row)
    if unplanned := observed - owners.keys():
        issues_by_id[None] = sorted(unplanned)
    results = []
    for number, issues in issues_by_id.items():
        works = grouped[number]
        counts = Counter(dict.fromkeys(("P0", "P1", "P2", "P3"), 0))
        counts.update(row["priority"] for row in works)
        results.append(
            {
                "milestone": number,
                "issues": issues,
                "without_work": [issue for issue in issues if issue not in observed],
                "works": [row["work"] for row in works],
                "priorities": dict(counts),
            }
        )
    return results


def _ranking(candidates: list[dict], priorities: dict[int, str]) -> dict:
    scores = {unit: [] for unit in _UNITS}
    blocked = {}
    seen = set()
    if not isinstance(candidates, list):
        raise ValueError("invalid_plan")
    for candidate in candidates:
        if not isinstance(candidate, dict) or candidate.keys() != _CANDIDATE:
            raise ValueError("invalid_candidate")
        work = _required(candidate["work"], 1)
        unit = candidate["unit"]
        if work not in priorities or unit not in _UNITS or (work, unit) in seen:
            raise ValueError("invalid_candidate")
        seen.add((work, unit))
        frequency = _required(candidate["frequency"])
        savings = _required(candidate["savings"])
        confidence = _required(candidate["confidence_bp"])
        minutes = _required(candidate["implementation_minutes"]) + _required(
            candidate["maintenance_minutes"]
        )
        if confidence > 10_000 or not minutes:
            raise ValueError("invalid_candidate")
        if priorities[work] != "P3":
            blocked[work] = priorities[work]
            continue
        # 근소한 차이도 순위에 반영하고 표시할 때만 실수로 바꾼다.
        score = Fraction(frequency * savings * confidence, 10_000 * minutes)
        scores[unit].append((-score, work))
    return {
        "blocked": [
            {"work": w, "priority": blocked[w]}
            for w in sorted(blocked, key=lambda w: (blocked[w], w))
        ],
        "by_unit": {
            unit: [{"work": w, "score": float(-s)} for s, w in sorted(pairs)]
            for unit, pairs in scores.items()
            if pairs
        },
    }


def _totals(rows: list[dict], fields=None) -> dict:
    """단위는 작업 한 건이다. 일부만 합한 값과 전혀 관측하지 않은 값을 구분한다."""
    if fields is None:
        fields = sorted({key for row in rows for key in row})
    result = {}
    for key in fields:
        values = [row[key] for row in rows if row.get(key) is not None]
        result[key] = {
            "observed": sum(values) if values else None,
            "unknown": len(rows) - len(values),
        }
    return result


def _checks(group: str, rows: list[dict]) -> dict:
    safety, quality = required_checks(group)
    checks = {}
    for name in sorted(safety | quality):
        failed = sum(name in row["risks"] or name in row["failures"] for row in rows)
        unknown = sum(name in row["missing"] for row in rows)
        checks[name] = {
            "failed": failed,
            "unknown": unknown,
            "passed": len(rows) - failed - unknown,
        }
    return checks


def _metrics(group: str, rows: list[dict]) -> dict:
    facts = [row["facts"] for row in rows]
    wall = [f["wall_us"] for f in facts if "wall_us" in f]
    result = {
        "work": [row["work"] for row in rows],
        "checks": _checks(group, rows),
        "missing": dict(Counter(code for row in rows for code in row["missing"])),
        "wall_us": {"observed_p95": _p95(wall) if wall else None, "unknown": len(rows) - len(wall)},
    }
    if group == "maintenance":
        result["person_minutes"] = _totals(
            [f.get("person_minutes", {}) for f in facts], sorted(PHASES)
        )
        reasons = [f.get("reason_minutes", {}) for f in facts]
        result["reason_minutes"] = _totals(reasons, sorted({"measurement"}.union(*reasons)))
        timers = [f.get("focus", {}) for f in facts]
        durations = []
        for timer in timers:
            confirmed = Counter()
            for span in timer.get("confirmed", ()):
                confirmed[span["category"]] += span["confirmed_us"]
            durations.append(confirmed)
        result["focus"] = {
            "pending": sum(timer.get("pending", 0) for timer in timers),
            "confirmed": sum(len(timer.get("confirmed", ())) for timer in timers),
            "confirmed_us": _totals(durations, sorted(CATEGORIES)),
        }
        return result

    result["usage"] = _totals(facts, _USAGE)
    result["billed_nano_usd"] = _totals(
        [f.get("billed_nano_usd", {}) for f in facts], sorted(_BILL)
    )
    if group == "development":
        result["changes"] = _totals(facts, ("prs", "changed_files", "additions", "deletions"))
    else:
        outcomes = Counter()
        for fact in facts:
            outcomes.update(fact.get("outcomes", {}))
        result["outcomes"] = dict(outcomes)
        result["benchmark"] = _totals(
            [f.get("benchmark", {}) for f in facts],
            ("violations", "duplicates", "unverified", "success", "error"),
        )
        if any("memory" in f for f in facts):
            result["memory"] = _totals([f.get("memory", {}) for f in facts])
    signals = [f.get("signals", {}) for f in facts]
    result["without_signals"] = sum(not signal for signal in signals)
    result["counters"] = _totals([s.get("counters", {}) for s in signals])
    for dimension in ("roles", "stages"):
        buckets = [s.get(dimension, {}) for s in signals]
        result[dimension] = {
            name: _totals([bucket.get(name, {}) for bucket in buckets])
            for name in sorted({name for bucket in buckets for name in bucket})
        }
    return result


def report(items: list[dict], plan: dict | None = None) -> dict:
    """검증을 마친 작업만 받는다. 같은 집단·버전·조건 안에서만 합산하고 작업 번호로 표시한다."""
    if plan is None:
        plan = {"candidates": []}
    if not isinstance(plan, dict) or not plan or not plan.keys() <= {"candidates", "milestones"}:
        raise ValueError("invalid_plan")
    rows = status(items)
    priorities = {row["work"]: row["priority"] for row in rows}
    categories = Counter(dict.fromkeys(sorted(CATEGORIES), 0))
    categories.update(event["category"] for event in observations(items))
    by_work = {item["work"]: item for item in items}
    scopes = defaultdict(list)
    regressions = defaultdict(list)
    for row in rows:
        item = by_work[row["work"]]
        group, conditions = item["group"], item["conditions_hash"]
        scopes[group, item["revision"], conditions].append(row)
        if "regression" in row["failures"]:
            regressions[group, conditions, item["issue"], item["case"]].append(row["work"])
    groups = defaultdict(list)
    for (group, _, _), entries in scopes.items():
        groups[group].append(_metrics(group, entries))
    metrics = {
        "actions": dict(Counter(row["next"] for row in rows)),
        "groups": dict(groups),
        "recurring_regressions": [works for works in regressions.values() if len(works) > 1],
    }
    if "milestones" in plan:
        metrics["milestones"] = _milestones(plan["milestones"], rows)
    return {
        "priorities": dict(Counter(priorities.values())),
        "work": [{k: row[k] for k in ("work", "issue", "priority", "next")} for row in rows],
        "categories": dict(categories),
        "metrics": metrics,
        "ranking": _ranking(plan.get("candidates", []), priorities),
    }
