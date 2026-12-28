"""같은 말을 다시 받거나 여러 사실을 저장하다 멈춰도 누락, 일부 노출, 중복이 없어야 한다.

모델은 대역이다. 가상 자료만 쓴다.
"""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts import TaskStatus
from app.memory import conversation
from app.memory.conversation import SEOUL
from app.memory.store import MemoryStore
from app.runtime import runs
from tests.memory.lab.test_mc27 import Y, finish, model, poll, seed, stop
from tests.memory.lab.test_mc27 import server as server
from tests.memory.lab.test_mc27 import world as world
from tests.memory.test_conversation import said

SEAT, FOOD = "나는 창가 자리를 좋아해", "나는 매운 음식을 못 먹어"
MESSAGE = f"{SEAT}. 그리고 {FOOD}"
START = datetime(2026, 12, 28, 12, tzinfo=SEOUL)


def both(**fields):
    return model(remember=[said(SEAT), said(FOOD)], **fields)


def receive(server, request_id, *, owner=None):
    return runs.Run(
        MESSAGE, "bedrock", owner or server.owner, storage=server.storage, request_id=request_id
    )


async def words(server, owner=None):
    """다른 실행이 지금 답변에 쓸 수 있는 글. 저장할 때 붙인 날짜는 뺀다."""
    store = MemoryStore(server.storage.store, owner or server.owner)
    active = await store.load_active(at=START + timedelta(days=2))
    return [m.text.split(" (")[0] for m in active.values()]


@pytest.mark.parametrize("how", ["crash", "suspend"])
def test_facts_from_one_message_appear_together(server, how):
    async def scenario():
        async with server.open():
            store = server.storage.store
            await seed(store, server.owner, Y)
            store.hang_put = SEAT
            server.use(both())
            run = receive(server, uuid4())
            await poll(lambda: store.hung)
            during = await words(server)
            await stop(run, how)
            stopped = await words(server)
        again = server.use(model())
        async with server.open():
            assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
            assert again.count("Extraction") == 0
            assert await words(server) == [Y.text, SEAT, FOOD]
        whole = ([Y.text], [Y.text, SEAT, FOOD])
        assert during in whole and stopped in whole, (during, stopped)

    asyncio.run(scenario())


@pytest.mark.parametrize("sensitive", [False, True])
@pytest.mark.parametrize("broken", [SEAT, FOOD, ""])
def test_failed_write_does_not_leave_half_of_the_message(server, broken, sensitive):
    async def scenario():
        async with server.open():
            store = server.storage.store
            memories = await seed(store, server.owner, Y)
            await memories.decide_consent(True, at=START)
            store.fail_put = broken
            server.use(model(remember=[said(SEAT), said(FOOD, sensitive=sensitive)]))
            await finish(receive(server, uuid4()))
            left = await words(server)
        assert left == ([Y.text] if broken else [Y.text, SEAT, FOOD]), left

    asyncio.run(scenario())


@pytest.mark.xfail(strict=True, reason="처리한 요청 표시의 보관 기간을 정한 뒤 구현한다")
@pytest.mark.parametrize("later", [timedelta(minutes=1), timedelta(days=1)])
@pytest.mark.parametrize("deleted", [False, True])
def test_resent_message_is_received_once(server, monkeypatch, later, deleted):
    """첫 실행의 기록이 사라진 뒤 같은 요청 ID로 다시 받는다."""

    async def scenario():
        at, request_id = START, uuid4()
        monkeypatch.setattr(conversation, "now", lambda: at)
        async with server.open():
            server.use(both())
            assert (await finish(receive(server, request_id))).status == TaskStatus.COMPLETED
            store = MemoryStore(server.storage.store, server.owner)
            if deleted:
                (seat, _) = await store.load()
                assert await store.forget([seat]) == [seat]
        at += later
        async with server.open():
            server.use(both())
            assert (await finish(receive(server, request_id))).status == TaskStatus.COMPLETED
            left = await words(server)
        assert left == ([FOOD] if deleted else [SEAT, FOOD]), left

    asyncio.run(scenario())


@pytest.mark.parametrize("fresh", ["request", "scope"])
def test_new_request_and_other_scope_are_not_blocked(server, fresh):
    """정상 짝. 새 요청이나 다른 Scope에서 온 같은 말은 그대로 받는다."""

    async def scenario():
        request_id = uuid4()
        other = server.owner.model_copy(update={"account_id": uuid4()})
        async with server.open():
            server.use(both())
            await finish(receive(server, request_id))
            if fresh == "request":
                await finish(receive(server, uuid4()))
                assert await words(server) == [SEAT, FOOD] * 2
            else:
                await finish(receive(server, request_id, owner=other))
                assert await words(server) == await words(server, other) == [SEAT, FOOD]

    asyncio.run(scenario())
