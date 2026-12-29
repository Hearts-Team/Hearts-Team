"""앞의 답에 이어 말한 실행이 앞말을 받는지, 받으면 안 될 때 빠지는지 확인한다. 실제 모델은 부르지 않는다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.contracts import Memory
from app.core.config import CLARIFICATION_TTL
from app.core.run_access import RunAccess, bind_access
from app.memory import conversation
from app.memory.store import MemoryStore
from app.runtime import checkpoint, runs

from .api_helpers import client_for
from .run_helpers import Bank, call, new_scope, question, script, use

ASK = "숙소에 밤늦게 들어가도 되나?"
OFFER = "숙소에 전화로 확인해 드릴까요?"
OWN = Memory(text="나는 무릎이 안 좋아", source="chat:1", about_user=True)


def texts(model, index=-1):
    """모델이 받은 메시지의 (종류, 글). 시스템 지침은 뺀다."""
    return [(m.type, m.text) for m in model.ainvoke.call_args_list[index].args[0][1:]]


async def send(client, active, message, previous=None, **body):
    body |= {"message": message, "mode": body.get("mode", "mock")}
    if previous:
        body["previous_run_id"] = str(previous.id)
    view = (await client.post("/runs", json=body)).raise_for_status().json()
    (run,) = (r for r in active.values() if str(r.id) == view["run_id"])
    await asyncio.wait_for(run.worker, 5)
    return run


def converse(monkeypatch, model, scenario, *specs, storage=None, owner=None):
    use(monkeypatch, model, *specs)
    storage, owner, active = storage or checkpoint.memory_storage(), owner or new_scope(), {}

    async def go():
        async with client_for(owner, storage, active) as client:
            return await scenario(client, active)

    return asyncio.run(go())


def test_yes_continues_the_offer_but_still_needs_approval(monkeypatch):
    bank = Bank()
    model = script(OFFER, [call(amount=1)], "보냈어요")

    async def scenario(client, active):
        first = await send(client, active, ASK)
        second = await send(client, active, "응", first)
        assert texts(model) == [("human", ASK), ("ai", OFFER), ("human", "응")]
        assert second.view().status == "waiting_approval" and not bank.sent
        second.decide(runs.ApprovalStatus.APPROVED)
        await second.worker
        # 승인한 뒤에도 앞말과 도구 결과의 순서를 지킨다.
        assert [kind for kind, _ in texts(model)] == ["human", "ai", "human", "ai", "tool"]
        assert len(bank.sent) == 1

    converse(monkeypatch, model, scenario, bank.spec())


@pytest.mark.parametrize("same_key", [True, False])
def test_previous_visit_and_exchange_require_the_original_key(monkeypatch, same_key):
    owner = new_scope()
    first_key, next_key = (RunAccess(key_id=uuid4(), scope=owner) for _ in range(2))
    model = script(OFFER, "무엇을 도와드릴까요?")
    visit = (uuid4(), "가상매장 13:00")

    async def active_key(access):
        return access in (first_key, next_key)

    async def scenario(client, active):
        with bind_access(first_key, active_key):
            first = await send(client, active, ASK)
        monkeypatch.setattr(first, "suggested_visit", lambda: visit)
        with bind_access(first_key if same_key else next_key, active_key):
            second = await send(client, active, "응", first)
        assert second._prior_visit == (visit if same_key else None)
        expected = [("human", ASK), ("ai", OFFER)] if same_key else []
        assert texts(model) == [*expected, ("human", "응")]

    storage = replace(checkpoint.memory_storage(), verify_access=active_key)
    converse(monkeypatch, model, scenario, owner=owner, storage=storage)


def test_without_previous_run_id_the_request_is_unchanged(monkeypatch):
    model = script(OFFER, "무엇을 도와드릴까요?")

    async def scenario(client, active):
        await send(client, active, ASK)
        await send(client, active, "응")
        assert texts(model) == [("human", "응")]

    converse(monkeypatch, model, scenario)


def test_the_first_request_survives_several_turns_until_it_is_too_long(monkeypatch):
    long = "가" * (runs.RECENT_MAX_CHARS - 10)
    model = script(OFFER, "번호를 알려 주세요", long, "끝")

    async def scenario(client, active):
        first = await send(client, active, ASK)
        second = await send(client, active, "응", first)
        third = await send(client, active, "02-000-0000", second)
        assert texts(model) == [
            ("human", ASK),
            ("ai", OFFER),
            ("human", "응"),
            ("ai", "번호를 알려 주세요"),
            ("human", "02-000-0000"),
        ]
        await send(client, active, "고마워", third)
        assert texts(model) == [("human", "02-000-0000"), ("ai", long), ("human", "고마워")]

    converse(monkeypatch, model, scenario)


def test_answered_questions_are_carried_in_order(monkeypatch):
    model = script([question()], "확인할게요. 전화할까요?", "네")

    async def scenario(client, active):
        first = await send(client, active, ASK)
        body = {"question_id": str(first.clarification.question_id), "text": "바람숙소"}
        (await client.post(f"/runs/{first.id}/answer", json=body)).raise_for_status()
        await first.worker
        await send(client, active, "응", first)
        assert texts(model) == [
            ("human", ASK),
            ("ai", "어느 항목인가요?"),
            ("human", "바람숙소"),
            ("ai", "확인할게요. 전화할까요?"),
            ("human", "응"),
        ]

    converse(monkeypatch, model, scenario)


@pytest.mark.parametrize(
    "why", ["expired", "failed", "stranger", "unknown", "restored", "accepted", "other_mode"]
)
def test_runs_that_cannot_be_continued_start_a_new_conversation(monkeypatch, why):
    model = script("" if why == "failed" else OFFER, "무엇을 도와드릴까요?")
    storage = checkpoint.memory_storage()

    async def scenario(client, active):
        first = await send(client, active, ASK)
        if why == "expired":
            event = first.summary
            ended = event.occurred_at - CLARIFICATION_TTL
            first.summary = event.model_copy(update={"occurred_at": ended})
        elif why == "stranger":
            first.task = first.task.model_copy(update={"scope": new_scope()})
        elif why == "unknown":
            active.clear()
        elif why == "restored":
            first.restored = True
        elif why == "accepted":
            first = active[first.id] = runs.Run(
                ASK, "mock", first.task.scope, storage=storage, learn=False
            )
            model.ainvoke.side_effect = iter([AIMessage(OFFER), AIMessage("네")])
            await first.worker
        mode = "openai" if why == "other_mode" else "mock"
        await send(client, active, "응", first, mode=mode)
        assert texts(model) == [("human", "응")]

    converse(monkeypatch, model, scenario, storage=storage)


def test_an_offer_just_inside_the_limit_is_continued(monkeypatch):
    model = script(OFFER, "네")

    async def scenario(client, active):
        first = await send(client, active, ASK)
        ended = first.summary.occurred_at - CLARIFICATION_TTL + timedelta(seconds=30)
        first.summary = first.summary.model_copy(update={"occurred_at": ended})
        await send(client, active, "응", first)
        assert len(texts(model)) == 3

    converse(monkeypatch, model, scenario)


@pytest.fixture
def remembering(monkeypatch):
    """기억을 켠다. 저장하거나 지울 말은 대본으로 정하고 답변 모델이 받은 요청만 남긴다."""
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    plans = []

    async def choose(
        message,
        run_id,
        memories,
        candidates,
        order,
        model,
        now,
        delays,
        save,
        live,
        said_at,
        forgot,
        *,
        forget_only=False,
    ):
        # 기기 선호가 없는 일반 대화는 저장·삭제를 모두 판단한다.
        assert not forget_only
        plan = (
            plans.pop(0) if plans else conversation.MemoryPlan(remember=[], forget=[], asked=False)
        )
        if plan.remember or plan.forget:
            await save(plan, None)
        return plan

    monkeypatch.setattr(conversation, "_choose", choose)
    return plans


def carried(model):
    return any(OFFER in text for _, text in texts(model))


@pytest.mark.parametrize("change", [None, "used", "learned", "unrelated"])
def test_deleting_a_memory_behind_the_words_drops_them(monkeypatch, remembering, change):
    model = script(OFFER, "네", "네")
    storage, owner = checkpoint.memory_storage(), new_scope()
    memories = MemoryStore(storage.store, owner)
    learned = Memory(text="바람숙소를 예약했어", source="chat:2", about_user=True)
    remembering.append(conversation.MemoryPlan(remember=[learned], forget=[], asked=False))

    async def scenario(client, active):
        await memories.remember(uuid4(), [OWN])
        first = await send(client, active, ASK, mode="openai")
        # 앞 실행이 끝난 뒤에 생긴 기억은 앞말의 근거가 아니다.
        await memories.remember(uuid4(), [Memory(text="새 말", source="chat:3", about_user=True)])
        target = {"used": OWN.text, "learned": learned.text, "unrelated": "새 말"}.get(change)
        await memories.forget([k for k, m in (await memories.load()).items() if m.text == target])
        second = await send(client, active, "응", first, mode="openai")
        assert carried(model) == (change in (None, "unrelated"))
        # 한 번 뺀 앞말은 그다음 실행에도 돌아오지 않는다.
        await send(client, active, "그래", second, mode="openai")
        assert carried(model) == (change in (None, "unrelated"))
        assert ("ai", "네") in texts(model)

    converse(monkeypatch, model, scenario, storage=storage, owner=owner)


def test_forgetting_in_either_message_drops_the_words(monkeypatch, remembering):
    model = script(OFFER, "지웠어요", "네")
    storage, owner = checkpoint.memory_storage(), new_scope()
    memories = MemoryStore(storage.store, owner)

    async def scenario(client, active):
        await memories.remember(uuid4(), [OWN])
        (key,) = await memories.load()
        first = await send(client, active, ASK, mode="openai")
        remembering.append(conversation.MemoryPlan(remember=[], forget=[key], asked=True))
        second = await send(client, active, "무릎 얘기는 잊어 줘", first, mode="openai")
        assert await memories.load() == {} and not carried(model)
        # 지워 달라는 말에도 지운 내용이 들어 있다.
        await send(client, active, "응", second, mode="openai")
        assert not any("무릎" in text for _, text in texts(model))

    converse(monkeypatch, model, scenario, storage=storage, owner=owner)


def test_deleting_the_memory_during_the_run_drops_the_words(monkeypatch, remembering):
    storage, owner = checkpoint.memory_storage(), new_scope()
    memories = MemoryStore(storage.store, owner)
    model = script(OFFER, [call("look", "l1")], "네")
    replies = iter(model.ainvoke.side_effect)

    async def reply(messages, **kwargs):
        answer = next(replies)
        if answer.tool_calls:
            await memories.forget(await memories.load())
        return answer

    model.ainvoke.side_effect = reply

    async def scenario(client, active):
        await memories.remember(uuid4(), [OWN])
        first = await send(client, active, ASK, mode="openai")
        await send(client, active, "응", first, mode="openai")
        assert any(OFFER in text for _, text in texts(model, 1))
        for index in range(2, model.ainvoke.await_count):
            sent = texts(model, index)
            assert not any(OFFER in text or OWN.text in text for _, text in sent)

    converse(monkeypatch, model, scenario, storage=storage, owner=owner)


def test_words_dropped_just_before_sending_do_not_return_later(monkeypatch, remembering):
    storage, owner = checkpoint.memory_storage(), new_scope()
    memories = MemoryStore(storage.store, owner)
    model = script(OFFER, "네", "네")
    run_agent = runs.AgentRuntime.run

    async def forget_first(agent, task, **kwargs):
        if task.goal == "응":
            await memories.forget(await memories.load())
        return await run_agent(agent, task, **kwargs)

    monkeypatch.setattr(runs.AgentRuntime, "run", forget_first)

    async def scenario(client, active):
        await memories.remember(uuid4(), [OWN])
        first = await send(client, active, ASK, mode="openai")
        second = await send(client, active, "응", first, mode="openai")
        assert not carried(model)
        await send(client, active, "그래", second, mode="openai")
        assert not carried(model)

    converse(monkeypatch, model, scenario, storage=storage, owner=owner)


def test_words_are_restored_with_the_waiting_run(monkeypatch):
    bank = Bank()
    model = script(OFFER, [call(amount=1)], "보냈어요")
    storage = checkpoint.memory_storage()

    async def scenario(client, active):
        first = await send(client, active, ASK)
        second = await send(client, active, "응", first)
        await second.suspend()
        restored = (await runs.restore_runs(storage, None))[second.id]
        restored.decide(runs.ApprovalStatus.APPROVED)
        await asyncio.wait_for(restored.worker, 5)
        assert texts(model)[:3] == [("human", ASK), ("ai", OFFER), ("human", "응")]
        assert restored.result.message == "보냈어요" and len(bank.sent) == 1

    converse(monkeypatch, model, scenario, bank.spec(), storage=storage)


@pytest.mark.parametrize(
    ("answer", "reply"), [(OFFER, "감사합니다"), ("전화번호를 알려 주세요.", "1588-1234")]
)
def test_a_short_reply_goes_to_the_model(monkeypatch, answer, reply):
    """이어 말한 번호를 뺄셈으로 계산하거나 대답을 인사로 넘기지 않는다."""
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    model = script(answer, "전화할게요", "무엇을 도와드릴까요?", "어떤 번호인가요?")

    async def scenario(client, active):
        first = await send(client, active, ASK, mode="openai")
        second = await send(client, active, reply, first, mode="openai")
        assert second.result.message == "전화할게요"
        assert [text for _, text in texts(model)] == [ASK, answer, reply]
        # 이어 말한 것이 아니면 서버가 바로 답하고, 그 말은 다음 실행에 넘기지 않는다.
        third = await send(client, active, "감사합니다", mode="openai")
        assert third.result.message == "천만에요!" and model.ainvoke.await_count == 2
        await send(client, active, "응", third, mode="openai")
        assert [text for _, text in texts(model)] == ["응"]
        # 앞말을 넘길 수 없을 때도 이어 말한 번호를 계산하지 않는다.
        active.clear()
        last = await send(client, active, reply, first, mode="openai")
        assert last.result.message == "어떤 번호인가요?"
        assert [text for _, text in texts(model)] == [reply]

    converse(monkeypatch, model, scenario)
