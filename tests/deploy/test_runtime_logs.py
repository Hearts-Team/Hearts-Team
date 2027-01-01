"""실제 앱이 쓴 진단 로그와 호스트 전송 경계, 30일 보관 설정을 확인한다."""

import asyncio
import json
import logging
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts import Scope, Task
from app.core import dashboard_aws
from app.core import logging as events
from app.runtime import runs
from app.runtime.trace import RunTrace
from deploy import runtime_logs as ship

PREFIX = b"2026-01-02T03:04:05.123456789Z INFO:     "


@pytest.fixture
def record(caplog):
    with caplog.at_level(logging.INFO, logger=events.logger.name):
        log = events.RunLog(uuid4(), uuid4())
        log.event("tool", "completed", tool_name="get_schedule", duration_ms=1.2)
    return json.loads(caplog.records[-1].getMessage())


def line(record):
    return PREFIX + json.dumps(record, separators=(",", ":")).encode() + b"\n"


def log_lines(caplog):
    return [
        PREFIX.replace(b"INFO", r.levelname.encode()) + r.getMessage().encode() + b"\n"
        for r in caplog.records
        if r.name == events.logger.name
    ]


def test_allowlist_tracks_app_schema():
    schema = events._Fields.model_json_schema()
    fields = set(schema["properties"]) - {"key_id"}
    names = {
        "stage": "Stage",
        "status": "Status",
        "role": "ModelRole",
        "tool_outcome": "ToolOutcome",
    }
    assert ship.REQUIRED == set(schema["required"]) | {"schema", "at"}
    assert fields == ship.IDS | ship.COUNTS | ship.POSITIVE | ship.TIMES | names.keys()
    assert ship.LABELS == {
        "schema": {events.SCHEMA},
        **{k: set(schema["$defs"][v]["enum"]) for k, v in names.items()},
        "tool_name": events._TOOLS | {"public_data", "other"},
        "model_id": events._MODELS | {"other"},
        "error_code": events._CODES | {"unknown", "other"},
    }


@pytest.mark.parametrize(
    "cause,model_code,expected",
    [
        (("model", "handoff"), None, "model_handoff"),
        (("device", "receipt_unknown"), None, "device_receipt_unknown"),
        (("device", "empty_screen"), None, "device_empty_screen"),
        (("server", "handoff"), None, "server_handoff"),
        (("server", "sensitive_screen"), None, "server_sensitive_screen"),
        (("server", "wrong_action"), None, "server_wrong_action"),
        (("server", "unknown_target"), None, "server_unknown_target"),
        (("server", "repeated_action"), None, "server_repeated_action"),
        (("server", "validation_failed"), None, "server_validation_failed"),
        (("system", "no_decision"), None, "system_no_decision"),
        (("system", "command_limit"), None, "system_command_limit"),
        (("system", "model_error"), None, "system_model_error"),
        (("system", "time_limit"), None, "system_time_limit"),
        (("system", "time_limit"), "MODEL_UNAVAILABLE", "system_time_limit"),
        (("system", "budget_exceeded"), "BUDGET_EXCEEDED", "BUDGET_EXCEEDED"),
        (("external", "model_unavailable"), "MODEL_UNAVAILABLE", "MODEL_UNAVAILABLE"),
        (("model", "synthetic-private"), None, "unknown"),
        (None, None, "unknown"),
    ],
)
def test_task_failure_code_only_in_diagnostics(cause, model_code, expected, caplog, monkeypatch):
    monkeypatch.delenv("HEARTS_LOG_KEY_ID", raising=False)
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    task = Task(task_id=uuid4(), scope=scope, source="user", goal="synthetic-private")
    public = []
    trace = RunTrace(task, public.append)
    trace.termination = cause
    trace.model_failure_code = model_code
    trace.finish(failure="synthetic-private")

    assert public[-1].failure == "synthetic-private" and public[-1].failure_code == model_code
    assert "synthetic-private" not in caplog.text
    sent = [ship.parse(line) for line in log_lines(caplog)]
    assert all(sent)
    (end,) = [body for _, body in sent if json.loads(body)["status"] == "failed"]
    event = dashboard_aws._event(end, dashboard_aws._Query(run_id=trace.run_id, errors_only=True))
    assert event["stage"] == "task" and event["error_code"] == expected


def test_privacy_boundary(record):
    message = line(record)
    stamp, body = ship.parse(message)
    assert stamp % ship.SECOND == 123456789 and json.loads(body) == record
    assert ship.parse(message.replace(b"INFO:", b"WARNING:"))
    for changes in (
        {"prompt": "synthetic"},
        {"key_id": str(uuid4())},
        {"schema": "unexpected"},
        {"user_id": str(uuid4())},
        {"at": "synthetic"},
        {"run_id": "synthetic"},
        {"status": "synthetic"},
        {"error_code": "synthetic"},
        {"role": ["synthetic"]},
        {"duration_ms": float("nan")},
        {"wait_ms": -1},
        {"sequence": True},
        {"stage": {"a": "synthetic"}},
        {"model_id": "synthetic"},
        {"input_tokens": 1.5},
    ):
        assert ship.parse(line(record | changes)) is None
    for invalid in (
        b"GET /api/runs\n",
        b"prefix " + message,
        message[:-2] + b"\n",
        message.replace(b'{"schema"', b'error {"schema"'),
        line({"schema": events.SCHEMA}),
    ):
        assert ship.parse(invalid) is None


def test_failure_cancellation_and_recovery_never_forward_free_text(caplog, monkeypatch):
    monkeypatch.setenv("HEARTS_LOG_KEY_ID", "0")
    marker = "synthetic@example.invalid"
    with caplog.at_level(logging.INFO, logger=events.logger.name):
        log = events.RunLog(uuid4(), uuid4(), key_id=uuid4())
        log.event("tool", "failed", error_code=marker, tool_name=marker)
        log.event("task", "cancelled")
        log.event("checkpoint", "restored")
        monkeypatch.setenv("HEARTS_LOG_KEY_ID", "1")
        log.event("task", "completed")
    lines = log_lines(caplog)
    lines += [PREFIX + f"Authorization: Bearer {marker}\n".encode(), PREFIX + b"Traceback\n"]
    sent = [event[1] for raw in lines if (event := ship.parse(raw))]
    assert [json.loads(msg)["status"] for msg in sent] == ["failed", "cancelled", "restored"]
    assert all(marker not in msg and "key_id" not in msg for msg in sent)


@pytest.mark.parametrize("fail_at", ["graph", "marker"])
def test_cleanup_failure_reaches_forwarder_without_changing_result(fail_at, monkeypatch, caplog):
    storage = runs.memory_storage()
    secret = "synthetic-private-detail"
    monkeypatch.delenv("HEARTS_LOG_KEY_ID", raising=False)
    caplog.set_level(logging.INFO, logger=events.logger.name)

    async def scenario():
        with monkeypatch.context() as fault:
            target, method = (
                (storage.saver, "adelete_thread")
                if fail_at == "graph"
                else (storage.store, "adelete")
            )
            fault.setattr(type(target), method, AsyncMock(side_effect=TimeoutError(secret)))
            run = runs.Run(
                "화요일 일정", "mock", Scope(user_id=uuid4(), assistant_id=uuid4()), storage=storage
            )
            await run.worker
            assert run.view().status == "completed"
            assert (await storage.store.aget(runs.RUNS, str(run.id))).value == {
                "terminal": "completed"
            }
        assert await runs.restore_runs(storage, None) == {}
        assert await storage.store.aget(runs.RUNS, str(run.id)) is None
        return run

    run = asyncio.run(scenario())
    sent = [json.loads(e[1]) for raw in log_lines(caplog) if (e := ship.parse(raw))]
    assert secret not in caplog.text
    (end,) = [e for e in sent if e["stage"] == "task" and e["status"] == "completed"]
    (cleanup,) = [e for e in sent if e["stage"] == "cleanup"]
    assert cleanup["status"] == "failed" and cleanup["error_code"] == "CLEANUP_FAILED"
    assert cleanup["sequence"] > end["sequence"]
    assert cleanup["run_id"] == end["run_id"] == str(run.id)
    assert cleanup["task_id"] == end["task_id"] == str(run.task.task_id)


def test_stream_eof_sends_only_events_through_stdin(record, monkeypatch, tmp_path):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=b"{}")

    async def stream():
        reader = asyncio.StreamReader()
        reader.feed_data(PREFIX + b"synthetic\n" + line(record))
        reader.feed_data(line(record | {"value": "synthetic"}))
        reader.feed_eof()
        await ship.collect(reader)

    monkeypatch.setattr(ship, "CURSOR", tmp_path / "since")
    monkeypatch.setattr(ship.subprocess, "run", run)
    asyncio.run(stream())
    ((args, kwargs),) = calls
    assert "file:///dev/stdin" in args and record["run_id"] not in " ".join(args)
    assert kwargs["capture_output"] and kwargs["check"]
    (event,) = json.loads(kwargs["input"])
    assert json.loads(event["message"]) == record
    stamp, _ = ship.parse(line(record))
    assert event["timestamp"] == stamp // 1_000_000
    assert ship.CURSOR.read_text() == str(stamp)


@pytest.mark.parametrize("new_segment", [False, True])
def test_retry_same_timestamp_at_batch_boundary(record, monkeypatch, tmp_path, new_segment):
    monkeypatch.setattr(ship, "CURSOR", tmp_path / "since")
    # 같은 나노초에 순번만 다르거나, 순번이 같아도 복원 구간이 다르면 새 이벤트다.
    rows = [
        line(record | {"sequence": i}).replace(b"123456789Z", f"{i:09}Z".encode())
        for i in range(1, 500)
    ]
    last = record | {"sequence": 500}
    following = {"segment_id": str(uuid4())} if new_segment else {"sequence": 501}
    rows.extend([line(last), line(last | following)])
    sent = []

    def put(batch):
        if len(sent) == 500:
            raise TimeoutError
        sent.extend(batch)

    async def replay():
        since, _ = ship.position()
        reader = asyncio.StreamReader()
        for raw in rows:
            if ship.parse(raw)[0] >= since:
                reader.feed_data(raw)
        reader.feed_eof()
        await ship.collect(reader)

    monkeypatch.setattr(ship, "put", put)
    with pytest.raises(TimeoutError):
        asyncio.run(replay())
    assert len(sent) == 500
    monkeypatch.setattr(ship, "put", sent.extend)
    asyncio.run(replay())
    asyncio.run(replay())
    assert [e["message"] for e in sent] == [ship.parse(row)[1] for row in rows]
    for path in tmp_path.iterdir():
        assert record["segment_id"] not in path.read_text()
        assert record["run_id"] not in path.read_text()


def test_legacy_position_and_interrupted_checkpoint_favor_replay(record, monkeypatch, tmp_path):
    monkeypatch.setattr(ship, "CURSOR", tmp_path / "since")
    row = ship.parse(line(record))
    stamp, message = row
    ship.CURSOR.write_text(str(stamp + 1))
    assert ship.position() == (stamp, set())
    batches = []
    monkeypatch.setattr(ship, "put", batches.append)
    ship.flush([row])
    assert ship.position() == (stamp, {ship.fingerprint(message)})
    # 지문 파일만 교체된 시점에 중단되면 잘못된 시각의 지문으로 건너뛰지 않는다.
    ship.CURSOR.write_text(str(stamp - 1))
    assert ship.position() == (stamp - 2, set())


def test_rejected_batch_does_not_advance_position(record, monkeypatch, tmp_path):
    monkeypatch.setattr(ship, "CURSOR", tmp_path / "since")
    ship.save(1)
    monkeypatch.setattr(
        ship.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, stdout=b'{"rejectedLogEventsInfo":{"tooOldLogEventEndIndex":0}}'
        ),
    )
    with pytest.raises(RuntimeError):
        ship.flush([ship.parse(line(record))])
    assert ship.CURSOR.read_text() == "1"
    assert ship.position() == (1, set())


def test_batches_are_bounded_and_ordered(record, monkeypatch, tmp_path):
    batches = []
    monkeypatch.setattr(ship, "put", batches.append)
    monkeypatch.setattr(ship, "CURSOR", tmp_path / "since")
    rows = [(i, json.dumps(record | {"sequence": i + 1}).ljust(3000)) for i in reversed(range(400))]
    ship.flush([(86400 * ship.SECOND, json.dumps(record)), *rows])
    assert len(batches) == 3
    assert sum(map(len, batches)) == 401
    for batch in batches:
        assert sum(len(e["message"]) + 26 for e in batch) <= 1_048_576
        assert 0 <= batch[-1]["timestamp"] - batch[0]["timestamp"] < 86_400_000


def test_shared_group_has_one_write_only_stream_and_30_day_retention():
    root = Path(__file__).resolve().parents[2]
    template = (root / "deploy/dev.yml").read_text()
    resources = template.split("  RuntimeLogGroup:\n")[1].split("  HostProfile:\n")[0]
    assert f"LogGroupName: {ship.GROUP}\n      RetentionInDays: 30\n" in resources
    assert f"LogStreamName: {ship.STREAM}\n" in resources
    assert resources.count("Action:") == 1 and "Action: logs:PutLogEvents" in resources
    assert "log-group:${RuntimeLogGroup}:log-stream:${RuntimeLogStream}" in resources
    assert "*" not in resources
