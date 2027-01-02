"""첨부한 파일이 접수부터 답변, 재시작, 삭제까지 어디에 남는지 확인한다. 모두 가상 자료다."""

import asyncio
import json
import logging
from base64 import b64encode
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessageChunk, HumanMessage, ToolMessage

from app.contracts import ApprovalStatus, ClarificationAnswer, Memory, Task
from app.contracts.files import FileKind, FileProblem
from app.core.bedrock_limiter import verify_evidence
from app.core.config import CLARIFICATION_TTL, ModelRole, ModelRoutes
from app.memory import conversation
from app.memory.extraction import Changes
from app.memory.store import MemoryStore
from app.runtime import AgentRuntime, checkpoint, file_tools, planner, router, runs
from app.runtime.file_tools import FOLLOW_UPS, GONE, NO_TEXT, FileInput
from app.runtime.venue_tools import VenueTools

from .api_helpers import client_for
from .run_helpers import call, new_scope, question, script, tool_result, until
from .test_continue_answer import send
from .test_file_budget import FakeFiles, stored

ASK = "이게 뭐야?"
TOOLS = {"find_files", "open_file", "delete_files"}
OWNER = new_scope()
QUOTE = "Hearts의 이전 메시지\n> 계약서에 QUOTED-ANSWER라고 적혀 있어요\n\n"


@pytest.fixture
def lab(monkeypatch):
    """파일 저장소 대역. 설명 요청은 어떤 파일로 시작했는지만 남긴다."""
    for name in ("HEARTS_MAIN_MODEL", "HEARTS_LLM_MODELS", "HEARTS_MEMORY"):
        monkeypatch.delenv(name, raising=False)
    files = FakeFiles(OWNER)
    files.described = []

    async def describe(service, file_ids, model, versions):
        files.described.append(list(file_ids))

    for module in (runs, router):
        monkeypatch.setattr(module, "files_for", lambda storage, scope: files.owned_by(scope))
    monkeypatch.setattr(file_tools, "describe", describe)
    return files


def talk(monkeypatch, model, scenario, *, storage=None):
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    storage, active = storage or checkpoint.memory_storage(), {}

    async def go():
        async with client_for(OWNER, storage, active) as client:
            return await scenario(client, active, storage)

    return asyncio.run(go())


def attach(*files):
    return {"files": [str(f.file_id) for f in files], "mode": "openai"}


def seen(model, index=-1):
    """모델이 받은 요청 메시지의 글과 붙은 블록의 종류."""
    messages = model.ainvoke.await_args_list[index].args[0]
    request = [m for m in messages if isinstance(m, HumanMessage)][-1]
    if isinstance(request.content, str):
        return request.content, []
    texts = [b["text"] for b in request.content if b["type"] == "text"]
    return "\n".join(texts), [b["type"] for b in request.content if b["type"] != "text"]


def offered(model):
    return {tool.name for tool in model.bind_tools.call_args.args[0]}


async def saved(storage, run):
    """DB에 저장되는 값. 실행 기록과 이 실행의 모든 체크포인트다."""
    row = await storage.store.aget(runs.RUNS, str(run.id))
    config = {"configurable": {"thread_id": str(run.id)}}
    checkpoints = "".join([repr(item) async for item in storage.saver.alist(config)])
    assert row and checkpoints
    return row.value, checkpoints


def test_only_file_ids_are_saved_logged_or_shown(monkeypatch, lab, caplog):
    caplog.set_level(logging.DEBUG)
    photo = lab.put(stored("NAME-A.jpg", sent=False), b"BODY-A")
    old = lab.put(
        stored("NAME-B.txt", FileKind.DOCUMENT, summary="SUMMARY-B", said="SAID-B"), "BODY-B"
    )
    ref = old.file_id.hex[:8]
    model = script(
        [call("find_files", "f1", query="")], [call("open_file", "o1", ref=ref)], [question()], "컵"
    )

    # SDK 없는 모델 대역에서도 설명 생성에 필요한 전송 직전 확인을 거친다.
    replies = model.ainvoke.side_effect

    async def invoke(*args, **kwargs):
        await verify_evidence(before_send=True)
        return next(replies)

    model.ainvoke.side_effect = invoke

    async def scenario(client, active, storage):
        run = await send(client, active, ASK, **attach(photo))
        assert run.view().status == "waiting_clarification"
        record, checkpoints = await saved(storage, run)
        assert record["files"] == [str(photo.file_id)] and str(old.file_id) in checkpoints
        assert record["file_revisions"][str(photo.file_id)] == photo.revision
        assert photo.blob not in json.dumps(record) and old.blob not in json.dumps(record)

        kept = json.dumps(record, ensure_ascii=False) + checkpoints
        kept += "".join(run.events) + run.view().model_dump_json() + repr(run.trace.snapshot())
        listing = model.ainvoke.await_args_list[1].args[0][-1]
        assert isinstance(listing, ToolMessage)
        for marker in ("NAME-B", "SUMMARY-B", "SAID-B"):
            assert marker in listing.text
        text, blocks = seen(model)
        assert blocks == ["image_url"]
        for marker in ("NAME-A", "NAME-B", "BODY-B"):
            assert marker in text
        markers = ["NAME-", "SUMMARY-B", "SAID-B", "BODY-", b64encode(b"BODY-A").decode()]

        answer = {"question_id": str(run.clarification.question_id), "text": "부엌"}
        (await client.post(f"/runs/{run.id}/answer", json=answer)).raise_for_status()
        await run.worker
        assert run.result.message == "컵" and seen(model)[1] == ["image_url"]
        kept += "".join(run.events) + run.view().model_dump_json() + caplog.text
        activities = await storage.activities.page(OWNER, limit=5, offset=0)
        kept += activities.model_dump_json()
        assert not [marker for marker in markers if marker in kept]
        # 끝난 실행의 메모리에도 이름과 설명을 든 객체를 남기지 않는다.
        assert run._file_input is None
        assert await storage.store.aget(runs.RUNS, str(run.id)) is None

    talk(monkeypatch, model, scenario)
    assert lab.sends == [((photo.file_id,), ASK)]
    assert lab.described == [[photo.file_id]] * len(lab.described) and lab.described


@pytest.mark.parametrize(
    "change",
    [
        {"voice": True},
        {"mode": "mock"},
        {"mode": "bedrock"},
        {"files": []},
        {"files": [str(uuid4()) for _ in range(6)]},
        {"files": [str(OWNER.user_id)] * 2},
        {"files": ["not-a-uuid"]},
    ],
)
def test_unsupported_requests_are_rejected_before_touching_files(monkeypatch, lab, change):
    photo = lab.put(stored(sent=False))

    async def scenario(client, active, _):
        body = {"message": ASK, **attach(photo), **change}
        reply = await client.post("/runs", json=body)
        assert reply.status_code == 422 and not active and not lab.sends

    talk(monkeypatch, script(), scenario)


def test_mobile_runs_cannot_have_files():
    body = router.StartRun.model_construct(
        message=ASK, mode="openai", files=[uuid4()], mobile=object(), voice=False
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(router.begin_run(body, Mock()))
    assert error.value.status_code == 422


@pytest.mark.parametrize("why", ["deleted", "expired", "stranger", "one_of_two", "off", "error"])
def test_a_missing_file_starts_no_run(monkeypatch, lab, why):
    photo = stored("SECRET-NAME.jpg", sent=False)
    if why == "expired":
        photo = photo.model_copy(update={"expires_at": datetime.now(UTC)})
    if why not in ("deleted", "one_of_two"):
        owner = OWNER.model_copy(update={"account_id": uuid4()})
        lab.put(photo, scope=owner if why == "stranger" else OWNER)
    files = [photo, lab.put(stored(sent=False))] if why == "one_of_two" else [photo]
    if why == "off":
        monkeypatch.setattr(router, "files_for", lambda storage, scope: None)
    if why == "error":
        monkeypatch.setattr(FakeFiles, "send", AsyncMock(side_effect=OSError("SECRET-NAME")))

    async def scenario(client, active, _):
        reply = await client.post("/runs", json={"message": ASK, **attach(*files)})
        problem = FileProblem("unavailable" if why == "error" else "missing")
        assert (reply.status_code, reply.json()) == (problem.status, {"detail": problem.detail})
        assert not active

    talk(monkeypatch, script(), scenario)


def test_a_retry_returns_the_first_run_even_after_the_file_is_gone(monkeypatch, lab):
    photo, other = lab.put(stored(sent=False)), lab.put(stored(sent=False))
    model = script("컵")

    async def scenario(client, active, _):
        body = {"message": ASK, "request_id": str(uuid4()), **attach(photo)}
        first = (await client.post("/runs", json=body)).raise_for_status().json()
        await active[next(iter(active))].worker
        lab.rows.clear()
        again = (await client.post("/runs", json=body)).raise_for_status().json()
        assert again["run_id"] == first["run_id"] and len(lab.sends) == 1
        for change in (attach(other), attach(photo, other), {"files": None}):
            reply = await client.post("/runs", json=body | change)
            assert reply.status_code == 409
        assert len(active) == 1 and len(lab.sends) == 1

    talk(monkeypatch, model, scenario)
    assert model.ainvoke.await_count == 1


@pytest.mark.parametrize("late", ["sent", "missing"])
def test_simultaneous_retries_start_one_run(monkeypatch, lab, late):
    photo = lab.put(stored(sent=False))
    model = script("컵")
    waiting, gate, original = [], asyncio.Event(), FakeFiles.send

    async def scenario(client, active, _):
        async def send_file(self, ids, said):
            waiting.append(said)
            first = len(waiting) == 1
            await gate.wait()
            if not first and late == "missing":
                # 첫 요청이 접수된 뒤에 파일이 지워져도 같은 실행을 돌려준다.
                await until(lambda: active)
                raise FileProblem("missing")
            return await original(self, ids, said)

        monkeypatch.setattr(FakeFiles, "send", send_file)
        body = {"message": ASK, "request_id": str(uuid4()), **attach(photo)}
        posts = [asyncio.create_task(client.post("/runs", json=body)) for _ in range(3)]
        await until(lambda: len(waiting) == 3)
        assert not active
        gate.set()
        replies = await asyncio.gather(*posts)
        assert [r.status_code for r in replies] == [202] * 3
        assert len({r.json()["run_id"] for r in replies}) == len(active) == 1
        (run,) = active.values()
        await run.worker

    talk(monkeypatch, model, scenario)
    assert model.ainvoke.await_count == 1


def test_a_full_server_does_not_extend_the_files(monkeypatch, lab):
    photo = lab.put(stored(sent=False))

    def busy():
        raise HTTPException(429, "실행 중인 요청이 많습니다.")

    async def scenario(client, active, _):
        monkeypatch.setattr(router, "check_capacity", busy)
        reply = await client.post("/runs", json={"message": ASK, **attach(photo)})
        assert reply.status_code == 429 and not lab.sends and not active

    talk(monkeypatch, script(), scenario)


def test_follow_up_questions_look_at_the_same_photo(monkeypatch, lab):
    photo = lab.put(stored("머그컵.jpg", sent=False))
    model = script(*["답"] * (FOLLOW_UPS + 2))

    async def scenario(client, active, _):
        run = await send(client, active, ASK, **attach(photo))
        for turn in range(1, FOLLOW_UPS + 2):
            run = await send(client, active, "다른 데도 금 간 곳 있어?", run, mode="openai")
            text, blocks = seen(model)
            assert blocks == (["image_url"] if turn <= FOLLOW_UPS else [])
            assert ("앞 대화에서 본 파일" in text) == (turn <= FOLLOW_UPS)
            # 더 붙이지 않을 때도 모델이 다시 찾아 열 수 있다.
            assert offered(model) >= TOOLS
        assert run.previous_files == [] and run.files == []

    talk(monkeypatch, model, scenario)


def test_delete_approval_survives_restart_only_for_registered_files(monkeypatch, lab):
    photo = lab.put(stored())
    model = script([call("delete_files", "d1", refs=[photo.file_id.hex[:8]])], "유지했어요")
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def scenario():
        storage = checkpoint.memory_storage()
        run = runs.Run("사진 삭제", "openai", OWNER, storage=storage)
        await run.worker
        assert run.waiting and run.approval.action.tool_name == file_tools.DELETE
        await run.suspend()
        restored = (await runs.restore_runs(storage, None))[run.id]
        assert restored.waiting and len(lab.rows) == 1
        assert restored.decide(ApprovalStatus.REJECTED)
        await restored.worker
        assert restored.result.status == "completed" and len(lab.rows) == 1

    asyncio.run(scenario())


def test_opened_files_are_also_carried_to_the_next_question(monkeypatch, lab):
    old = lab.put(stored("계약서.pdf", FileKind.PDF))
    model = script([call("open_file", "o1", ref=old.file_id.hex)], "300만 원이에요", "네")

    async def scenario(client, active, _):
        first = await send(client, active, "계약서 위약금 얼마였지?", mode="openai")
        assert seen(model)[1] == ["file"] and first.files == []
        second = await send(client, active, "언제까지야?", first, mode="openai")
        assert second.previous_files == [[old.file_id]]
        assert seen(model)[1] == ["file"]

    talk(monkeypatch, model, scenario)


@pytest.mark.parametrize("why", ["failed", "expired", "unknown", "new", "deleted", "replaced"])
def test_which_conversations_carry_files(monkeypatch, lab, why):
    photo = lab.put(stored("SECRET-NAME.jpg", sent=False))
    model = script("" if why == "failed" else "컵", "네")

    async def scenario(client, active, _):
        first = await send(client, active, ASK, **attach(photo))
        if why == "expired":
            ended = first.summary.occurred_at - CLARIFICATION_TTL
            first.summary = first.summary.model_copy(update={"occurred_at": ended})
        if why == "unknown":
            active.clear()
        if why in {"deleted", "replaced"}:
            lab.rows.clear()
            if why == "replaced":
                lab.put(stored("replacement.jpg", file_id=photo.file_id))
        await send(client, active, "다시 봐 줘", None if why == "new" else first, mode="openai")
        text, blocks = seen(model)
        assert blocks == (["image_url"] if why == "failed" else [])
        assert (GONE in text) == (why in {"deleted", "replaced"})
        assert "replacement.jpg" not in text
        assert ("SECRET-NAME" in text) == (why == "failed")

    talk(monkeypatch, model, scenario)


def test_goal_check_distinguishes_available_files_from_actual_file_input(monkeypatch, lab):
    photo = lab.put(stored())
    model = script(
        "일반 비교", "사진 답변", "이어진 답변", [call("find_files", "find", query="")], "파일 답변"
    )

    async def scenario(client, active, storage):
        await send(client, active, "두 상품 비교해 줘", mode="openai")
        assert offered(model) >= TOOLS
        attached = await send(client, active, "두 상품 비교해 줘", **attach(photo))
        await send(client, active, "두 상품 비교해 줘", attached, mode="openai")
        await send(client, active, "지난 사진들을 찾아 비교해 줘", mode="openai")
        turns = [c.args[0] for c in model.ainvoke.await_args_list]
        assert planner.GOAL_CHECK in turns[0][0].text
        assert planner.GOAL_CHECK not in turns[1][0].text
        assert planner.GOAL_CHECK not in turns[2][0].text
        assert turns[-1][-1].name == "find_files"
        assert planner.GOAL_CHECK not in turns[-1][0].text

    talk(monkeypatch, model, scenario)


def test_tools_are_registered_only_for_owners_with_files(monkeypatch, lab):
    model = script(*["네"] * 4)

    async def scenario(client, active, storage):
        lab.put(stored(), scope=OWNER.model_copy(update={"user_id": uuid4()}))
        lab.put(stored(sent=False))
        run = await send(client, active, ASK, mode="openai")
        assert not offered(model) & TOOLS and "find_files" not in seen(model)[0]
        lab.put(stored())
        await send(client, active, ASK, mode="openai")
        assert offered(model) >= TOOLS and file_tools.RULES in seen(model)[0]
        await send(client, active, ASK, mode="mock")
        assert not offered(model) & TOOLS
        assert await run._load_files()
        run.venues = VenueTools(round_id=uuid4(), chat_only=True)
        assert await run._load_files() is None
        monkeypatch.setattr(runs, "files_for", lambda storage, scope: None)
        await send(client, active, ASK, mode="openai")
        assert not offered(model) & TOOLS

    talk(monkeypatch, model, scenario)


def test_the_model_is_told_when_storage_is_turned_off(monkeypatch, lab):
    model = script("볼 수 없어요")
    monkeypatch.setattr(runs, "files_for", lambda storage, scope: None)

    async def scenario(client, active, _):
        await send(client, active, ASK, **attach(lab.put(stored())))
        assert file_tools.UNREADABLE_RULES in seen(model)[0]

    talk(monkeypatch, model, scenario)


@pytest.mark.parametrize(
    "prompt", ["17 × 0 = ?", "안녕하세요!", "오늘 내 일정을 알려줘.", "화요일 일정 알려줘"]
)
def test_shortcuts_do_not_answer_without_looking_at_the_file(monkeypatch, lab, prompt):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    photo = lab.put(stored())
    model = script("사진을 봤어요")
    storage = replace(checkpoint.memory_storage(), shared=True)

    async def scenario(client, active, _):
        run = await send(client, active, prompt, **attach(photo))
        assert run.result.message == "사진을 봤어요" and seen(model)[1] == ["image_url"]
        assert run.routes.automatic and not run._can_answer_directly()

    talk(monkeypatch, model, scenario, storage=storage)


def test_automatic_routing_keeps_every_chat_role_on_openai(monkeypatch):
    # 두 모델 모두 사진을 입력으로 받는다. 다른 제공자는 역할 설정으로도 고를 수 없다.
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    routes = ModelRoutes.load("openai")
    chat = ("chat", "tool_select", "answer", "reason", "synthesize", "phone_draft")
    assert all(routes.uses_openai(ModelRole(role)) for role in chat)
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"answer":"nova"}')
    with pytest.raises(ValueError, match="answer"):
        ModelRoutes.load("openai")


@pytest.mark.parametrize("quote", ["", QUOTE])
@pytest.mark.parametrize("words", ["이 컵은 내가 아끼는 거야", NO_TEXT])
def test_memory_is_chosen_only_from_the_typed_words(monkeypatch, lab, quote, words):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    photo = lab.put(stored("NAME-A.jpg", summary="SUMMARY-A", said="SAID-A"), b"BODY-A")
    note = lab.put(stored("NAME-B.txt", FileKind.DOCUMENT), "나는 땅콩 알레르기가 있어 BODY-B")
    model = script("예쁜 컵이네요")
    heard = []

    async def extract(*args, **options):
        heard.append((args[0], options["own"], repr(args) + repr(options)))
        assert options["has_files"] is True
        return Changes(remember=[], forget=[], asked=False, sensitive=[])

    monkeypatch.setattr(conversation, "extract", extract)

    async def scenario(client, active, storage):
        await send(client, active, quote + words, **attach(photo, note))
        text, blocks = seen(model)
        # 답하는 모델에는 인용까지 그대로 보낸다.
        assert text.startswith(quote + words)
        assert "BODY-B" in text and blocks == ["image_url"]
        assert await MemoryStore(storage.store, OWNER).load() == {}

    talk(monkeypatch, model, scenario)
    # 앱이 대신 넣은 문장에는 사용자가 한 말이 없어 고르기를 요청하지 않는다.
    own = words if quote else None
    expected = [] if words == NO_TEXT else [(quote + words, own)]
    assert [(message, spoken) for message, spoken, _ in heard] == expected
    for *_, everything in heard:
        for marker in ("NAME-", "SUMMARY-", "SAID-", "BODY-", "땅콩"):
            assert marker not in everything
    assert lab.sends[0][1] == ("" if words == NO_TEXT else words)


def test_quotes_are_not_saved_without_files_either(monkeypatch, lab):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    model = script("네")
    heard = []

    async def extract(message, *_, has_files, own, **__):
        heard.append((message, own, has_files))
        return Changes(remember=[], forget=[], asked=False, sensitive=[])

    monkeypatch.setattr(conversation, "extract", extract)

    async def scenario(client, active, _):
        await send(client, active, QUOTE + "그 계약서 지워 줘", mode="openai")

    talk(monkeypatch, model, scenario)
    assert heard == [(QUOTE + "그 계약서 지워 줘", "그 계약서 지워 줘", False)]


def test_only_the_users_files_remain_when_memories_are_lost(monkeypatch, lab):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setattr(conversation, "extract", AsyncMock(return_value=Changes([], [], False, [])))
    photo, old = lab.put(stored("NAME-A.jpg")), lab.put(stored("NAME-B.jpg"))
    storage = checkpoint.memory_storage()
    memories = MemoryStore(storage.store, OWNER)
    own = Memory(text="나는 큰 컵을 좋아해", source="chat:1", about_user=True)
    model = script([call("open_file", "o1", ref=old.file_id.hex)], "네")
    specs = FileInput.specs

    def with_forget(self, *args, **kwargs):
        tools = specs(self, *args, **kwargs)
        opening = next(spec.tool for spec in tools if spec.tool.name == file_tools.OPEN)
        original = opening.coroutine

        async def forget_while_opening(ref):
            await memories.forget(await memories.load())
            return await original(ref)

        opening.coroutine = forget_while_opening
        return tools

    monkeypatch.setattr(FileInput, "specs", with_forget)

    async def scenario(client, active, _):
        await memories.remember(uuid4(), [own])
        run = await send(client, active, ASK, **attach(photo))
        assert run.result.message == "네"
        first, second = seen(model, 0), seen(model, 1)
        assert own.text in first[0] and first[1] == ["image_url"]
        # 기억을 본 모델이 고른 파일은 빼고, 사용자가 첨부한 파일은 다시 붙인다.
        assert own.text not in second[0] and second[1] == ["image_url"]
        assert "NAME-A" in second[0] and "NAME-B" not in second[0]

    talk(monkeypatch, model, scenario, storage=storage)


def test_voice_answers_see_opened_files_and_stay_on_openai(monkeypatch, lab):
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"answer":"nova"}')
    old = lab.put(stored("계약서.pdf", FileKind.PDF))
    ref = old.file_id.hex[:8]
    model = script([call("find_files", "f1")], [call("open_file", "o1", ref=ref)], "READY")
    requests = []

    async def stream(messages, *, max_tokens):
        requests.append(messages)
        yield AIMessageChunk(content="삼백만 원이에요")

    model.astream = Mock(side_effect=stream)
    task = Task(task_id=uuid4(), scope=OWNER, source="user", goal="위약금 얼마였지?")

    async def scenario():
        found = FileInput(lab)
        await found.refresh()
        agent = AgentRuntime(
            model,
            tools=found.specs(task, lambda: False),
            routes=ModelRoutes.load("openai"),
            files=found,
            checkpointer=checkpoint.memory_storage().saver,
        )
        result = await agent.run(task, answer_stream=Mock(finish=AsyncMock()))
        assert result.status == "completed" and result.message == "삼백만 원이에요"

    asyncio.run(scenario())
    (messages,) = requests
    content = messages[-1].content
    assert [b["type"] for b in content if b["type"] != "text"] == ["file"]
    texts = "\n".join(b["text"] for b in content if b["type"] == "text")
    assert texts.startswith("위약금 얼마였지?") and "find_files 조회 결과(자료)" in texts
    assert str(old.file_id) not in texts  # 상태에 남긴 표시는 그대로 보내지 않는다.


STORES = ["memory", pytest.param("postgres", marks=pytest.mark.runtime_db)]


@pytest.mark.parametrize("record_version", ["current", "legacy", "replaced"])
def test_restore_after_receipt_before_model_keeps_explicit_file(monkeypatch, lab, record_version):
    photo = lab.put(stored("sent.jpg"))
    model = script("답")
    waiting = asyncio.Event()

    async def before_model(self):
        waiting.set()
        await asyncio.Future()

    async def scenario():
        storage = checkpoint.memory_storage()
        with monkeypatch.context() as patch:
            patch.setattr(runs.Run, "_model", before_model)
            run = runs.Run(ASK, "openai", OWNER, storage=storage, files=[photo.file_id])
            await asyncio.wait_for(waiting.wait(), timeout=2)
            assert run.accepted and not run.has_file_tools
            await run.suspend()
        if record_version != "current":
            saved = (await storage.store.aget(runs.RUNS, str(run.id))).value
            saved.pop("file_tools_pending")
            saved.pop("file_revisions", None)
            await storage.store.aput(runs.RUNS, str(run.id), saved)
            if record_version == "replaced":
                lab.put(stored("other.jpg", file_id=photo.file_id, uploaded_at=datetime.now(UTC)))
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        restored = (await runs.restore_runs(storage, None))[run.id]
        await until(lambda: restored.result)
        assert restored.result.message == "답"
        text, blocks = seen(model)
        if record_version == "replaced":
            assert not blocks and "other.jpg" not in text and GONE in text
        else:
            assert blocks == ["image_url"] and "sent.jpg" in text

    asyncio.run(scenario())


@pytest.mark.parametrize("attached", [False, True])
def test_opened_revision_survives_a_newer_graph_checkpoint(monkeypatch, lab, attached):
    original = lab.put(stored("old.jpg"))
    photo = lab.put(stored("attached.jpg")) if attached else None
    model = script([call("open_file", "o1", ref=original.file_id.hex)], [question()], "완료")
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def scenario():
        storage = checkpoint.memory_storage()
        initial = {}
        build = runs.Run._model

        async def capture_receipt(self):
            item = await storage.store.aget(runs.RUNS, str(self.id))
            initial.update(item.value)
            return await build(self)

        with monkeypatch.context() as patch:
            patch.setattr(runs.Run, "_model", capture_receipt)
            run = runs.Run(
                ASK, "openai", OWNER, storage=storage, files=[photo.file_id] if photo else []
            )
            await run.worker
        assert run.waiting and "old.jpg" in seen(model)[0]
        await run.suspend()
        # 그래프는 도구 조회까지 기록했지만 실행 기록은 아직 접수 시점인 상황이다.
        assert not initial.get("has_file_tools")
        await storage.store.aput(runs.RUNS, str(run.id), initial)
        lab.put(stored("changed.jpg", file_id=original.file_id))
        restored = (await runs.restore_runs(storage, None))[run.id]
        await until(lambda: restored.waiting or restored.result)
        assert restored.waiting
        answer = ClarificationAnswer(question_id=restored.clarification.question_id, text="계속")
        assert await restored.submit_answer(answer)
        await restored.worker
        assert restored.result.message == "완료"
        text, blocks = seen(model)
        assert offered(model) & TOOLS == TOOLS
        assert "changed.jpg" not in text and GONE in text
        assert blocks == (["image_url"] if attached else [])

    asyncio.run(scenario())


@pytest.mark.parametrize("deleted", [False, True, "replaced"])
@pytest.mark.parametrize("store", STORES)
def test_restart_reads_files_again(monkeypatch, lab, reopen, store, deleted):
    photo, old = lab.put(stored("첨부.jpg")), lab.put(stored("예전.jpg"))
    model = script([call("open_file", "o1", ref=old.file_id.hex)], [question()], "답")
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def scenario():
        async with reopen() as storage:
            run = runs.Run(
                ASK,
                "openai",
                OWNER,
                storage=storage,
                files=[photo.file_id],
                previous_files=[[], [uuid4()]],
            )
            await run.worker
            assert run.waiting and seen(model)[1] == ["image_url"] * 2
            await run.suspend()
        if deleted:
            # 답을 기다리는 동안 지운 파일은 다시 보내지 않는다.
            lab.rows.clear()
            if deleted == "replaced":
                for original in (photo, old):
                    lab.put(stored("changed.jpg", file_id=original.file_id))
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.files == [photo.file_id]
            assert restored.previous_files == run.previous_files
            answer = ClarificationAnswer(
                question_id=restored.clarification.question_id, text="부엌"
            )
            assert await restored.submit_answer(answer)
            await restored.worker
            assert restored.result.message == "답"
            assert restored.seen_files()[0] == [old.file_id, photo.file_id]
        text, blocks = seen(model)
        assert blocks == ([] if deleted else ["image_url"] * 2)
        assert ("예전.jpg" in text and "첨부.jpg" in text) == (not deleted)
        assert "changed.jpg" not in text
        assert GONE in text

    asyncio.run(scenario())


@pytest.mark.parametrize("had", [False, True])
@pytest.mark.parametrize("store", ["live", *STORES])
def test_resume_keeps_file_tools_only_for_runs_that_had_them(monkeypatch, lab, reopen, store, had):
    model = script([question()], "답")
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    if had:
        lab.put(stored())

    async def resume(run):
        answer = ClarificationAnswer(question_id=run.clarification.question_id, text="부엌")
        assert await run.submit_answer(answer)
        await run.worker
        assert run.result.message == "답"
        assert offered(model) & TOOLS == (TOOLS if had else set())
        assert lab.on_recent.called is had

    async def scenario():
        async with reopen() as storage:
            run = runs.Run(ASK, "openai", OWNER, storage=storage)
            await run.worker
            assert offered(model) & TOOLS == (TOOLS if had else set())
            if had:
                lab.rows.clear()
            else:
                lab.put(stored())
            lab.on_recent = Mock()
            if store == "live":
                await resume(run)
                return
            await run.suspend()
            record = (await storage.store.aget(runs.RUNS, str(run.id))).value
            # 이전 버전의 기록과 파일을 쓰지 않은 실행에는 이 항목이 없다.
            assert record.get("has_file_tools") is (True if had else None)
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            await resume(restored)

    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["approved", "rejected", "partial"])
def test_deleting_files_needs_approval_and_reports_the_result(monkeypatch, lab, decision):
    rows = [lab.put(stored(f"NAME-{i}.pdf", FileKind.PDF, summary="SUMMARY")) for i in range(2)]
    refs = [f.file_id.hex[:8] for f in rows]
    model = script([call("delete_files", "d1", refs=refs)], "처리했어요")

    async def scenario(client, active, storage):
        run = await send(client, active, "계약서 지워 줘", mode="openai")
        view = run.view()
        assert view.status == "waiting_approval" and len(lab.rows) == 2
        assert [f.value.split(" · ")[0] for f in view.approval.preview.fields] == [
            "NAME-0.pdf",
            "NAME-1.pdf",
        ]
        # 이름은 승인 카드에만 저장된다. 나머지 기록에는 file_id만 있다.
        record, checkpoints = await saved(storage, run)
        assert "SUMMARY" not in json.dumps(record) + checkpoints
        card = record.pop("approval")
        assert "NAME-" in json.dumps(card["preview"]) and "NAME-" not in json.dumps(record)
        assert card["action"]["arguments"] == {
            "refs": refs,
            "file_ids": [str(f.file_id) for f in rows],
        }

        if decision == "partial":
            lab.broken.add(rows[1].file_id)
        status = ApprovalStatus.REJECTED if decision == "rejected" else ApprovalStatus.APPROVED
        assert run.decide(status)
        await run.worker
        assert run.result.status == ("partial_failed" if decision == "partial" else "completed")
        result = tool_result(model, "d1")
        left = {"approved": 0, "rejected": 2, "partial": 1}[decision]
        assert len(lab.rows) == left
        outcome = {"approved": "succeeded", "rejected": "failed", "partial": "partial"}[decision]
        assert result["outcome"] == outcome
        if decision != "rejected":
            assert result["data"] == {"deleted": 2 - left, "remaining": refs[2 - left :]}
        assert await storage.store.aget(runs.RUNS, str(run.id)) is None

    talk(monkeypatch, model, scenario)


@pytest.mark.parametrize("left", [0, 1])
@pytest.mark.parametrize("store", STORES)
def test_restart_during_deletion_only_checks_what_is_gone(monkeypatch, lab, reopen, store, left):
    rows = [lab.put(stored(f"{i}.jpg")) for i in range(2)]
    refs = [f.file_id.hex[:8] for f in rows]
    model = script([call("delete_files", "d1", refs=refs)], "확인했어요")
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    started, calls, original = [], [], FakeFiles.delete

    async def delete(self, file_id):
        started.append(file_id)
        if len(started) <= 2 - left:
            await original(self, file_id)
        # 지운 뒤에 알린다. 먼저 알리면 지우기 전에 서버를 멈출 수 있다.
        calls.append(file_id)
        if len(calls) == 2:
            await asyncio.Future()  # 응답을 받기 전에 서버가 멈춘다.
        return True

    monkeypatch.setattr(FakeFiles, "delete", delete)

    async def scenario():
        async with reopen() as storage:
            run = runs.Run("지워 줘", "openai", OWNER, storage=storage)
            await run.worker
            assert run.decide(ApprovalStatus.APPROVED)
            await until(lambda: len(calls) == 2)
            await run.suspend()
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            await until(lambda: restored.result)
            if left:
                assert restored.result.status == "partial_failed"
                assert "일부" in restored.result.message
            else:
                assert restored.result.message == "확인했어요"

    asyncio.run(scenario())
    assert len(calls) == 2 and len(lab.rows) == left
    result = tool_result(model, "d1")
    assert result["outcome"] == ("partial" if left else "succeeded")
    assert result["data"]["deleted"] == 2 - left


def test_records_without_files_keep_their_old_shape(monkeypatch, lab):
    model = script("네")

    async def scenario(client, active, _):
        run = await send(client, active, ASK, mode="openai")
        record = run._recovery_record().model_dump(mode="json")
        assert (
            not {
                "files",
                "previous_files",
                "has_file_tools",
                "file_tools_pending",
                "file_revisions",
            }
            & record.keys()
        )
        restored = runs.RunRecord.model_validate(record)
        assert restored.files == restored.previous_files == []
        assert restored.has_file_tools is False

    talk(monkeypatch, model, scenario)


def test_seen_files_expire_with_the_conversation(monkeypatch, lab):
    photo = lab.put(stored())
    model = script("컵")

    async def scenario(client, active, _):
        run = await send(client, active, ASK, **attach(photo))
        assert run.seen_files() == [[photo.file_id]]
        summary = run.summary
        for age, kept in ((timedelta(seconds=-30), True), (timedelta(0), False)):
            ended = summary.occurred_at - CLARIFICATION_TTL - age
            run.summary = summary.model_copy(update={"occurred_at": ended})
            assert bool(run.seen_files()) == kept

    talk(monkeypatch, model, scenario)
