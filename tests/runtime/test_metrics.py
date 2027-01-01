"""실제 RunLog가 남긴 이벤트로 합산과 저장을 확인한다. 시각과 ID는 모두 가상 값이다."""

import asyncio
import sqlite3
import stat
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from threading import Event, Thread
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

import pytest

from app.contracts import ToolOutcome
from app.contracts.shopping import ShoppingAction
from app.core import gateway, metrics, usage
from app.core import logging as events
from app.core.budget import BudgetExceeded
from app.core.config import OPENAI_MODEL_ID, ModelRole
from app.core.logging import RunLog, observers
from app.core.metrics import BOOT, STEPS, MetricsLedger, bucket
from app.core.metrics_report import summarize
from app.core.usage import UsageTracker, log_phase, transmission, using
from app.integration.notices import NoticeReading
from app.interaction.mobile_route import RouteChoice
from app.interaction.mobile_use import Choice, VisualChoice
from app.memory.extraction import Extraction, Judgement
from app.proactivity import detection
from app.proactivity.grouping import Match
from app.proactivity.reasoning import Reading
from app.runtime.chat_reply import ReplyIntent
from deploy import runtime_logs

DAY = date(2026, 12, 29)
MODEL = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=100)


class Clock:
    """로그의 시각과 걸린 시간을 함께 움직인다."""

    def __init__(self):
        self.start = datetime(2026, 12, 29, 1, tzinfo=UTC)
        self.ms = 0

    def now(self, tz=UTC):
        return self.start + timedelta(milliseconds=self.ms)

    def monotonic(self):
        return self.ms / 1000


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(events, "datetime", clock)
    for module in (events, usage):
        monkeypatch.setattr(module, "monotonic", clock.monotonic)
    monkeypatch.setattr(metrics, "today", lambda: DAY)
    return clock


@pytest.fixture
def ledger(clock, budget_path, monkeypatch):
    ledger = MetricsLedger()
    monkeypatch.setattr(events, "observers", [ledger.observe])
    return ledger


def new_log(**kwargs):
    return RunLog(uuid4(), uuid4(), **kwargs)


def read(ledger):
    """하루치 시험에서 단계별 수치만 본다."""
    return {cell.step: cell.data for cell in ledger.cells(date.min)}


def spread(data, prefix):
    return {key: count for key, count in data.items() if key.startswith(prefix)}


async def send(clock, ms, model=MODEL, tokens=None):
    async with transmission(model, [], {}) as (_, response):
        clock.ms += ms
        if tokens:
            counts = dict(zip(("input_tokens", "output_tokens"), tokens, strict=True))
            response.observe(SimpleNamespace(usage_metadata=counts))


def test_overlapping_children_are_subtracted_once(clock, ledger):
    log = new_log()
    first, second = log.call_id("tool", 1), log.call_id("tool", 2)
    log.event("task", "started")
    clock.ms = 100
    log.event("tool", "started", tool_name="get_schedule", call_id=first)
    with log.parent(first), log.phase("public_select"):
        clock.ms = 170
    clock.ms = 200
    log.event("tool", "started", tool_name="web_search", call_id=second)
    clock.ms = 400
    log.event("tool", "completed", tool_name="get_schedule", call_id=first, duration_ms=300)
    clock.ms = 500
    log.event("tool", "completed", tool_name="web_search", call_id=second, duration_ms=300)
    clock.ms = 1000
    log.event("task", "completed", duration_ms=1000)

    data = read(ledger)
    assert (data["task"]["wall_us"], data["task"]["self_us"]) == (1_000_000, 600_000)
    assert data["tool.get_schedule"]["wall_us"] == 300_000
    assert data["tool.get_schedule"]["self_us"] == 230_000
    assert data["tool.web_search"]["self_us"] == 300_000
    assert data["public_select"]["self_us"] == 70_000
    assert data["task"][f"h.wall.{bucket(1000)}"] == data["task"][f"h.self.{bucket(600)}"] == 1
    assert data["tool.get_schedule"]["h.calls.1"] == 1
    assert not spread(data["task"], "h.calls") and "untimed" not in data["task"]


def test_model_request_belongs_to_the_plan_step(clock, ledger):
    log = new_log()
    tool = log.call_id("tool", 1)
    log.event("tool", "started", tool_name="browser_use", call_id=tool)

    async def scenario():
        with log.call("tool", 1), log.phase("plan"):
            clock.ms += 30
            with gateway.step(ModelRole.BROWSER_PLAN, UsageTracker(log=log)):
                await send(clock, 200, tokens=(10, 2))
            clock.ms += 20

    asyncio.run(scenario())
    clock.ms += 5
    log.event("tool", "completed", tool_name="browser_use", call_id=tool, duration_ms=255)
    data = read(ledger)
    assert (data["plan"]["wall_us"], data["plan"]["self_us"]) == (250_000, 50_000)
    assert data["llm.browser_plan"]["self_us"] == 200_000
    assert data["tool.browser_use"]["self_us"] == 5_000


@pytest.mark.parametrize(
    "role,schema,step",
    [
        (ModelRole.TOOL_SELECT, ReplyIntent, "llm.chat_reply"),
        (ModelRole.TOOL_SELECT, RouteChoice, "llm.mobile_route"),
        (ModelRole.MOBILE_PLAN, Choice, "llm.mobile_use"),
        (ModelRole.MOBILE_PLAN, VisualChoice, "llm.mobile_use"),
        (ModelRole.MOBILE_PLAN, ShoppingAction, "llm.shopping"),
        (ModelRole.MEMORY_EXTRACT, Judgement, "llm.memory_judge"),
        (ModelRole.MEMORY_EXTRACT, Extraction, "llm.memory_extract"),
        (ModelRole.NOTICE_READ, NoticeReading, "llm.notice_read"),
        (ModelRole.NOTICE_READ, Reading, "llm.notice_judge"),
        (ModelRole.NOTICE_READ, Match, "llm.notice_match"),
        (ModelRole.MAIL_GROUP, Match, "llm.mail_group"),
    ],
)
def test_features_sharing_a_model_role_are_counted_apart(
    clock, ledger, run_logs, role, schema, step
):
    class Model:
        max_tokens = 100

        def with_structured_output(self, schema, include_raw=False):
            async def ainvoke(messages, **options):
                await send(clock, 100, tokens=(10, 2))
                answer = schema.model_construct()
                raw = SimpleNamespace(response_metadata={})
                return {"raw": raw, "parsed": answer} if include_raw else answer

            return SimpleNamespace(ainvoke=ainvoke)

    async def scenario():
        if role in (ModelRole.NOTICE_READ, ModelRole.MAIL_GROUP):
            await detection.ask(Model(), schema, [], role=role)
        else:
            await gateway.structured(role=role, schema=schema, messages=[], model=Model())

    asyncio.run(scenario())
    data = read(ledger)
    assert data.keys() == {step} <= STEPS.keys()
    assert data[step]["sent"] == 1 and data[step]["input"] == 10
    # 응답 형식의 이름은 로그에 남지 않는다. 모르는 값이 섞이면 전송기가 그 줄을 버린다.
    (row,) = run_logs()
    assert row["role"] == role and schema.__name__ not in row.values()
    assert all(runtime_logs.allowed(name, value) for name, value in row.items())


def test_time_spent_waiting_for_a_person_is_kept_apart(clock, ledger):
    log = new_log()
    approval = uuid4()
    log.event("task", "started")
    log.event("model", "started", call_id=log.call_id("model", 1))
    clock.ms = 100
    log.event("model", "completed", call_id=log.call_id("model", 1), duration_ms=100)
    # ID 없이 남는 실패는 호출이 아니며 실행의 끝도 아니다.
    log.event("checkpoint", "failed", error_code="SAVE_FAILED")
    log.event("approval", "waiting", call_id=approval)
    clock.ms = 60_100
    log.event("approval", "approved", call_id=approval)
    tool = {"tool_name": "make_phone_call", "call_id": log.call_id("tool", 1)}
    with log.parent(approval):
        log.event("tool", "started", **tool)
        clock.ms = 60_400
        log.event("tool", "completed", duration_ms=300, tool_outcome=ToolOutcome.UNKNOWN, **tool)
    clock.ms = 60_500
    log.event("task", "completed", duration_ms=60_500)

    data = read(ledger)
    assert (data["task"]["wall_us"], data["task"]["self_us"]) == (500_000, 100_000)
    assert data["approval"] == {
        "s.waiting": 1,
        "s.approved": 1,
        "wall_us": 60_000_000,
        f"h.wall.{bucket(60_000)}": 1,
        "h.calls.1": 1,
    }
    assert data["tool.make_phone_call"]["o.unknown"] == 1
    assert data["checkpoint"] == {"s.failed": 1, "e.SAVE_FAILED": 1}


@pytest.mark.parametrize(
    ("stage", "label"),
    [
        ("phone_result_wait", "전화 결과 대기"),
        ("device_response_wait", "기기 응답 대기"),
        ("slot_reacquire_wait", "실행 슬롯 재확보 대기"),
    ],
)
def test_external_wait_is_part_of_elapsed_time_but_not_runtime_self(clock, ledger, stage, label):
    log = new_log()
    log.event("task", "started")
    clock.ms = 100
    with log.phase(stage):
        clock.ms = 1000
    log.event("task", "completed", duration_ms=1000)

    data = read(ledger)
    assert data["task"]["wall_us"] == 1_000_000
    assert data["task"]["self_us"] == 100_000
    assert data[stage]["self_us"] == 900_000
    report = {s.step: s for s in summarize(ledger.cells(date.min))}
    assert report[stage].label == label
    assert report[stage].calls == 1
    assert report[stage].share == 0.9 and report["task"].share == 0.1


def test_timed_out_phone_wait_is_subtracted_but_not_a_normal_latency(clock, ledger):
    log = new_log()
    log.event("task", "started")
    with pytest.raises(TimeoutError), log.phase("phone_result_wait"):
        clock.ms = 300_000
        raise TimeoutError
    clock.ms += 100
    log.event("task", "failed", duration_ms=clock.ms)
    data = read(ledger)
    assert data["task"]["self_us"] == 100_000
    wait = data["phone_result_wait"]
    assert wait["self_us"] == 300_000_000 and wait["s.failed"] == 1
    assert not spread(wait, "h.wall.") and not spread(wait, "h.self.")


@pytest.mark.parametrize(
    ("name", "stage", "label"),
    [
        ("make_phone_call", "phone_result_wait", "전화 결과 대기"),
        ("web_search", "search_api_wait", "웹 검색 API 응답 대기"),
        ("public_data", "public_api_wait", "공공데이터 API 응답 대기"),
        ("update_calendar_event", "calendar_api_wait", "캘린더 API 응답 대기"),
    ],
)
def test_nested_wait_only_reduces_the_parent_tool_self(clock, ledger, name, stage, label):
    log = new_log()
    log.event("task", "started")
    tool = dict(tool_name=name, call_id=uuid4())
    clock.ms = 100
    log.event("tool", "started", **tool)
    clock.ms = 300
    with log.parent(tool["call_id"]), log.phase(stage):
        clock.ms = 1000
    log.event("tool", "completed", duration_ms=900, **tool)
    log.event("task", "completed", duration_ms=1000)
    data = read(ledger)
    assert data["task"]["self_us"] == 100_000
    assert data[f"tool.{name}"]["self_us"] == 200_000
    assert data[f"tool.{name}"]["wall_us"] == 900_000
    assert data[stage]["self_us"] == 700_000
    report = {s.step: s for s in summarize(ledger.cells(date.min))}
    assert report[stage].label == label and report[stage].calls == 1


def test_cancel_during_approval_excludes_the_open_wait(clock, ledger):
    log = new_log()
    log.event("task", "started")
    clock.ms = 100
    log.event("approval", "waiting", call_id=uuid4())
    clock.ms = 9_100
    log.event("task", "cancelled", duration_ms=9_100)
    data = read(ledger)
    assert (data["task"]["wall_us"], data["task"]["self_us"]) == (100_000, 100_000)
    assert not spread(data["task"], "h.") and "wall_us" not in data["approval"]


def test_wait_outlasting_its_parent_is_still_excluded(clock, ledger):
    log = new_log()
    question = uuid4()
    log.event("task", "started")
    with log.phase("memory_load"):
        log.event("clarification", "waiting", call_id=question)
        clock.ms = 100
    # 상위 단계가 먼저 끝난 뒤에 답했다. 답은 그 단계를 상위로 가리킨다.
    clock.ms = 5_000
    log.event("clarification", "answered", call_id=question)
    clock.ms = 5_200
    log.event("task", "completed", duration_ms=5_200)
    data = read(ledger)
    assert (data["task"]["wall_us"], data["task"]["self_us"]) == (200_000, 200_000)
    assert data["clarification"]["wall_us"] == 5_000_000


def test_calls_started_before_a_restart_are_untimed(clock, ledger):
    log = new_log()
    log.event("task", "restored")
    log.event("approval", "approved", call_id=uuid4())
    log.event("task", "resumed")
    with log.phase("memory_load"):
        clock.ms += 40
    log.event("tool", "completed", tool_name="browser_use", call_id=uuid4(), duration_ms=70_000)
    log.event("task", "completed", duration_ms=90_000)
    data = read(ledger)
    assert data["approval"] == {"s.approved": 1, "untimed": 1}
    assert data["tool.browser_use"] == {"s.completed": 1, "untimed": 1}
    assert data["task"] == {"s.restored": 1, "s.resumed": 1, "s.completed": 1, "untimed": 1}
    assert data["memory_load"]["self_us"] == 40_000
    assert not spread(data["memory_load"], "h.calls")


def test_oldest_run_is_forgotten_not_guessed(clock, ledger):
    logs = [new_log() for _ in range(metrics.MAX_RUNS + 1)]
    for log in logs:
        log.event("task", "started")
    clock.ms = 10
    for log in (logs[0], logs[-1]):
        log.event("task", "completed", duration_ms=10)
    task = read(ledger)["task"]
    assert (task["s.completed"], task["untimed"], task["wall_us"]) == (2, 1, 10_000)


def test_unknown_usage_is_not_counted_as_zero(clock, ledger, monkeypatch):
    tracker = UsageTracker(log=new_log())
    unpriced = SimpleNamespace(region_name="test", model_id="synthetic-model", max_tokens=10)

    async def scenario():
        tracker.log.event("task", "started")
        with gateway.step(ModelRole.ANSWER, tracker):
            with pytest.raises(ValueError):
                async with transmission(MODEL, [], {}):
                    clock.ms += 50
                    raise ValueError
            await send(clock, 200, tokens=(1000, 50))
        with gateway.step(ModelRole.ANSWER, tracker):
            await send(clock, 300, unpriced, tokens=(8, 1))
        monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
        with gateway.step(ModelRole.ANSWER, tracker), pytest.raises(BudgetExceeded):
            await send(clock, 0)
        tracker.log.event("task", "completed", duration_ms=clock.ms)

    asyncio.run(scenario())
    data = read(ledger)["llm.answer"]
    assert (data["s.failed"], data["s.completed"], data["s.deferred"]) == (1, 2, 1)
    assert (data["sent"], data["retries"], data["held"]) == (3, 1, 1)
    assert (data["no_usage"], data["no_cost"]) == (1, 2)
    assert (data["input"], data["output"], data["cost_nano"]) == (1008, 51, 1_250_000)
    assert spread(data, "h.input") == {f"h.input.{bucket(n)}": 1 for n in (8, 1000)}
    assert spread(data, "m.") == {f"m.{OPENAI_MODEL_ID}": 2, "m.other": 1}
    # 실패한 시간은 합에만 넣고, 보내지 않은 요청은 횟수에 넣지 않는다.
    assert data["wall_us"] == 550_000
    assert spread(data, "h.wall") == {f"h.wall.{bucket(n)}": 1 for n in (200, 300)}
    assert spread(data, "h.calls") == {"h.calls.3": 1}


def test_rejected_request_does_not_look_like_a_small_one(clock, ledger):
    new_log().event(
        "llm",
        "throttled",
        call_id=uuid4(),
        attempt=1,
        role=ModelRole.CHAT,
        model_id=OPENAI_MODEL_ID,
        error_code="OPENAI_THROTTLED",
        input_tokens=0,
        output_tokens=0,
        cost_nano_usd=0,
        duration_ms=12,
    )
    data = read(ledger)["llm.chat"]
    assert data["sent"] == data["e.OPENAI_THROTTLED"] == 1 and data["cost_nano"] == 0
    assert "no_usage" not in data and not spread(data, "h.")


def test_replaying_the_logs_gives_the_same_totals(clock, ledger, run_logs, monkeypatch):
    # 한국 시간으로 자정을 넘기는 실행이다.
    clock.start = datetime(2026, 12, 28, 14, 59, 59, tzinfo=UTC)

    async def scenario():
        with log_phase("task") as tracker:
            with pytest.raises(TimeoutError), log_phase("collect"):
                clock.ms += 700
                raise TimeoutError
            with log_phase("mail_classify"), gateway.step(ModelRole.MAIL_CLASSIFY):
                await send(clock, 600, tokens=(40, 4))
            tracker.log.event("tool", "failed", tool_name="kr_synthetic", call_id=uuid4())
            tracker.log.event("budget", "warning", error_code="daily")

    asyncio.run(scenario())
    rows = run_logs()
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH")
    copy = MetricsLedger()
    for row in rows:
        copy.observe(row)
    totals, again = (
        [(cell.day, cell.step, cell.data) for cell in each.cells(date.min)]
        for each in (ledger, copy)
    )
    assert totals == again
    assert {day for day, *_ in totals} == {"2026-12-28", "2026-12-29"}
    counted = Counter()
    for _, _, data in totals:
        counted.update(spread(data, "s."))
    assert counted.total() == len(rows) == 9
    assert counted == Counter(f"s.{row['status']}" for row in rows)


def finish_call(log, name="web_search"):
    log.event("tool", "completed", tool_name=name, duration_ms=1)


def test_recovered_save_counts_each_event_once(clock, tmp_path, monkeypatch, caplog):
    folder = tmp_path / "missing"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(folder / "budget.sqlite"))
    ledger = MetricsLedger()
    monkeypatch.setattr(events, "observers", [ledger.observe])
    log = new_log()
    finish_call(log)
    for _ in range(2):
        ledger.flush()
    assert ledger.persistent is False
    with pytest.raises(OSError):
        ledger.cells(date.min)
    (warning,) = [r.getMessage() for r in caplog.records if r.name == metrics.logger.name]
    assert "FileNotFoundError" in warning and str(tmp_path) not in warning

    folder.mkdir()
    saved = ledger._open

    @contextmanager
    def lost_reply():
        with saved() as db:
            yield db
        raise sqlite3.OperationalError

    # 저장은 됐지만 성공한 줄 모르는 경우에도 다시 저장한다.
    monkeypatch.setattr(ledger, "_open", lost_reply)
    ledger.flush()
    assert ledger.persistent is False
    monkeypatch.setattr(ledger, "_open", saved)
    for _ in range(2):
        ledger.flush()
        assert ledger.persistent is True
        assert read(MetricsLedger())["tool.web_search"]["s.completed"] == 1
    finish_call(log)
    assert read(ledger)["tool.web_search"]["s.completed"] == 2
    ledger.close()
    assert read(MetricsLedger())["tool.web_search"]["s.completed"] == 2
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600


def test_new_server_keeps_the_previous_totals(clock, ledger, monkeypatch):
    log = new_log()
    finish_call(log)
    ledger.close()
    monkeypatch.setenv("HEARTS_RELEASE", "pr-8")
    after = MetricsLedger()
    after.boot = "2100-01-01T00:00:00.000+00:00"
    monkeypatch.setattr(events, "observers", [after.observe])
    for _ in range(2):
        finish_call(log)
    cells = after.cells(date.min)
    assert {(c.boot, c.release, c.data["s.completed"]) for c in cells} == {
        (ledger.boot, "unknown", 1),
        (after.boot, "pr-8", 2),
    }
    assert [c[:2] for c in cells] == sorted(c[:2] for c in cells)
    assert after.cells(DAY) == cells and after.cells(DAY + timedelta(days=1)) == []


@pytest.mark.parametrize("saved", [True, False])
def test_expired_days_are_removed(clock, budget_path, monkeypatch, saved):
    if not saved:
        monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH")
    ledger = MetricsLedger()
    monkeypatch.setattr(events, "observers", [ledger.observe])
    start = clock.start
    for ago in (90, 89, 1, 0):
        clock.start = start - timedelta(days=ago)
        finish_call(new_log())

    def days():
        return [(DAY - date.fromisoformat(cell.day)).days for cell in ledger.cells(date.min)]

    for _ in range(2):
        ledger.flush()
    assert days() == [89, 1, 0] and ledger.persistent is saved
    # 저장한 옛 날짜는 메모리에 쌓아 두지 않는다.
    assert len(ledger._cells) == (2 if saved else 3)
    monkeypatch.setattr(metrics, "today", lambda: DAY + timedelta(days=1))
    ledger.flush()
    assert days() == [1, 0]


def test_events_during_a_save_are_neither_blocked_nor_lost(clock, ledger, monkeypatch):
    log = new_log()
    finish_call(log)
    opened, release = Event(), Event()
    save = ledger._open

    @contextmanager
    def slow():
        opened.set()
        assert release.wait(5)
        with save() as db:
            yield db

    monkeypatch.setattr(ledger, "_open", slow)
    saving = Thread(target=ledger.flush)
    saving.start()
    assert opened.wait(5)
    writing = Thread(target=finish_call, args=(log,))
    writing.start()
    writing.join(5)
    blocked = writing.is_alive()
    closing = Thread(target=ledger.close)
    closing.start()
    release.set()
    for thread in (saving, closing, writing):
        thread.join(5)
    assert not blocked
    assert read(MetricsLedger())["tool.web_search"]["s.completed"] == 2


def test_overlapping_servers_collect_until_they_stop(budget_path, monkeypatch):
    before = list(observers)
    monkeypatch.setenv("HEARTS_RELEASE", "pr-7")
    first, second = MetricsLedger(), MetricsLedger()
    second.boot = "2100-01-01T00:00:00.000+00:00"

    async def scenario():
        log = new_log()
        async with first.collecting():
            async with second.collecting():
                finish_call(log)
            finish_call(log)
        finish_call(log)

    asyncio.run(scenario())
    assert observers == before
    stored = {(c.boot, c.step): c for c in MetricsLedger().cells(date.min)}
    assert len(stored) == 4 and {c.release for c in stored.values()} == {"pr-7"}
    for ledger, count in ((first, 2), (second, 1)):
        assert stored[ledger.boot, BOOT].data == {"s.started": 1}
        assert stored[ledger.boot, "tool.web_search"].data["s.completed"] == count


def test_observer_failure_changes_nothing(run_logs, monkeypatch):
    def broken(record, tool_name):
        raise RuntimeError

    monkeypatch.setattr(events, "observers", [broken])
    log = new_log()
    with log.phase("memory_load"):
        log.event("model", "completed")
    with pytest.raises(ValueError, match="original"), log.phase("collect"):
        raise ValueError("original")
    assert [(row["sequence"], row["status"]) for row in run_logs()] == [
        (1, "started"),
        (2, "completed"),
        (3, "completed"),
        (4, "started"),
        (5, "failed"),
    ]


def test_mock_runs_are_logged_but_not_counted(ledger, run_logs):
    log = new_log(mock=True)

    async def scenario():
        with using(UsageTracker(log=log)), log_phase("memory_load"):
            log.event("model", "completed", duration_ms=0)

    asyncio.run(scenario())
    assert len(run_logs()) == 3 and ledger.cells(date.min) == []


def test_file_keeps_neither_ids_nor_unlisted_names(clock, ledger, monkeypatch):
    monkeypatch.setenv("HEARTS_LOG_KEY_ID", "1")
    log = new_log(key_id=uuid4())
    call = uuid4()
    log.event("task", "started")
    names = ("synthetic_private", "kr_synthetic_clinic", "inspect_booking", 7)
    for name in names:
        log.event("tool", "started", tool_name=name, call_id=call)
        log.event("tool", "completed", tool_name=name, call_id=call, duration_ms=1)
    log.event("approval", "failed", tool_name=names[0], error_code=names[0])
    log.event("task", "completed", duration_ms=1)
    ledger.close()
    data = read(MetricsLedger())
    assert {step: row["s.completed"] for step, row in data.items() if "tool." in step} == {
        "tool.inspect_booking": 1,
        "tool.other": 2,
        "tool.public_data": 1,
    }
    assert data["approval"]["e.other"] == 1
    stored = ledger.path.read_bytes().decode(errors="replace")
    assert "tool.inspect_booking" in stored
    for value in (log.run_id, log.task_id, log.segment_id, log.key_id, call):
        assert str(value) not in stored and value.hex not in stored
    assert "synthetic" not in stored


def test_every_logged_stage_has_a_label():
    stages = {*get_args(events.Stage.__value__)} - {"tool", "llm"}
    roles = {f"llm.{role}" for role in ModelRole}
    tools = {f"tool.{name}" for name in events._TOOLS}
    assert stages | roles | tools <= STEPS.keys()


@pytest.mark.parametrize("name", ["pr-301", "pr-9999999", "sha-0123456789ab"])
def test_release_comes_from_the_deployment(monkeypatch, name):
    monkeypatch.setenv("HEARTS_RELEASE", name)
    assert MetricsLedger().release == name


@pytest.mark.parametrize(
    "name", ["", "pr-0", "pr-12345678", "pr-301\n", "sha-0123456789AB", "sha-0123", "main"]
)
def test_unexpected_release_is_unknown(monkeypatch, name):
    monkeypatch.setenv("HEARTS_RELEASE", name)
    assert MetricsLedger().release == "unknown"


def test_statuses_are_known_to_the_log():
    assert metrics.FAILS < metrics.ENDS < {*get_args(events.Status.__value__)}
