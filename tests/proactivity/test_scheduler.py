import asyncio
import logging
import threading
import time
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import Scope
from app.integration.collect import Change
from app.integration.connectors.gmail import GmailChanges
from app.proactivity import scheduler as scheduler_module
from app.proactivity.detection import Meaning
from app.proactivity.grouping import Match
from app.proactivity.inbox import PAYLOAD_RETENTION, STALE_AFTER, Inbox, Outcome
from app.proactivity.inbox import metadata as tables
from app.proactivity.scheduler import Connection, Scheduler
from app.proactivity.watch import Kind, Watcher
from mocks.integration import FakeMailbox

from .conftest import NOW
from .test_detection import THROTTLED, ScriptedModel, no_wait
from .test_grouping import NEW
from .test_inbox import SCOPE, Clock, Stopped, rows

MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)
OTHER_ACCOUNT = SCOPE.model_copy(update={"account_id": uuid4()})


class TooOld(Exception):
    """이력이 지워져 읽던 위치에서 이어 읽을 수 없다."""


class FakeSource:
    """Gmail이 아닌 서비스의 대역. 위치는 몇 번째까지 읽었는지를 적은 글이다."""

    def __init__(self, name="delivery"):
        self.name = name
        self.changes = []
        self.error = None
        self.expired = False
        self.asked = []
        self.while_reading = lambda: None

    def happen(self, what, at=NOW):
        number = str(len(self.changes) + 1)
        self.changes.append(Change("updated", number, number, at, {"status": what}))

    def changes_since(self, cursor):
        self.asked.append(cursor)
        if self.error:
            raise self.error
        if cursor is None:
            return [], f"n{len(self.changes)}"
        if self.expired:
            raise TooOld
        found = self.changes[int(cursor[1:]) :], f"n{len(self.changes)}"
        self.while_reading()
        return found


class AnyModel:
    """소식에 적힌 글을 그대로 뜻으로 답하고, 모두 다른 일로 본다."""

    def __init__(self, **facts):
        self.facts = facts
        self.judged = []

    def with_structured_output(self, schema, include_raw):
        parsed = NEW if schema is Match else None
        assert schema in (Meaning, Match)

        class Asker:
            async def ainvoke(_, prompt):
                if parsed:
                    return await ScriptedModel(parsed).ainvoke(prompt)
                what = prompt[1][1].split('"')[1]
                self.judged.append(what)
                meaning = Meaning(
                    steering=False, needed=True, what=what, deadline=None, **self.facts
                )
                return await ScriptedModel((meaning, "tool_use")).ainvoke(prompt)

        return Asker()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def start(url, clock):
    """부를 때마다 프로그램을 다시 켠 것처럼 같은 파일로 새로 시작한다."""
    engines = []

    def _start(model, *connections, sleep=no_wait):
        engine = sa.create_engine(url)
        engines.append(engine)
        tables.create_all(engine)
        return Scheduler(engine, model, lambda: connections, clock, sleep)

    yield _start
    for engine in engines:
        engine.dispose()


def connect(source, scope=SCOPE):
    return Connection(scope, source, (TooOld,))


def tick(scheduler, times=1):
    for _ in range(times):
        asyncio.run(scheduler.tick())


def saved(url):
    return [(row["payload"]["status"], row["outcome"]) for row in rows(url)]


def test_new_mail_is_judged_without_being_asked(start, url):
    mailbox, model = FakeMailbox(), AnyModel()
    mailbox.deliver("old", "연결하기 전의 메일", "a@example.com", 0)
    scheduler = start(model, connect(GmailChanges(mailbox)))
    tick(scheduler)
    assert rows(url) == []

    mailbox.deliver("m1", "면접 시간 변경 안내", "hr@example.com", 1901844600000)
    mailbox.mark_read("m1")
    tick(scheduler, times=2)
    [row] = rows(url)
    assert (row["source"], row["what"], row["outcome"]) == (
        "gmail",
        "면접 시간 변경 안내",
        Outcome.NEEDED,
    )
    assert model.judged == ["면접 시간 변경 안내"]


def test_mail_that_came_while_the_program_was_off_is_found(start, url):
    source = FakeSource()
    tick(start(AnyModel(), connect(source)))
    source.happen("꺼져 있을 때 옴")
    tick(start(AnyModel(), connect(source)))
    assert source.asked == [None, "n0"]
    assert saved(url) == [("꺼져 있을 때 옴", Outcome.NEEDED)]


@pytest.mark.parametrize("position_first", [True, False])
def test_stopping_between_two_writes_loses_nothing(start, url, monkeypatch, position_first):
    """소식과 읽은 위치 가운데 하나만 저장되면 소식을 잃거나 다시 가져온다."""
    source, add = FakeSource(), Inbox._add
    tick(start(AnyModel(), connect(source)))
    source.happen("배송 지연")

    def stop(self, conn, events):
        if not position_first:
            add(self, conn, events)
        raise Stopped

    with monkeypatch.context() as patch:
        patch.setattr(Inbox, "_add", stop)
        with pytest.raises(Stopped):
            tick(start(AnyModel(), connect(source)))
    assert rows(url) == []

    tick(start(AnyModel(), connect(source)), times=2)
    assert source.asked == [None, "n0", "n0", "n1"]
    assert saved(url) == [("배송 지연", Outcome.NEEDED)]


def test_failing_service_does_not_stop_the_others_and_catches_up(start, url, caplog, run_logs):
    broken, fine = FakeSource("bank"), FakeSource("delivery")
    scheduler = start(AnyModel(), connect(broken), connect(fine))
    tick(scheduler)
    broken.happen("요금 미납")
    fine.happen("배송 지연")
    broken.error = ConnectionError("계좌 110-123 요청 실패")
    tick(scheduler, times=2)
    assert [what for what, _ in saved(url)] == ["배송 지연"]
    # 오류의 글에는 개인정보가 있을 수 있어 종류만 남긴다.
    assert "bank 확인 실패" in caplog.text and "ConnectionError" in caplog.text
    assert "110-123" not in caplog.text
    logs = run_logs()
    assert not any(
        s in str(logs) for s in ["bank", "delivery", "요금 미납", "배송 지연", "110-123"]
    )
    failed = [r for r in logs if r["stage"] == "collect" and r["status"] == "failed"]
    assert len(failed) == 2
    assert len({r["run_id"] for r in failed}) == 2
    for row in failed:
        batch = [r for r in logs if r["run_id"] == row["run_id"]]
        assert batch[0]["stage"] == "scheduler" and batch[0]["call_id"] == row["parent_call_id"]
        assert [r["stage"] for r in batch if r["status"] == "completed"] == [
            "collect",
            "mail_classify",
            "mail_group",
            "mail_compare",
            "check_time",
            "scheduler",
        ]

    broken.error = None
    tick(scheduler)
    assert sorted(what for what, _ in saved(url)) == ["배송 지연", "요금 미납"]


def test_ticks_collect_new_notices_without_resending_a_failed_one(start, url):
    source, model = FakeSource(), ScriptedModel(THROTTLED)
    scheduler = start(model, connect(source))
    tick(scheduler)
    source.happen("가")
    source.happen("나", NOW + MINUTE)
    tick(scheduler)
    assert len(model.prompts) == 1
    assert saved(url) == [("가", Outcome.UNKNOWN), ("나", None)]

    source.happen("다", NOW + 2 * MINUTE)
    restored = AnyModel()
    tick(start(restored, connect(source)), times=2)
    assert restored.judged == ["나", "다"]
    assert saved(url) == [("가", Outcome.UNKNOWN), ("나", Outcome.NEEDED), ("다", Outcome.NEEDED)]


def test_disconnecting_while_reading_keeps_nothing(start, url, open_inbox):
    source = FakeSource()
    scheduler = start(AnyModel(), connect(source))
    tick(scheduler)
    source.happen("연결을 끊을 때 읽던 소식")
    source.while_reading = lambda: open_inbox().forget(SCOPE)
    tick(scheduler)
    assert rows(url) == []

    # 다시 연결하면 끊긴 동안의 소식은 가져오지 않는다.
    source.while_reading = lambda: None
    tick(scheduler)
    assert source.asked == [None, "n0", None]
    assert rows(url) == []


def test_forgetting_one_account_keeps_the_position_of_the_others(open_inbox):
    inbox = open_inbox()
    no_account = SCOPE.model_copy(update={"account_id": None})
    for scope in (SCOPE, OTHER_ACCOUNT, no_account):
        inbox.advance(scope, "delivery", [], None, "n1", NOW)
    inbox.forget(no_account)
    left = [inbox.cursor(scope, "delivery") for scope in (SCOPE, OTHER_ACCOUNT, no_account)]
    assert left == ["n1", "n1", None]


def test_slower_of_two_readers_does_not_move_the_position_back(start, url):
    source = FakeSource()
    slow, fast = (start(AnyModel(), connect(source)) for _ in range(2))
    tick(slow)
    source.happen("가")

    def overtake():
        source.while_reading = lambda: None
        source.happen("나")
        tick(fast)

    source.while_reading = overtake
    # 이미 실행 중인 루프 안에서 다른 프로그램을 돌릴 수 없어 읽는 스레드에서 돌린다.
    tick(slow)
    tick(slow)
    assert source.asked == [None, "n0", "n0", "n2"]
    assert [what for what, _ in saved(url)] == ["가", "나"]


# 이력이 지워져 놓친 소식


def test_reading_restarts_from_now_when_the_history_is_gone(start, url, caplog):
    source = FakeSource()
    scheduler = start(AnyModel(), connect(source))
    tick(scheduler)
    source.happen("이력이 지워져 놓침")
    source.expired = True
    tick(scheduler)
    assert "놓친 소식이 있음" in caplog.text

    source.expired = False
    source.happen("그 뒤에 옴")
    tick(scheduler)
    assert [what for what, _ in saved(url)] == ["그 뒤에 옴"]


# 와야 할 것이 오지 않았다고 말해도 되는 때


def missing(url, clock):
    engine = sa.create_engine(url)
    found = Watcher(engine, clock).open(SCOPE.user_id, SCOPE.assistant_id)
    engine.dispose()
    return [signal.record.what for signal in found if signal.kind is Kind.MISSING]


@pytest.fixture
def waiting(start, clock):
    """택배로 물건을 기다리는 사용자. 메일 계정도 연결돼 있다."""
    delivery, mail = FakeSource("delivery"), FakeSource("mail")
    model = AnyModel(awaiting="의자", awaited_by=NOW + DAY)
    scheduler = start(model, connect(delivery), connect(mail, OTHER_ACCOUNT))
    tick(scheduler)
    delivery.happen("의자 9일 도착 예정")
    tick(scheduler)
    return scheduler, delivery, mail


@pytest.mark.parametrize("unread", ["delivery", "mail"])
def test_nothing_is_called_missing_until_every_account_is_read(waiting, url, clock, unread):
    scheduler, delivery, mail = waiting
    source = {"delivery": delivery, "mail": mail}[unread]
    clock.now = NOW + DAY + MINUTE
    source.error = ConnectionError()
    tick(scheduler)
    assert missing(url, clock) == []

    source.error = None
    tick(scheduler)
    assert missing(url, clock) == ["의자 9일 도착 예정"]


def test_nothing_is_called_missing_when_the_answer_may_have_been_lost(waiting, url, clock):
    scheduler, delivery, _ = waiting
    clock.now = NOW + DAY / 2
    delivery.expired = True
    tick(scheduler)
    delivery.expired = False
    clock.now = NOW + DAY + MINUTE
    tick(scheduler)
    assert missing(url, clock) == []


def test_lost_history_is_forgiven_after_old_matters_are_dropped(open_inbox, clock):
    inbox = open_inbox(clock)
    inbox.advance(SCOPE, "delivery", [], None, "n1", NOW)
    inbox.advance(SCOPE, "delivery", [], "n1", "n2", NOW, lost=True)
    assert inbox.collected_until(SCOPE, "delivery") is None
    clock.now = NOW + STALE_AFTER
    inbox.advance(SCOPE, "delivery", [], "n2", "n3", clock.now)
    assert inbox.collected_until(SCOPE, "delivery") == clock.now


def test_notice_that_came_while_reading_is_not_counted_as_read(start, clock, open_inbox):
    source = FakeSource()
    scheduler = start(AnyModel(), connect(source))
    tick(scheduler)

    def take_long():
        clock.now += MINUTE

    source.while_reading = take_long
    tick(scheduler)
    assert open_inbox(clock).collected_until(SCOPE, "delivery") == NOW


def test_account_never_read_counts_as_unread(start, url, clock, open_inbox):
    scheduler = start(AnyModel(), connect(FakeSource()))
    tick(scheduler)
    until = scheduler._collected_until
    person = SCOPE.user_id, SCOPE.assistant_id
    first, second = connect(FakeSource()), connect(FakeSource(), OTHER_ACCOUNT)
    assert until([first], *person) == NOW
    assert until([first, second], *person) is None
    assert until([], *person) is None
    stranger = Scope(user_id=uuid4(), assistant_id=uuid4())
    assert until([first, connect(FakeSource(), stranger)], *person) == NOW


def test_old_originals_are_deleted_on_the_way(start, url, clock):
    source = FakeSource()
    scheduler = start(AnyModel(), connect(source))
    tick(scheduler)
    source.happen("오래된 소식")
    tick(scheduler)
    clock.now = NOW + PAYLOAD_RETENTION
    tick(scheduler)
    [row] = rows(url)
    assert row["payload"] is None


# 정해진 간격으로 되풀이하기


def run(scheduler, monkeypatch, *spent, **kwargs):
    """확인 한 번에 걸린 시간을 정해 되풀이하고, 사이에 쉰 시간을 돌려준다."""
    slept, now, left = [], [0.0], list(spent)

    async def _tick():
        result = left.pop(0)
        if isinstance(result, Exception):
            raise result
        now[0] += result

    async def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds
        if not left:
            raise Stopped

    monkeypatch.setattr(scheduler, "tick", _tick)
    monkeypatch.setattr(scheduler, "_sleep", sleep)
    monkeypatch.setattr(scheduler_module.time, "monotonic", lambda: now[0])
    with pytest.raises(Stopped):
        asyncio.run(scheduler.run(MINUTE, **kwargs))
    return slept


def test_interval_counts_from_the_start_and_does_not_pile_up(start, monkeypatch):
    # 5분 걸린 판단 뒤에 밀린 네 번을 몰아서 하지 않는다.
    assert run(start(AnyModel()), monkeypatch, 10, 300, 0) == [50, 0, 60]


def test_unexpected_error_does_not_end_the_loop(start, monkeypatch, caplog):
    done = []
    error = ValueError("메일 제목")
    slept = run(start(AnyModel()), monkeypatch, error, 0, after=lambda: done.append(1))
    assert (slept, done) == ([60, 60], [1])
    assert "ValueError" in caplog.text and "메일 제목" not in caplog.text


def test_waiting_for_a_service_does_not_block_other_work(start, url):
    source, release = FakeSource(), threading.Event()
    source.while_reading = lambda: release.wait(5)
    scheduler = start(AnyModel(), connect(source))
    tick(scheduler)

    async def scenario():
        reading = asyncio.create_task(scheduler.tick())
        began = time.monotonic()
        await asyncio.sleep(0.05)
        assert not reading.done() and time.monotonic() - began < 2
        release.set()
        await reading

    asyncio.run(scenario())


def test_log_counts_only_new_notices(start, caplog):
    caplog.set_level(logging.INFO, logger="app.proactivity.scheduler")
    source = FakeSource()
    scheduler = start(AnyModel(), connect(source))
    tick(scheduler)
    source.happen("가")
    tick(scheduler, times=2)
    assert [record.getMessage() for record in caplog.records] == ["delivery에서 새 소식 1개"]


def test_console_counts_only_own_notice_without_text(start, url, caplog, capsys):
    first, second = FakeSource(), FakeSource()
    scheduler = start(AnyModel(), connect(first), connect(second, OTHER_ACCOUNT))
    tick(scheduler)
    first.happen("synthetic-private-one")
    second.happen("synthetic-private-two")
    tick(scheduler)
    caplog.set_level(logging.INFO, logger="app.proactivity.scheduler")
    engine = sa.create_engine(url)
    try:
        scheduler_module.show(engine, NOW, SCOPE)
    finally:
        engine.dispose()
    assert "판단한 소식 1건" in caplog.text
    assert "synthetic-private" not in caplog.text + capsys.readouterr().out
