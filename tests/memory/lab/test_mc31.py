"""같은 말을 다시 받거나 여러 사실을 저장하다 멈춰도 누락, 일부 노출, 중복이 없어야 한다.

모델은 대역이다. 가상 자료만 쓴다.
"""

import asyncio
import hashlib
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts import TaskStatus
from app.memory import conversation
from app.memory.conversation import SEOUL, UNKNOWN_NOTE
from app.memory.store import MemoryStore
from app.runtime import runs
from tests.memory.lab.test_mc27 import X, Y, Z, finish, model, poll, seed, stop
from tests.memory.lab.test_mc27 import server as server
from tests.memory.lab.test_mc27 import world as world
from tests.memory.test_conversation import said

SEAT, FOOD = "나는 창가 자리를 좋아해", "나는 매운 음식을 못 먹어"
MESSAGE = f"{SEAT}. 그리고 {FOOD}"
START = datetime(2026, 12, 28, 12, tzinfo=SEOUL)


def both(**fields):
    return model(remember=[said(SEAT), said(FOOD)], **fields)


def receive(server, request_id, *, owner=None, goal=MESSAGE, continues=False):
    return runs.Run(
        goal,
        "bedrock",
        owner or server.owner,
        storage=server.storage,
        request_id=request_id,
        continues=continues,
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


@pytest.mark.parametrize("memories", [[], [X, Y]], ids=["empty", "selection-failed"])
@pytest.mark.parametrize(
    ("goal", "continues"), [("내가 뭐라고 했지?", False), ("고맙습니다", True)]
)
def test_resent_question_is_recognized_without_extraction(server, memories, goal, continues):
    """앞말을 찾지 못해도, 고를 기억이 없거나 고르기에 실패해도 접수 표시는 남는다."""

    async def scenario():
        request_id = uuid4()
        async with server.open():
            await seed(server.storage.store, server.owner, *memories)
            first = server.use(model(broken="Selection"))
            run = receive(server, request_id, goal=goal, continues=continues)
            result = await finish(run)
            assert first.count("Extraction") == 0 and run.memory_note == ""
            if memories:
                assert first.count("Selection") == 1 and first.count("") == 0
                assert result.status == TaskStatus.FAILED
                assert "기억을 확인하지 못해" in result.message
            else:
                assert first.count("Selection") == 0 and first.count("") == 1
                assert result.status == TaskStatus.COMPLETED
        async with server.open():
            again = server.use(model(remember=[said(goal)]))
            retry = receive(server, request_id, goal=goal, continues=continues)
            assert (await finish(retry)).status == TaskStatus.COMPLETED
            assert again.count("Extraction") == 0
            (answer,) = [text for step, text in again.full if step == ""]
            assert UNKNOWN_NOTE in answer and all(m.text in answer for m in memories)
            assert await server.memories() == memories

    asyncio.run(scenario())


def test_resent_deletion_does_not_reach_another_memory(server):
    """남은 Y가 이제 첫 번째다. 같은 부탁을 다시 처리하면 Y까지 지운다."""

    async def scenario():
        request_id, goal = uuid4(), "내가 뭐라고 했지? 첫 번째 취향은 잊어 줘"
        async with server.open():
            await seed(server.storage.store, server.owner, X, Y)
            first = server.use(model(forget=[1], asked=True))
            run = receive(server, request_id, goal=goal)
            assert (await finish(run)).status == TaskStatus.COMPLETED
            assert first.count("Extraction") == 1 and await words(server) == [Y.text]
        async with server.open():
            again = server.use(model(forget=[1], asked=True))
            retry = receive(server, request_id, goal=goal)
            assert (await finish(retry)).status == TaskStatus.COMPLETED
            assert await words(server) == [Y.text]
        assert again.count("Extraction") == 0
        (answer,) = [text for step, text in again.full if step == ""]
        assert UNKNOWN_NOTE in answer

    asyncio.run(scenario())


def test_received_mark_does_not_stop_the_interrupted_run(server):
    """표시는 지우기 전에 남는다. 중단된 실행은 표시가 있어도 처음 고른 대로 마저 지운다."""

    async def scenario():
        async with server.open():
            store = server.storage.store
            memories = await seed(store, server.owner, X, Y, Z)
            store.hang_delete = 1
            server.use(model(forget=[1, 2], asked=True))
            request_id = uuid4()
            run = receive(server, request_id)
            await poll(lambda: store.hung)
            assert (await memories.receive(request_id, START))[:2] == (False, True)
            await stop(run, "crash")
        server.use(model())
        async with server.open():
            assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
            assert await words(server) == [Z.text]

    asyncio.run(scenario())


@pytest.mark.parametrize("forget", [[], [1]])
def test_message_that_failed_to_save_can_be_received_again(server, forget):
    """지운 뒤 저장에 실패했으면 다시 받을 때 저장만 한다. 이제 첫 번째인 Y는 지우지 않는다."""

    async def scenario():
        request_id = uuid4()
        rest = [Y.text] if forget else [X.text, Y.text]
        async with server.open():
            store = server.storage.store
            await seed(store, server.owner, X, Y)
            store.fail_put = FOOD
            server.use(both(forget=forget, asked=True))
            await finish(receive(server, request_id))
            assert await words(server) == rest
            receipt = await MemoryStore(store, server.owner).receive(request_id, START)
            assert receipt[:2] == (False, bool(forget))
        async with server.open():
            server.storage.store.fail_put = ""
            script = server.use(both(forget=forget, asked=True))
            await finish(receive(server, request_id))
            assert await words(server) == [*rest, SEAT, FOOD]
            assert (UNKNOWN_NOTE in script.full[-1][1]) == bool(forget)
            # 이제 처리를 마쳤으므로 다시 받아도 바꾸지 않는다.
            server.use(both(forget=forget, asked=True))
            await finish(receive(server, request_id))
            assert await words(server) == [*rest, SEAT, FOOD]

    asyncio.run(scenario())


def test_received_mark_has_no_words_and_no_expiry(server):
    async def scenario():
        request_id = uuid4()
        async with server.open():
            server.use(both())
            await finish(receive(server, request_id))
            store = server.storage.store
            namespace = MemoryStore(store, server.owner).received_namespace
            (mark,) = await store.asearch(namespace)
            digest = hashlib.sha256(str(request_id).encode()).hexdigest()
            assert (mark.key, mark.value) == (digest, {})
            if server.connect:
                async with store.conn.connection() as conn:
                    rows = await conn.execute(
                        "SELECT expires_at, ttl_minutes FROM store WHERE key = %s", (digest,)
                    )
                    (row,) = await rows.fetchall()
                assert row["expires_at"] is None and row["ttl_minutes"] is None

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
