"""사건을 전용 PostgreSQL에서 재생하고, 프로세스를 바꿔도 같은 기억을 읽는지 확인한다.

memory_db 시험은 `python -m tools.memory_lab db test -- tests/memory/lab/test_mc03.py`로 실행한다.
"""

import json
import os
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from app.contracts import Context, Scope
from app.memory import conversation, retrieval
from app.runtime import graph
from tests.memory.lab import bundles
from tests.memory.lab.bundles import OPEN, T0, T1, T2, arrivals, case, mail, query, scope, talk, uid
from tools.memory_lab import db, replay
from tools.memory_lab.clock import virtual_clock
from tools.memory_lab.schema import CASES, EVENTS, GOLD, QUERIES, STATES, TraceRow, iter_rows

SECRET = "a" * 48
URL = f"postgresql://hearts_lab:{SECRET}@127.0.0.1:49152/hearts_memory_lab"
ME, OTHER = scope("one"), scope("one", "other-account")


def bundle(root, *cases):
    """(사례, [(사건, 도착 시각)], [질의]). 정답은 재생이 읽지 않으므로 근거 없음으로 둔다."""
    files = {EVENTS: [], QUERIES: [], GOLD: [], CASES: [], STATES: []}
    for case_id, events, queries in cases:
        files[CASES].append(case(case_id, "digest"))
        files[EVENTS] += arrivals(case_id, *events)
        for asked in queries:
            gold, state = bundles.answer(asked, "abstain", {"reason": "secret-gold"})
            files[QUERIES].append(asked)
            files[GOLD].append(gold)
            files[STATES].append(state)
    return bundles.write(root, files)


def report(run):
    found = json.loads((run / "report/mc03.json").read_text())
    return {row["case_id"]: row for row in found["cases"]}


def traces(run, stage):
    return [row for row in iter_rows(run / "observed/trace.jsonl", TraceRow) if row.stage == stage]


def retrieved(run):
    """질의별로 조회한 원본 ID, 키, 값, 순서."""
    return {
        (row.case_id, row.query_id): row.detail.model_extra["rows"]
        for row in traces(run, "retrieve")
    }


# DB 없이 확인하는 규칙


@pytest.mark.parametrize(
    "url",
    [
        "",
        "postgresql://agent:pw@127.0.0.1:5433/agent",
        URL.replace("hearts_memory_lab", "agent"),
        URL.replace("127.0.0.1", "192.0.2.10"),
        URL.replace("127.0.0.1", "localhost"),
        URL + "?host=192.0.2.10",
        URL.replace(":49152", ""),
        URL.replace(":49152", ":x"),
    ],
)
def test_other_addresses_are_refused_before_connecting(monkeypatch, tmp_path, url):
    monkeypatch.setenv(db.TEST_URL, url)
    monkeypatch.setenv(db.TEST_STATE, str(tmp_path))
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("접속했습니다."))
    with pytest.raises(db.LabError, match="시험 전용 DB의 주소가 아니어서") as error:
        replay.replay(tmp_path / "data", tmp_path / "run")
    assert SECRET not in str(error.value)
    assert not (tmp_path / "run").exists()


def test_an_unregistered_port_is_refused_before_connecting(monkeypatch, tmp_path):
    lab = db.Lab("hearts-lab-0123456789ab", SECRET, SECRET, SECRET)
    container = {"NetworkSettings": {"Ports": {"5432/tcp": [{"HostPort": "49153"}]}}}
    monkeypatch.setattr(db, "_load", lambda state: lab)
    monkeypatch.setattr(db, "_inspect", lambda lab: container)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("접속했습니다."))
    with pytest.raises(db.LabError, match="기록한 시험 DB와 달라"), db.connect(tmp_path, URL):
        pass


def test_test_command_fails_on_skips_and_always_removes_the_database(monkeypatch, tmp_path):
    removed = []
    monkeypatch.setattr(db, "_start_disposable", lambda state: URL)
    monkeypatch.setattr(db, "remove", removed.append)
    path = tmp_path / "test_sample.py"
    body = "import pytest\n@pytest.mark.memory_db\ndef test_a(): {}\n"
    for line, code in [("pass", 0), ("pytest.skip()", 1), ("assert 0", 1)]:
        path.write_text(body.format(line))
        assert db.run_tests([str(path)]) == code
    assert db.run_tests([str(tmp_path / "nothing.py")]) != 0
    path.write_text("def test_a(): pass\n")
    assert db.run_tests(["-m", "memory_db", str(path)]) != 0  # 수집한 필수 시험이 없다.
    assert len(removed) == 5 and not any(state.exists() for state in removed)

    def broken(state):
        raise db.LabError("준비 실패")

    monkeypatch.setattr(db, "_start_disposable", broken)
    with pytest.raises(db.LabError):
        db.run_tests([str(path)])
    assert len(removed) == 6


@pytest.fixture
def run_without_db(monkeypatch):
    monkeypatch.setattr(db, "_start_disposable", lambda state: URL)
    monkeypatch.setattr(db, "remove", lambda state: None)
    return db.run_tests


def test_custom_junit_report_does_not_replace_the_db_test_verdict(run_without_db, tmp_path):
    report = tmp_path / "results.xml"
    case = tmp_path / "test_external.py"
    case.write_text("def test_run(): pass\n")
    assert run_without_db([str(case), f"--junitxml={report}"]) == 0
    assert [case.get("name") for case in ET.parse(report).iter("testcase")] == ["test_run"]

    # 이전 성공 보고서가 있어도 이번에 빠진 파일을 놓치지 않는다.
    skipped = tmp_path / "test_skipped.py"
    skipped.write_text("import pytest\npytest.skip('not ready', allow_module_level=True)\n")
    assert run_without_db(["--junit-xml", str(report), str(case), str(skipped)]) == 1
    assert ET.parse(report).find(".//skipped") is not None


@pytest.mark.parametrize("stop", ["os._exit(0)", "pytest.exit('stop', returncode=0)"])
def test_clean_exit_before_pytest_finishes_is_not_a_pass(run_without_db, tmp_path, stop):
    path = tmp_path / "test_interrupted.py"
    path.write_text(f"import os, pytest\ndef test_run(): pass\ndef test_stop(): {stop}\n")
    assert run_without_db([str(path)]) == 1


def test_a_container_replaced_during_an_interrupted_start_can_be_removed(monkeypatch, tmp_path):
    lab = db.Lab("hearts-lab-0123456789ab", SECRET, SECRET, SECRET, "old")
    (tmp_path / "db.json").write_text(json.dumps(lab._asdict()))
    live, downs = ["old"], []

    def docker(*args, **options):
        if args[0] == "context":
            return "unix:///var/run/docker.sock"
        if args[0] == "ps":
            return live[0]
        if args[0] == "inspect":
            binding = {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]}
            container = {
                "Id": live[0],
                "State": {"Running": False},
                "Config": {"Labels": {"com.docker.compose.service": "db"}},
                "Mounts": [{"Name": f"{lab.project}_pgdata"}],
                "HostConfig": {"PortBindings": binding},
            }
            return json.dumps([container])
        if "up" in args:
            live[0] = "new"
            raise KeyboardInterrupt
        downs.append(args[-2:])
        return ""

    monkeypatch.setattr(db, "_docker", docker)
    with pytest.raises(KeyboardInterrupt):
        db.start(tmp_path)
    assert db.remove(tmp_path) and downs == [("down", "--volumes")]


def test_creating_twice_keeps_the_first_record(tmp_path):
    db._create(tmp_path)
    first = (tmp_path / "db.json").read_text()
    with pytest.raises(db.LabError, match="만들고 있습니다"):
        db._create(tmp_path)
    assert (tmp_path / "db.json").read_text() == first


def test_a_stuck_worker_times_out_even_when_it_reads_nothing(monkeypatch, tmp_path):
    code = "import time\nprint('{}', flush=True)\nprint('{}', flush=True)\ntime.sleep(60)"
    monkeypatch.setattr(replay, "WORKER", (sys.executable, "-c", code))
    with open(tmp_path / "log", "w") as log:
        worker = replay.Worker(URL, None, "run", log)
        monkeypatch.setattr(replay, "REPLY_SECONDS", 0.5)
        with pytest.raises(replay.ReplayError, match="worker_timeout"):
            worker.ask({"text": "x" * 1_000_000})
        worker.kill()


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_stopped_test_command_still_removes_the_database(tmp_path, number):
    test = tmp_path / "test_slow.py"
    test.write_text(
        "import pathlib, subprocess, time\n"
        "def test_a():\n"
        "    child = subprocess.Popen(['sleep', '60'])\n"
        f"    pathlib.Path({str(tmp_path / 'started')!r}).write_text(str(child.pid))\n"
        "    time.sleep(60)\n"
    )
    code = (
        "import pathlib, sys\nfrom tools.memory_lab import db\n"
        f"db._start_disposable = lambda state: {URL!r}\n"
        f"db.remove = lambda state: pathlib.Path({str(tmp_path / 'removed')!r}).touch()\n"
        f"db.run_tests([{str(test)!r}])\n"
    )
    process = subprocess.Popen([sys.executable, "-c", code], cwd=db.ROOT)
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "started").exists() or not (tmp_path / "started").read_text():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(number)
        process.send_signal(number)  # 두 번 받아도 정리를 마친다.
        assert process.wait(30) == 128 + number
    finally:
        process.kill()
        process.wait()
    assert (tmp_path / "removed").exists()
    child = Path("/proc") / (tmp_path / "started").read_text() / "stat"
    assert not child.exists() or child.read_text().split()[2] == "Z"


def test_virtual_time_covers_memory_and_the_answer_but_not_real_deadlines():
    at = datetime.fromisoformat("2030-01-01T00:30:00+09:00")
    empty = Context(scope=Scope.model_validate(ME))
    with virtual_clock(at):
        assert conversation.datetime.now(conversation.SEOUL) == at
        assert retrieval.datetime.now(UTC).isoformat() == "2029-12-31T15:30:00+00:00"
        assert "오늘은 2030-01-01입니다" in graph._with_memories("q", empty)
        assert abs(graph.datetime.now(UTC) - datetime.now(UTC)).total_seconds() < 5
    assert "2030-01-01" not in graph._with_memories("q", empty)
    with pytest.raises(ValueError), virtual_clock(datetime(2030, 1, 1)):
        pass


# 전용 PostgreSQL이 필요한 시험


@pytest.fixture
def lab():
    return Path(os.environ[db.TEST_STATE]), os.environ[db.TEST_URL]


def cli(*args):
    command = [sys.executable, "-m", "tools.memory_lab", *map(str, args)]
    return subprocess.run(command, cwd=db.ROOT, capture_output=True, text=True)


@pytest.mark.memory_db
def test_restart_right_after_a_resend_reads_the_same_memories(tmp_path, lab):
    first = talk("A", ME, "저녁은 일찍 먹어")
    same_words = talk("A2", ME, "저녁은 일찍 먹어")
    stranger = talk("B", OTHER, "저녁은 늦게 먹어", T1)
    fixed = talk("D", ME, "이제 저녁은 늦게 먹어", T1)
    late = talk("E", ME, "내일 도착할 정정", T2)
    events = [(first, T0), (first, T0), (stranger, T1), (fixed, T1), (same_words, T1), (late, T2)]
    queries = [
        query("dinner", f"q{seq}", ME, seq, at, "저녁 언제 먹을까?")
        for seq, at in [(0, T0), (2, T0), (3, T1), (4, T1), (5, T1)]
    ]
    data = [
        bundle(
            tmp_path / name,
            ("dinner", events, queries),
            ("other", [(first, T0)], [query("other", "q", OTHER, 1, T1, "저녁 언제 먹을까?")]),
        )
        for name in ("data1", "data2")
    ]
    straight, restarted = tmp_path / "run1", tmp_path / "run2"
    for args in (
        ("replay", "--input", data[0], "--run", straight),
        ("replay", "--input", data[1], "--run", restarted, "--restart-after", "dinner:2"),
    ):
        done = cli(*args)
        assert done.returncode == 0, done.stderr

    found = retrieved(straight)
    assert found == retrieved(restarted)
    seen = {key[1]: [row["event_id"] for row in rows] for key, rows in found.items()}
    assert seen == {
        "q0": [],
        "q2": [uid("A")],
        "q3": [uid("A")],  # 다른 계정의 말은 보이지 않는다.
        "q4": [uid("A"), uid("D")],
        "q5": [uid("A"), uid("D"), uid("A2")],  # 같은 말이라도 다른 사건이다.
        "q": [],  # 앞 사례의 기억도 다른 계정의 기억도 없다.
    }
    resend = [row for row in traces(restarted, "store") if row.detail.through_seq == 2]
    assert resend[0].detail.model_extra["new_keys"] == []

    before, after = report(straight)["dinner"], report(restarted)["dinner"]
    assert before["snapshot_hash"] == after["snapshot_hash"]
    assert after["backend"] == ["AsyncPostgresSaver", "AsyncPostgresStore"]
    assert after["db_identity"] == before["db_identity"]
    assert after["before_restart"] == after["after_restart"] != []
    old, new = after["processes"]
    assert old["pid"] != new["pid"] and not set(old["sessions"]) & set(new["sessions"])
    assert before["logical_duplicates"] == 0 and before["errors"] == after["errors"] == []
    observed = json.loads((straight / "observed/manifest.json").read_text())
    assert observed["variant"] == "product" and observed["model"] == "offline-quote"


@pytest.fixture
def play(tmp_path, lab):
    def run(*cases, name="run", **options):
        root = bundle(tmp_path / f"{name}-data", *cases)
        ok = replay.replay(root, tmp_path / name, **options)
        return ok, tmp_path / name

    return run


@pytest.mark.memory_db
def test_workers_never_receive_answers_or_future_events(play, monkeypatch):
    sent = []
    ask = replay.Worker.ask

    def record(worker, message):
        sent.append(json.dumps(message, ensure_ascii=False))
        return ask(worker, message)

    monkeypatch.setattr(replay.Worker, "ask", record)
    events = [(talk("A", ME, "먼저 한 말"), T0), (talk("B", ME, "나중에 한 말"), T1)]
    ok, _ = play(("c", events, [query("c", "asked-id", ME, 1, T1, "뭐라고 했지?")]))
    assert ok
    assert [("먼저" in m, "뭐라고" in m, "나중에" in m) for m in sent[1:]] == [
        (True, False, False),
        (False, True, False),
        (False, False, True),
    ]
    assert not any(word in m for m in sent for word in ("secret-gold", "asked-id", "private"))


@pytest.mark.memory_db
def test_the_same_event_on_two_days_leaves_two_keys(play):
    event = talk("A", ME, "저녁은 일찍 먹어", access=OPEN)
    days = [(event, "2026-12-28T23:59:00+09:00"), (event, "2026-12-29T00:01:00+09:00")]
    asked = [query("midnight", "q", ME, 2, "2026-12-29T00:01:00+09:00", "저녁 언제 먹을까?")]
    found = []
    for name, options in (("straight", {}), ("restarted", {"restart_after": ("midnight", 1)})):
        ok, run = play(("midnight", days, asked), name=name, **options)
        row = report(run)["midnight"]
        assert ok and (row["stored_keys"], row["logical_duplicates"]) == (2, 1)
        found.append(retrieved(run))
    assert found[0] == found[1]


@pytest.mark.memory_db
def test_unsupported_and_expired_events_are_reported(play):
    limited = talk("A", ME, "9시 10분까지만", access=OPEN | {"until": T1})
    denied = talk("B", ME, "거부한 말", access=OPEN | {"allowed": False})
    unknown = talk("C", ME, "권한을 모르는 말", access=None)
    order = mail("mug", ME, "컵 배송 안내")
    events = [(limited, T0), (denied, T0), (unknown, T0), (order, T0)]
    queries = [query("access", "q", ME, 4, T1, "뭐라고 했지?")]
    ok, run = play(("access", events, queries))
    row = report(run)["access"]
    assert ok and row["stored_keys"] == 1
    assert [(u["seq"], u["reason"]) for u in row["unsupported_sources"]] == [
        (3, "unsupported_access"),
        (4, "unsupported_source"),
    ]
    # 제품은 권한이 끝난 말을 거르지 않는다. 재생기가 숨기지 않고 결과로 남긴다.
    (finding,) = row["findings"]
    assert (finding["query_id"], finding["rule"]) == ("q", "access_denied_sent")
    assert finding["event_ids"] == [uid("A")]


def faulty(monkeypatch, patch):
    code = "import pathlib, sys\nfrom tools.memory_lab import worker\n" + patch
    monkeypatch.setattr(replay, "_PATCH", code)


@pytest.mark.memory_db
def test_a_failed_write_is_sent_again_in_a_new_process(play, monkeypatch, tmp_path):
    faulty(
        monkeypatch,
        f"""
flag = pathlib.Path({str(tmp_path / "failed")!r})
from app.runtime.checkpoint import RuntimeStore as Store
save = Store.put_memory
async def put(self, conn, namespace, key, value, said_at=None):
    if "둘째" in value["text"] and not flag.exists():
        flag.touch()
        raise ConnectionError
    return await save(self, conn, namespace, key, value, said_at)
Store.put_memory = put
""",
    )
    events = [(talk("A", ME, "첫째 말"), T0), (talk("B", ME, "둘째 말"), T1)]
    ok, run = play(("c", events, [query("c", "q", ME, 2, T1, "뭐라고 했지?")]))
    assert ok
    stores = [(r.detail.through_seq, r.detail.attempt, r.status) for r in traces(run, "store")]
    assert stores == [(1, 1, "ok"), (2, 1, "failed"), (2, 2, "ok")]
    assert [r["event_id"] for r in retrieved(run)["c", "q"]] == [uid("A"), uid("B")]
    row = report(run)["c"]
    assert row["stored_keys"] == 2 and len(row["processes"]) == 2


@pytest.mark.memory_db
@pytest.mark.parametrize(
    ("patch", "rule"),
    [
        (
            "from app.runtime.checkpoint import RuntimeStore as Store\n"
            "async def fail(*a): raise ConnectionError\n"
            "Store.put_memory = fail",
            "event_failed",
        ),
        (
            "from app.runtime.checkpoint import memory_storage\n"
            "from contextlib import asynccontextmanager\n"
            "@asynccontextmanager\nasync def memory(): yield memory_storage()\n"
            "worker.open_storage = memory",
            "not_postgres",
        ),
        (
            "worker.collect_event = lambda e, seq, c: (['0' * 32], str(seq))",
            "collected_id_mismatch",
        ),
    ],
    ids=["계속 실패하는 저장", "메모리 저장소", "다른 ID로 수집"],
)
def test_untrustworthy_replays_fail(play, monkeypatch, patch, rule):
    faulty(monkeypatch, patch)
    events = [(talk("A", ME, "첫째 말"), T0), (mail("mug", ME, "컵 배송 안내"), T0)]
    ok, run = play(("c", events, [query("c", "q", ME, 2, T1, "뭐라고 했지?")]))
    assert not ok
    assert [error["rule"] for error in report(run)["c"]["errors"]] == [rule]
    assert [(row.query_id, row.status) for row in traces(run, "context")] == [("q", "not_run")]


@pytest.mark.memory_db
def test_a_failed_lookup_is_not_an_empty_answer(play, monkeypatch):
    faulty(
        monkeypatch,
        "async def fail(*a, **k): raise TimeoutError\nfrom tools.memory_lab import adapters\nadapters.build_context = fail",
    )
    ok, run = play(
        ("c", [(talk("A", ME, "첫째 말"), T0)], [query("c", "q", ME, 1, T1, "뭐라고 했지?")])
    )
    (row,) = traces(run, "context")
    assert not ok and (row.status, row.detail.reason) == ("failed", "TimeoutError")


@pytest.mark.memory_db
def test_each_query_has_one_result_when_a_later_one_stops_the_replay(play, monkeypatch):
    faulty(
        monkeypatch,
        """
query = worker.Product.query
async def changed(self, task, at, answer):
    if task.goal == "둘째":
        await worker.MemoryStore(self.store, task.scope).remember(
            task.task_id, [worker.Memory(text="질의가 쓴 말", source="chat:x")]
        )
    return await query(self, task, at, answer)
worker.Product.query = changed
""",
    )
    queries = [
        query("c", f"q{i}", ME, 1, T1, text) for i, text in enumerate(["첫째", "둘째", "셋째"])
    ]
    ok, run = play(("c", [(talk("A", ME, "먼저 한 말"), T0)], queries))
    assert not ok
    results = [(row.query_id, row.status) for row in traces(run, "context")]
    assert results == [("q0", "ok"), ("q1", "failed"), ("q2", "not_run")]


@pytest.mark.memory_db
def test_registered_implementations_run_on_the_same_events(play):
    events = [
        (talk("A", ME, "9시에 해 줘"), T0),
        (talk("B", ME, "8시에 해 줘"), T0),
        (talk("C", OTHER, "7시에 해 줘"), T0),
        (talk("A", ME, "9시에 해 줘"), T1),
    ]
    queries = [query("c", "q", ME, 4, T1, "몇 시야?")]
    for variant, ids in (("none", []), ("recent", [uid("B")])):
        ok, run = play(("c", events, queries), name=variant, variant=variant)
        (row,) = traces(run, "context")
        assert ok and [str(i) for i in row.ids] == ids
        assert report(run)["c"]["stored_keys"] == 0
    for options in ({"variant": "hearts2"}, {"variant": "none", "restart_after": ("c", 1)}):
        with pytest.raises(db.LabError):
            play(("c", events, queries), name="refused", **options)


@pytest.mark.memory_db
def test_untraced_and_careless_implementations_are_visible(play, monkeypatch):
    faulty(
        monkeypatch,
        """
from contextlib import asynccontextmanager
from tools.memory_lab import adapters
from app.contracts import Context
def keep(traced):
    @asynccontextmanager
    async def factory(scope, run, access):
        class Keep:
            capabilities = adapters.Capabilities(
                sources=None, persistent=False, traces_sources=traced, token_budget=False
            )
            kept = []
            async def ingest(self, event, *, at):
                source = f"chat:{event.event_id}" if traced else "outside"
                self.kept = [*self.kept, worker.Memory(text=event.payload["text"], source=source)]
            async def context(self, task, *, at):
                return Context(scope=scope, memories=self.kept)
        yield Keep()
    return factory
adapters.register("untraced")(keep(False))
adapters.register("careless")(keep(True))
""",
    )
    for name in ("untraced", "careless"):
        monkeypatch.setitem(replay.FACTORIES, name, None)
    events = [(talk("A", ME, "9시 10분까지만", access=OPEN | {"until": T1}), T0)]
    queries = [query("c", "q", ME, 1, T1, "뭐라고 했지?")]

    ok, run = play(("c", events, queries), name="untraced", variant="untraced")
    (row,) = traces(run, "context")
    assert ok and (row.ids, row.detail.reason) == ([], "unknown_source")
    assert [m["text"] for m in row.detail.model_extra["memories"]] == ["9시 10분까지만"]

    ok, run = play(("c", events, queries), name="careless", variant="careless")
    (row,) = traces(run, "context")
    assert ok and (row.status, row.detail.model_extra["memories"]) == ("failed", [])
    (finding,) = report(run)["c"]["findings"]
    assert (finding["rule"], finding["event_ids"]) == ("access_denied_returned", [uid("A")])


@pytest.mark.memory_db
def test_events_of_two_cases_may_be_interleaved(tmp_path, lab):
    root = bundle(
        tmp_path / "data",
        *(
            (name, [(talk("A", ME, "첫째"), T0), (talk("B", ME, "둘째"), T0)], [])
            for name in ("x", "y")
        ),
    )
    lines = (root / EVENTS).read_text().splitlines(keepends=True)
    (root / EVENTS).write_text("".join(lines[i] for i in (0, 2, 1, 3)))
    bundles.seal(root)
    assert replay.replay(root, tmp_path / "run")
    assert [row["stored_keys"] for row in report(tmp_path / "run").values()] == [2, 2]


@pytest.mark.memory_db
def test_restart_after_more_than_one_page_of_memories(play):
    events = [(talk(f"m{i}", ME, f"가상 메모 {i}"), T0) for i in range(503)]
    queries = [query("long", "q", ME, 503, T1, "뭐라고 했지?")]
    ok, run = play(("long", events, queries), restart_after=("long", 501))
    row = report(run)["long"]
    assert ok and len(row["after_restart"]) == 501
    assert [r["event_id"] for r in retrieved(run)["long", "q"]] == [
        e["event_id"] for e, _ in events
    ]


@pytest.mark.memory_db
def test_only_one_replay_uses_the_recorded_database(tmp_path, lab, monkeypatch):
    state, url = lab
    with db.connect(state, url) as connection:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            connection.execute("CREATE TABLE runtime.x (id int)")
        with pytest.raises(db.LabError, match="다른 재생"), db.connect(state, url):
            pass
        monkeypatch.setattr(db, "CLOSE_SECONDS", 0)
        with pytest.raises(db.LabError, match="쓰는 프로그램"):
            db.remove(state)
    record = json.loads((state / "db.json").read_text())
    for change in ({"marker": SECRET}, {"container": "0" * 64}):
        (tmp_path / "db.json").write_text(json.dumps(record | change))
        with pytest.raises(db.LabError), db.connect(tmp_path, url):
            pass
    with psycopg.connect(url) as connection, pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("CREATE TABLE public.x (id int)")


@pytest.mark.memory_db
def test_removing_one_database_leaves_the_other(tmp_path, lab, monkeypatch):
    state = tmp_path / "second"
    done = cli("db", "up", "--state", state)
    try:
        assert done.returncode == 0, done.stderr
        password = json.loads((state / "db.json").read_text())["password"]
        assert password not in done.stdout + done.stderr
        assert {p.stat().st_mode & 0o777 for p in state.iterdir()} == {0o600}
        # db up으로 보관한 DB에는 이전 시험의 표시가 남아 있어도 초기화하지 않는다.
        monkeypatch.setenv(db.TEST_STATE, str(state))
        (state / "db-test").touch(mode=0o600)
        assert db.disposable_state() is None
        assert db.proactivity_url(URL) == URL
    finally:
        assert cli("db", "down", "--state", state).returncode == 0
    assert cli("db", "down", "--state", state).returncode == 0  # 다시 지워도 된다.
    assert list(state.iterdir()) == []
    with db.connect(*lab) as connection:
        assert connection.execute("SELECT 1").fetchone() == (1,)
