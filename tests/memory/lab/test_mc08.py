"""정정하거나 지운 뒤 옛 요청이 늦게 와도 옛값이 최신 값으로 돌아오지 않아야 한다.

모델은 대역이다. 가상 자료만 쓴다.
"""

import asyncio
import json
from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts import Memory, TaskStatus
from app.memory import conversation
from app.memory.conversation import SEOUL
from app.memory.store import MemoryStore
from app.runtime import runs
from tests.memory.lab.test_mc27 import Model, finish, model, poll, stop
from tests.memory.lab.test_mc27 import server as server
from tests.memory.lab.test_mc27 import world as world
from tests.memory.test_conversation import said

OLD, NEW = "메일 요약은 9시에 해 줘", "메일 요약은 이제 8시에 해 줘"
WEEK = "이번 주만 메일 요약은 10시에 해 줘"
# 월요일. 이번 주는 1월 3일에 끝난다.
START = datetime(2026, 12, 28, 12, tzinfo=SEOUL)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        at = START

    monkeypatch.setattr(conversation, "now", lambda: Clock.at)
    return Clock


async def tell(server, words, request_id=None, **script):
    """사용자가 한 말을 새 실행으로 받는다."""
    server.use(model(remember=[said(words)], **script))
    run = runs.Run(
        words, "bedrock", server.owner, storage=server.storage, request_id=request_id or uuid4()
    )
    assert (await finish(run)).status == TaskStatus.COMPLETED


async def current(server, at=START):
    """답변에 쓸 수 있는 글을 모델에 보내는 순서대로 반환한다."""
    active = await MemoryStore(server.storage.store, server.owner).load_active(at=at)
    return [m.text.split(" (")[0] for m in active.values()]


@pytest.mark.parametrize("change", ["corrected", "deleted"])
@pytest.mark.parametrize("restart", [False, True])
def test_late_copy_of_the_old_request_does_not_bring_back_the_old_value(
    server, clock, change, restart
):
    async def scenario():
        request_id = uuid4()
        async with server.open():
            await tell(server, OLD, request_id)
            if change == "corrected":
                await tell(server, NEW)
            else:
                memories = MemoryStore(server.storage.store, server.owner)
                await memories.forget(list(await memories.load()))
            expected = await current(server)
            clock.at += timedelta(days=1)
            if not restart:
                await tell(server, OLD, request_id)
                assert await current(server) == expected
        if restart:
            async with server.open():
                await tell(server, OLD, request_id)
                assert await current(server) == expected
        assert expected == ([OLD, NEW] if change == "corrected" else [])

    asyncio.run(scenario())


@pytest.mark.parametrize("how", ["crash", "suspend"])
@pytest.mark.parametrize("stage", ["choosing", "saving"])
def test_interrupted_old_request_does_not_become_the_latest_value(server, clock, how, stage):
    """옛 실행이 저장하기 전에 멈춘 사이 사용자가 고쳐 말했다. 재개해도 먼저 한 말이 앞에 있어야 한다."""

    async def scenario():
        async with server.open():
            entered = asyncio.Event()
            remember = MemoryStore.remember

            async def stuck(self, *args):
                entered.set()
                await asyncio.Future()

            if stage == "saving":
                server.patch.setattr(MemoryStore, "remember", stuck)
            gates = {"Extraction": asyncio.Event()} if stage == "choosing" else {}
            script = server.use(model(remember=[said(OLD)], gates=gates))
            run = runs.Run(OLD, "bedrock", server.owner, storage=server.storage, request_id=uuid4())
            await poll(lambda: entered.is_set() or (gates and script.count("Extraction")))
            await stop(run, how)
            server.patch.setattr(MemoryStore, "remember", remember)
            clock.at += timedelta(minutes=1)
            await tell(server, NEW)
            assert await current(server) == [NEW]
        server.use(model(remember=[said(OLD)]))
        async with server.open():
            assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
            left = await current(server)
        assert left == [OLD, NEW], left

    asyncio.run(scenario())


def test_saying_the_old_value_again_is_a_new_statement(server, clock):
    """정상 짝. 사용자가 새 요청으로 직접 다시 말하면 가장 최근 말로 남는다."""

    async def scenario():
        async with server.open():
            await tell(server, OLD)
            await tell(server, NEW)
            clock.at += timedelta(days=1)
            await tell(server, OLD)
            assert await current(server) == [OLD, NEW, OLD]

    asyncio.run(scenario())


def test_exception_ends_and_the_usual_setting_stays_after_a_late_copy(server, clock):
    async def scenario():
        request_id = uuid4()
        async with server.open():
            await tell(server, OLD)
            server.use(model(remember=[said(WEEK, expires_on="2027-01-03")]))
            run = runs.Run(
                WEEK, "bedrock", server.owner, storage=server.storage, request_id=request_id
            )
            await finish(run)
            assert await current(server) == [OLD, WEEK]
        clock.at = datetime(2027, 1, 4, 0, tzinfo=SEOUL)
        async with server.open():
            assert await current(server, clock.at) == [OLD]
            # 끝난 예외를 늦게 다시 받아도 다음 주의 예외가 되지 않는다.
            server.use(model(remember=[said(WEEK, expires_on="2027-01-10")]))
            run = runs.Run(
                WEEK, "bedrock", server.owner, storage=server.storage, request_id=request_id
            )
            await finish(run)
            assert await current(server, clock.at) == [OLD]

    asyncio.run(scenario())


class ByToday(Model):
    """받은 today가 속한 주의 일요일을 마지막 날로 고른다."""

    def _generate(self, messages, *args, **kwargs):
        if self.tool == "Extraction":
            today = date.fromisoformat(json.loads(messages[-1].text)["today"][:10])
            sunday = today + timedelta(days=6 - today.weekday())
            self.remember[:] = [said(WEEK, expires_on=sunday.isoformat())]
        return super()._generate(messages, *args, **kwargs)


@pytest.mark.parametrize("forget", [False, True])
@pytest.mark.parametrize("stopped", [False, True])
def test_request_that_failed_to_save_keeps_its_first_time(server, clock, forget, stopped):
    """저장에 실패한 요청을 나중에 다시 받는다. 처음 받은 날과 순서로 저장한다."""

    async def scenario():
        first, second = uuid4(), uuid4()
        clock.at = datetime(2027, 1, 3, 22, tzinfo=SEOUL)
        async with server.open():
            store = server.storage.store
            if forget:
                await tell(server, "잊을 말")
            store.fail_put = "메일"
            await tell(server, OLD, first, forget=[1] if forget else [], asked=forget)
            server.use(ByToday(seen=[], full=[], replies=[], remember=[]))
            await finish(
                runs.Run(WEEK, "bedrock", server.owner, storage=server.storage, request_id=second)
            )
            assert await current(server) == []
            store.fail_put = ""
            clock.at += timedelta(minutes=1)
            await tell(server, NEW)
        clock.at += timedelta(hours=3)
        async with server.open():
            store = server.storage.store
            server.use(ByToday(seen=[], full=[], replies=[], remember=[]))
            await finish(
                runs.Run(WEEK, "bedrock", server.owner, storage=server.storage, request_id=second)
            )
            if stopped:
                # 다시 받은 실행까지 저장하다 멈춰도 처음 받은 시각을 잃지 않는다.
                store.hang_put = OLD
                server.use(model(remember=[said(OLD)]))
                run = runs.Run(
                    OLD, "bedrock", server.owner, storage=server.storage, request_id=first
                )
                await poll(lambda: store.hung)
                await stop(run, "crash")
            else:
                await tell(server, OLD, first)
        if stopped:
            server.use(model())
            async with server.open():
                assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
        async with server.open():
            assert await current(server, clock.at) == [OLD, NEW]
            memories = MemoryStore(server.storage.store, server.owner)
            old, _ = (await memories.load()).values()
            assert "2027-01-03 일요일에 한 말" in old.text

    asyncio.run(scenario())


@pytest.mark.parametrize("how", ["crash", "suspend"])
@pytest.mark.parametrize("late", [False, True])
def test_this_week_means_the_week_it_was_said(server, clock, how, late):
    """이번 주의 마지막 날에 받고 고르기 전에 멈춘다. 다음 주에 재개하면 이미 끝난 예외다."""

    async def scenario():
        clock.at = datetime(2027, 1, 3, 22, tzinfo=SEOUL)
        async with server.open():
            await tell(server, OLD)
            gates = {"Extraction": asyncio.Event()}
            script = server.use(ByToday(seen=[], full=[], replies=[], remember=[], gates=gates))
            run = runs.Run(
                WEEK, "bedrock", server.owner, storage=server.storage, request_id=uuid4()
            )
            await poll(lambda: script.count("Extraction"))
            await stop(run, how)
        clock.at += timedelta(hours=3 if late else 1)
        server.use(ByToday(seen=[], full=[], replies=[], remember=[]))
        async with server.open():
            assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
            memories = MemoryStore(server.storage.store, server.owner)
            texts = [m.text for m in (await memories.load()).values()]
        assert len(texts) == (1 if late else 2), texts
        assert all("2027-01-03 일요일에 한 말" in text for text in texts)

    asyncio.run(scenario())


def test_facts_from_one_late_message_keep_their_order(server):
    async def scenario():
        async with server.open():
            memories = MemoryStore(server.storage.store, server.owner)
            facts = [Memory(text=f"말 {i}", source="chat:1") for i in range(5)]
            later = Memory(text="나중에 한 말", source="chat:2")
            await memories.remember(uuid4(), [later], said_at=START + timedelta(microseconds=1))
            await memories.remember(uuid4(), facts, said_at=START)
            assert list((await memories.load()).values()) == [*facts, later]

    asyncio.run(scenario())
