"""실제 앱이 쓴 진단 로그와 호스트 전송 경계, 30일 보관 설정을 확인한다."""

import asyncio
import json
import logging
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from app.core import logging as events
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
    lines = [
        PREFIX.replace(b"INFO", row.levelname.encode()) + row.getMessage().encode() + b"\n"
        for row in caplog.records
        if row.name == events.logger.name
    ]
    lines += [PREFIX + f"Authorization: Bearer {marker}\n".encode(), PREFIX + b"Traceback\n"]
    sent = [event[1] for raw in lines if (event := ship.parse(raw))]
    assert [json.loads(msg)["status"] for msg in sent] == ["failed", "cancelled", "restored"]
    assert all(marker not in msg and "key_id" not in msg for msg in sent)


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
    assert ship.CURSOR.read_text() == str(stamp + 1)


def test_rejected_batch_does_not_advance_position(monkeypatch, tmp_path):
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
        ship.flush([(101, "{}")])
    assert ship.CURSOR.read_text() == "1"


def test_batches_are_bounded_and_ordered(monkeypatch, tmp_path):
    batches = []
    monkeypatch.setattr(ship, "put", batches.append)
    monkeypatch.setattr(ship, "CURSOR", tmp_path / "since")
    ship.flush([(86400 * ship.SECOND, "{}")] + [(i, "X" * 3000) for i in reversed(range(400))])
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
