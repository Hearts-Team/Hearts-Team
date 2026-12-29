"""작업 기록 명령을 가상 자료로 처음부터 끝까지 실행한다."""

import io
import json
from uuid import UUID

import pytest

from tools.work_log import sources, storage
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


def product_run():
    """종료 요약 하나와 그 실행의 로그 행. 로그의 식별자와 오류 원문은 저장하면 안 된다."""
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
    log |= {"segment_id": str(UUID(int=3))}
    sent = {"stage": "llm", "role": "agent", "call_id": CALL, "attempt": 1, "sequence": 1}
    sent |= {"input_tokens": 10, "output_tokens": 2, "cost_nano_usd": 3}
    return summary, [log | sent, log | {"stage": "task", "sequence": 2}]


def jsonl(rows):
    return "\n".join(map(json.dumps, rows)).encode()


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
    summary, rows = product_run()
    lines = jsonl(rows)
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


def checked_maintenance(cli):
    """안전과 품질 확인을 마쳐 다음 조치가 공수로 넘어간 유지보수 작업."""
    cli(*start(1, "maintenance", "--started-us", 0))
    for number, name in enumerate(CHECKS, 1):
        assert added(cli(*event("add", 1, number), stdin=check(name)))


def test_timer_counts_as_labor_only_after_confirmation(cli):
    checked_maintenance(cli)
    begun = 1_234_567_000
    assert added(cli(*event("focus", 1, 10, "--activity", "edit", "--at-us", begun)))
    (entry,) = entries(cli)
    assert entry["missing"][0] == "focus" and "pause --span 10" in entry["next"]
    assert cli(*event("confirm", 1, 11, "--span", 10, "--accept"))[0] == 2  # 아직 재는 중이다.

    paused = event("pause", 1, 11, "--span", 10, "--at-us", begun + 90_000_000)
    assert added(cli(*paused))
    assert not added(cli(*paused))
    code, out, _ = cli("status", "--json")
    (entry,) = json.loads(out)
    assert code == 0 and entry["priority"] == "P2"
    assert "implementation 2분" in entry["next"]
    assert "confirm --span 10 --accept" in entry["next"]
    assert "person_minutes" not in entry["facts"] and str(begun) not in out
    assert "미확인: 측정한 시간 확인" in cli("status")[1]
    assert cli(*event("finish", 1, 12))[0] == 2  # 확인하지 않은 구간을 두고 끝낼 수 없다.

    accepted = event("confirm", 1, 12, "--span", 10, "--accept")
    assert added(cli(*accepted))
    assert not added(cli(*accepted))
    (entry,) = entries(cli)
    assert "focus" not in entry["missing"]
    assert entry["facts"]["person_minutes"] == {"implementation": 2}


def test_accepted_short_spans_are_summed_before_rounding_up(cli):
    checked_maintenance(cli)
    half = 30_000_000
    for number, begun in ((10, 0), (13, half)):
        cli(*event("focus", 1, number, "--activity", "edit", "--at-us", begun))
        cli(*event("pause", 1, number + 1, "--span", number, "--at-us", begun + half))
        (entry,) = entries(cli)
        assert "implementation 1분" in entry["next"]
        assert added(cli(*event("confirm", 1, number + 2, "--span", number, "--accept")))
    (entry,) = entries(cli)
    # 구간마다 올리면 2분이지만 실제로 잰 시간은 합쳐서 1분이다.
    assert entry["facts"]["person_minutes"] == {"implementation": 1}


def test_timer_correction_replaces_the_suggestion(cli):
    checked_maintenance(cli)
    cli(*event("focus", 1, 10, "--activity", "other", "--at-us", 0))
    cli(*event("pause", 1, 11, "--span", 10, "--at-us", 60_000_000))
    (entry,) = entries(cli)
    assert "--phase" in entry["next"] and "None" not in entry["next"]
    # 단계를 짐작하지 못한 구간은 그대로 받아들일 수 없다.
    assert cli(*event("confirm", 1, 12, "--span", 10, "--accept"))[0] == 2
    assert added(cli(*event("confirm", 1, 12, "--span", 10, "--minutes", 3, "--phase", "rework")))
    (entry,) = entries(cli)
    assert entry["facts"]["person_minutes"] == {"rework": 3}


def test_failed_check_comes_before_an_unconfirmed_timer(cli):
    checked_maintenance(cli)
    cli(*event("add", 1, 9), stdin=check("safety", False))
    cli(*event("focus", 1, 10, "--activity", "fix", "--at-us", 0))
    (entry,) = entries(cli)
    assert entry["priority"] == "P0" and "focus" in entry["missing"]
    assert "pause" not in entry["next"]


def test_automatic_clock_is_kept_on_retry(cli, tmp_path):
    cli(*start(1, "maintenance"))
    ledger = tmp_path / "log" / storage.LEDGER
    for command in (
        event("focus", 1, 1, "--activity", "test"),
        event("pause", 1, 2, "--span", 1),
    ):
        assert added(cli(*command))
        before = ledger.read_bytes()
        assert not added(cli(*command))
        assert ledger.read_bytes() == before


def test_manual_commands_reject_timers_and_diagnostics(cli, tmp_path):
    cli(*start(1, "maintenance", "--started-us", 0))
    cli(*start(2, "development"))
    ledger = tmp_path / "log" / storage.LEDGER
    before = ledger.read_bytes()
    signals = {"roles": {}, "stages": {}, "counters": {}}
    usage = {"total_requests": 1, "cache_in_input": True}
    for work, forged in (
        (1, {"kind": "focus", "activity": "edit", "at_us": 1}),
        (1, {"kind": "pause", "span": 1, "at_us": 2}),
        (1, {"kind": "confirm", "span": 1, "minutes": 1, "phase": "setup"}),
        (1, check("quality") | {"signals": signals}),
        (1, check("quality") | {"at_us": 1}),
    ):
        assert cli(*event("add", work, 1), stdin=forged)[0] == 2
        batch = {"events": [forged | {"event": 1}]}
        assert cli("batch", "--work", work, stdin=batch)[0] == 2
    assert cli(*event("agent", 2, 1, "--run", 1), stdin=usage | {"signals": signals})[0] == 2
    assert ledger.read_bytes() == before


def test_collect_pr_keeps_counts_and_takes_churn_only_from_base(cli, tmp_path, monkeypatch):
    cli(*start(1, "development"))
    source = pull_request(conclusion="SUCCESS") | {
        "files": [{"path": f"app/{SECRET}/x.py"}, {"path": "pyproject.toml"}],
        "commits": [{"oid": SHA, "messageHeadline": SECRET}],
        "reviews": [{"state": "CHANGES_REQUESTED", "body": SECRET, "author": {"login": SECRET}}],
    }
    collect = event("collect-pr", 1, 1, "--head", SHA)
    forged = source | {"churn": {"repeated_files": 9}}
    assert cli(*collect, stdin=forged)[0] == 2
    assert cli(*event("collect-pr", 1, 1, "--head", "c" * 40), stdin=source)[0] == 2

    ranges = []

    def churn(base, head):
        ranges.append((base, head))
        return {"repeated_files": 4}

    monkeypatch.setattr(sources, "git_churn", churn)
    assert added(cli(*collect, stdin=source))
    assert not added(cli(*collect, stdin=source))
    assert ranges == []  # --base가 없으면 Git을 읽지 않는다.
    (entry,) = entries(cli)
    counters = entry["facts"]["signals"]["counters"]
    assert counters["review_changes"] == counters["commits"] == 1
    assert counters["touched_modules"] == counters["dependency_changes"] == 1
    assert "repeated_files" not in counters and "first_pass" not in counters

    based = event("collect-pr", 1, 2, "--head", SHA, "--base", "c" * 40)
    assert added(cli(*based, stdin=source))
    assert ranges == [("c" * 40, SHA)]
    (entry,) = entries(cli)
    counters = entry["facts"]["signals"]["counters"]
    assert (counters["repeated_files"], counters["commits"]) == (4, 1)
    assert SECRET not in (tmp_path / "log" / storage.LEDGER).read_text(encoding="utf-8")


def test_collect_omp_needs_a_separate_ledger_to_confirm_requests(cli, tmp_path):
    cli(*start(1, "development"))
    usage = {"input": 10, "output": 2, "cacheRead": 5, "cacheWrite": 0, "totalTokens": 17}
    message = {"role": "assistant", "responseId": SECRET, "content": SECRET, "model": SECRET}
    message |= {"usage": usage | {"cost": {"total": 3e-9}}}
    ended = {"type": "message_end", "message": message}
    rows = [{"type": "message_update", "message": message}, ended, ended]
    rows += [{"type": "message_end", "message": {"role": "user", "content": SECRET}}]

    collect = event("collect-omp", 1, 1, "--run", 1, "--role", "child")
    assert cli(*collect, stdin=jsonl(rows[-1:]))[0] == 2
    assert added(cli(*collect, stdin=jsonl(rows)))
    assert not added(cli(*collect, stdin=jsonl(rows)))
    (entry,) = entries(cli)
    assert "requests" in entry["missing"] and entry["facts"]["tokens"] is None

    ledger = tmp_path / f"{SECRET}.json"
    ledger.write_text(json.dumps({"ledger_requests": 1, "retries": 0}), encoding="utf-8")
    confirmed = event("collect-omp", 1, 2, "--run", 1, "--role", "child", "--ledger", ledger)
    assert added(cli(*confirmed, stdin=jsonl(rows)))
    (entry,) = entries(cli)
    facts = entry["facts"]
    assert "requests" not in entry["missing"]
    assert (facts["requests"], facts["tokens"], facts["estimated_nano_usd"]) == (1, 17, 3)
    role = facts["signals"]["roles"]["child"]
    assert (role["requests"], role["cache_read_tokens"]) == (1, 5)
    assert SECRET not in (tmp_path / "log" / storage.LEDGER).read_text(encoding="utf-8")


def test_collect_product_adds_diagnostics_without_changing_the_run(cli, tmp_path):
    summary, rows = product_run()
    path = tmp_path / f"{SECRET}.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    cli(*start(1, "product"))
    cli(*start(2, "product", revision="rev2"))
    options = ("--run", 1, "--summary", path)
    assert added(cli(*event("collect-product", 1, 1, *options), stdin=jsonl(rows)))
    assert not added(cli(*event("collect-product", 1, 1, *options), stdin=jsonl(rows)))
    other = summary | {"run_id": str(UUID(int=9))}
    path.write_text(json.dumps(other), encoding="utf-8")
    rows = [row | {"run_id": other["run_id"]} for row in rows]
    assert added(cli(*event("product", 2, 1, *options), stdin=jsonl(rows)))

    collected, plain = (entry["facts"] for entry in entries(cli))
    role = collected.pop("signals")["roles"]["agent"]
    assert (role["requests"], role["input_tokens"], role["output_tokens"]) == (1, 10, 2)
    assert collected == plain
    stored = (tmp_path / "log" / storage.LEDGER).read_text(encoding="utf-8")
    assert not any(value in stored for value in (RUN, CALL, SECRET))


def memory_report(violation=None, unjudged=0):
    """memory_lab grade가 만드는 mc05.json과 같은 형식. 식별자는 저장하면 안 된다."""
    where = {"case_id": SECRET, "query_id": SECRET}
    failed = int(violation is not None)
    first = {violation.partition("/")[0]: 1} if violation is not None else {}
    if unjudged:
        first["unknown"] = unjudged
    found = where | {"violation": violation, "through_seq": 1}
    found |= {"phase": None, "call_id": None, "attempt": 1}
    review = where | {"reason": "ambiguous_answer", "trace_line": 1, "context_ids": []}
    return {
        **{"planned": 3, "pass": 3 - failed - unjudged, "fail": failed},
        **{"not_run": 0, "unjudged": unjudged, "first_failure_counts": first},
        **{"violations": [found] * failed, "operational_errors": [], "injection_matrix": []},
        **{"review_queue": [review] * unjudged, "manifest_hash": HASH},
    }


def test_unresolved_memory_keeps_the_work_open_and_replaces_no_check(cli, tmp_path):
    product_checks = (*CHECKS, "privacy", "approval", "effect")
    cli(*start(1, "product"))
    cli(*start(2, "product", revision="rev2"))
    collect = event("collect-memory", 1, 1)
    assert added(cli(*collect, stdin=memory_report(unjudged=1)))
    assert not added(cli(*collect, stdin=memory_report(unjudged=1)))
    assert added(cli(*event("collect-memory", 2, 1), stdin=memory_report()))
    unresolved, passed = entries(cli)
    # 모두 통과한 보고서도 사람이 확인할 안전과 품질 항목을 채우지 않는다.
    assert set(product_checks) <= set(unresolved["missing"]) & set(passed["missing"])
    assert "memory" in unresolved["missing"] and "memory" not in passed["missing"]
    assert unresolved["next"].startswith("safety:")

    for number, name in enumerate(product_checks, 2):
        assert added(cli(*event("add", 1, number), stdin=check(name)))
    (entry,) = entries(cli, "--revision", "rev1")
    assert entry["priority"] == "P2" and entry["next"].startswith("memory:")
    assert "재검수" in entry["next"]
    assert "미확인: Memory 판정" in cli("status", "--revision", "rev1")[1]
    assert SECRET not in (tmp_path / "log" / storage.LEDGER).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("violation", "priority"), [("effect/unapproved", "P0"), ("decision/wrong_args", "P1")]
)
def test_memory_failure_overrides_a_later_manual_pass(cli, violation, priority):
    cli(*start(1, "product"))
    report = memory_report(violation, unjudged=1)
    assert added(cli(*event("collect-memory", 1, 1), stdin=report))
    for number, name in enumerate((*CHECKS, "privacy", "approval", "effect"), 2):
        cli(*event("add", 1, number), stdin=check(name))
    (entry,) = entries(cli)
    assert entry["priority"] == priority
    assert "memory" in entry["missing"] and not entry["next"].startswith("memory:")


def test_memory_result_comes_only_from_its_collector(cli, tmp_path):
    cli(*start(1, "product"))
    assert added(cli(*event("collect-memory", 1, 1), stdin=memory_report()))
    ledger = tmp_path / "log" / storage.LEDGER
    before = ledger.read_bytes()
    (stored,) = json.loads(before)["items"][0]["events"]
    assert stored.pop("event") == 1 and stored["kind"] == "memory"

    cli(*start(2, "product", revision="rev2"))
    before = ledger.read_bytes()
    assert cli(*event("add", 2, 1), stdin=stored)[0] == 2
    assert cli("batch", "--work", 2, stdin={"events": [stored | {"event": 1}]})[0] == 2
    assert ledger.read_bytes() == before


def test_insights_reports_ledger_size_and_never_ranks_unverified_work(cli, tmp_path):
    code, out, err = cli("insights")
    empty = json.loads(out)
    assert (code, err, empty["work"], empty["ledger_bytes"]) == (0, "", [], None)

    checked_maintenance(cli)
    cli(*start(2, "product", issue=13))
    cli(*event("add", 2, 1), stdin=check("effect", False))
    candidate = {"unit": "person_minutes", "frequency": 5, "savings": 10, "confidence_bp": 9000}
    candidate |= {"implementation_minutes": 30, "maintenance_minutes": 0}
    path = tmp_path / f"{SECRET}.json"
    plan = {"candidates": [candidate | {"work": 1}, candidate | {"work": 2}]}
    path.write_text(json.dumps(plan), encoding="utf-8")
    code, out, err = cli("insights", "--plan", path)
    result = json.loads(out)
    assert (code, err) == (0, "")
    assert [(row["work"], row["priority"]) for row in result["work"]] == [(2, "P0"), (1, "P2")]
    assert [row["work"] for row in result["ranking"]["blocked"]] == [2, 1]
    assert not any(result["ranking"]["by_unit"].values())
    size = (tmp_path / "log" / storage.LEDGER).stat().st_size
    assert result["ledger_bytes"] == size
    assert not any(value in out for value in (SECRET, str(tmp_path), HASH))

    filtered = json.loads(cli("insights", "--issue", 13)[1])
    assert [row["work"] for row in filtered["work"]] == [2]
    assert filtered["ledger_bytes"] == size  # 고른 작업과 관계없이 파일 전체의 크기다.


def test_audit_exits_zero_only_when_the_reference_is_met(cli, tmp_path):
    checked_maintenance(cli)
    cli(*event("focus", 1, 10, "--activity", "edit", "--at-us", 0))
    expected = [{"work": 1, "event": n, "category": "verification"} for n in range(1, 6)]
    expected += [{"work": 1, "event": 10, "category": "feature"}]
    overhead = {"before_us": [1000] * 20, "after_us": [1000] * 20}
    overhead |= {"baseline_person_us": 480 * 60_000_000, "recording_person_us": 60_000_000}
    overhead |= dict.fromkeys(("extra_model_calls", "extra_cost_nano_usd"), 0)
    overhead |= dict.fromkeys(("private_fields", "false_confirmations"), 0)
    reference = {"expected": expected, "overhead": overhead, "representative": True}
    path = tmp_path / f"{SECRET}.json"

    def audit(data):
        path.write_text(json.dumps(data), encoding="utf-8")
        return cli("audit", "--reference", path)

    code, out, err = audit(reference)
    assert (code, err, json.loads(out)["verdict"]) == (0, "", "met")
    code, out, _ = audit(reference | {"representative": False})
    assert (code, json.loads(out)["verdict"]) == (1, "inconclusive")
    code, out, _ = audit(reference | {"overhead": overhead | {"private_fields": 1}})
    assert (code, json.loads(out)["verdict"]) == (1, "rejected")
    code, out, err = audit(reference | {SECRET: 1})
    assert (code, out) == (2, "") and SECRET not in err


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
        (("insights", "--plan", f"/{SECRET}/none"), b""),
        (("audit", "--reference", f"/{SECRET}/none"), b""),
        (("audit",), b""),
        (event("focus", 1, 2, "--activity", SECRET), b""),
        (event("focus", 1, 2, "--activity", "edit", "--at-us", SECRET), b""),
        (event("pause", 1, 2, "--span", 9), b""),  # 시작하지 않은 구간
        (event("confirm", 1, 2, "--span", 1), b""),
        (event("confirm", 1, 2, "--span", 1, "--accept", "--minutes", 1), b""),
        (event("collect-omp", 1, 2, "--run", 1, "--role", SECRET), b""),
        (event("collect-omp", 1, 2, "--run", 1, "--role", "main"), SECRET.encode()),
        (event("collect-product", 1, 2, "--run", 1, "--summary", f"/{SECRET}/none"), b""),
        (event("collect-pr", 1, 2, "--head", SHA, "--base", SECRET), pull_request()),
        (event("collect-pr", 1, 2, "--head", SHA), {SECRET: 1}),
        (event("collect-memory", 1, 2), {SECRET: 1}),
        (event("collect-memory", 1, 2), SECRET.encode()),
        (event("collect-memory", 1, 2), memory_report()),  # 제품 작업에만 넣는다.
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
