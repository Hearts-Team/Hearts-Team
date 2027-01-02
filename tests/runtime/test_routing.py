"""자동 선택은 실제 SDK의 전송 직전에서 검사한다. 외부 모델·전화·DB는 사용하지 않는다."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from langchain_core.tools import tool

from app.contracts import ApprovalStatus, Memory, ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.core.config import LUNA_MODEL_ID as LUNA
from app.core.config import MEMORY_ANSWER_MAX_TOKENS, ModelRole, ModelRoutes
from app.core.config import OPENAI_MODEL_ID as TERRA
from app.memory.store import MemoryStore
from app.runtime import planner, runs
from app.runtime.routing import calculate, greeting_reply

from .api_helpers import stream_result
from .openai_helpers import call, message, mock_openai, response
from .openai_helpers import client as client
from .run_helpers import Bank, new_scope


@pytest.fixture(autouse=True)
def auto(client, monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)


def execute(client, prompt, **options):
    job = client.post("/runs", json={"message": prompt, **options})
    assert job.status_code == 202
    path = "/runs/" + job.json()["run_id"]
    events = client.get(path + "/events").text
    result = stream_result(events)
    assert result == client.get(path).json()
    assert result["status"] == "completed"
    return result


def _empty_extraction():
    return response(call("Extraction", remember=[], forget=[], asked=False))


def _assert_single_memory_load(run_logs):
    reads = [r for r in run_logs() if r["stage"] == "memory_load" and r["status"] == "completed"]
    assert len(reads) == 1


@pytest.mark.parametrize(
    ("prompt", "role", "model"),
    [
        ("안녕하세요, 오늘은 어때요?", "chat", LUNA),
        ("두 정책의 장단점을 심층 분석해 줘", "reason", TERRA),
        ("전화할 내용을 정리해 줘", "phone_draft", TERRA),
        ("도서관 전화번호를 검색해 줘", "tool_select", LUNA),
    ],
)
def test_single_judgement(client, api, prompt, role, model):
    sent, replies = api
    replies.append(response(message("답변"), model=model))
    assert client.get("/config").json()["openai_auto"]
    usage = execute(client, prompt)["summary"]["bedrock"]
    assert [r["model"] for r in sent] == [model]
    assert usage["roles"][0]["role"] == role
    assert usage["total_requests"] == 1
    assert (planner.GOAL_CHECK in json.dumps(sent[0], ensure_ascii=False)) == (role == "reason")


@pytest.mark.parametrize(
    ("mode", "goal", "model", "checked"),
    [
        ("openai", "2만원 이하 무료배송 샴푸 3개 찾아 줘", TERRA, True),
        ("openai", "가격, 기능, 단점을 표로 정리해 줘", TERRA, True),
        ("openai", "오늘 일정 알려 줘", TERRA, False),
        ("openai", "3개월 이상이 무슨 뜻이야?", TERRA, False),
        ("openai", "3개 이하가 몇 개야?", TERRA, False),
        ("openai", "2만원 이하 무료배송 상품 찾아줘", TERRA, True),
        ("openai", "두 숙소를 비교하고 예약해 줘", TERRA, False),
        ("luna", "두 정책의 장단점을 비교해 줘", LUNA, False),
    ],
)
def test_goal_check_respects_fixed_model(client, api, monkeypatch, mode, goal, model, checked):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", mode)
    sent, replies = api
    replies.append(response(message("답변"), model=model))
    assert execute(client, goal)["message"] == "답변"
    assert [r["model"] for r in sent] == [model]
    assert json.dumps(sent[0], ensure_ascii=False).count(planner.GOAL_CHECK) == int(checked)


def test_voice_planning_does_not_get_text_goal_check(api, reopen, elevenlabs):
    sent, replies = api
    replies.append(response(call("ask_user", question="어떤 기간인가요?", options=[])))

    async def scenario():
        async with reopen() as storage:
            run = runs.Run(
                "두 기간을 비교해 줘", "openai", new_scope(), storage=storage, voice=True
            )
            await run.worker
            assert run.view().status == "waiting_clarification"
            await run.cancel()

    asyncio.run(scenario())
    assert [r["model"] for r in sent] == [TERRA]
    assert planner.GOAL_CHECK not in json.dumps(sent, ensure_ascii=False)


@pytest.mark.parametrize("memory", ["0", "1"])
@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("17 × 0 = ?", "0"),
        ("안녕하세요!", "안녕하세요! 무엇을 도와드릴까요?"),
        ("반가워요~", "저도 반가워요!"),
        ("감사합니다.", "천만에요!"),
    ],
)
def test_local_reply_does_not_invoke_sdk(client, api, monkeypatch, memory, prompt, expected):
    sent, _ = api
    monkeypatch.setenv("HEARTS_MEMORY", memory)
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
    result = execute(client, prompt)
    assert result["message"] == expected
    assert result["summary"]["model_calls"] == 0 and not sent
    assert result["summary"].get("bedrock") is None


@pytest.mark.parametrize(
    ("prompt", "style", "answer", "plain"),
    [
        ("2+3", "계산 결과는 한글로 읽어 줘", "다섯", "5"),
        ("안녕하세요", "인사는 영어로 해 줘", "Hello!", "안녕하세요! 무엇을 도와드릴까요?"),
    ],
)
def test_local_reply_respects_active_memory_in_the_current_scope(
    api, monkeypatch, reopen, prompt, style, answer, plain
):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.append(response(message(answer), model=LUNA))
    preference = Memory(text=style, source="chat:1", about_user=True)

    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            other = owner.model_copy(update={"account_id": uuid4()})
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [preference])
            await MemoryStore(storage.store, other).remember(uuid4(), [preference])
            run = runs.Run(prompt, "openai", owner, storage=storage)
            assert run.worker is not None
            await run.worker
            assert run.view().message == answer
            assert [r["model"] for r in sent] == [LUNA]
            assert preference.text in json.dumps(sent[-1]["input"], ensure_ascii=False)
            assert list((await memories.load()).values()) == [preference]

            await memories.forget(await memories.load())
            expired = preference.model_copy(update={"expires_at": datetime.now(UTC)})
            await memories.remember(uuid4(), [expired])
            fresh = runs.Run(prompt, "openai", owner, storage=storage)
            assert fresh.worker is not None
            await fresh.worker
            result = fresh.view()
            assert result.message == plain
            assert result.summary is not None and result.summary.model_calls == 0
            assert len(sent) == 1
            assert len((await storage.activities.page(owner, limit=20, offset=0)).items) == 2

    asyncio.run(scenario())


def test_calculation_rechecks_deletions_during_model_setup(api, monkeypatch, reopen):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            response(call("Selection", ids=[])),
            response(message("다섯"), model=LUNA),
        ]
    )
    removed = Memory(text="계산 결과에 별을 붙여 줘", source="chat:1", about_user=True)
    kept = Memory(text="답을 한글로 읽어 줘", source="chat:2", about_user=True)
    other = Memory(text="친구는 매운 음식을 좋아해", source="chat:3", about_user=False)
    build = runs.Run._model

    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [removed, kept, other])
            key = next(k for k, m in (await memories.load()).items() if m == removed)

            async def during_setup(run):
                assert not sent
                await memories.forget([key])
                return await build(run)

            monkeypatch.setattr(runs.Run, "_model", during_setup)
            run = runs.Run("2+3", "openai", owner, storage=storage)
            assert run.worker is not None
            await run.worker
            assert run.view().message == "다섯"
            assert [r["model"] for r in sent] == [TERRA, LUNA]
            selection, answer = (json.dumps(r["input"], ensure_ascii=False) for r in sent)
            for body in (selection, answer):
                assert removed.text not in body and kept.text in body
            assert other.text in selection and other.text not in answer

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["delete", "expire", "read_error"])
@pytest.mark.parametrize("keep_own", [False, True])
def test_calculation_routes_from_live_memories_after_model_setup(
    api, monkeypatch, reopen, change, keep_own
):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    end = datetime(2030, 1, 1, tzinfo=UTC)
    at = end - timedelta(microseconds=1)
    monkeypatch.setattr(runs.Run, "now", lambda self: at)
    own = Memory(text="숫자는 한글로 읽어 줘", source="chat:1", about_user=True)
    other = Memory(text="친구는 홍차를 좋아해", source="chat:2", expires_at=end)
    build = runs.Run._model

    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [other])
            if keep_own:
                await memories.remember(uuid4(), [own])
                replies.append(response(message("다섯"), model=LUNA))

            keys = [k for k, m in (await memories.load()).items() if m == other]

            async def fail(self, **kwargs):
                raise OSError("synthetic-private")

            async def during_setup(run):
                assert not sent
                if change == "delete":
                    await memories.forget(keys)
                elif change == "expire":
                    monkeypatch.setattr(runs.Run, "now", lambda self: end)
                else:
                    monkeypatch.setattr(MemoryStore, "load_active", fail)
                return await build(run)

            monkeypatch.setattr(runs.Run, "_model", during_setup)
            run = runs.Run("2+3", "openai", owner, storage=storage)
            assert run.worker is not None
            await run.worker
            result = run.view()
            if change == "read_error":
                assert result.status == "failed" and not sent
                assert result.message and "기억을 확인하지 못해" in result.message
            elif keep_own:
                assert result.message == "다섯" and [r["model"] for r in sent] == [LUNA]
                prompt = json.dumps(sent[0]["input"], ensure_ascii=False)
                assert own.text in prompt and other.text not in prompt
            else:
                assert result.message == "5" and not sent
                assert result.summary is not None and result.summary.model_calls == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("selected", [True, False])
def test_calculation_keeps_original_indices_when_a_memory_disappears(
    api, monkeypatch, reopen, selected
):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.append(response(call("Selection", ids=[2] if selected else [])))
    if selected:
        replies.append(response(message("5개"), model=LUNA))
    removed = Memory(text="옛 산식", source="chat:1")
    kept = Memory(text="신청서의 수량 단위는 개", source="chat:2")
    build = runs.Run._model

    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            memories = MemoryStore(storage.store, owner)
            await memories.remember(uuid4(), [removed, kept])
            key = next(k for k, m in (await memories.load()).items() if m == removed)

            async def during_setup(run):
                await memories.forget([key])
                return await build(run)

            monkeypatch.setattr(runs.Run, "_model", during_setup)
            run = runs.Run("2+3", "openai", owner, storage=storage)
            assert run.worker is not None
            await run.worker
            result = run.view()
            assert result.message == ("5개" if selected else "5")
            assert [r["model"] for r in sent] == [TERRA] + ([LUNA] if selected else [])
            for request in sent:
                body = json.dumps(request["input"], ensure_ascii=False)
                assert removed.text not in body and kept.text in body
            assert result.summary is not None and result.summary.bedrock is not None
            assert result.summary.bedrock.retries == 0
            assert result.summary.bedrock.estimated_cost_usd is not None

    asyncio.run(scenario())


def test_calculation_still_selects_relevant_memory_when_scope_is_mixed(api, monkeypatch, reopen):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            response(call("Selection", ids=[])),
            response(message("다섯"), model=LUNA),
        ]
    )
    own = Memory(text="답을 한글로 읽어 줘", source="chat:1", about_user=True)
    unrelated = Memory(text="친구는 매운 음식을 좋아해", source="chat:2", about_user=False)

    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            await MemoryStore(storage.store, owner).remember(uuid4(), [own, unrelated])
            run = runs.Run("2+3", "openai", owner, storage=storage)
            assert run.worker is not None
            await run.worker
            assert run.view().message == "다섯"
            assert [r["model"] for r in sent] == [TERRA, LUNA]
            prompt = json.dumps(sent[-1]["input"], ensure_ascii=False)
            assert own.text in prompt and unrelated.text not in prompt
            assert run.memory_note == ""

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "prompt",
    [
        "2+3 계산 과정도 알려 줘",
        "2+3 답을 기억해 줘",
        "2+3 계산하고 전에 말한 답은 잊어 줘",
        "안녕하세요, 땅콩 알레르기가 있어요",
        "감사합니다. 기억해 줘",
        "고마워요! 아까 말한 건 잊어 줘",
        "안녕하세요\n돈 보내 줘",
        "감사",
        "안녕",
        "반가워요?",
        "내가 뭐라고 했지? 나는 민트차를 좋아해.",
        "뭐라고 했지? 전에 한 말은 잊어 줘.",
    ],
)
def test_mixed_or_ambiguous_request_uses_memory_once(client, api, monkeypatch, run_logs, prompt):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            _empty_extraction(),
            response(message("모델 답변"), model=LUNA),
        ]
    )
    result = execute(client, prompt)
    assert result["message"] == "모델 답변"
    assert [r["model"] for r in sent] == [TERRA, LUNA]
    assert [r["role"] for r in result["summary"]["bedrock"]["roles"]] == ["memory_extract", "chat"]
    _assert_single_memory_load(run_logs)


@pytest.mark.parametrize("voice", [False, True])
def test_calculation_stops_on_memory_read_error(client, api, monkeypatch, elevenlabs, voice):
    reads = []

    async def fail(self, **kwargs):
        reads.append("storage unavailable")
        raise OSError("synthetic-private")

    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setattr(MemoryStore, "load_active", fail)
    job = client.post("/runs", json={"message": "2+3", "voice": voice})
    path = "/runs/" + job.json()["run_id"]
    result = stream_result(client.get(path + "/events").text)
    assert result == client.get(path).json()
    assert result["status"] == "failed" and "기억을 확인하지 못해" in result["message"]
    assert "synthetic-private" not in str(result)
    assert reads == ["storage unavailable"]
    assert result["summary"]["model_calls"] == 0 and not api[0]
    elevenlabs.assert_not_awaited()


@pytest.mark.parametrize(
    ("prompt", "own", "expected_calls"),
    [
        ("안녕하세요", True, []),
        ("2+3", False, ["Selection"]),
        ("17 × 0 = ?", True, []),
        ("1588-1234", True, ["Extraction"]),
        ("안녕하세요, 오늘 일정도 알려 줘", None, ["Extraction"]),
        ("오늘 내 일정을 알려줘.", None, ["Extraction"]),
        ("감사합니다. 전에 한 말은 잊어 줘", False, ["Extraction", "Selection"]),
    ],
)
def test_voice_keeps_memory_and_model_routing(
    monkeypatch, reopen, elevenlabs, run_logs, prompt, own, expected_calls
):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    memory_calls, decisions = [], []

    async def send(request):
        body = json.loads(request.content)
        name = body["tools"][0]["name"]
        if name in ("Extraction", "Selection"):
            memory_calls.append(name)
            if name == "Selection":
                reply = response(call(name, ids=[]))
            else:
                reply = _empty_extraction()
        else:
            decisions.append(json.dumps(body["input"], ensure_ascii=False))
            reply = response(call("ask_user", question="어떻게 답할까요?", options=[]), model=LUNA)
        return httpx.Response(request=request, **reply)

    async def scenario():
        async with reopen() as storage:
            storage = replace(storage, shared=True)
            scope = new_scope()
            text = "인사는 영어로 해 줘" if own else "친구는 수영을 좋아해"
            if own is not None:
                record = Memory(text=text, source="chat:1", about_user=own)
                await MemoryStore(storage.store, scope).remember(uuid4(), [record])
            run = runs.Run(prompt, "openai", scope, storage=storage, voice=True)
            assert run.worker is not None
            await run.worker
            assert run.view().status == "waiting_clarification"
            assert sorted(memory_calls) == expected_calls
            assert len(decisions) == 1 and prompt in decisions[0]
            if own is not None:
                assert (text in decisions[0]) is own
            elevenlabs.assert_not_awaited()
            await run.cancel()

    with mock_openai(monkeypatch, send):
        asyncio.run(scenario())
    _assert_single_memory_load(run_logs)


@pytest.mark.parametrize(
    ("reply", "extract"),
    [
        ("감사합니다!", False),
        ("반가워요~", False),
        ("1588-1234", True),
        ("2+3", True),
        ("고마워요. 그 번호는 잊어 줘", True),
    ],
)
def test_follow_up_keeps_the_offer_for_the_answer_only(client, api, monkeypatch, reply, extract):
    sent, replies = api
    offer = "숙소에 전화해서 확인해 드릴까요?"
    replies.append(response(message(offer), model=LUNA))
    first = execute(client, "밤늦게 도착해도 되나?")
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    if extract:
        replies.append(_empty_extraction())
    replies.append(response(message("앞말을 보고 답했습니다."), model=LUNA))
    result = execute(client, reply, previous_run_id=first["run_id"])
    assert result["message"] == "앞말을 보고 답했습니다."
    assert len(sent) == 2 + int(extract)
    if extract:
        assert sent[1]["tools"][0]["name"] == "Extraction"
        assert offer not in json.dumps(sent[1]["input"], ensure_ascii=False)
    answer = json.dumps(sent[-1]["input"], ensure_ascii=False)
    assert offer in answer and reply in answer


@pytest.mark.parametrize("suspend", [False, True])
def test_local_voice_stops_before_second_sentence(api, reopen, elevenlabs, suspend):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def block(request):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    elevenlabs.side_effect = block

    async def scenario():
        async with reopen() as storage, asyncio.timeout(5):
            run = runs.Run("안녕하세요", "openai", new_scope(), storage=storage, voice=True)
            await started.wait()
            assert run.result is None and not api[0]
            if suspend:
                await run.suspend()
                assert run.result is None
            else:
                await run.cancel()
                assert run.view().status == "cancelled"
            assert stopped.is_set()
        if suspend:
            api[1].append(response(call("ask_user", question="어떻게 답할까요?", options=[])))
            async with reopen() as storage:
                restored = (await runs.restore_runs(storage, None))[run.id]
                assert restored.worker is not None
                await restored.worker
                assert restored.view().status == "waiting_clarification"
                assert not any(event.startswith("event: sentence") for event in restored.events)
                await restored.cancel()
        elevenlabs.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("prompt", ["2+3", "고마워요"])
def test_interrupted_memory_read_does_not_shortcut_after_restore(api, monkeypatch, reopen, prompt):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            _empty_extraction(),
            response(message("복원 후 답변"), model=LUNA),
        ]
    )

    async def scenario():
        started = asyncio.Event()

        async def block(self, **kwargs):
            started.set()
            await asyncio.Future()

        async with reopen() as storage, asyncio.timeout(5):
            with monkeypatch.context() as patch:
                patch.setattr(MemoryStore, "load_active", block)
                run = runs.Run(prompt, "openai", new_scope(), storage=storage)
                await started.wait()
                await run.suspend()
                assert run.result is None and not sent
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.worker is not None
            await restored.worker
            assert restored.view().message == "복원 후 답변"
            assert [r["model"] for r in sent] == [TERRA, LUNA]

    asyncio.run(scenario())


@pytest.mark.parametrize("day", ["오늘", "다음 주 화요일"])
def test_personal_schedule_keeps_the_owner_preference_and_ignores_other_records(
    api, monkeypatch, reopen, day
):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            response(call("Selection", ids=[])),
            response(call("get_schedule", day=day), model=LUNA),
            response(message("일정을 읽지 못했어요."), model=LUNA),
        ]
    )
    own = Memory(text="일정은 열두 시간제로 보여 줘", source="chat:1", about_user=True)
    other = Memory(text="친구가 가는 식당은 가상 분식", source="chat:2")

    async def scenario():
        async with reopen() as storage:
            storage = replace(storage, shared=True)
            owner = new_scope()
            await MemoryStore(storage.store, owner).remember(uuid4(), [own, other])
            run = runs.Run(f"{day} 내 일정을 알려줘.", "openai", owner, storage=storage)
            await run.worker
            assert run.view().message == "일정을 읽지 못했어요."
            assert [r["model"] for r in sent] == [TERRA, LUNA, LUNA]
            assert "Selection" == sent[0]["tools"][0]["name"]
            for request in sent[1:]:
                body = json.dumps(request["input"], ensure_ascii=False)
                assert own.text in body and other.text not in body
            assert "일정을 읽지 못했습니다" in body

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "prompt",
    [
        "다음 주 화요일 내 일정을 알려 줘. 메모도 정리해 줘.",
        "화요일 일정 있어",
        "화요일 팀 회의는 몇 시야?",
        '"화요일 일정"',
    ],
)
def test_ambiguous_or_mixed_schedule_still_extracts_memory(api, monkeypatch, reopen, prompt):
    _assert_extraction_before_chat(api, monkeypatch, reopen, prompt, "후속 판단", shared=True)


def test_constrained_recall_still_extracts_memory(api, monkeypatch, reopen):
    _assert_extraction_before_chat(
        api,
        monkeypatch,
        reopen,
        "뭐라고 했지?",
        "제약을 반영한 답변",
        shared=False,
        constraints=["한 문장으로 답해 줘"],
    )


def _assert_extraction_before_chat(
    api, monkeypatch, reopen, prompt, answer, *, shared, constraints=None
):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            _empty_extraction(),
            response(message(answer), model=LUNA),
        ]
    )

    async def scenario():
        async with reopen() as storage:
            run = runs.Run(prompt, "openai", new_scope(), storage=replace(storage, shared=shared))
            if constraints:
                run.task = run.task.model_copy(update={"constraints": constraints})
            assert run.worker is not None
            await run.worker
            assert run.view().message == answer
            assert [r["model"] for r in sent] == [TERRA, LUNA]
            assert sent[0]["tools"][0]["name"] == "Extraction"

    asyncio.run(scenario())


def test_one_confirmed_lookup_skips_final_model(client, api, monkeypatch):
    async def unexpected_search(_):
        pytest.fail("가상 일정에 공공데이터 검색이 필요하지 않습니다.")

    monkeypatch.setattr(runs.public_tools, "select", unexpected_search)
    sent, replies = api
    replies.append(response(call("get_schedule", day="화요일"), model=LUNA))
    result = execute(client, "화요일 팀 회의는 몇 시야?")
    assert result["message"] == "화요일 오전 10시 팀 회의"
    assert [r["model"] for r in sent] == [LUNA]
    assert result["summary"]["tool_calls"] == result["summary"]["model_calls"] == 1
    usage = result["summary"]["bedrock"]
    assert usage["roles"][0]["role"] == "tool_select"
    assert usage["estimated_cost_usd"] == pytest.approx(0.0000032)
    assert usage["cache_savings_usd"] == 0
    assert "standard_cost_usd" not in usage
    assert result["result_preview"]["fields"][0]["outcome"] == "succeeded"


@pytest.mark.parametrize("prompt", ["월요일 일정", "화요일 일정 알려 주고 메모도 정리해 줘"])
def test_wrong_day_or_extra_work_requires_another_turn(client, api, prompt):
    sent, replies = api
    replies.extend(
        [
            response(call("get_schedule", day="화요일"), model=LUNA),
            response(message("후속 판단"), model=LUNA),
        ]
    )
    result = execute(client, prompt)
    assert result["message"] == "후속 판단"
    assert [r["model"] for r in sent] == [LUNA, LUNA]


def test_multiple_results_escalate_once_without_losing_tools(client, api):
    sent, replies = api
    first = call("get_schedule", day="월요일")
    second = dict(call("get_schedule", day="화요일"), call_id="call_2", id="fc_2")
    third = dict(first, call_id="call_3", id="fc_3")
    final = response(message("조회 완료"))
    final["json"]["usage"]["input_tokens_details"].update(cached_tokens=8, cache_write_tokens=2)
    replies.extend(
        [
            response(
                {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
                first,
                second,
                model=LUNA,
            ),
            response(third),
            final,
        ]
    )
    result = execute(client, "월요일과 화요일 일정을 알려줘")
    assert [r["model"] for r in sent] == [LUNA, TERRA, TERRA]
    assert [json.dumps(r, ensure_ascii=False).count(planner.GOAL_CHECK) for r in sent] == [0, 1, 1]
    assert all("get_schedule" in {t["name"] for t in r["tools"]} for r in sent)
    for request in sent[1:]:
        assert "opaque" not in json.dumps(request)
        for kind in ("function_call", "function_call_output"):
            ids = [m["call_id"] for m in request["input"] if m["type"] == kind]
            assert ids[:2] == ["call_1", "call_2"]
    usage = result["summary"]["bedrock"]
    assert [(x["role"], x["requests"]) for x in usage["roles"]] == [
        ("tool_select", 1),
        ("synthesize", 2),
    ]
    assert result["summary"]["tool_calls"] == 3
    # 캐시를 읽은 입력도 이미 합계에 포함된다. 역할과 모델을 중복 과금하지 않는다.
    assert (usage["cache_read_tokens"], usage["cache_write_tokens"]) == (8, 2)
    assert usage["estimated_cost_usd"] == pytest.approx(0.0000601)
    assert usage["standard_cost_usd"] == pytest.approx(0.0000672)
    assert usage["cache_savings_usd"] == pytest.approx(0.0000071)
    for detail in (usage["models"][1], usage["roles"][1]):
        assert detail["estimated_cost_usd"] == pytest.approx(0.0000569)
        assert detail["cache_savings_usd"] == usage["cache_savings_usd"]


@pytest.mark.parametrize("gateway", [None, "auto"])
def test_decision_uses_pinned_routes_after_restore(api, monkeypatch, reopen, gateway):
    sent, replies = api
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    replies.extend([response(call("pay", amount=3), model=LUNA), response(message("완료"))])

    async def scenario():
        async with reopen() as storage:
            scope = new_scope()
            routes = None
            if gateway:
                monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
                routes = ModelRoutes.load("openai", llm_gateway=gateway)
            pending = runs.Run("송금 요청", "openai", scope, storage=storage, gateway_routes=routes)
            await pending.worker
            assert pending.waiting and not bank.sent
            await pending.suspend()
        monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[pending.id]
            assert restored.routes.automatic
            assert restored.view().llm_gateway == gateway
            assert restored.decide(ApprovalStatus.APPROVED)
            await restored.worker
            assert len(bank.sent) == 1
            assert restored.view().status == "completed"
            assert [r["model"] for r in sent] == [LUNA, TERRA]
            assert planner.GOAL_CHECK not in json.dumps(sent, ensure_ascii=False)

    asyncio.run(scenario())


def test_concurrent_gateway_choices_keep_their_own_usage(monkeypatch, reopen):
    async def send(request):
        model = json.loads(request.content)["model"]
        return httpx.Response(request=request, **response(message("답변"), model=model))

    async def scenario():
        async with reopen() as storage:
            selected = runs.Run(
                "두 곳의 장단점 비교해줘",
                "openai",
                new_scope(),
                storage=storage,
                gateway_routes=ModelRoutes.load("openai", llm_gateway="luna"),
            )
            regular = runs.Run("두 곳의 장단점 비교해줘", "openai", new_scope(), storage=storage)
            await asyncio.gather(selected.worker, regular.worker)
            for run, model, policy in ((selected, LUNA, "luna"), (regular, TERRA, None)):
                view = run.view()
                assert view.status == "completed" and view.llm_gateway == policy
                usage = view.summary.bedrock
                assert [(item.model_id, item.requests) for item in usage.models] == [(model, 1)]

    with mock_openai(monkeypatch, send):
        asyncio.run(scenario())


def test_gateway_policy_is_opt_in_and_respects_role_settings(monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"chat":"openai","memory_select":"luna"}')
    defaults = ModelRoutes.load("openai")
    assert "llm_gateway" not in defaults.model_dump(mode="json")
    for policy in ("luna", "terra", "auto"):
        routes = ModelRoutes.load("openai", llm_gateway=policy)
        assert routes.select(ModelRole.MEMORY_SELECT) == LUNA
        assert routes.select(ModelRole.BROWSER_PLAN) == defaults.select(ModelRole.BROWSER_PLAN)
        assert routes.select(ModelRole.CHAT) == TERRA
        assert routes.automatic == (policy == "auto")
    assert ModelRoutes.load("openai") == defaults
    for mode in ("mock", "bedrock"):
        with pytest.raises(ValueError, match="OpenAI"):
            ModelRoutes.load(mode, llm_gateway="auto")


def test_explicit_mode_and_existing_checkpoints_are_not_upgraded(monkeypatch):
    assert not ModelRoutes.load("mock").automatic
    assert not ModelRoutes.load("bedrock").automatic
    assert not ModelRoutes.load("openai", legacy=True).automatic
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"chat":"nova"}')
    with pytest.raises(ValueError, match="auto"):
        ModelRoutes.load("openai")


def test_partial_result_requires_another_turn(client, api, monkeypatch):
    @tool(response_format="content_and_artifact")
    def lookup() -> tuple[str, ToolOutcome]:
        """가상 조회 결과를 반환한다."""
        return "확인 필요", ToolOutcome.PARTIAL

    spec = ToolSpec(tool=lookup, needs_approval=False, direct_answer=lambda *_: "확정")
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([spec], []))
    sent, replies = api
    replies.extend(
        [
            response(call("lookup"), model=LUNA),
            response(message("후속 판단"), model=LUNA),
        ]
    )
    result = execute(client, "조회해 줘")
    assert result["message"] == "후속 판단"
    assert [r["model"] for r in sent] == [LUNA, LUNA]
    assert result["summary"]["tool_calls"] == 1


def test_local_expression_is_exact_and_approval_is_not_shortcut():
    assert greeting_reply("안녕하십니까") == "안녕하세요! 무엇을 도와드릴까요?"
    assert greeting_reply("고마워요") == greeting_reply("고맙습니다!") == "천만에요!"
    assert greeting_reply("감사합니다. 내일 일정을 보여 주세요.") is None
    assert calculate("10 - 13") == ("-3", "-")
    for goal in ("2+3 후 전화해", "2+3+4", "2**3", "1000000000000+1", "2/0"):
        assert calculate(goal) is None
    with pytest.raises(ValueError, match="일반 조회"):
        replace(Bank().spec(), direct_answer=lambda *_: "완료")


@pytest.mark.parametrize(
    "prompt", ["안녕하세요!", "2+3", "뭐라고 했지?", "내일 일정을 보여 주세요."]
)
def test_fixed_model_still_answers_read_only_requests(client, api, monkeypatch, prompt):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.append(response(message("지정 모델 답변")))
    result = execute(client, prompt)
    assert result["message"] == "지정 모델 답변"
    assert [r["model"] for r in sent] == [TERRA]


def test_fixed_model_recall_selects_memories_without_extracting(api, monkeypatch, reopen):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend([response(call("Selection", ids=[])), response(message("민트차를 좋아해요."))])
    own = Memory(text="민트차를 좋아해", source="chat:1", about_user=True)
    other = Memory(text="친구가 키우는 고양이는 나비", source="chat:2", about_user=False)

    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            await MemoryStore(storage.store, owner).remember(uuid4(), [own, other])
            run = runs.Run("내가 뭐라고 했지?", "openai", owner, storage=storage)
            assert run.worker is not None
            await run.worker
            assert run.view().message == "민트차를 좋아해요."
            assert [r["model"] for r in sent] == [TERRA, TERRA]
            assert sent[0]["tools"][0]["name"] == "Selection"
            body = json.dumps(sent[1]["input"], ensure_ascii=False)
            assert own.text in body and other.text not in body

    asyncio.run(scenario())


def test_memory_disables_shortcut_and_retains_output_limit(client, api, monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            response(call("get_schedule", day="화요일"), model=LUNA),
            response(message("기억을 반영한 답변"), model=LUNA),
        ]
    )
    result = execute(client, "화요일 일정")
    assert result["message"] == "기억을 반영한 답변"
    assert [r["model"] for r in sent] == [LUNA, LUNA]
    (output,) = [item for item in sent[1]["input"] if item.get("type") == "function_call_output"]
    assert "오전 10시 팀 회의" in output["output"]
    assert [r["max_output_tokens"] for r in sent] == [MEMORY_ANSWER_MAX_TOKENS] * 2


def test_mobile_plan_is_separate_from_routing_and_browser(monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"browser_plan":"openai"}')
    routes = ModelRoutes.load()
    assert routes.select(ModelRole.MOBILE_PLAN) == TERRA
    assert routes.select(ModelRole.TOOL_SELECT) == routes.select(ModelRole.CHAT) == LUNA
    assert routes.select(ModelRole.BROWSER_PLAN) == TERRA
    saved = routes.model_dump_json()
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"browser_plan":"openai","mobile_plan":"luna"}')
    changed = ModelRoutes.load()
    assert changed.select(ModelRole.MOBILE_PLAN) == LUNA
    for role in ModelRole:
        if role != ModelRole.MOBILE_PLAN:
            assert changed.select(role) == routes.select(role)
            assert changed.uses_openai(role) == routes.uses_openai(role)
    assert ModelRoutes.model_validate_json(saved).select(ModelRole.MOBILE_PLAN) == TERRA
    assert ModelRoutes.load("mock").select(ModelRole.MOBILE_PLAN) == "mock"


def test_auto_role_overrides_and_existing_specialists(monkeypatch):
    monkeypatch.delenv("BEDROCK_BROWSER_MODEL_ID", raising=False)
    monkeypatch.delenv("BEDROCK_MODEL_ID", raising=False)
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_extract":"luna","chat":"openai"}')
    routes = ModelRoutes.load()
    assert routes.select(ModelRole.CHAT) == TERRA
    assert routes.select(ModelRole.MEMORY_EXTRACT) == LUNA
    assert routes.select(ModelRole.MEMORY_SELECT) == TERRA
    assert routes.select(ModelRole.BROWSER_PLAN) == "global.amazon.nova-2-lite-v1:0"
    assert routes.select(ModelRole.MAIL_CLASSIFY) == "global.amazon.ergo-1.0"
