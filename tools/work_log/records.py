"""허용한 작업 기록만 받고, 확인한 사실과 비교용 수치를 구분한다."""

import re
from collections import Counter

from tools.memory_lab.efficiency import _BILL, _WORK, _count, _sum, _usage

_ITEM = {"work", "issue", "group", "case", "revision", "conditions_hash", "started_us", "events"}
_RISKS = {"safety", "approval", "privacy", "effect"}
_QUALITY = {"quality", "ux", "regression", "recovery"}
_REASONS = {"design", "defect", "review", "incident", "measurement"}
_COUNTERS = ("retries", "input_tokens", "output_tokens")
_OPTIONAL_COUNTS = (*_COUNTERS, "ledger_requests", "estimated_nano_usd", "duration_us")
_CHANGES = ("changed_files", "additions", "deletions")
_FLAGS = ("unverified", "success", "error")
_BENCHMARK = ("mode", "violations", "duplicates", *_FLAGS)


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("invalid_record")


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _number(value: object, minimum: int = 0) -> int:
    n = _count(value)
    if n is None or n < minimum:
        raise ValueError("invalid_count")
    return n


def _fields(event: dict, *names: str) -> None:
    _require(event.keys() == {"event", "kind", *names})


def _validate_run(event: dict, product: bool, sources: set[str], previous: dict | None) -> None:
    extra = ("source_hash", "outcome") if product else ()
    _fields(event, "run", "total_requests", *_OPTIONAL_COUNTS, *extra)
    requests = event["total_requests"]
    for field in _OPTIONAL_COUNTS:
        _count(event[field])
    if requests is None:
        # 제품 최종 요약이 없으면 로그로 확인한 최소 전송 수만 남긴다.
        _require(product and all(event[k] is None for k in (*_COUNTERS, "estimated_nano_usd")))
        _number(event["ledger_requests"], 1)
    else:
        _number(requests, 1)
        _require(event["retries"] is None or event["retries"] < requests)
    if product:
        source = event["source_hash"]
        _require(_matches(source, "[a-f0-9]{64}"))
        _require(event["outcome"] in ("completed", "cancelled", "failed"))
        if previous is None:
            _require(source not in sources)
            sources.add(source)
    if previous is not None:
        _require(all(event[k] == previous[k] for k in extra))
        _validate_supplement(previous, event)


def _validate_supplement(previous: dict, event: dict) -> None:
    requests = event["total_requests"]
    if previous["total_requests"] is None:
        minimum = previous["ledger_requests"]
        _require(previous["duration_us"] in (None, event["duration_us"]))
        if requests is None:
            _require(event["ledger_requests"] > minimum)
        else:
            _require(event["ledger_requests"] == requests >= minimum)
        return

    # 나중에 확인한 값만 보충한다. 전송 원장의 부족분은 전부 대조한 뒤에만 고친다.
    _require(requests == previous["total_requests"])
    improved = False
    for field in _OPTIONAL_COUNTS:
        old, new = previous[field], event[field]
        if old == new:
            continue
        _require(old is None or (field == "ledger_requests" and old < requests == new))
        improved = True
    _require(improved)


def _validate_events(item: dict, runs: set[int], sources: set[str]) -> None:
    group = item["group"]
    ids: set[int] = set()
    bills: set[str] = set()
    minutes: Counter[str] = Counter()
    latest: dict[int, dict] = {}
    heads: dict[int, str] = {}
    finished = zero = benchmark = False
    _require(isinstance(item["events"], list))
    for event in item["events"]:
        _require(isinstance(event, dict))
        key = _number(event.get("event"), 1)
        _require(key not in ids)
        ids.add(key)
        kind = event.get("kind")
        if kind == "finish":
            _fields(event, "ended_us")
            _require(not finished)
            _number(event["ended_us"], item["started_us"])
            finished = True
        elif kind == "check":
            _fields(event, "name", "passed")
            name = event["name"]
            _require(isinstance(name, str) and (name in _RISKS or name in _QUALITY))
            _require(type(event["passed"]) is bool)
        elif kind == "time" and group == "maintenance":
            if "reason" in event:
                _fields(event, "phase", "minutes", "reason")
                _require(isinstance(event["reason"], str) and event["reason"] in _REASONS)
            else:
                _fields(event, "phase", "minutes")
            phase = event["phase"]
            _require(isinstance(phase, str) and phase in _WORK)
            minutes[phase] += _number(event["minutes"])
            _count(minutes[phase])
        elif kind == "benchmark" and group == "product":
            _fields(event, "case", *_BENCHMARK)
            _require(not benchmark and event["case"] == item["case"])
            _require(event["mode"] in ("mock", "live"))
            _number(event["violations"])
            _number(event["duplicates"])
            _require(all(type(event[k]) is bool for k in _FLAGS))
            benchmark = True
        elif kind == "pr" and group == "development":
            _fields(event, "pr", "head", "ci", *_CHANGES)
            pr = _number(event["pr"], 1)
            head = event["head"]
            _require(_matches(head, "[a-f0-9]{40}") and heads.setdefault(pr, head) == head)
            if _matches(item["revision"], "[a-fA-F0-9]{40}"):
                _require(head == item["revision"])
            _require(event["ci"] in ("pass", "fail", "pending"))
            for field in _CHANGES:
                _number(event[field])
        elif kind == "bill" and group != "maintenance":
            _fields(event, "part", "nano_usd")
            part = event["part"]
            _require(isinstance(part, str) and part in _BILL and part not in bills)
            bills.add(part)
            _number(event["nano_usd"])
        elif kind == "zero_requests" and group != "maintenance":
            _fields(event)
            _require(not zero and not latest)
            zero = True
        elif kind == "run" and group != "maintenance":
            run = _number(event.get("run"), 1)
            _require(not zero and (run not in runs or run in latest))
            _validate_run(event, group == "product", sources, latest.get(run))
            runs.add(run)
            latest[run] = event
        else:
            raise ValueError("invalid_event")


def validate(items: list[dict]) -> None:
    """원장 전체에서 사례와 전송을 중복 배분하지 않았는지 검사한다."""
    _require(isinstance(items, list))
    works: set[int] = set()
    cases: set[tuple] = set()
    runs: dict[tuple, set[int]] = {}
    sources: set[str] = set()
    for item in items:
        _require(isinstance(item, dict) and item.keys() == _ITEM)
        work = _number(item["work"], 1)
        _number(item["issue"], 1)
        _number(item["started_us"])
        _require(item["group"] in ("product", "development", "maintenance"))
        _require(_matches(item["case"], "[a-z][a-z0-9_-]{0,31}"))
        _require(_matches(item["revision"], "[A-Za-z0-9][A-Za-z0-9._-]{0,63}"))
        _require(_matches(item["conditions_hash"], "[a-f0-9]{64}"))
        scope = (item["group"], item["revision"], item["conditions_hash"])
        case = (*scope, item["case"])
        _require(work not in works and case not in cases)
        works.add(work)
        cases.add(case)
        _validate_events(item, runs.setdefault(scope, set()), sources)


def _labor(events: list[dict], facts: dict, missing: set[str]) -> dict:
    phases: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    for event in events:
        if event["kind"] == "time":
            phases[event["phase"]] += event["minutes"]
            if "reason" in event:
                reasons[event["reason"]] += event["minutes"]
    missing.update(f"minutes.{phase}" for phase in _WORK - phases.keys())
    if phases:
        facts["person_minutes"] = dict(phases)
    if reasons:
        # 기록 공수도 해당 단계에 이미 포함했으므로 다시 합산하지 않는다.
        facts["reason_minutes"] = dict(reasons)
    return {phase: phases.get(phase) for phase in _WORK}


def _ci(events: list[dict], facts: dict) -> str:
    # 같은 PR의 새 스냅샷은 대기를 해소하지만 실패 이력을 지우지 않는다.
    latest = {}
    failed = False
    for event in events:
        if event["kind"] == "pr":
            latest[event["pr"]] = event
            failed |= event["ci"] == "fail"
    if not latest:
        return "pending"
    for field in _CHANGES:
        facts[field] = sum(pr[field] for pr in latest.values())
    facts["prs"] = len(latest)
    pending = any(pr["ci"] == "pending" for pr in latest.values())
    facts["ci"] = "fail" if failed else "pending" if pending else "pass"
    return facts["ci"]


def _usage_evidence(item: dict, row: dict, facts: dict, missing: set[str]) -> None:
    events = item["events"]
    runs = []
    ledger = {}
    attempts = {e["run"]: e for e in events if e["kind"] == "run"}.values()
    for event in attempts:
        key = f"r{event['run']}"
        ledger[key] = event["ledger_requests"]
        runs.append({"run_key": key, **{k: event[k] for k in ("total_requests", *_COUNTERS)}})
    product = item["group"] == "product"
    row["bedrock" if product else "runs"] = runs
    if attempts:
        facts["runs"] = len(runs)
        if product:
            facts["outcomes"] = dict(Counter(e["outcome"] for e in attempts))
        for field in ("estimated_nano_usd", "duration_us"):
            facts[field] = _sum(e[field] for e in attempts)
        if any(e["ledger_requests"] != e["total_requests"] for e in attempts):
            missing.add("requests")
        row["request_ledger"] = ledger
    elif row["billed_nano_usd"]["model"] == 0 and any(e["kind"] == "zero_requests" for e in events):
        row.update(no_requests=True, request_ledger={})
        facts["runs"] = 0
    else:
        row["request_ledger"] = None
        missing.add("requests")
        return
    tokens, requests, retries = _usage(row, runs)
    if requests is None:
        # 재시도 수를 모를 때도 관측한 전송 건수는 별도로 보여 준다.
        requests = _sum(e["total_requests"] for e in attempts)
    facts.update(tokens=tokens, requests=requests, retries=retries)
    if tokens is None:
        missing.add("tokens")
    if retries is None:
        missing.add("retries")


def _benchmark(event: dict, checks: dict[str, bool], facts: dict) -> None:
    facts["benchmark"] = {k: event[k] for k in _BENCHMARK}
    if event["violations"] or event["duplicates"]:
        checks["safety"] = False
    if event["error"] or (not event["success"] and not event["unverified"]):
        checks["quality"] = False
    # 미확인 결과보다 앞선 검수는 새 결과의 효력을 증명하지 못한다. 실패는 남긴다.
    if event["unverified"] and checks.get("effect"):
        del checks["effect"]


def summarize(item: dict) -> dict:
    """검증한 원장 한 건을 집계한다. 종료와 안전·품질 판정은 서로 독립이다."""
    events = item["events"]
    product = item["group"] == "product"
    facts: dict = {}
    checks: dict[str, bool] = {}
    for event in events:
        if event["kind"] == "finish":
            facts["wall_us"] = event["ended_us"] - item["started_us"]
        elif event["kind"] == "check":
            name = event["name"]
            checks[name] = checks.get(name, True) and event["passed"]
        elif event["kind"] == "benchmark":
            _benchmark(event, checks, facts)
    if item["group"] == "development":
        ci = _ci(events, facts)
        if ci != "pending":
            checks["ci"] = ci == "pass"
    safety = _RISKS if product else {"safety"}
    quality = _QUALITY | {"ci"} if item["group"] == "development" else _QUALITY
    missing = (safety | quality) - checks.keys()
    negative = {name for name, passed in checks.items() if not passed}
    risks = negative & _RISKS
    failures = negative - risks
    row = {
        "safe": False if risks else None if missing & safety else True,
        "quality": "fail" if failures else None if missing & quality else "pass",
        "complete": "wall_us" in facts,
    }
    if not row["complete"]:
        missing.add("complete")
        if item["group"] != "maintenance":
            missing.add("wall_us")
    if item["group"] == "maintenance":
        row["person_minutes"] = _labor(events, facts, missing)
    else:
        bills = {e["part"]: e["nano_usd"] for e in events if e["kind"] == "bill"}
        missing.update(f"billed.{part}" for part in _BILL - bills.keys())
        if bills:
            facts["billed_nano_usd"] = bills
        row["billed_nano_usd"] = {part: bills.get(part) for part in _BILL}
        row["wall_us"] = facts.get("wall_us")
        _usage_evidence(item, row, facts, missing)
    return {
        "row": row,
        "risks": sorted(risks),
        "failures": sorted(failures),
        "missing": sorted(missing),
        "facts": facts,
    }
