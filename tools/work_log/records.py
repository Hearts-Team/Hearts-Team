"""허용한 작업 기록만 받고, 확인한 사실과 비교용 수치를 구분한다."""

import re
from collections import Counter

from tools.memory_lab.efficiency import _BILL, _WORK, _count, _sum, _usage
from tools.work_log import focus, memory, signals
from tools.work_log.inputs import _required

_ITEM = {"work", "issue", "group", "case", "revision", "conditions_hash", "started_us", "events"}
_RISKS = {"safety", "approval", "privacy", "effect"}
_QUALITY = {"quality", "ux", "regression", "recovery"}
_REASONS = {"design", "defect", "review", "incident", "measurement"}
_COUNTERS = ("retries", "input_tokens", "output_tokens")
_OPTIONAL_COUNTS = (*_COUNTERS, "ledger_requests", "estimated_nano_usd", "duration_us")
_CHANGES = ("changed_files", "additions", "deletions")
_FLAGS = ("unverified", "success", "error")
_BENCHMARK = ("mode", "violations", "duplicates", *_FLAGS)
_TIMERS = ("focus", "pause", "confirm")
_SIGNALS = frozenset({"signals"})


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("invalid_record")


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _fields(event: dict, *names: str, optional: frozenset[str] = frozenset()) -> None:
    _require(event.keys() - optional == {"event", "kind", *names})


def _validate_run(event: dict, product: bool, sources: set[str], previous: dict | None) -> None:
    extra = ("source_hash", "outcome") if product else ()
    _fields(event, "run", "total_requests", *_OPTIONAL_COUNTS, *extra, optional=_SIGNALS)
    requests = event["total_requests"]
    for field in _OPTIONAL_COUNTS:
        _count(event[field])
    if requests is None:
        # 제품 최종 요약이 없으면 로그로 확인한 최소 전송 수만 남긴다.
        _require(product and all(event[k] is None for k in (*_COUNTERS, "estimated_nano_usd")))
        _required(event["ledger_requests"], 1)
    else:
        _required(requests, 1)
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
    # 수치가 같아도 없던 진단 신호를 처음 붙이는 것은 보충이다. 신호만 바꾸는 것은 아니다.
    improved = "signals" in event and "signals" not in previous
    if previous["total_requests"] is None:
        minimum = previous["ledger_requests"]
        _require(previous["duration_us"] in (None, event["duration_us"]))
        if requests is None:
            observed = event["ledger_requests"]
            _require(observed > minimum or (improved and observed == minimum))
        else:
            _require(event["ledger_requests"] == requests >= minimum)
        return

    # 나중에 확인한 값만 보충한다. 전송 원장의 부족분은 전부 대조한 뒤에만 고친다.
    _require(requests == previous["total_requests"])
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
    finished = zero = benchmark = graded = False
    _require(isinstance(item["events"], list))
    for event in item["events"]:
        _require(isinstance(event, dict))
        key = _required(event.get("event"), 1)
        _require(key not in ids)
        ids.add(key)
        kind = event.get("kind")
        if kind == "finish":
            _fields(event, "ended_us")
            _require(not finished)
            _required(event["ended_us"], item["started_us"])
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
            minutes[phase] += _required(event["minutes"])
            _count(minutes[phase])
        elif kind in _TIMERS and group == "maintenance":
            pass  # 구간의 짝과 겹침은 모든 작업을 읽은 뒤 focus.validate가 검사한다.
        elif kind == "benchmark" and group == "product":
            _fields(event, "case", *_BENCHMARK)
            _require(not benchmark and event["case"] == item["case"])
            _require(event["mode"] in ("mock", "live"))
            _required(event["violations"])
            _required(event["duplicates"])
            _require(all(type(event[k]) is bool for k in _FLAGS))
            benchmark = True
        elif kind == "memory" and group == "product":
            _require(not graded)
            memory.validate(event)
            graded = True
        elif kind == "pr" and group == "development":
            _fields(event, "pr", "head", "ci", *_CHANGES, optional=_SIGNALS)
            pr = _required(event["pr"], 1)
            head = event["head"]
            _require(_matches(head, "[a-f0-9]{40}") and heads.setdefault(pr, head) == head)
            if _matches(item["revision"], "[a-fA-F0-9]{40}"):
                _require(head == item["revision"])
            _require(event["ci"] in ("pass", "fail", "pending"))
            for field in _CHANGES:
                _required(event[field])
            if "signals" in event:
                signals.validate(group, event)
        elif kind == "bill" and group != "maintenance":
            _fields(event, "part", "nano_usd")
            part = event["part"]
            _require(isinstance(part, str) and part in _BILL and part not in bills)
            bills.add(part)
            _required(event["nano_usd"])
        elif kind == "zero_requests" and group != "maintenance":
            _fields(event)
            _require(not zero and not latest)
            zero = True
        elif kind == "run" and group != "maintenance":
            run = _required(event.get("run"), 1)
            _require(not zero and (run not in runs or run in latest))
            _validate_run(event, group == "product", sources, latest.get(run))
            if "signals" in event:
                signals.validate(group, event)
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
        work = _required(item["work"], 1)
        _required(item["issue"], 1)
        _required(item["started_us"])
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
        # 수치마다 정상이어도 합계가 범위를 넘으면 조회할 수 없으므로 저장하기 전에 거부한다.
        signals.summarize(item)
    focus.validate(items)


def required_checks(group: str) -> tuple[set[str], set[str]]:
    """작업 구분별로 반드시 판정해야 하는 안전 항목과 품질 항목이다."""
    safety = _RISKS if group == "product" else {"safety"}
    quality = _QUALITY | {"ci"} if group == "development" else _QUALITY
    return safety, quality


def _labor(item: dict, facts: dict, missing: set[str]) -> dict:
    phases: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    rows = [event for event in item["events"] if event["kind"] == "time"]
    # 타이머를 쓰지 않은 작업의 결과에는 새 항목을 만들지 않는다.
    used = any(event["kind"] in _TIMERS for event in item["events"])
    timer = focus.summary(item) if used else None
    if timer is not None:
        # 0분 확인은 그 구간이 작업이 아니었다는 뜻이다. 단계 전체가 0분이라는 근거는 아니다.
        rows += [span for span in timer["confirmed"] if span["minutes"]]
    for row in rows:
        phases[row["phase"]] += row["minutes"]
        if row.get("reason") is not None:
            reasons[row["reason"]] += row["minutes"]
    missing.update(f"minutes.{phase}" for phase in _WORK - phases.keys())
    if phases:
        facts["person_minutes"] = dict(phases)
    if reasons:
        # 기록 공수도 해당 단계에 이미 포함했으므로 다시 합산하지 않는다.
        facts["reason_minutes"] = dict(reasons)
    if timer is not None:
        facts["focus"] = timer
        if timer["pending"]:
            # 확인하지 않은 구간이 있으면 나머지 단계를 모두 입력했어도 합계를 비교하지 않는다.
            missing.add("focus")
            return dict.fromkeys(_WORK)
    return {phase: phases.get(phase) for phase in _WORK}


def _ci(prs: dict[int, dict], failed: set[int], facts: dict) -> str:
    # 같은 PR의 새 스냅샷은 대기를 해소하지만 실패 이력을 지우지 않는다.
    if not prs:
        return "pending"
    for field in _CHANGES:
        facts[field] = sum(pr[field] for pr in prs.values())
    facts["prs"] = len(prs)
    pending = any(pr["ci"] == "pending" for pr in prs.values())
    facts["ci"] = "fail" if failed else "pending" if pending else "pass"
    return facts["ci"]


def _usage_evidence(
    item: dict, latest: dict[int, dict], row: dict, facts: dict, missing: set[str]
) -> None:
    events = item["events"]
    runs = []
    ledger = {}
    attempts = latest.values()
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
    runs, prs, failed = signals.latest(events)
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
        elif event["kind"] == "memory":
            memory.apply(event, checks, facts)
    if item["group"] == "development":
        ci = _ci(prs, failed, facts)
        if ci != "pending":
            checks["ci"] = ci == "pass"
    safety, quality = required_checks(item["group"])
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
    if "memory" in facts and facts["memory"]["unresolved"]:
        # 종료했어도 판정하지 못한 질의가 남으면 비교하지 않는다. 잰 경과 시간은 그대로 둔다.
        missing.add("memory")
        row["complete"] = False
    if item["group"] == "maintenance":
        row["person_minutes"] = _labor(item, facts, missing)
    else:
        bills = {e["part"]: e["nano_usd"] for e in events if e["kind"] == "bill"}
        missing.update(f"billed.{part}" for part in _BILL - bills.keys())
        if bills:
            facts["billed_nano_usd"] = bills
        row["billed_nano_usd"] = {part: bills.get(part) for part in _BILL}
        row["wall_us"] = facts.get("wall_us")
        _usage_evidence(item, runs, row, facts, missing)
        # 진단 신호는 facts에만 두고 비교 입력인 row에는 넣지 않는다.
        if diagnostics := signals.summarize(item):
            facts["signals"] = diagnostics
    return {
        "row": row,
        "risks": sorted(risks),
        "failures": sorted(failures),
        "missing": sorted(missing),
        "facts": facts,
    }
