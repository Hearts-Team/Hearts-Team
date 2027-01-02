"""모델의 판단과 무관하게 항상 지켜야 하는 규칙. 실제 모델을 호출하지 않는다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.contracts import Context, Memory, Scope, Task, TaskSource
from app.memory import ranking
from app.memory.retrieval import OWN_MAX_CHARS, build_context
from tools.memory_lab.request import read_memory_request


class ScriptedModel(BaseChatModel):
    """정해 둔 번호를 고르고, 받은 기억을 남긴다. ids가 None이면 고르지 않고 말로만 답한다."""

    ids: list[int] | None
    supporting_ids: list[int] = []
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.extend(read_memory_request(messages[-1].text)["memories"])
        calls = []
        if self.ids is not None:
            args = {"ids": self.ids, "supporting_ids": self.supporting_ids}
            calls = [{"name": "Selection", "args": args, "id": "call-1"}]
        message = AIMessage(content="", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])

    @property
    def _llm_type(self):
        return "scripted"


@pytest.fixture
def task():
    return Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal="저녁 먹을 곳 찾아 줘",
    )


SPICY = Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True)
MINSU = Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu")


def test_selected_memories_are_returned_unchanged(task):
    """모델은 번호만 고른다. 없는 번호와 중복은 결과에 영향을 주지 않는다."""
    parcel = Memory(text="지난주 택배 도착", source="delivery:last-week")
    model = ScriptedModel(ids=[3, 1, 3, 99])

    context = asyncio.run(build_context(task, [SPICY, parcel, MINSU], model))

    assert context.scope == task.scope
    assert context.memories == [SPICY, MINSU]


def test_expired_memory_never_reaches_model_or_context(task):
    now = datetime.now(UTC)
    old, new = now - timedelta(days=1), now + timedelta(days=1)
    expired = Memory(text="민수는 이번 주만 10시", source="chat:old", expires_at=old)
    mine = Memory(text="이번 주만 금주", source="chat:mine", expires_at=old, about_user=True)
    valid = Memory(text="민수는 다음 주까지 금주", source="chat:new", expires_at=new)
    model = ScriptedModel(ids=[1, 2, 3])

    context = asyncio.run(build_context(task, [expired, mine, valid], model))

    assert [memory["text"] for memory in model.seen] == [valid.text]
    assert context.memories == [valid]


def test_own_memories_are_passed_even_if_the_model_does_not_pick_them(task):
    """고르다 빠뜨려도 본인의 조건은 답변까지 간다. 다른 사람의 기억은 골라야 간다."""
    model = ScriptedModel(ids=[])
    context = asyncio.run(build_context(task, [MINSU, SPICY], model))
    assert context.memories == [SPICY]


def test_only_own_memories_need_no_model(task):
    model = ScriptedModel(ids=None)
    late = Memory(text="늦은 시간은 싫어", source="chat:late", about_user=True)
    assert asyncio.run(build_context(task, [SPICY, late], model)).memories == [SPICY, late]
    assert model.seen == []


@pytest.mark.parametrize(("extra", "kept"), [(0, 2), (1, 1)])
def test_own_memories_over_the_limit_are_selected_again(task, extra, kept):
    """한도를 넘으면 일부만 자르지 않고 모델이 모두 다시 고른다."""
    long = "가" * (OWN_MAX_CHARS - len(SPICY.text) + extra)
    records = [SPICY, Memory(text=long, source="chat:long", about_user=True), MINSU]
    model = ScriptedModel(ids=[1, 3])
    context = asyncio.run(build_context(task, records, model))
    assert [m["source"] for m in model.seen] == [m.source for m in records]
    assert context.memories == [*records[:kept], MINSU]


def test_model_is_told_which_memories_are_not_confirmed_as_the_users(task):
    model = ScriptedModel(ids=[])
    asyncio.run(build_context(task, [SPICY, MINSU], model))
    assert [memory["about_user"] for memory in model.seen] == [True, False]


def test_missing_selection_is_an_error_not_an_empty_context(task):
    with pytest.raises(RuntimeError):
        asyncio.run(build_context(task, [SPICY, MINSU], ScriptedModel(ids=None)))


def test_no_usable_memory_skips_the_model(task):
    model = ScriptedModel(ids=None)
    assert asyncio.run(build_context(task, [], model)).memories == []
    assert model.seen == []


def test_only_identical_evidence_is_merged_without_renumbering(task):
    now = datetime(2026, 12, 1, tzinfo=UTC)
    other_source = MINSU.model_copy(update={"source": "mail:minsu"})
    temporary = MINSU.model_copy(update={"expires_at": now + timedelta(days=1)})
    opposite = MINSU.model_copy(update={"text": "친구 민수는 회를 먹어"})
    records = [MINSU, MINSU, other_source, temporary, opposite, SPICY, SPICY]
    model = ScriptedModel(ids=[5, 4, 3, 2, 1])

    context = asyncio.run(build_context(task, records, model, now=now))

    assert [m["id"] for m in model.seen] == [1, 3, 4, 5, 6, 7]
    assert context.memories == [MINSU, other_source, temporary, opposite, SPICY, SPICY]


def test_repeated_wall_time_keeps_both_expiries_but_not_the_same_instant_twice(task):
    first = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    second = first.replace(fold=1)
    records = [
        MINSU.model_copy(update={"expires_at": at}) for at in (first, second, first.astimezone(UTC))
    ]
    model = ScriptedModel(ids=[1, 2, 3])
    now = datetime(2026, 11, 1, 5, 29, tzinfo=UTC)
    context = asyncio.run(build_context(task, records, model, now=now))
    assert [m["id"] for m in model.seen] == [1, 2]
    assert [m.expires_at.astimezone(UTC) for m in context.memories] == [
        now + timedelta(minutes=1),
        now + timedelta(minutes=61),
    ]


def test_duplicate_own_records_count_toward_the_limit_before_dedup(task):
    half = SPICY.model_copy(update={"text": "가" * (OWN_MAX_CHARS // 2)})
    records = [half, half]
    model = ScriptedModel(ids=[])
    assert asyncio.run(build_context(task, records, model)).memories == records
    assert not model.seen

    context = asyncio.run(build_context(task, [*records, SPICY], model))
    assert [m["id"] for m in model.seen] == [1, 3]
    assert not context.memories


def _size(task, records):
    return len(Context(scope=task.scope, memories=records).model_dump_json().encode())


@pytest.mark.parametrize("source", ["order", "calendar", "feed"])
def test_supplementary_evidence_shares_capacity_across_sources(task, monkeypatch, source):
    flood = [Memory(text=f"상태 {i}", source=f"{source}:{i}") for i in range(3)]
    chat = Memory(text="새 소식", source="chat:0")
    # 같은 출처 안에서는 3번의 중요도가 가장 높다. 남는 한 자리는 대화에 쓴다.
    model = ScriptedModel(ids=[], supporting_ids=[3, 3, 2, 1, 4, 99, -1])
    expected = [flood[2], chat]
    monkeypatch.setattr(ranking, "CONTEXT_MAX_TOKENS", _size(task, expected))

    context = asyncio.run(build_context(task, [*flood, chat], model))

    assert context.memories == expected


def test_one_byte_short_fails_instead_of_losing_one_side_of_a_conflict(task, monkeypatch):
    old = Memory(text='행사장 "별관"\\동에 진입 가능', source="notice:1")
    new = Memory(text='행사장 "별관"\\동에 진입 불가', source="mail:\n2")
    detail = Memory(text="행사장 안내" * 200, source="map:3")
    records = [old, detail, SPICY, new]
    expected = [old, SPICY, new]
    limit = _size(task, expected)
    monkeypatch.setattr(ranking, "CONTEXT_MAX_TOKENS", limit)
    model = ScriptedModel(ids=[4, 1], supporting_ids=[2, 4])

    context = asyncio.run(build_context(task, records, model))

    assert context.memories == expected
    assert len(context.model_dump_json().encode()) == limit
    monkeypatch.setattr(ranking, "CONTEXT_MAX_TOKENS", limit - 1)
    with pytest.raises(RuntimeError, match="Context"):
        asyncio.run(build_context(task, records, model))


def test_oversized_source_cannot_bypass_budget_on_the_own_only_path(task):
    own = SPICY.model_copy(update={"source": "chat:" + "가" * ranking.CONTEXT_MAX_TOKENS})
    model = ScriptedModel(ids=None)
    with pytest.raises(RuntimeError, match="Context"):
        asyncio.run(build_context(task, [own], model))
    assert not model.seen
