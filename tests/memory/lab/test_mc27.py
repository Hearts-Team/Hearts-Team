"""잊어 달라고 한 기억의 글은 지운 뒤 안내, 답변 요청, 실행 기록에 남지 않는다.

실제 모델을 호출하지 않는다. 지울 것을 고르는 요청에는 지우기 전의 글이 들어간다.
HEARTS_TEST_DATABASE_URL이 있으면 재시작 시나리오를 PostgreSQL에서도 실행한다.
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import InjectedToolArg, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.base import PutOp
from langgraph.store.memory import InMemoryStore

from app.contracts import Action, ApprovalStatus, Context, Memory, TaskStatus, ToolResult
from app.contracts.interfaces import ToolSpec
from app.core import throttling
from app.memory import conversation
from app.memory.conversation import (
    FAILED_NOTE,
    NOTHING_NOTE,
    RESULT_NOTE,
    UNKNOWN_NOTE,
    Turn,
    safe_note,
    use_memory,
)
from app.memory.store import MemoryStore
from app.runtime import checkpoint, runs
from tests.memory.test_conversation import BUSY, DATABASE, Script, said, scope, task_for

GOAL = "첫 번째 취향은 잊어 줘"
# X는 고르지 않아도 넘어가는 본인 기억이고, Y는 모델이 골라야 넘어간다.
X = Memory(text="표지-X 고수를 좋아해", source="chat:source-x", about_user=True)
Y = Memory(text="표지-Y 민수는 창가 자리를 좋아해", source="chat:source-y")
OLD_DONE = (
    "사용자가 기억하거나 잊어 달라고 한 부탁은 이미 처리했습니다. "
    "이 결과와 다르게 말하지 말고 짧게 알리세요. "
    + '{"저장": [], "삭제": ["표지-X 고수를 좋아해"]}'
)
# 이전 버전은 지운 뒤 저장에 실패해도 이 안내를 남기고 지운 기억을 답변에 썼다.
OLD_FAILED = (
    "이번 말은 기억에 저장하거나 지우지 못했습니다. "
    "사용자가 기억하거나 잊어 달라고 부탁했을 때만 처리하지 못했다고 말하세요."
)


class Model(Script):
    """요청 전체를 남긴다. replies가 있으면 답변 단계에서 차례로 쓴다."""

    replies: list = []
    full: list = []
    gates: dict = {}
    broken: str = ""

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.full.append((self.tool, "\n".join(m.text for m in messages)))
        if gate := self.gates.get(self.tool):
            await gate.wait()
        if self.tool and self.tool == self.broken:
            raise RuntimeError(X.text)
        if not self.tool and self.replies:
            self.seen.append((self.tool, messages[-1].text))
            return self._reply(self.replies.pop(0))
        return self._generate(messages)

    def count(self, step):
        return sum(tool == step for tool, _ in self.full)


def model(**fields):
    return Model(**{"seen": [], "full": [], "replies": []} | fields)


class Faults:
    """몇 번째 삭제와 어떤 저장을 실패시키거나 멈출지 정한다."""

    fail_delete: int | None = None
    applied = False  # 실패한 삭제가 실제로는 반영됐는지
    unreadable = False
    fail_put = ""
    fail_plan = False
    hang_delete: int | None = None  # 이만큼 지운 직후 멈춘다.
    hang_put = ""  # 이 글을 저장한 직후 멈춘다.
    hung = False
    deletes = 0

    async def hang(self):
        self.hung = True
        await asyncio.Future()

    async def adelete(self, namespace, key):
        if namespace[0] == "memories":
            self.deletes += 1
            if self.deletes == self.fail_delete:
                if self.applied:
                    await super().adelete(namespace, key)
                raise RuntimeError(X.text)
        await super().adelete(namespace, key)
        if namespace[0] == "memories" and self.deletes == self.hang_delete:
            await self.hang()

    async def aget(self, namespace, key, **kwargs):
        if self.unreadable:
            raise RuntimeError(X.text)
        return await super().aget(namespace, key, **kwargs)

    async def aput(self, namespace, key, value, *args, **kwargs):
        if self.fail_plan and value.get("memory_plan"):
            raise RuntimeError(X.text)
        await super().aput(namespace, key, value, *args, **kwargs)

    def break_put(self, text):
        if self.fail_put and self.fail_put in text:
            raise RuntimeError(text)

    async def abatch(self, ops):
        """메모리 저장소는 한 메시지의 기억을 한 번에 쓴다."""
        ops = list(ops)
        texts = [
            op.value["text"]
            for op in ops
            if isinstance(op, PutOp) and op.namespace[0] == "memories" and op.value
        ]
        for text in texts:
            self.break_put(text)
        found = await super().abatch(ops)
        if self.hang_put and any(self.hang_put in text for text in texts):
            await self.hang()
        return found

    async def put_memory(self, conn, namespace, key, value, said_at=None):
        """PostgreSQL에서는 한 메시지의 트랜잭션이 끝나기 전에 멈춘다."""
        self.break_put(value["text"])
        saved = await super().put_memory(conn, namespace, key, value, said_at)
        if self.hang_put and self.hang_put in value["text"]:
            await self.hang()
        return saved


class Store(Faults, InMemoryStore):
    pass


class PostgresStore(Faults, checkpoint.RuntimeStore):
    pass


async def seed(store, owner, *memories):
    found = MemoryStore(store, owner)
    for memory in memories:
        await found.remember(uuid4(), [memory])
    return found


def learn(script, store=None, *, goal=GOAL, memories=(X, Y)):
    """한 번 처리한 뒤의 결과와 저장소에 남은 글."""
    store = store or Store()
    owner = scope()

    async def scenario():
        found = await seed(store, owner, *memories)
        turn = await use_memory(task_for(owner, goal), uuid4(), script, store)
        return turn, [m.text for m in (await found.load()).values()]

    return asyncio.run(scenario())


def clean(text, key=None):
    return not any(mark in text for mark in ("표지-X", X.source, *([key] if key else [])))


def test_note_has_only_the_count_and_the_other_memory_stays():
    turn, left = learn(model(forget=[1], asked=True))
    assert turn.note == RESULT_NOTE + " 기억 1건을 삭제했습니다."
    assert turn.context.memories == [Y] and left == [Y.text]


def test_forgetting_hides_equal_copies_but_keeps_distinct_memories_in_order():
    other = X.model_copy(update={"about_user": False})
    expiring = X.model_copy(update={"expires_at": datetime(9999, 1, 1, tzinfo=UTC)})
    both = expiring.model_copy(update={"about_user": False})
    kept = [other, Y, expiring, X.model_copy(update={"source": Y.source})]
    # 서로 다른 키의 X 두 건 중 하나만 지워도 이번 답변에는 같은 기억이 남지 않는다.
    turn, left = learn(
        model(forget=[2, 1, 2], asked=True), memories=(X, both, X.model_copy(), *kept)
    )
    assert turn.note == RESULT_NOTE + " 기억 2건을 삭제했습니다."
    assert left == [X.text, *(m.text for m in kept)]
    assert turn.context.memories == kept


def test_saved_words_are_not_in_the_note_either():
    script = model(remember=[said("표지-새말")], forget=[1], asked=True)
    turn, left = learn(script, goal="첫 번째는 잊고 표지-새말 기억해 줘")
    assert turn.note == RESULT_NOTE + " 기억 1건을 삭제했습니다. 기억 1건을 저장했습니다."
    assert left[0] == Y.text and "표지-새말" in left[1]


@pytest.mark.parametrize("slow", ["Selection", "Extraction"])
def test_deletion_waits_until_both_requests_are_done(slow):
    async def scenario():
        owner, store, gate = scope(), Store(), asyncio.Event()
        found = await seed(store, owner, X, Y)
        script = model(forget=[1], asked=True, gates={slow: gate})
        turn = asyncio.create_task(use_memory(task_for(owner, GOAL), uuid4(), script, store))
        await poll(lambda: len(script.full) == 2 and len(script.seen) == 1)
        await asyncio.sleep(0.02)
        assert store.deletes == 0
        gate.set()
        async with asyncio.timeout(5):
            assert (await turn).context.memories == [Y]
        assert list((await found.load()).values()) == [Y]

    asyncio.run(scenario())


def test_retried_selection_never_sends_a_deleted_memory(monkeypatch):
    async def scenario():
        owner, store = scope(), Store()
        found = await seed(store, owner, X, Y)
        sent = []

        class Busy(Model):
            async def _agenerate(self, messages, *args, **kwargs):
                if self.tool == "Selection":
                    sent.append((X.text in messages[-1].text, X in (await found.load()).values()))
                    if len(sent) == 1:
                        raise BUSY
                return await super()._agenerate(messages, *args, **kwargs)

        async def wait(seconds):
            await asyncio.sleep(0.02)  # 저장할 말 고르기는 그사이 끝난다.

        monkeypatch.setattr(throttling, "sleep", wait)
        script = Busy(seen=[], full=[], replies=[], forget=[1], asked=True)
        turn = await use_memory(
            task_for(owner, GOAL), uuid4(), script, store, throttle_delays=(1, 2)
        )
        assert sent == [(True, True), (True, True)]  # 두 번 모두 지우기 전이다.
        assert turn.context.memories == [Y] and list((await found.load()).values()) == [Y]

    asyncio.run(scenario())


def test_second_deletion_fails_and_only_the_first_is_reported():
    store = Store()
    store.fail_delete = 2
    turn, left = learn(model(forget=[1, 2], asked=True), store)
    assert turn.note == RESULT_NOTE + " 기억 1건을 삭제했습니다. 기억 1건은 지우지 못했습니다."
    assert left == [Y.text] and turn.context.memories == [Y]


def test_deletion_that_only_lost_its_response_counts_as_deleted():
    store = Store()
    store.fail_delete, store.applied = 1, True
    turn, left = learn(model(forget=[1], asked=True), store)
    assert turn.note == RESULT_NOTE + " 기억 1건을 삭제했습니다."
    assert left == [Y.text] and turn.context.memories == [Y]


@pytest.mark.parametrize("broken", ["", "Selection"])
def test_unconfirmed_deletion_stops_the_answer(caplog, broken):
    store = Store()
    store.fail_delete, store.unreadable = 1, True
    with pytest.raises(RuntimeError):
        learn(model(forget=[1], asked=True, broken=broken), store)
    assert clean(caplog.text)


def test_failed_save_after_deletion_keeps_the_deletion(caplog):
    store = Store()
    store.fail_put = "둘째"
    script = model(remember=[said("첫째"), said("둘째"), said("셋째")], forget=[1], asked=True)
    turn, left = learn(script, store, goal="첫 번째는 잊고 첫째 둘째 셋째 기억해 줘")
    assert turn.note == (
        RESULT_NOTE + " 기억 1건을 삭제했습니다. 기억 3건은 저장했는지 확인하지 못했습니다."
    )
    # 한 메시지의 기억은 일부만 남기지 않는다.
    assert turn.context.memories == [Y] and left == [Y.text]
    assert clean(caplog.text) and "둘째" not in caplog.text


def test_failed_extraction_deletes_nothing():
    turn, left = learn(model(forget=[1], asked=True, broken="Extraction"))
    assert turn == Turn(turn.context, FAILED_NOTE)
    assert turn.context.memories == [X, Y] and left == [X.text, Y.text]


@pytest.mark.parametrize(("asked", "note"), [(True, NOTHING_NOTE), (False, "")])
def test_nothing_to_do(asked, note):
    turn, left = learn(model(forget=[9], asked=asked))
    assert turn.note == note and left == [X.text, Y.text]


@pytest.mark.parametrize(
    "note",
    ["", FAILED_NOTE, NOTHING_NOTE, UNKNOWN_NOTE, RESULT_NOTE + " 기억 12건을 삭제했습니다."],
)
def test_current_notes_are_reused(note):
    assert safe_note(note) == note


@pytest.mark.parametrize(
    "note",
    [OLD_DONE, OLD_FAILED, X.text, RESULT_NOTE + " " + X.text, f"{FAILED_NOTE}\n{X.text}"],
)
def test_other_notes_are_replaced_without_learning_again(note):
    async def scenario():
        owner, store, script = scope(), Store(), model(forget=[1], asked=True)
        found = await seed(store, owner, Y)
        turn = await use_memory(task_for(owner, GOAL), uuid4(), script, store, note=note)
        assert turn.note == UNKNOWN_NOTE and turn.context.memories == [Y]
        assert script.count("Extraction") == 0 and len(await found.load()) == 1

    asyncio.run(scenario())


# 실제 실행: 저장된 기록과 대화를 다시 열어 이어 간다.


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    return World(monkeypatch)


@pytest.fixture(
    params=[
        "memory",
        pytest.param("postgres", marks=pytest.mark.skipif(not DATABASE, reason="DB 주소 없음")),
    ]
)
def server(request, world, monkeypatch):
    """world.open()을 다시 부르면 서버를 새로 시작한 것처럼 저장소를 다시 연다."""
    if request.param == "postgres":
        monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)
        monkeypatch.setattr(checkpoint, "RuntimeStore", PostgresStore)
        world.connect = checkpoint.open_storage
    return world


class World:
    def __init__(self, monkeypatch):
        self.patch = monkeypatch
        self.storage = checkpoint.Storage(InMemorySaver(), Store())
        self.connect = None
        self.owner = scope()
        self.paid = []
        self.block_payment = False
        self.lookup = AsyncMock(return_value=[])
        monkeypatch.setattr(runs.public_tools, "select", self.lookup)

        @tool
        async def pay(memo: str, *, action: Annotated[Action, InjectedToolArg]) -> ToolResult:
            """돈을 보낸다."""
            self.paid.append(memo)
            if self.block_payment:
                await asyncio.Future()
            return ToolResult(operation_id=action.operation_id, outcome="succeeded")

        monkeypatch.setattr(
            runs.Run, "_tools", lambda run: ([ToolSpec(tool=pay, needs_approval=True)], [])
        )

    @asynccontextmanager
    async def open(self):
        if self.connect is None:
            vars(self.storage.store).update(hang_delete=None, hang_put="")
            yield
            return
        async with self.connect() as self.storage:
            yield

    async def memories(self):
        return list((await MemoryStore(self.storage.store, self.owner).load()).values())

    def use(self, script):
        self.patch.setattr(runs, "build_model", lambda mode: script)
        return script

    def start(self):
        return runs.Run(GOAL, "bedrock", self.owner, storage=self.storage)

    async def start_old(self, note, script, until):
        """이전 버전이 지운 글을 안내에 넣고 답변하던 상태에서 서버를 멈춘다."""
        self.use(script)
        context = Context(scope=self.owner, memories=[Y])

        async def old(*args, save, **kwargs):
            await save(None, note)
            return Turn(context, note)

        with self.patch.context() as patch:
            # 옛 서버에는 대화를 검증할 근거가 없었다. 중단한 뒤 새 서버에서만 검사한다.
            patch.setattr(conversation, "use_memory", old)
            patch.setattr(runs.Run, "_unsafe_checkpoint", AsyncMock(return_value=None))
            patch.setattr(runs, "MemoryInput", Mock(return_value=None))
            run = self.start()
            async with asyncio.timeout(5):
                await until(run)
            await run.suspend()
        return run

    async def reopen(self, run):
        return (await runs.restore_runs(self.storage, None))[run.id]

    async def record(self, run):
        item = await self.storage.store.aget(runs.RUNS, str(run.id))
        return json.dumps(item.value, ensure_ascii=False) if item else ""


async def finish(run):
    async with asyncio.timeout(5):
        await run.worker
    return run.result


async def poll(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def pay_call(memo="점심"):
    return AIMessage(content="", tool_calls=[{"name": "pay", "args": {"memo": memo}, "id": "p1"}])


def test_run_never_sends_or_stores_the_forgotten_words(world, caplog):
    caplog.set_level(logging.DEBUG)

    async def scenario():
        found = await seed(world.storage.store, world.owner, X, Y)
        key = next(iter(await found.load()))
        gate = asyncio.Event()
        script = world.use(model(forget=[1], asked=True, gates={"": gate}))
        run = world.start()
        await poll(lambda: script.count("") == 1)
        record = await world.record(run)
        assert RESULT_NOTE in record and clean(record, key)
        gate.set()
        assert (await finish(run)).status == TaskStatus.COMPLETED
        answers = [text for step, text in script.full if step == ""]
        assert answers and all(clean(text, key) and Y.text in text for text in answers)
        stream = "".join([part async for part in run.stream(0)])
        assert clean(stream, key) and clean(caplog.text, key)

    asyncio.run(scenario())


def test_failed_save_does_not_bring_the_memory_back_to_the_answer(world):
    async def scenario():
        await seed(world.storage.store, world.owner, X, Y)
        world.storage.store.fail_put = "취향"
        script = world.use(model(remember=[said("취향")], forget=[1], asked=True))
        assert (await finish(world.start())).status == TaskStatus.COMPLETED
        (answer,) = [text for step, text in script.full if step == ""]
        assert clean(answer) and Y.text in answer

    asyncio.run(scenario())


def test_unconfirmed_deletion_fails_the_run_before_the_answer(world, caplog):
    async def scenario():
        await seed(world.storage.store, world.owner, X, Y)
        world.storage.store.fail_delete, world.storage.store.unreadable = 1, True
        script = world.use(model(forget=[1], asked=True))
        run = world.start()
        result = await finish(run)
        assert result.status == TaskStatus.FAILED and "기억을 확인하지 못해" in result.message
        assert "끝까지 처리했는지 확인하지 못했어요" in result.message
        assert script.count("") == 0
        assert clean("".join(run.events)) and clean(caplog.text)

    asyncio.run(scenario())


def test_restart_after_deletion_does_not_delete_another(server):
    """남은 Y가 이제 첫 번째다. 다시 처리하면 Y까지 지운다."""

    async def scenario():
        async with server.open():
            await seed(server.storage.store, server.owner, X, Y)
            script = server.use(model(forget=[1], asked=True, gates={"": asyncio.Event()}))
            run = server.start()
            await poll(lambda: script.count("") == 1)
            await run.suspend()
        again = server.use(model(forget=[1], asked=True))
        async with server.open():
            assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
            assert again.count("Extraction") == 0 and await server.memories() == [Y]
        (answer,) = [text for step, text in again.full if step == ""]
        assert "1건을 삭제했습니다" in answer and Y.text in answer and clean(answer)

    asyncio.run(scenario())


async def stop(run, how):
    """crash는 종료 절차 없이 죽는다. 그 뒤로는 아무것도 저장하지 않는다."""
    if how == "suspend":
        await run.suspend()
    else:
        run.suspending = True
        run.worker.cancel()
        await asyncio.gather(run.worker, return_exceptions=True)


Z = Memory(text="표지-Z 조용한 곳이 좋아", source="chat:source-z", about_user=True)


@pytest.mark.parametrize("how", ["crash", "suspend"])
@pytest.mark.parametrize(
    ("hang", "forget", "remember", "left", "counts"),
    [
        ({"hang_delete": 1}, [1], [], [Y, Z], "1건을 삭제했습니다."),
        ({"hang_delete": 1}, [1, 2], [], [Z], "2건을 삭제했습니다."),
        ({"hang_delete": 1}, [1], ["취향"], [Y, Z, "취향"], "1건을 삭제했습니다. 기억 1건을 저장"),
        ({"hang_put": "첫"}, [1], ["첫", "취향"], [Y, Z, "첫", "취향"], "삭제했습니다. 기억 2건을"),
    ],
)
def test_restart_halfway_finishes_only_the_first_choice(
    server, how, hang, forget, remember, left, counts
):
    async def scenario():
        async with server.open():
            store = server.storage.store
            await seed(store, server.owner, X, Y, Z)
            vars(store).update(hang)
            server.use(model(forget=forget, remember=[said(r) for r in remember], asked=True))
            run = server.start()
            await poll(lambda: store.hung)
            await stop(run, how)
            assert json.loads(await server.record(run))["memory_note"] is None

        # 다시 고르면 다른 기억을 지우고 다른 말을 저장한다.
        again = server.use(model(forget=[1], remember=[said("번째")], asked=True))
        async with server.open():
            assert (await finish(await server.reopen(run))).status == TaskStatus.COMPLETED
            texts = [m.text.split(" (")[0] for m in await server.memories()]
        assert again.count("Extraction") == 0
        assert texts == [m if isinstance(m, str) else m.text for m in left]
        (answer,) = [text for step, text in again.full if step == ""]
        assert counts in answer and clean(answer)

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["none", "withdrawn", "agreed_again", "off"])
def test_restart_stores_sensitive_words_only_under_the_same_consent(server, change):
    at = datetime(2026, 12, 28, 9, tzinfo=UTC)

    async def scenario():
        async with server.open():
            store = server.storage.store
            memories = await seed(store, server.owner, X, Y)
            await memories.decide_consent(True, at=at)
            store.hang_delete = 1
            words = [said("취향"), said("첫", sensitive=True)]
            server.use(model(forget=[1], remember=words, asked=True))
            run = server.start()
            await poll(lambda: store.hung)
            await stop(run, "crash")

        server.use(model())
        with server.patch.context() as patch:
            async with server.open():
                memories = MemoryStore(server.storage.store, server.owner)
                if change in ("withdrawn", "agreed_again"):
                    await memories.decide_consent(False, at=at + timedelta(minutes=1))
                if change == "agreed_again":
                    await memories.decide_consent(True, at=at + timedelta(minutes=2))
                if change == "off":
                    patch.setenv("HEARTS_MEMORY", "0")
                result = await finish(await server.reopen(run))
                assert result.status == TaskStatus.COMPLETED
                texts = [m.text.split(" (")[0] for m in await server.memories()]
        expected = {"none": [Y.text, "취향", "첫"], "off": [Y.text]}
        assert texts == expected.get(change, [Y.text, "취향"])

    asyncio.run(scenario())


@pytest.mark.parametrize("broken", ["model", "lookup", "load", "off"])
def test_restart_that_fails_still_finishes_the_first_choice(server, broken):
    """재시작한 뒤 답변을 준비하지 못해도 고른 대로 지우고, 지운 사실을 알린다."""

    async def scenario():
        async with server.open():
            store = server.storage.store
            await seed(store, server.owner, X, Y, Z)
            store.hang_delete = 1
            server.use(model(forget=[1, 2], remember=[said("취향")], asked=True))
            run = server.start()
            await poll(lambda: store.hung)
            await stop(run, "crash")

        again = server.use(model(forget=[1], asked=True))
        with server.patch.context() as patch:
            fail = AsyncMock(side_effect=RuntimeError(X.text))
            if broken == "model":
                patch.setattr(runs, "build_model", Mock(side_effect=RuntimeError(X.text)))
            elif broken == "lookup":
                server.lookup.side_effect = RuntimeError(X.text)
            elif broken == "load":
                patch.setattr(MemoryStore, "load_active", fail)
            else:
                patch.setenv("HEARTS_MEMORY", "0")
            async with server.open():
                restored = await server.reopen(run)
                result = await finish(restored)
                assert await server.record(run) == ""
        async with server.open():
            texts = [m.text.split(" (")[0] for m in await server.memories()]
        assert again.count("Extraction") == 0 and clean(result.message)
        if broken == "off":  # 기억을 껐으면 새로 저장하지 않는다.
            assert result.status == TaskStatus.COMPLETED and texts == [Z.text]
            assert "2건을 삭제했습니다" in again.full[-1][1] and clean(again.full[-1][1])
        else:
            assert result.status == TaskStatus.FAILED and texts == [Z.text, "취향"]
            assert "기억 2건은 이미 지웠어요" in result.message

    asyncio.run(scenario())


def test_failed_answer_tells_what_was_already_deleted(world):
    """지운 사실을 모르고 같은 말을 다시 보내면 남은 Y까지 지운다."""

    async def scenario():
        found = await seed(world.storage.store, world.owner, X, Y)
        world.use(model(forget=[1], asked=True, broken="Selection"))
        result = await finish(world.start())
        assert result.status == TaskStatus.FAILED and list((await found.load()).values()) == [Y]
        assert "기억 1건은 이미 지웠어요" in result.message and clean(result.message)

    asyncio.run(scenario())


def test_failure_without_deletion_adds_nothing(world):
    async def scenario():
        await seed(world.storage.store, world.owner, X, Y)
        world.use(model(broken="Selection"))
        message = (await finish(world.start())).message
        assert message == "기억을 확인하지 못해 답변을 멈췄어요. 다시 시도해 주세요."

    asyncio.run(scenario())


def test_nothing_changes_unless_the_plan_is_saved(world, caplog):
    async def scenario():
        found = await seed(world.storage.store, world.owner, X, Y)
        world.storage.store.fail_plan = True
        script = world.use(model(forget=[1], remember=[said("취향")], asked=True))
        assert (await finish(world.start())).status == TaskStatus.COMPLETED
        assert list((await found.load()).values()) == [X, Y]
        assert FAILED_NOTE in script.full[-1][1] and clean(caplog.text)

    asyncio.run(scenario())


def test_plan_is_dropped_once_the_result_is_saved(world):
    async def scenario():
        await seed(world.storage.store, world.owner, X, Y)
        script = world.use(model(forget=[1], asked=True, gates={"": asyncio.Event()}))
        run = world.start()
        await poll(lambda: script.count("") == 1)
        assert json.loads(await world.record(run))["memory_plan"] is None
        await run.cancel()

    asyncio.run(scenario())


def test_cancel_stops_the_changes_and_leaves_no_record(server):
    """고르기가 끝난 뒤 저장을 기다리다 취소해도 뒤늦게 지우거나 기록을 되살리지 않는다."""

    async def scenario():
        async with server.open():
            await seed(server.storage.store, server.owner, X, Y)
            gate = asyncio.Event()
            script = server.use(model(forget=[1], asked=True, gates={"Extraction": gate}))
            run = server.start()
            await poll(lambda: len(script.seen) == 1)  # Selection의 응답이 나갔다.
            await asyncio.sleep(0.02)
            await run.cancel()
            gate.set()
            await asyncio.sleep(0.05)
            assert run.result.status == TaskStatus.CANCELLED
            assert await server.record(run) == ""
            assert await server.memories() == [X, Y]

    asyncio.run(scenario())


OLD_NOTES = pytest.mark.parametrize("note", [OLD_DONE, OLD_FAILED, "알 수 없는 형식 " + X.text])


@OLD_NOTES
def test_old_note_without_a_saved_conversation_continues_and_restarts_again(world, note):
    async def scenario():
        await seed(world.storage.store, world.owner, Y)
        started = asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with world.patch.context() as patch:
            patch.setattr(runs.AgentRuntime, "run", block)
            run = await world.start_old(note, model(), lambda _: started.wait())
        assert note in json.loads(await world.record(run))["memory_note"]

        script = world.use(model(forget=[1], asked=True, gates={"": asyncio.Event()}))
        run = await world.reopen(run)
        await poll(lambda: script.count("") == 1)
        assert UNKNOWN_NOTE in script.full[-1][1] and clean(script.full[-1][1])
        assert clean(await world.record(run)) and script.count("Extraction") == 0
        await run.suspend()

        # 안내를 바꾼 뒤 저장한 대화는 멈추지 않는다.
        world.use(model())
        assert (await finish(await world.reopen(run))).status == TaskStatus.COMPLETED

    asyncio.run(scenario())


@OLD_NOTES
@pytest.mark.parametrize("crash", [False, True])
def test_old_conversation_stops_before_any_model_or_lookup(server, note, crash):
    async def scenario():
        old = model(gates={"": asyncio.Event()})

        async def answering(run):
            await poll(lambda: old.count("") == 1)

        async with server.open():
            run = await server.start_old(note, old, answering)
        assert note in old.full[0][1]
        server.lookup.reset_mock()
        script = server.use(model())
        if crash:  # 안내만 바꿔 저장하고 다시 죽어도 저장된 대화를 믿지 않는다.
            check = AsyncMock(side_effect=asyncio.Future)
            async with server.open():
                with server.patch.context() as patch:
                    patch.setattr(runs.Run, "_unsafe_checkpoint", check)
                    patch.setattr(runs.Run, "_finish", AsyncMock())
                    again = await server.reopen(run)
                    await poll(lambda: check.await_count)
                    await again.suspend()
                assert UNKNOWN_NOTE in await server.record(run)
        async with server.open():
            restored = await server.reopen(run)
            result = await finish(restored)
            assert await server.record(run) == ""
        assert result.status == TaskStatus.FAILED and "이어 가지 않았어요" in result.message
        assert "이미 실행됐을 수" not in result.message
        assert script.full == [] and server.lookup.await_count == 0
        assert clean("".join(restored.events))

    asyncio.run(scenario())


@pytest.mark.parametrize("memory", ["1", "0"])
@pytest.mark.parametrize("status", [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED])
def test_old_conversation_waiting_for_approval_stops_too(server, status, memory):
    async def scenario():
        async def waiting(run):
            await poll(lambda: run.waiting and run.worker.done())

        async with server.open():
            run = await server.start_old(OLD_DONE, model(replies=[pay_call()]), waiting)
        server.patch.setenv("HEARTS_MEMORY", memory)
        script = server.use(model())
        async with server.open():
            restored = await server.reopen(run)
            assert restored.waiting and restored.decide(status)
            result = await finish(restored)
        assert result.status == TaskStatus.FAILED and "이어 가지 않았어요" in result.message
        assert "이미 실행됐을 수" not in result.message
        assert server.paid == [] and script.full == []

    asyncio.run(scenario())


def test_old_conversation_stopped_during_a_tool_says_it_may_have_run(server):
    async def scenario():
        server.block_payment = True

        async def paying(run):
            await poll(lambda: run.waiting)
            run.decide(ApprovalStatus.APPROVED)
            await poll(lambda: server.paid)

        async with server.open():
            run = await server.start_old(OLD_DONE, model(replies=[pay_call()]), paying)
        script = server.use(model())
        async with server.open():
            result = await finish(await server.reopen(run))
        assert result.status == TaskStatus.FAILED and "이미 실행됐을 수" in result.message
        assert server.paid == ["점심"] and script.full == []

    asyncio.run(scenario())


def test_current_conversation_waiting_for_approval_still_resumes(server):
    async def scenario():
        async with server.open():
            await seed(server.storage.store, server.owner, X, Y)
            server.use(model(forget=[1], asked=True, replies=[pay_call()]))
            run = server.start()
            await poll(lambda: run.waiting and run.worker.done())
            await run.suspend()
        script = server.use(model())
        async with server.open():
            restored = await server.reopen(run)
            restored.decide(ApprovalStatus.APPROVED)
            assert (await finish(restored)).status == TaskStatus.COMPLETED
        assert server.paid == ["점심"] and script.count("Extraction") == 0
        assert all(clean(text) and Y.text in text for _, text in script.full)

    asyncio.run(scenario())
