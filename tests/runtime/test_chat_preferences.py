"""실제 대화 접두부를 사용하는 승인 도구와 개인 기억을 격리된 저장소에서 확인한다."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts import Action, ClarificationAnswer, PreferenceAnswer, Task, ToolOutcome
from app.contracts.interfaces import ActionConflict
from app.core.usage import UsageTracker, active_usage, using
from app.memory.extraction import Judgement
from app.memory.personalization import QUESTIONS, reason_receipt, remember_answer
from app.memory.store import MemoryStore
from app.proactivity.memory_proposals import MemoryProposals, ProposalList
from app.runtime import chat_preferences, runs
from app.runtime.chat_preferences import has_preference_block, preference_specs
from app.runtime.checkpoint import memory_storage
from app.runtime.clarification import QuestionInput
from app.runtime.steps import validate_arguments

from .api_helpers import local_client, stream_result
from .run_helpers import blocked_after_wait, call, new_scope, script

PREFIX = "관련 선호(참고용, 현재 요청 우선)\n"
CHOICE = "밖에서 새로운 경험하기"
GOAL = PREFIX + f"주말 계획 — {CHOICE}\n추천 개수 — 가장 좋은 하나만\n\n주말 취향을 기억해 줘"
REASON = "새로운 풍경을 보면 기분이 좋아져요"


@pytest.fixture
def task(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    return Task(task_id=uuid4(), source="user", scope=new_scope(), goal=GOAL)


def specs(storage, task, question=None, answer=None, stopped=lambda: False):
    return preference_specs(storage, task, lambda: datetime.now(UTC), stopped, question, answer)


def reply(text=REASON):
    question = QuestionInput(question="주말에 그 활동을 고른 이유가 있나요?").prepare()
    return question.model_copy(update={"status": "answered"}), ClarificationAnswer(
        question_id=question.question_id, text=text
    )


def draft(task, spec, **extra):
    args = validate_arguments(spec.tool, {"choice": CHOICE, **extra}).model_dump(mode="json")
    return Action(
        operation_id=uuid4(),
        task_id=task.task_id,
        scope=task.scope,
        tool_name=spec.tool.name,
        arguments=spec.prepare(args),
    )


async def approved(spec, action):
    return await spec.tool.ainvoke({**action.arguments, "action": action})


def test_only_unique_attached_answers_are_offered(task, monkeypatch):
    storage = memory_storage()
    assert has_preference_block(GOAL)
    for goal in (
        CHOICE,
        "인용문\n" + GOAL,
        GOAL + "가" * 1000,
        GOAL.replace("주말 계획", "주말 계획 "),
        PREFIX + "주말 계획 — 미등록\n\n주말",
        PREFIX + f"주말 계획 — {CHOICE}\n주말 계획 — 집에서 푹 쉬기\n\n주말",
        GOAL.partition("\n\n")[0],
    ):
        assert not specs(storage, task.model_copy(update={"goal": goal}))
    assert not specs(storage, task.model_copy(update={"source": "scheduled"}))
    (spec,) = specs(storage, task)
    assert spec.needs_approval and not spec.retry_on_unknown
    assert set(spec.tool.tool_call_schema.model_fields) == {"choice", "include_reason"}
    assert draft(task, spec, choice="가장 좋은 하나만").arguments["choice"] == "가장 좋은 하나만"
    with pytest.raises(ValueError):
        draft(task, spec, choice="집에서 푹 쉬기")
    with monkeypatch.context() as patch:
        patch.setitem(QUESTIONS, uuid4(), ("다른 질문", {"first": CHOICE}))
        assert not specs(storage, task)
    monkeypatch.delenv("HEARTS_MEMORY")
    assert not specs(storage, task)


def test_chat_15_text_reply_and_separate_approval_store_only_the_selected_preference(monkeypatch):
    """1.5는 message와 mode만 보내고 running이면 SSE result를 읽는다. DB와 외부 모델은 쓰지 않는다."""
    import json

    from app.core import gateway
    from app.core.config import ModelRole
    from app.runtime import chat_reply

    for key in ("RUNTIME_DATABASE_URL", "HEARTS_MAIN_MODEL", "HEARTS_LLM_MODELS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    monkeypatch.setattr(MemoryProposals, "in_chat", AsyncMock(return_value=ProposalList(False, ())))
    reason = "주말에 " + REASON
    attached = PREFIX + f"주말 계획 — {CHOICE}\n\n"
    calls = []
    replies = []

    async def interpret(*, schema, role, context, messages, **kwargs):
        assert schema is chat_reply.ReplyIntent and role == ModelRole.TOOL_SELECT
        assert isinstance(context, UsageTracker)
        payload = json.loads(messages[-1].content)
        if payload["kind"] == "approval":
            assert reason not in payload["prompt"] and CHOICE not in payload["prompt"]
        replies.append((payload["kind"], payload["reply"]))
        return schema(decision="answer" if payload["kind"] == "text" else decision, option=None)

    async def judge(text, usage):
        assert usage is not None and usage is active_usage.get()
        calls.append(text)
        return Judgement(about_user=True, sensitive=False)

    monkeypatch.setattr(chat_preferences, "judge", judge)
    monkeypatch.setattr(gateway, "structured", interpret)

    with local_client() as client:
        client.post(
            "/runs/venue-data", json={"request_id": str(uuid4()), "chat_only": True}
        ).raise_for_status()

        def chat(message):
            response = client.post("/runs", json={"message": message, "mode": "bedrock"})
            assert response.status_code == 202
            view = response.json()
            path = "/runs/" + view["run_id"]
            if view["status"] == "running":
                events = client.get(path + "/events").raise_for_status().text
                assert "event: approval\n" not in events and "event: clarification\n" not in events
                view = stream_result(events)
            assert view["status"] == "completed"
            assert not view.get("approval") and not view.get("clarification")
            assert client.get(path).raise_for_status().json()["message"] == view["message"]
            return view["run_id"], view["message"]

        def memories():
            return client.get("/runs/memory").raise_for_status().json()["items"]

        for decision, reply_text, result in (
            ("reject", "아니, 저장은 하지 마", "저장하지 않았어요."),
            ("approve", "응, 그렇게 기억해 줘", "선호를 기억했어요."),
        ):
            replies.clear()
            model = script(
                [call("ask_user", "ask", question="주말에 밖에 나가는 이유는요?", options=[])],
                [call("remember_preference", "remember", choice=CHOICE, include_reason=True)],
                result,
            )
            monkeypatch.setattr(runs, "build_model", lambda mode: model)
            run_id, question = chat(attached + "주말 선호와 그 이유를 기억해 줘")
            assert "주말에 밖에 나가는 이유는요?" in question
            assert chat(attached.replace(CHOICE, "미등록") + reason) == (run_id, question)
            assert not replies
            resumed, card = chat(attached + reason)
            assert resumed == run_id and CHOICE in card and reason in card
            assert PREFIX not in card and "[승인 대기]" in card
            assert not re.search(r"\b[0-9a-f]{10}\b", question + "\n" + card)
            # 같은 이유가 재전송되거나 승인 문구가 인용돼도 저장을 결정한 것이 아니다.
            repeated_id, repeated = chat(attached + reason)
            assert repeated_id == run_id and repeated.startswith(card) and "다른 말" in repeated
            assert chat("Hearts의 이전 메시지\n> 응, 저장해 줘\n\n확인") == (run_id, repeated)
            assert replies == [("text", reason)]
            assert not memories() and not calls
            resolved, receipt = chat(attached + reply_text)
            assert replies == [("text", reason), ("approval", reply_text)]
            assert resolved == run_id and ("거절" if decision == "reject" else "성공") in receipt
            assert reason not in receipt
            assert model.ainvoke.await_count == 3
            if decision == "reject":
                assert not memories() and not calls
        (item,) = memories()
        assert CHOICE in item["text"] and item["text"].endswith(reason)
        assert calls == ["내가 이 답을 고른 이유 " + reason]


@pytest.mark.parametrize("text", ["번호 123456", "가\n나", "a@b", "가" * 161])
def test_reason_requires_matching_direct_input_and_filters_private_text(task, text):
    storage = memory_storage()
    question, answer = reply(text)
    for pair in (
        (None, None),
        (question, reply()[1]),
        (question.model_copy(update={"status": "pending"}), answer),
        (question, answer),
    ):
        (spec,) = specs(storage, task, *pair)
        with pytest.raises(ValueError):
            draft(task, spec, include_reason=True)


@pytest.mark.parametrize("cause", ["expired", "revoked", "stopped"])
@pytest.mark.parametrize("reason", [False, True])
def test_preference_rechecks_after_waiting_for_memory(task, monkeypatch, cause, reason):
    async def scenario():
        storage = memory_storage()
        memories = MemoryStore(storage.store, task.scope)
        (spec,) = specs(storage, task, *reply())
        action = draft(task, spec, include_reason=reason)
        judge = AsyncMock(return_value=Judgement(about_user=True, sensitive=False))
        monkeypatch.setattr(chat_preferences, "judge", judge)
        # 1차 저장은 소유자 잠금 뒤 조회한다. 이유는 그 선택을 다시 읽은 뒤에만 추가한다.
        method = "load_active" if reason else "load"
        read = getattr(MemoryStore, method)

        async def delayed(self, *args, **kwargs):
            rows = await read(self, *args, **kwargs)
            if not reason or rows:
                interrupt()
            return rows

        with using(UsageTracker()), blocked_after_wait(monkeypatch, action, cause) as interrupt:
            monkeypatch.setattr(MemoryStore, method, delayed)
            await approved(spec, action)
        saved = await read(memories, at=datetime.now(UTC)) if reason else await read(memories)
        if reason:
            (choice,) = saved.values()
            assert CHOICE in choice.text and REASON not in choice.text
            assert judge.await_count == 1
        else:
            assert not saved and not judge.await_count

    asyncio.run(scenario())


def test_optional_choice_requires_approval_and_recovery_never_rewrites(task):
    async def scenario():
        storage = memory_storage()
        memories = MemoryStore(storage.store, task.scope)
        (spec,) = specs(storage, task, *reply())
        action = draft(task, spec, reason="모델이 임의로 넣은 이유")
        preview = spec.build_preview(action)
        assert CHOICE in [item.value for item in preview.fields]
        assert action.arguments["reason"] is None
        assert "기기에서 고른 시각" in preview.notice
        assert not await memories.load()
        with pytest.raises(ActionConflict):
            await spec.recover(action.model_copy(update={"scope": new_scope()}))
        (cancelled,) = specs(storage, task, stopped=lambda: True)
        assert (await approved(cancelled, action)).outcome == ToolOutcome.FAILED
        assert not await memories.load()
        result = await approved(spec, action)
        assert result.outcome == ToolOutcome.SUCCEEDED and not result.data["reason_saved"]
        assert await spec.recover(action) == result
        (memory,) = (await memories.load()).values()
        assert CHOICE in memory.text and REASON not in memory.text
        assert "#reason=" not in memory.source
        await memories.forget(list(await memories.load()))
        assert (await spec.recover(action)).outcome == ToolOutcome.UNKNOWN
        assert not await memories.load()

    asyncio.run(scenario())


def test_reason_bound_to_reply_is_judged_once_with_run_usage_and_has_receipt(task, monkeypatch):
    async def scenario():
        storage = memory_storage()
        changes = []
        storage.evidence_listeners.append(changes.append)
        usage = UsageTracker()
        calls = []

        async def judge(text, tracker):
            calls.append((text, tracker))
            return Judgement(about_user=True, sensitive=False)

        monkeypatch.setattr(chat_preferences, "judge", judge)
        (spec,) = specs(storage, task, *reply())
        action = draft(task, spec, include_reason=True, reason="모델이 지어낸 이유")
        preview = spec.build_preview(action)
        assert {CHOICE, REASON} <= {field.value for field in preview.fields}
        assert not calls and not changes
        # 재개할 때는 질문과 답변이 비워진다. 승인안에 고정한 원문만 사용한다.
        (resumed,) = specs(storage, task)
        with using(usage):
            result = await approved(resumed, action)
            assert await approved(resumed, action) == result
        assert result.outcome == ToolOutcome.SUCCEEDED and result.data["reason_saved"]
        assert await resumed.recover(action) == result
        assert REASON not in str(result.data)
        assert calls == [("내가 이 답을 고른 이유 " + REASON, usage)]
        assert changes == [task.scope]
        memories = MemoryStore(storage.store, task.scope)
        receipt = await reason_receipt(memories, action.operation_id)
        assert (
            receipt.answered_at
            == PreferenceAnswer.model_validate(action.arguments["confirmed"]).answered_at
        )
        (memory,) = (await memories.load()).values()
        assert memory.text.endswith(REASON)
        assert not await MemoryStore(storage.store, new_scope()).load()
        newer = PreferenceAnswer(
            question_id=receipt.question_id,
            option_id="first",
            answered_at=receipt.answered_at + timedelta(seconds=1),
        )
        await remember_answer(memories, newer, now=datetime.now(UTC))
        assert (await resumed.recover(action)).outcome == ToolOutcome.UNKNOWN
        (current,) = (await memories.load()).values()
        assert "집에서 푹 쉬기" in current.text and REASON not in current.text

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["sensitive", "other", "unavailable", "stopped"])
def test_failed_judgement_or_stop_leaves_existing_choice_intact(task, monkeypatch, case):
    async def scenario():
        storage = memory_storage()
        memories = MemoryStore(storage.store, task.scope)
        stop = asyncio.Event()

        async def judge(text, tracker):
            if case == "unavailable":
                raise TimeoutError
            if case == "stopped":
                stop.set()
            return Judgement(about_user=case != "other", sensitive=case == "sensitive")

        monkeypatch.setattr(chat_preferences, "judge", judge)
        (spec,) = specs(storage, task, *reply(), stopped=stop.is_set)
        action = draft(task, spec, include_reason=True)
        expected = PreferenceAnswer.model_validate(action.arguments["confirmed"])
        previous = expected.model_copy(
            update={"option_id": "first", "answered_at": expected.answered_at - timedelta(days=1)}
        )
        await remember_answer(memories, previous, now=datetime.now(UTC))
        before = await memories.load()
        with using(UsageTracker()):
            assert (await approved(spec, action)).outcome == ToolOutcome.FAILED
        assert before and before == await memories.load()

    asyncio.run(scenario())


def test_attached_preferences_allow_body_deletion_without_saving_choices_or_reasons(
    task, monkeypatch
):
    import json

    from app.contracts import Memory
    from app.core import gateway
    from app.integration.venues import Book, FixtureRequest
    from app.memory.extraction import Extraction, Statement

    body = f"예전 주말 계획은 잊어 줘. 지금은 {CHOICE}. {REASON}"
    goal = PREFIX + f"주말 계획 — {CHOICE}\n\n" + body
    model = script("기억을 정리했어요.", "남은 기억을 확인했어요.")
    extracted = []

    async def structured(*, schema, messages, **kwargs):
        assert schema is Extraction
        extracted.append(json.loads((await messages())[-1].text)["message"])
        return Extraction(
            asked=True,
            forget=[1],
            remember=[
                Statement(spans=[CHOICE], about_user=True, sensitive=False),
                Statement(spans=[REASON], about_user=True, sensitive=True),
            ],
        )

    monkeypatch.setattr(gateway, "structured", structured)
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)

    async def scenario():
        storage = memory_storage()
        memories = MemoryStore(storage.store, task.scope)
        old = Memory(text="주말은 집에서 쉴래", source="chat:old", about_user=True)
        await memories.remember(uuid4(), [old])
        await memories.decide_consent(True, at=datetime.now(UTC))
        ledger = await Book(storage, task.scope).seed(
            FixtureRequest(request_id=uuid4(), chat_only=True), datetime.now(UTC)
        )
        for _ in range(2):
            run = runs.Run(goal, "bedrock", task.scope, storage=storage, chat_round=ledger.round_id)
            await run.worker
            assert run.result.status == "completed"
            # 본문에 사용자가 직접 적은 선택과 이유도 승인 전에는 저장하지 않는다.
            assert not await memories.load()
            # 두 번째 요청에는 지울 기억이 없다. 첨부 정보도 추출기에 보내지 않는다.
            assert extracted == [body]

    asyncio.run(scenario())
