"""본인의 민감정보는 동의한 동안에만 기억한다. 실제 모델을 호출하지 않는다."""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from app.contracts import Memory
from app.main import create_app
from app.memory.conversation import (
    RESULT_NOTE,
    MemoryPlan,
    apply_plan,
    safe_note,
    use_memory,
)
from app.memory.store import (
    CONSENT_KEY,
    SENSITIVE,
    MemoryPostgresStore,
    MemoryStore,
    SensitiveConsent,
)
from app.runtime import checkpoint
from tests.memory.test_conversation import Script, said, scope, task_for
from tests.runtime.api_helpers import HOST, local_client, shared_proxy, web
from tools.memory_lab import db

NOW = datetime(2026, 12, 28, 9, tzinfo=UTC)
LATER = NOW + timedelta(minutes=1)
PATH = "/runs/memory/sensitive-consent"
HEALTH = "나는 땅콩 알레르기가 있어"
SEAT = "창가 자리가 좋아"
OWN = Memory(text=HEALTH, source="chat:1", about_user=True)
ORDINARY = Memory(text=SEAT, source="chat:2", about_user=True)
SAVED = " 기억 1건을 저장했습니다."
WITHHELD = " 민감정보 1건은 저장에 동의했는지 확인되지 않아 저장하지 않았습니다."


@pytest.fixture
def postgres(monkeypatch):
    url = os.environ[db.TEST_URL]
    with db.connect(Path(os.environ[db.TEST_STATE]), url):
        monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
        yield checkpoint.open_storage


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.memory_db)])
def reopen(request):
    """다시 부르면 서버를 새로 시작한 것처럼 저장소를 다시 연다."""
    if request.param == "postgres":
        return request.getfixturevalue("postgres")
    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    return same


async def texts(memories):
    return [m.text for m in (await memories.load()).values()]


def hears(**script):
    return Script(remember=[said(HEALTH, sensitive=True), said(SEAT)], seen=[], **script)


async def tell(storage, owner, model, **kwargs):
    return await use_memory(
        task_for(owner, f"{HEALTH}. {SEAT}"), uuid4(), model, storage.store, **kwargs
    )


@pytest.mark.parametrize("consent", ["none", "refused", "unreadable", "broken"])
@pytest.mark.parametrize("asked", [False, True])
def test_without_consent_only_the_sensitive_words_are_dropped(reopen, monkeypatch, asked, consent):
    async def scenario():
        async with reopen() as storage:
            owner, plans = scope(), []
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [Memory(text="잊을 말", source="chat:0")])
            if consent == "refused":
                await memories.decide_consent(False, at=NOW)
            elif consent == "broken":  # 언제 동의했는지 알 수 없는 기록은 동의가 아니다.
                await storage.store.aput(
                    memories.consent_namespace, CONSENT_KEY, {"agreed": True, "decided_at": None}
                )
            elif consent == "unreadable":

                async def fail(self):
                    raise ConnectionError

                monkeypatch.setattr(MemoryStore, "consent", fail)

            async def save(plan, note):
                plans.append(plan)

            forget = [1] if asked else []
            turn = await tell(storage, owner, hears(asked=asked, forget=forget), save=save)
            left = await texts(memories)
            assert len(left) == (1 if asked else 2) and left[-1].startswith(SEAT)
            # 실행 기록에 남기는 계획에도 민감정보를 넣지 않는다.
            assert "땅콩" not in plans[0].model_dump_json() and plans[-1] is None
            note = RESULT_NOTE + " 기억 1건을 삭제했습니다." + SAVED + WITHHELD if asked else ""
            assert turn.note == note and safe_note(turn.note) == turn.note

    asyncio.run(scenario())


def test_consent_keeps_sensitive_words_until_it_is_withdrawn(reopen):
    owner = scope()
    other = owner.model_copy(update={"account_id": uuid4()})
    expired = OWN.model_copy(update={"text": "지난달 진료", "expires_at": NOW})

    async def scenario():
        async with reopen() as storage:
            for who in (owner, other):
                memories = MemoryStore(storage.store, who)
                assert await memories.consent() == SensitiveConsent()
                await memories.decide_consent(True, at=NOW)
                assert (await tell(storage, who, hears(asked=True))).note == (
                    RESULT_NOTE + " 기억 2건을 저장했습니다."
                )
            memories = MemoryStore(storage.store, owner)
            theirs = await MemoryStore(storage.store, other).consent()
            # 다른 계정의 동의로는 저장할 수 없다.
            assert await memories.remember(uuid4(), [], [expired], theirs) == (0, 1)
            agreed = await memories.consent()
            assert await memories.remember(uuid4(), [], [expired], agreed) == (1, 0)

        async with reopen() as storage:
            memories = MemoryStore(storage.store, owner)
            assert (await memories.consent()).agreed
            turn = await use_memory(
                task_for(owner, "간식 골라 줘"), uuid4(), Script(seen=[]), storage.store
            )
            assert len(turn.context.memories) == 2
            await memories.decide_consent(False, at=LATER)

        async with reopen() as storage:
            memories = MemoryStore(storage.store, owner)
            assert not (await memories.consent()).agreed
            (left,) = await texts(memories)
            assert left.startswith(SEAT)
            # 다시 동의해도 지운 기억은 돌아오지 않는다.
            await memories.decide_consent(True, at=LATER)
            assert len(await texts(memories)) == 1
            # 다른 계정의 선택과 기억은 그대로다.
            untouched = MemoryStore(storage.store, other)
            assert (await untouched.consent()).agreed and len(await texts(untouched)) == 2

    asyncio.run(scenario())


def test_agreeing_again_after_an_unreadable_record_is_a_new_consent(reopen):
    async def scenario():
        async with reopen() as storage:
            memories = MemoryStore(storage.store, scope())
            old = await memories.decide_consent(True, at=NOW)
            broken = {"agreed": True, "decided_at": None}
            await storage.store.aput(memories.consent_namespace, CONSENT_KEY, broken)
            await memories.decide_consent(False, at=NOW - timedelta(minutes=1))
            await memories.decide_consent(True, at=NOW)
            assert await memories.remember(uuid4(), [], [OWN], old) == (0, 1)
            assert await texts(memories) == []

    asyncio.run(scenario())


@pytest.mark.parametrize("again", [False, True])
def test_plan_made_before_the_withdrawal_never_stores_it(reopen, again):
    """저장한 계획을 서버가 다시 시작한 뒤 마저 처리한다. again이면 그사이 다시 동의했다."""

    async def scenario():
        async with reopen() as storage:
            memories, run_id = MemoryStore(storage.store, scope()), uuid4()
            consent = await memories.decide_consent(True, at=NOW)
            plan = MemoryPlan(
                remember=[ORDINARY], forget=[], asked=True, sensitive=[OWN], consent=consent
            )
            plan = MemoryPlan.model_validate(plan.model_dump(mode="json"))
            for _ in range(2):  # 같은 계획을 다시 처리해도 한 번만 남는다.
                note, _ = await apply_plan(plan, run_id, memories)
                assert note == RESULT_NOTE + " 기억 2건을 저장했습니다."
                assert sorted(await texts(memories)) == sorted([HEALTH, SEAT])
                # 동의한 채로 다시 동의해도 같은 동의이므로 기다리던 저장을 막지 않는다.
                assert await memories.decide_consent(True, at=LATER) == consent
            # 시계가 멈추거나 되돌아가도 철회 전후의 동의를 구별한다.
            await memories.decide_consent(False, at=NOW)
            if again:
                assert await memories.decide_consent(True, at=NOW) != consent
            note, _ = await apply_plan(plan, run_id, memories)
            assert note == RESULT_NOTE + SAVED + WITHHELD
            assert await texts(memories) == [SEAT]

    asyncio.run(scenario())


@pytest.mark.parametrize("agreed", [False, True])
def test_choice_changed_while_choosing_keeps_the_words_out_of_the_plan(reopen, agreed):
    """고르는 사이 동의하거나 철회한다. 어느 쪽이든 이번 말의 민감정보는 남기지 않는다."""

    async def scenario():
        async with reopen() as storage:
            owner, plans = scope(), []
            memories = MemoryStore(storage.store, owner)
            await memories.decide_consent(not agreed, at=NOW)

            async def save(plan, note):
                plans.append(plan)

            class Slow(Script):
                async def _agenerate(self, messages, *args, **kwargs):
                    if self.tool == "Extraction":
                        await memories.decide_consent(agreed, at=LATER)
                    return self._generate(messages)

            words = [said(HEALTH, sensitive=True), said(SEAT)]
            await tell(storage, owner, Slow(remember=words, seen=[]), save=save)
            assert (await memories.consent()).agreed is agreed
            assert "땅콩" not in plans[0].model_dump_json()
            (left,) = await texts(memories)
            assert left.startswith(SEAT)

    asyncio.run(scenario())


@pytest.mark.memory_db
def test_saving_waits_for_a_withdrawal_in_progress(postgres):
    async def scenario():
        async with postgres() as storage, postgres() as other:
            owner = scope()
            memories = MemoryStore(storage.store, owner)
            consent = await memories.decide_consent(True, at=NOW)
            async with other.store.conn.connection() as conn:
                async with conn.transaction():
                    refused = SensitiveConsent(decided_at=LATER).model_dump(mode="json")
                    await conn.execute(
                        "UPDATE store SET value = %s WHERE prefix = %s",
                        (Jsonb(refused), ".".join(memories.consent_namespace)),
                    )
                    saving = asyncio.create_task(memories.remember(uuid4(), [], [OWN], consent))
                    await asyncio.sleep(0.2)
                    assert not saving.done()
            assert await saving == (0, 1) and await texts(memories) == []

    asyncio.run(scenario())


def on(conn, owner):
    """이미 연 트랜잭션 안에서 실행하는 MemoryStore."""

    class Held:
        @asynccontextmanager
        async def connection(self):
            yield conn

    members = {"conn": Held(), "put_memory": MemoryPostgresStore.put_memory}
    return MemoryStore(type("Store", (), members)(), owner)


@pytest.mark.memory_db
@pytest.mark.parametrize("first", [False, True])
def test_simultaneous_first_choices_are_decided_in_order(postgres, first):
    async def scenario():
        async with postgres() as storage, postgres() as other:
            owner = scope()
            memories = MemoryStore(storage.store, owner)
            async with other.store.conn.connection() as conn:
                async with conn.transaction():
                    earlier = await on(conn, owner).decide_consent(first, at=NOW)
                    waiting = asyncio.create_task(memories.decide_consent(True, at=LATER))
                    await asyncio.sleep(0.2)
                    assert not waiting.done()
            later = await waiting
            assert await memories.consent() == later and later.agreed
            # 먼저 한 동의가 있으면 나중 요청이 바꾸지 않아야 기다리던 저장이 유효하다.
            assert (later == earlier) is first

    asyncio.run(scenario())


@pytest.mark.memory_db
def test_withdrawal_waits_for_saving_in_progress_and_deletes_it(postgres):
    async def scenario():
        async with postgres() as storage, postgres() as other:
            owner = scope()
            memories = MemoryStore(storage.store, owner)
            consent = await memories.decide_consent(True, at=NOW)
            async with other.store.conn.connection() as conn:
                writer = on(conn, owner)
                async with conn.transaction():
                    # 저장 문장은 실행됐지만 아직 확정되지 않았다.
                    assert await writer.remember(uuid4(), [], [OWN], consent) == (1, 0)
                    leaving = asyncio.create_task(memories.decide_consent(False, at=LATER))
                    await asyncio.sleep(0.2)
                    assert not leaving.done()
            await leaving
            assert await texts(memories) == []

    asyncio.run(scenario())


@pytest.mark.memory_db
def test_failed_deletion_leaves_the_choice_unchanged(postgres):
    async def scenario():
        async with postgres() as storage, postgres() as other:
            memories = MemoryStore(storage.store, scope())
            consent = await memories.decide_consent(True, at=NOW)
            await memories.remember(uuid4(), [], [OWN], consent)
            async with other.store.conn.connection() as conn, conn.transaction():
                await conn.execute(
                    "SELECT 1 FROM store WHERE prefix = %s AND starts_with(key, %s) FOR UPDATE",
                    (".".join(memories.namespace), SENSITIVE),
                )
                # 지울 행이 잠겨 있어 DB의 제한 시간 5초를 넘긴다.
                with pytest.raises(Exception, match="timeout"):
                    await memories.decide_consent(False, at=LATER)
            assert await memories.consent() == consent and await texts(memories) == [HEALTH]
            await memories.decide_consent(False, at=LATER)
            assert await texts(memories) == []

    asyncio.run(scenario())


def test_api_records_the_choice_and_rejects_unclear_ones(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with local_client() as client:
        assert client.get(PATH).json() == {"agreed": False, "decided_at": None}
        for body in ({}, {"agreed": "true"}, {"agreed": 1}, {"agreed": True, "user_id": "x"}):
            assert client.put(PATH, json=body).status_code == 422
        assert client.get(PATH).json()["decided_at"] is None

        agreed = client.put(PATH, json={"agreed": True}).json()
        assert agreed["agreed"] and client.get(PATH).json() == agreed
        assert client.put(PATH, json={"agreed": False}).json()["agreed"] is False

        async def fail(*args, **kwargs):
            raise RuntimeError(HEALTH)

        for name in ("consent", "decide_consent"):
            monkeypatch.setattr(MemoryStore, name, fail)
        for response in (client.get(PATH), client.put(PATH, json={"agreed": False})):
            assert response.status_code == 503 and "땅콩" not in response.text


def test_one_user_cannot_choose_for_another(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    headers = shared_proxy(monkeypatch)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    origin = {"Origin": f"https://{HOST}"}
    with TestClient(create_app(), base_url=f"http://{HOST}") as client:
        mine, yours = headers | web("dev1") | origin, headers | web("dev2") | origin
        assert client.put(PATH, json={"agreed": True}, headers=mine).status_code == 200
        assert client.get(PATH, headers=mine).json()["agreed"] is True
        assert client.get(PATH, headers=yours).json()["agreed"] is False
        assert client.put(PATH, json={"agreed": True}, headers=headers).status_code == 403


def test_explicit_forget_blocks_replay_but_withdrawal_adds_no_markers(reopen):
    async def scenario():
        async with reopen() as storage:
            memories = MemoryStore(storage.store, scope())
            consent = await memories.decide_consent(True, at=NOW)
            run_id = uuid4()
            assert await memories.remember(run_id, [], [OWN], consent) == (1, 0)
            await memories.remember(run_id, [ORDINARY])
            keys = list(await memories.load())
            assert await memories.forget(keys) == keys
            # 이미 잊은 말은 동의가 없어 저장하지 않은 것이 아니다.
            assert await memories.remember(run_id, [ORDINARY], [OWN], consent) == (0, 0)
            assert not await memories.load()
            assert await memories.remember(uuid4(), [], [OWN], consent) == (1, 0)
            await memories.decide_consent(False, at=LATER)
            assert not await memories.load()
            markers = await storage.store.asearch(("forgotten", *memories.namespace[1:]))
            assert {m.key for m in markers} == {
                hashlib.sha256(k.encode()).hexdigest() for k in keys
            }
            assert all(m.value == {} for m in markers)

    asyncio.run(scenario())
