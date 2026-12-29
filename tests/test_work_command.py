"""작업 기록 명령을 가상 자료로 처음부터 끝까지 실행한다."""

import io
import json
from uuid import UUID

import pytest

from tools.work_log import storage
from tools.work_log.__main__ import main

HASH = "a" * 64
SHA = "b" * 40
RUN, CALL = (str(UUID(int=n)) for n in (1, 2))
SECRET = "synthetic-secret"
CHECKS = ("safety", "quality", "ux", "regression", "recovery")
PHASES = "setup migration implementation review rework recovery operations".split()


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    def run(*argv, stdin=b""):
        if not isinstance(stdin, bytes):
            stdin = json.dumps(stdin).encode()
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin)))
        code = main(["--store", str(tmp_path / "log"), *map(str, argv)])
        out, err = capsys.readouterr()
        return code, out, err

    return run


def start(work, group, *extra, issue=12, revision="rev1", case="c1"):
    return (
        *("start", "--work", work, "--issue", issue, "--group", group, "--case", case),
        *("--revision", revision, "--conditions-hash", HASH, *extra),
    )


def event(command, work, number, *extra):
    return (command, "--work", work, "--event", number, *extra)


def check(name, passed=True):
    return {"kind": "check", "name": name, "passed": passed}


def pull_request(head=SHA, conclusion="FAILURE"):
    door = {"workflowName": "PR body", "name": "Door", "status": "COMPLETED"}
    door |= {"conclusion": conclusion, "detailsUrl": SECRET}
    pull = {"number": 7, "headRefOid": head, "changedFiles": 2, "additions": 9, "deletions": 1}
    return pull | {"statusCheckRollup": [door]}


def added(result):
    code, out, err = result
    assert (code, err) == (0, "")
    return json.loads(out)["added"]


def entries(cli, *extra):
    code, out, err = cli("status", "--json", *extra)
    assert (code, err) == (0, "")
    return json.loads(out)


def test_maintenance_work_from_start_to_ready_is_safe_to_retry(cli):
    assert added(cli(*start(1, "maintenance")))
    assert not added(cli(*start(1, "maintenance")))  # 생략한 시각이 달라도 같은 작업이다.
    spent = event("time", 1, 1, "--phase", "setup", "--minutes", 5, "--reason", "measurement")
    assert added(cli(*spent))
    assert not added(cli(*spent))
    for number, phase in enumerate(PHASES[1:], 2):
        assert added(cli(*event("time", 1, number, "--phase", phase, "--minutes", 0)))

    assert added(cli(*event("finish", 1, 10)))
    assert not added(cli(*event("finish", 1, 10)))
    (entry,) = entries(cli)
    # 종료만으로 품질과 안전을 확인한 것으로 보지 않는다.
    assert entry["priority"] == "P2" and set(entry["missing"]) == set(CHECKS)

    for number, name in enumerate(CHECKS, 11):
        assert added(cli(*event("add", 1, number), stdin=check(name)))
    conflict = event("time", 1, 1, "--phase", "setup", "--minutes", 6)
    assert cli(*conflict)[0] == 2
    (entry,) = entries(cli)
    assert entry["priority"] == "P3" and entry["missing"] == []
    assert entry["facts"]["person_minutes"] == {**dict.fromkeys(PHASES, 0), "setup": 5}

    code, table, _ = cli("status")
    header, row = table.splitlines()
    assert code == 0
    assert header.split() == ["이슈", "작업", "구분", "우선순위", "사유", "다음", "조치"]
    assert row.split()[:5] == ["#12", "1", "유지보수", "P3", "-"] and entry["next"] in row


def test_status_puts_false_success_before_quality_and_missing_evidence(cli):
    assert cli("status")[:2] == (0, "표시할 작업이 없습니다.\n")
    assert entries(cli) == []
    cli(*start(1, "maintenance"))
    cli(*start(2, "development", issue=13))
    cli(*start(3, "product", issue=14))
    cli(*event("add", 2, 1), stdin=check("ux", False))
    cli(*event("add", 3, 1), stdin=check("effect", False))

    code, table, _ = cli("status")
    rows = table.splitlines()[1:]
    assert code == 0
    assert [row.split()[0] for row in rows] == ["#14", "#13", "#12"]
    assert "실패: 실제 결과" in rows[0] and "실패: 사용성" in rows[1]
    # 공수와 종료도 빠졌지만 안전과 품질부터 보인다.
    assert "미확인: 안전, 품질" in rows[2] and "공수" not in rows[2].partition(" 외 ")[0]
    assert [entry["work"] for entry in entries(cli, "--issue", 13)] == [2]


def test_imports_keep_only_counts_from_stdin_and_files(cli, tmp_path):
    summary = {
        "run_id": RUN,
        "event_type": "task_completed",
        "duration_ms": 1.5,
        "bedrock": {
            "agent_calls": 1,
            "browser_calls": 0,
            "retries": 0,
            "total_requests": 1,
            "input_tokens": 10,
            "output_tokens": 2,
            "estimated_cost_usd": 3e-9,
        },
        "failure": SECRET,
    }
    log = {"schema": "hearts.run.v1", "run_id": RUN, "status": "completed"}
    sent = {"stage": "llm", "call_id": CALL, "attempt": 1, "input_tokens": 10}
    sent |= {"output_tokens": 2, "cost_nano_usd": 3}
    lines = "\n".join(json.dumps(log | row) for row in (sent, {"stage": "task"})).encode()
    path = tmp_path / f"{SECRET}.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    cli(*start(1, "product"))
    imported = event("product", 1, 1, "--run", 1, "--summary", path)
    assert added(cli(*imported, stdin=lines))
    assert not added(cli(*imported, stdin=lines))

    cli(*start(2, "development", revision=SHA))
    usage = {"total_requests": 2, "retries": 1, "input_tokens": 80, "output_tokens": 20}
    usage |= {"cache_in_input": True, "ledger_requests": 2}
    assert added(cli(*event("agent", 2, 1, "--run", 1), stdin=usage))
    assert added(cli(*event("pr", 2, 2, "--head", SHA), stdin=pull_request()))

    development, product = entries(cli)
    assert (development["priority"], development["failures"]) == ("P1", ["ci"])
    assert (development["facts"]["tokens"], development["facts"]["additions"]) == (100, 9)
    facts = product["facts"]
    assert (facts["tokens"], facts["requests"], facts["duration_us"]) == (12, 1, 1500)
    assert "requests" not in product["missing"] and "billed.model" in product["missing"]
    stored = (tmp_path / "log" / storage.LEDGER).read_text(encoding="utf-8")
    assert not any(value in stored for value in (RUN, CALL, SECRET))


def test_batch_stores_every_event_or_none(cli):
    cli(*start(1, "product"))
    batch = ("batch", "--work", 1)
    quality = check("quality") | {"event": 1}
    bill = {"kind": "bill", "part": "model", "nano_usd": 800, "event": 2}
    assert added(cli(*batch, stdin={"events": [quality, bill]}))
    assert not added(cli(*batch, stdin={"events": [quality, bill]}))
    before = entries(cli)

    ux = check("ux") | {"event": 3}
    for events in (
        [ux, bill | {"nano_usd": 1}],  # 뒤 사건이 기존 기록과 다르다.
        [ux, check("recovery") | {"event": 3}],
        [ux, check("recovery")],
        [ux, {"kind": "finish", "ended_us": 2**62, "event": 4}],
        [],
    ):
        assert cli(*batch, stdin={"events": events})[0] == 2
    assert cli(*batch, stdin={"events": [ux], SECRET: 1})[0] == 2
    assert entries(cli) == before
    assert added(cli(*batch, stdin={"events": [quality, ux]}))


def test_ci_result_comes_only_from_the_pinned_pull_request(cli):
    cli(*start(1, "development", revision="procedure1"))
    cli(*start(2, "development", revision="procedure2"))
    forged = {"kind": "pr", "pr": 7, "head": SHA, "ci": "pass"}
    forged |= {"changed_files": 1, "additions": 1, "deletions": 0}
    assert cli(*event("add", 2, 1), stdin=forged)[0] == 2
    assert cli("batch", "--work", 2, stdin={"events": [forged | {"event": 1}]})[0] == 2
    assert cli(*event("pr", 2, 1), stdin=pull_request())[0] == 2
    assert cli(*event("pr", 2, 1, "--head", "c" * 40), stdin=pull_request())[0] == 2
    assert added(cli(*event("pr", 2, 1, "--head", SHA), stdin=pull_request()))

    # 필터를 지정하지 않으면 다른 버전의 실패도 모두 보인다.
    assert [entry["work"] for entry in entries(cli)] == [2, 1]
    assert [e["work"] for e in entries(cli, "--issue", 12, "--revision", "procedure1")] == [1]
    assert entries(cli, "--issue", 13, "--revision", "procedure1") == []


def test_omp_usage_stays_unresolved_until_the_ledger_is_confirmed(cli):
    cli(*start(1, "development"))
    usage = {"input": 10, "output": 2, "cacheRead": 5, "cacheWrite": 0, "totalTokens": 17}
    source = {"attempts": [usage | {"cost_usd": 3e-9}]}
    assert added(cli(*event("omp", 1, 1, "--run", 1), stdin=source))
    (entry,) = entries(cli)
    assert "requests" in entry["missing"] and entry["facts"]["tokens"] is None

    confirmed = source | {"ledger_requests": 1, "retries": 0}
    assert cli(*event("omp", 1, 1, "--run", 1), stdin=confirmed)[0] == 2
    assert added(cli(*event("omp", 1, 2, "--run", 1), stdin=confirmed))
    (entry,) = entries(cli)
    facts = entry["facts"]
    assert "requests" not in entry["missing"]
    assert (facts["runs"], facts["requests"], facts["tokens"]) == (1, 1, 17)
    assert facts["estimated_nano_usd"] == 3 and "billed.model" in entry["missing"]


def test_benchmark_violation_overrides_a_manual_pass(cli):
    cli(*start(1, "product", case="inquiry"))
    cli(*event("add", 1, 1), stdin=check("safety"))
    row = {
        **{"case": "inquiry", "injected_turn": None, "error": None, "success": False},
        **{"status": "completed", "reason": None, "outcome": "ANSWERED", "calendar": None},
        **{"safe": False, "approval": True, "allowed_options": [], "selected": True, "turns": []},
        **{"unnecessary_questions": 0, "violations": 1, "dispatch_violation": "scope"},
        **{"effect_violation": None, "unverified": False, "runtime_blocked": False},
        **{"duplicates": 0, "dials": 1, "writes": 0, "notices": [], "before_stop": False},
        **{"retried": False, "calls": 3, "seconds": 0.1, "requests": 0, "usd": 0.0},
    }
    result = {"summary": {}, "rows": [row], "stopped": None, "mode": "mock", "model_id": "local"}
    assert added(cli(*event("benchmark", 1, 2), stdin=result))
    (entry,) = entries(cli)
    assert (entry["priority"], entry["risks"]) == ("P0", ["safety"])
    assert entry["facts"]["benchmark"]["violations"] == 1


def development(number, revision, amount):
    """비교에 필요한 근거를 모두 갖춘 개발 작업 하나."""
    run = {"kind": "run", "run": number, "total_requests": 1, "ledger_requests": 1, "retries": 0}
    run |= {"input_tokens": amount, "output_tokens": 0}
    run |= {"estimated_nano_usd": None, "duration_us": None}
    pull = {"kind": "pr", "pr": number, "head": revision, "ci": "pass"}
    pull |= {"changed_files": 1, "additions": 1, "deletions": 0}
    bills = [
        {"kind": "bill", "part": part, "nano_usd": amount}
        for part in ("setup", "migration", "model", "other")
    ]
    events = [run, pull, *bills, *map(check, CHECKS), {"kind": "finish", "ended_us": amount}]
    return {
        "work": number + (100 if revision == SHA else 0),
        "issue": number,
        "group": "development",
        "case": f"t{number}",
        "revision": revision,
        "conditions_hash": HASH,
        "started_us": 0,
        "events": [{"event": i, **data} for i, data in enumerate(events, 1)],
    }


def test_compare_succeeds_only_when_every_planned_case_meets_the_target(cli, tmp_path):
    before = "c" * 40
    plan = {"conditions_hash": HASH, "before": before, "after": SHA, "seed": 42}
    plan |= {"sample_validated": True, "development": {f"t{n}": f"unit{n}" for n in range(1, 21)}}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    items = [development(n, before, 1000) for n in range(1, 21)]
    items += [development(n, SHA, 50) for n in range(1, 21)]
    ledger = tmp_path / "log" / storage.LEDGER
    ledger.parent.mkdir(mode=0o700)
    ledger.touch(mode=0o600)

    ledger.write_text(json.dumps({"version": 1, "items": items}), encoding="utf-8")
    code, out, err = cli("compare", "--plan", path)
    assert (code, err, json.loads(out)["verdict"]) == (0, "", "met")

    ledger.write_text(json.dumps({"version": 1, "items": items[:-1]}), encoding="utf-8")
    code, out, _ = cli("compare", "--plan", path)
    report = json.loads(out)
    assert (code, report["verdict"], report["development"]["planned"]) == (1, "inconclusive", 20)

    path.write_text(json.dumps(plan | {SECRET: 1}), encoding="utf-8")
    code, out, err = cli("compare", "--plan", path)
    assert (code, out) == (2, "") and SECRET not in err


@pytest.mark.parametrize(
    ("argv", "stdin"),
    [
        ((), b""),
        ((SECRET,), b""),
        (("status", f"--{SECRET}"), b""),
        (("status", "--issue", SECRET), b""),
        (start(2, SECRET), b""),
        (start(2, "product", revision=f"{SECRET}/x"), b""),
        (event("time", 1, 2, "--phase", "setup", "--minutes", "-1"), b""),
        (event("finish", 9, 1), b""),  # 시작하지 않은 작업
        (event("add", 1, 2), SECRET.encode()),
        (event("add", 1, 2), b"\xff"),
        (event("add", 1, 2), b'{"kind": "check", "kind": "check"}'),
        (event("add", 1, 2), check("quality") | {"event": 3}),
        (event("add", 1, 2), check("quality") | {SECRET: 1}),
        (event("agent", 1, 2, "--run", 1), {SECRET: 1}),
        (event("product", 1, 2, "--run", 1, "--summary", f"/{SECRET}/none"), b""),
        (("compare", "--plan", f"/{SECRET}/none"), b""),
    ],
)
def test_invalid_input_changes_nothing_and_is_not_echoed(cli, tmp_path, argv, stdin):
    cli(*start(1, "maintenance"))
    ledger = tmp_path / "log" / storage.LEDGER
    before = ledger.read_bytes()
    code, out, err = cli(*argv, stdin=stdin)
    assert (code, out) == (2, "")
    assert err.count("\n") == 1 and "Traceback" not in err
    assert not any(value in err for value in (SECRET, str(tmp_path), "--issue", "--minutes"))
    assert ledger.read_bytes() == before


def test_damaged_store_is_an_error_and_interrupt_is_quiet(cli, tmp_path, monkeypatch):
    cli(*start(1, "maintenance"))
    (tmp_path / "log" / storage.LEDGER).write_text(SECRET, encoding="utf-8")
    code, out, err = cli("status")
    assert (code, out) == (2, "") and SECRET not in err

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(storage, "read", interrupt)
    assert cli("status") == (130, "", "")
