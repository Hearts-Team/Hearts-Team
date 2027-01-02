"""대화에서 들은 말의 저장, 재사용, 삭제. 모델의 판단은 대본으로 대신하고 실제 모델을 호출하지 않는다.

memory_db로 선택하면 같은 시나리오를 PostgreSQL에서도 실행한다.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.contracts import Memory, Scope, Task, TaskStatus
from app.memory import conversation
from app.memory.conversation import SEOUL, own_words, use_memory
from app.memory.extraction import EXTRACT_PROMPT, Extraction, extract
from app.memory.retrieval import Selection, build_context
from app.memory.store import MemoryStore
from app.runtime import checkpoint, runs
from app.runtime.chat_preferences import _PREFIX
from tools.memory_lab import db
from tools.memory_lab.request import read_memory_request

NOW = datetime(2026, 12, 24, 15, 0, tzinfo=SEOUL)
BUSY = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")


class Script(BaseChatModel):
    """말에서 고를 부분은 대본대로, 기억은 저장된 것을 모두 고른다. 받은 요청을 남긴다."""

    remember: list = []
    forget: list = []
    asked: bool = False
    errors: list = []
    tool: str = ""
    max_tokens: int = 1024
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        (schema,) = tools if len(tools) == 1 else (None,)
        name = getattr(schema, "__name__", "")
        return self.model_copy(update={"tool": name if isinstance(schema, type) else ""})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append((self.tool, messages[-1].text))
        if self.errors and (error := self.errors.pop(0)):
            raise error
        if self.tool == "Extraction":
            args = {"remember": self.remember, "forget": self.forget, "asked": self.asked}
        elif self.tool == "Selection":
            memories = read_memory_request(messages[-1].text)["memories"]
            args = {"ids": [m["id"] for m in memories]}
        else:
            return self._reply(AIMessage(content="답변"))
        return self._reply(
            AIMessage(content="", tool_calls=[{"name": self.tool, "args": args, "id": "c1"}])
        )

    @staticmethod
    def _reply(message):
        return ChatResult(generations=[ChatGeneration(message=message)])

    @property
    def _llm_type(self):
        return "script"


def said(spans, about_user=True, expires_on=None, sensitive=False):
    spans = [spans] if isinstance(spans, str) else spans
    return {
        "spans": spans,
        "about_user": about_user,
        "sensitive": sensitive,
        "expires_on": expires_on,
    }


def pick(message, *statements, records=(), **script):
    model = Script(remember=list(statements), seen=[], **script)
    return asyncio.run(extract(message, records, model, source="chat:1", now=NOW))


def scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


def task_for(owner, goal):
    return Task(task_id=uuid4(), scope=owner, source="user", goal=goal)


def use_postgres(monkeypatch):
    url = os.getenv(db.TEST_URL, "").strip()
    if not url:
        pytest.skip("DB 주소 없음")
    if state := db.disposable_state():
        # restore_runs는 이전 시험의 실행까지 복구한다. 검증한 일회용 DB만 비운다.
        with db.connect(state, url):
            db.clear(url)
    monkeypatch.setenv("RUNTIME_DATABASE_URL", url)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.memory_db)])
def reopen(request, monkeypatch):
    if request.param == "postgres":
        use_postgres(monkeypatch)
        return checkpoint.open_storage
    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    return same


def test_model_schema_edits_do_not_reach_the_next_memory_request():
    schema = Extraction.model_json_schema()
    schema["$defs"]["Statement"]["properties"].pop("sensitive")
    schema["required"].clear()
    Selection.model_json_schema()["properties"].pop("ids")

    custom = Extraction.model_json_schema(ref_template="schemas/{model}")
    assert custom["properties"]["remember"]["items"]["$ref"] == "schemas/Statement"
    fresh = Extraction.model_json_schema()
    assert fresh["properties"]["remember"]["items"]["$ref"] == "#/$defs/Statement"
    assert "sensitive" in fresh["$defs"]["Statement"]["properties"]
    assert "forget" in fresh["required"]
    assert "ids" in Selection.model_json_schema()["properties"]


def test_only_the_users_exact_words_are_kept():
    message = "그 집은 전화 예약만 된대. 나 모르는 데 전화하는 거 진짜 싫어 ㅋㅋ"
    changes = pick(message, said("나 모르는 데 전화하는 거 진짜 싫어"), said("전화 예약을 싫어함"))
    (memory,) = changes.remember
    assert memory.text == "나 모르는 데 전화하는 거 진짜 싫어 (2026-12-24 목요일에 한 말)"
    assert memory.about_user and memory.source == "chat:1" and memory.expires_at is None


SPLIT = "메일 요약 10시에 해 달란 건 잊고, 이번 주만 8시에 해 줘"


@pytest.mark.parametrize(
    ("spans", "text"),
    [
        (["메일 요약", "이번 주만 8시에 해 줘"], "메일 요약 … 이번 주만 8시에 해 줘"),
        ([" 이번 주만 ", "8시에 해 줘"], "이번 주만 8시에 해 줘"),  # 건너뛴 말이 없다.
        (["해", "해"], "해 … 해"),  # 같은 말은 앞에서 고른 다음 위치에서 찾는다.
    ],
)
def test_separate_spans_become_one_memory(spans, text):
    (memory,) = pick(SPLIT, said(spans)).remember
    assert memory.text == f"{text} (2026-12-24 목요일에 한 말)"


@pytest.mark.parametrize(
    "spans",
    [
        [],
        ["메일 요약", " "],
        ["메일 요약", "아침 8시에 해 줘"],
        ["이번 주만 8시에 해 줘", "메일 요약"],
        ["메일 요약 10시에", "10시에 해 달란"],
    ],
)
def test_one_wrong_span_drops_the_whole_memory(spans):
    good = said("이번 주만 8시에 해 줘")
    (memory,) = pick(SPLIT, said(spans), good).remember
    assert memory.text.startswith("이번 주만 8시에 해 줘 (")


@pytest.mark.parametrize(
    ("message", "spans"),
    [
        ("비번은 hunter22 내 거야", ["비번은", "내 거야"]),
        ("내 거야 비번 hunter22", ["내 거야", "hunter22"]),
        # 같은 값이 비밀번호라는 말과 떨어진 곳에 다시 나온다.
        ("비번은 hunter22 내 거야, hunter22", ["내 거야", "hunter22"]),
        ("비번은 hunter22 내 거야, Hunter22", ["내 거야", "Hunter22"]),
        ("hunter22 이거 말이야, 비번이 hunter22야", ["hunter22 이거"]),
        # 원문에서는 멀어서 비밀값으로 보이지 않지만 이으면 가까워진다.
        ("비번은 내가 예전부터 계속 쓰던 바로 그걸로 할게 hunter22", ["비번은", "hunter22"]),
    ],
)
def test_a_secret_in_any_span_drops_the_whole_memory(message, spans):
    changes = pick(f"{message}. 창가 자리가 좋아", said(spans), said("창가 자리가 좋아"))
    (memory,) = changes.remember
    assert memory.text.startswith("창가 자리가 좋아 (")


@pytest.mark.parametrize(
    ("message", "quote"),
    [
        ("와이파이 비밀번호는 hunter22야", "와이파이 비밀번호는 hunter22야"),
        ("비번 hunter22야 기억해 줘", "hunter22야"),
        ("인증번호 482913 왔어", "482913 왔어"),
        ("내 카드는 4111 1111 1111 1111이야", "내 카드는 4111 1111 1111 1111이야"),
        ("주민번호 900101-1234567", "주민번호 900101-1234567"),
        ("키는 abcdEFGH1234abcdEFGH1234 이거야", "키는 abcdEFGH1234abcdEFGH1234 이거야"),
    ],
)
def test_secrets_are_dropped_even_if_the_model_picks_them(message, quote):
    assert pick(message, said(quote)).remember == []


def test_ordinary_numbers_next_to_a_secret_are_kept():
    message = "비번은 hunter22야. 그리고 내 운동화 사이즈는 265고, 암호화폐는 300만 원까지만 해"
    kept = pick(message, said("내 운동화 사이즈는 265"), said("암호화폐는 300만 원까지만 해"))
    assert len(kept.remember) == 2


def test_expiry_is_the_next_midnight_and_past_days_are_dropped():
    message = "이번 주만 10시에 해 줘. 어제는 9시였어"
    changes = pick(
        message, said("이번 주만 10시", True, "2026-12-27"), said("어제는 9시", True, "2026-12-23")
    )
    (memory,) = changes.remember
    assert memory.expires_at.isoformat() == "2026-12-28T00:00:00+09:00"


def test_forgetting_needs_an_explicit_request():
    old = Memory(text="커피 못 마셔", source="chat:0", about_user=True)
    assert pick("요즘은 커피 마셔", records=[old], forget=[1]).forget == []
    assert pick("커피 얘기 잊어 줘", records=[old], forget=[1, 1, 9, 0], asked=True).forget == [0]


QUOTE = "Iris의 이전 메시지\n> 계약서의 위약금은 300만 원이에요\n\n"


@pytest.mark.parametrize(
    ("message", "words"),
    [
        (QUOTE + "이걸로 할게", "이걸로 할게"),
        (QUOTE + "첫 줄\n\n둘째 줄", "첫 줄\n\n둘째 줄"),
        (QUOTE + "\n빈 줄로 시작", "\n빈 줄로 시작"),
        ("Iris의 이전 메시지\n> \n\n좋아", "좋아"),
        (f"{_PREFIX}여행 계획 — 바다\n\n{QUOTE}좋아", f"{_PREFIX}여행 계획 — 바다\n\n좋아"),
        # 앱이 맨 앞에 붙인 한 덩어리만 뺀다. 직접 쓴 글은 비슷해도 남긴다.
        (QUOTE + QUOTE + "좋아", QUOTE + "좋아"),
        ("이거 봐\n" + QUOTE + "좋아", None),
        ("Iris의 이전 메시지\n계약서 얘기\n\n좋아", None),
        ("Iris의 이전 메시지\n> 첫 줄\n> 둘째 줄\n\n좋아", None),
        ("Iris의 이전 메시지\n> 답이 없는 인용", None),
        ("> 계약서\n\n좋아", None),
        (f"{_PREFIX}여행 계획 — 바다\n\n좋아", None),
        ("그냥 하는 말", None),
    ],
)
def test_only_the_quote_added_by_the_app_is_removed(message, words):
    assert own_words(message) == (message if words is None else words)


def test_only_the_app_quote_header_changes_for_the_model():
    preferences = f"{_PREFIX}여행 계획 — 바다\n\n"
    body = "> Hearts 프로젝트\n\nHearts의 이전 메시지라는 표현이 맞아?"
    for name in ("Iris", "Hearts"):
        message = preferences + f"{name}의 이전 메시지\n" + body
        assert conversation.model_message(message) == preferences + "Iris의 이전 메시지\n" + body
        assert own_words(message) == preferences + body.split("\n\n")[1]
        assert conversation.model_message("예시\n" + message) == "예시\n" + message


def test_quoted_answers_are_never_saved_and_spans_stay_exact(reopen):
    goal = QUOTE + "나는 매운 걸 못 먹어. 위약금은 300만 원 말고 200만 원이었어"

    async def scenario():
        async with reopen() as storage:
            owner = scope()
            model = Script(
                remember=[
                    said("계약서의 위약금은 300만 원이에요"),
                    said("나는 매운 걸 못 먹어"),
                    said(["위약금은", "200만 원이었어"]),
                ],
                seen=[],
            )
            task = task_for(owner, goal)
            await use_memory(task, uuid4(), model, storage.store, own=own_words(goal))
            ((_, request),) = model.seen
            # "그거 잊어 줘"의 뜻을 알 수 있게 모델에는 인용까지 보낸다.
            assert read_memory_request(request)["message"] == goal
            texts = [m.text for m in (await MemoryStore(storage.store, owner).load()).values()]
            assert sorted(text.split(" (")[0] for text in texts) == [
                "나는 매운 걸 못 먹어",
                "위약금은 … 200만 원이었어",
            ]

    asyncio.run(scenario())


def test_requests_about_files_are_told_apart_from_memories(monkeypatch):
    """파일 도구가 없으면 지시문이 한 글자도 바뀌지 않는다. 구분하는 것은 모델이다."""
    prompts = []

    async def capture(*, messages, **_):
        prompts.append((messages if isinstance(messages, list) else await messages())[0].text)
        return Extraction(remember=[], forget=[], asked=False)

    monkeypatch.setattr("app.memory.extraction.gateway.structured", capture)

    async def scenario():
        storage = checkpoint.memory_storage()
        for options in ({}, {"has_files": False}, {"has_files": True}):
            task = task_for(scope(), "그 계약서 지워 줘")
            await use_memory(task, uuid4(), Script(seen=[]), storage.store, **options)

    asyncio.run(scenario())
    assert prompts[:2] == [EXTRACT_PROMPT] * 2
    assert prompts[2].startswith(EXTRACT_PROMPT)
    rule = prompts[2].removeprefix(EXTRACT_PROMPT)
    for words in ("사진, 파일, 문서", "forget은 비우고", "asked는 false", "기억도 분명히"):
        assert words in rule


def test_words_from_one_conversation_reach_a_new_one_until_forgotten(reopen):
    owner = scope()

    async def scenario():
        async with reopen() as storage:
            model = Script(remember=[said("나는 매운 걸 못 먹어")], seen=[])
            first = await use_memory(
                task_for(owner, "나는 매운 걸 못 먹어"), uuid4(), model, storage.store
            )
            assert first.context.memories == [] and first.note == ""

        async with reopen() as storage:  # 서버를 다시 시작한 뒤의 새 대화
            second = await use_memory(
                task_for(owner, "저녁 골라 줘"), uuid4(), Script(seen=[]), storage.store
            )
            (memory,) = second.context.memories
            assert memory.text.startswith("나는 매운 걸 못 먹어") and memory.about_user

            stranger = await use_memory(
                task_for(scope(), "저녁 골라 줘"), uuid4(), Script(seen=[]), storage.store
            )
            assert stranger.context.memories == []

            forget = Script(forget=[1], asked=True, seen=[])
            third = await use_memory(
                task_for(owner, "매운 거 얘기는 잊어 줘"), uuid4(), forget, storage.store
            )
            assert third.context.memories == []
            assert "1건을 삭제했습니다" in third.note and "매운" not in third.note
            assert await MemoryStore(storage.store, owner).load() == {}

    asyncio.run(scenario())


def test_scope_includes_assistant_and_account(reopen):
    owner = scope()
    others = [
        owner.model_copy(update={"assistant_id": uuid4()}),
        owner.model_copy(update={"account_id": uuid4()}),
    ]

    async def scenario():
        async with reopen() as storage:
            memory = Memory(text="비공개", source="chat:1")
            await MemoryStore(storage.store, owner).remember(uuid4(), [memory])
            for other in others:
                assert await MemoryStore(storage.store, other).load() == {}

    asyncio.run(scenario())


def test_many_memories_load_in_order_and_repeats_are_stored_once(reopen):
    owner, run_id = scope(), uuid4()
    memories = [Memory(text=f"말 {i}", source="chat:1") for i in range(510)]

    async def scenario():
        async with reopen() as storage:
            store = MemoryStore(storage.store, owner)
            for _ in range(2):
                await store.remember(run_id, memories)
            loaded = [m.text for m in (await store.load()).values()]
            assert sorted(loaded) == sorted(m.text for m in memories)

    asyncio.run(scenario())


@pytest.mark.memory_db
def test_memories_outlive_the_run_retention(monkeypatch):
    use_postgres(monkeypatch)
    owner = scope()

    async def scenario():
        async with checkpoint.open_storage() as storage:
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [Memory(text="오래 남을 말", source="chat:1")])
            async with storage.saver.conn.connection() as conn:
                row = await conn.execute(
                    "SELECT expires_at FROM store WHERE prefix = %s",
                    (".".join(memories.namespace),),
                )
                assert (await row.fetchone())["expires_at"] is None

    asyncio.run(scenario())


def test_missing_sensitive_flag_prevents_both_storage_and_deletion():
    async def scenario():
        owner = scope()
        storage = checkpoint.memory_storage()
        memories = MemoryStore(storage.store, owner)
        old = Memory(text="창가가 좋아", source="chat:1", about_user=True)
        await memories.remember(uuid4(), [old])

        health = "나는 땅콩 알레르기가 있어"
        incomplete = {"spans": [health], "about_user": True}
        model = Script(remember=[incomplete], forget=[1], asked=True)
        turn = await use_memory(
            task_for(owner, f"창가 얘기는 잊어 줘. {health}"), uuid4(), model, storage.store
        )

        assert turn.note == conversation.FAILED_NOTE
        assert list((await memories.load()).values()) == [old]

    asyncio.run(scenario())


def test_failed_saving_still_answers_and_failed_selection_does_not():
    owner = scope()

    async def scenario():
        storage = checkpoint.memory_storage()
        memory = Memory(text="지영이는 땅콩 알레르기가 있어", source="chat:0")
        await MemoryStore(storage.store, owner).remember(uuid4(), [memory])
        task = task_for(owner, "저녁 골라 줘")

        class Broken(Script):
            broken: str

            def _generate(self, *args, **kwargs):
                if self.tool == self.broken:
                    raise RuntimeError("private-detail")
                return super()._generate(*args, **kwargs)

        turn = await use_memory(task, uuid4(), Broken(broken="Extraction"), storage.store)
        assert turn.note == conversation.FAILED_NOTE
        assert turn.context.memories == [memory]
        with pytest.raises(RuntimeError):
            await use_memory(task, uuid4(), Broken(broken="Selection"), storage.store)

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["ThrottlingException", "AccessDeniedException"])
def test_selection_surfaces_first_provider_error_without_resending(code):
    task = task_for(scope(), "저녁 골라 줘")
    records = [Memory(text="민수는 매운 걸 못 먹어", source="chat:0")]

    error = ClientError({"Error": {"Code": code}}, "Converse")
    model = Script(errors=[error], seen=[])
    with pytest.raises(ClientError) as raised:
        asyncio.run(build_context(task, records, model, throttle_delays=(1, 2, 4)))
    assert raised.value is error
    assert [role for role, _ in model.seen] == ["Selection"]


async def finish(run):
    async with asyncio.timeout(5):
        await run.worker
    return run.result


@pytest.mark.parametrize("on", [True, False])
def test_run_api_uses_memory_only_when_enabled(monkeypatch, on, run_logs):
    monkeypatch.setenv("HEARTS_MEMORY", "1" if on else "0")
    model = Script(remember=[said("나는 매운 걸 못 먹어")], seen=[])
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    storage, owner = checkpoint.memory_storage(), scope()

    async def scenario():
        for message in ("나는 매운 걸 못 먹어", "저녁 골라 줘"):
            run = runs.Run(message, "bedrock", owner, storage=storage)
            assert (await finish(run)).status == TaskStatus.COMPLETED
            # 저장한 기억과 말은 실행 이벤트에 나오지 않는다.
            assert "매운" not in "".join(run.events)
        stranger = runs.Run("저녁 골라 줘", "bedrock", scope(), storage=storage)
        await finish(stranger)

    asyncio.run(scenario())
    answers = [text for tool, text in model.seen if tool == ""]
    assert ["나는 매운 걸 못 먹어 (" in text for text in answers] == [False, on, False]
    assert any(tool for tool, _ in model.seen) == on
    logs = run_logs()
    reads = [r for r in logs if r["stage"] == "memory_load" and r["status"] == "completed"]
    writes = [r for r in logs if r["stage"] == "memory_write" and r["status"] == "completed"]
    assert len(reads) == (3 if on else 0)
    assert len(writes) == int(on)
    assert {r["run_id"] for r in logs if r["stage"] == "task"} >= {
        r["run_id"] for r in reads + writes
    }
    assert "매운" not in str(logs) and "저녁" not in str(logs)


def test_restart_does_not_save_the_same_words_twice(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    owner = scope()

    async def scenario():
        storage = checkpoint.memory_storage()
        model = Script(remember=[said("나는 매운 걸 못 먹어")], seen=[])
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        started = asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with monkeypatch.context() as patch:
            patch.setattr(runs.AgentRuntime, "run", block)
            run = runs.Run("나는 매운 걸 못 먹어", "bedrock", owner, storage=storage)
            await started.wait()
            await run.suspend()
        # 재시작 사이에 사용자가 지운 기억은 되살아나지 않는다.
        store = MemoryStore(storage.store, owner)
        await store.forget(await store.load())
        restored = (await runs.restore_runs(storage, None))[run.id]
        assert (await finish(restored)).status == TaskStatus.COMPLETED
        assert await store.load() == {}

    asyncio.run(scenario())


def test_expired_exception_gives_way_to_the_usual_preference():
    now = datetime.now(SEOUL)
    usual = Memory(text="메일 요약은 9시에 해 줘", source="chat:0", about_user=True)
    this_week = Memory(
        text="이번 주만 10시에 해 줘", source="chat:1", about_user=True, expires_at=now
    )
    task = task_for(scope(), "메일 요약해 줘")
    later = this_week.model_copy(update={"expires_at": now + timedelta(days=1)})
    for exception, expected in ((later, [usual, later]), (this_week, [usual])):
        context = asyncio.run(build_context(task, [usual, exception], Script(seen=[])))
        assert context.memories == expected


def test_only_direct_memory_entries_reach_models_or_deletion(reopen):
    owner = scope()
    own = Memory(text="내 기억", source="chat:own")
    shadow = Memory(text="확장 기록", source="chat:other")

    async def scenario():
        async with reopen() as storage:
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [own])
            (key,) = await memories.load()
            extra = (*memories.namespace, "other")
            await storage.store.aput(extra, key, shadow.model_dump(mode="json"), ttl=None)
            await storage.store.aput(extra, "only-child", {"status": "other"}, ttl=None)
            assert await memories.load() == {key: own}
            model = Script(seen=[], asked=True, forget=[1])
            turn = await use_memory(task_for(owner, "잊어 줘"), uuid4(), model, storage.store)
            assert {tool for tool, _ in model.seen} == {"Selection", "Extraction"}
            for _, text in model.seen:
                assert own.text in text and shadow.text not in text
            assert not turn.context.memories and not await memories.load()
            assert (await storage.store.aget(extra, key)).value == shadow.model_dump(mode="json")

    asyncio.run(scenario())


def test_active_read_keeps_original_order_and_exact_instant(reopen):
    at = datetime(2040, 1, 1, 0, 0, 0, 1, UTC)

    async def scenario():
        async with reopen() as storage:
            memories = MemoryStore(storage.store, scope())
            expected = {}
            for zone in (UTC, SEOUL):
                for delta in (-1, 0, 1):
                    end = (at + timedelta(microseconds=delta)).astimezone(zone)
                    key = f"{zone}:{delta}"
                    row = Memory(text=key, source="chat:test", expires_at=end)
                    await storage.store.aput(
                        memories.namespace, key, row.model_dump(mode="json"), ttl=None
                    )
                    if delta > 0:
                        expected[key] = row
            old = {"text": "기한 없는 기존 기억", "source": "chat:old"}
            await storage.store.aput(memories.namespace, "old", old, ttl=None)
            expected["old"] = Memory.model_validate(old)
            active = await memories.load_active(at=at.astimezone(SEOUL))
            assert list(active.items()) == list(expected.items())
            assert len(await memories.load()) == 7

    asyncio.run(scenario())
