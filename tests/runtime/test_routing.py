"""자동 선택은 실제 SDK의 전송 직전에서 검사한다. 외부 모델·전화·DB는 사용하지 않는다."""

import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from langchain_core.tools import tool

from app.contracts import ApprovalStatus, Scope, ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.core.config import LUNA_MODEL_ID as LUNA
from app.core.config import MEMORY_ANSWER_MAX_TOKENS, ModelRole, ModelRoutes
from app.core.config import OPENAI_MODEL_ID as TERRA
from app.runtime import runs
from app.runtime.routing import calculate

from .test_approval import Bank
from .test_approval import reopen as reopen
from .test_openai import api as api
from .test_openai import call, message, response
from .test_openai import client as client


@pytest.fixture(autouse=True)
def auto(client, monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)


def execute(client, prompt):
    job = client.post("/runs", json={"message": prompt})
    assert job.status_code == 202
    path = "/runs/" + job.json()["run_id"]
    events = client.get(path + "/events").text
    result = json.loads(events.split("event: result\ndata: ")[-1])
    assert result == client.get(path).json()
    assert result["status"] == "completed"
    return result


@pytest.mark.parametrize(
    ("prompt", "role", "model"),
    [
        ("안녕하세요", "chat", LUNA),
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


def test_calculation_does_not_invoke_sdk(client, api, monkeypatch):
    sent, _ = api
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
    result = execute(client, "17 × 0 = ?")
    assert result["message"] == "0"
    assert result["summary"]["model_calls"] == 0 and not sent
    assert result["summary"].get("bedrock") is None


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


@pytest.mark.parametrize("cached", [0, 8])
def test_multiple_results_escalate_once_without_losing_tools(client, api, cached):
    sent, replies = api
    first = call("get_schedule", day="월요일")
    second = dict(call("get_schedule", day="화요일"), call_id="call_2", id="fc_2")
    third = dict(first, call_id="call_3", id="fc_3")
    final = response(message("조회 완료"))
    final["json"]["usage"]["input_tokens_details"].update(
        cached_tokens=cached, cache_write_tokens=2 if cached else 0
    )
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
    if cached:
        # 캐시를 읽은 입력도 이미 합계에 포함된다. 역할과 모델을 중복 과금하지 않는다.
        assert (usage["cache_read_tokens"], usage["cache_write_tokens"]) == (8, 2)
        assert usage["estimated_cost_usd"] == pytest.approx(0.0000601)
        assert usage["standard_cost_usd"] == pytest.approx(0.0000672)
        assert usage["cache_savings_usd"] == pytest.approx(0.0000071)
        for detail in (usage["models"][1], usage["roles"][1]):
            assert detail["estimated_cost_usd"] == pytest.approx(0.0000569)
            assert detail["cache_savings_usd"] == usage["cache_savings_usd"]
    else:
        assert usage["estimated_cost_usd"] == pytest.approx(0.0000672)
        assert usage["cache_savings_usd"] == 0
        assert "standard_cost_usd" not in usage


def test_decision_uses_pinned_routes_after_restore(api, monkeypatch, reopen):
    sent, replies = api
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    replies.extend([response(call("pay", amount=3), model=LUNA), response(message("완료"))])

    async def scenario():
        async with reopen() as storage:
            scope = Scope(user_id=uuid4(), assistant_id=uuid4())
            pending = runs.Run("송금 요청", "openai", scope, storage=storage)
            await pending.worker
            assert pending.waiting and not bank.sent
            await pending.suspend()
        monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[pending.id]
            assert restored.routes.automatic
            assert restored.decide(ApprovalStatus.APPROVED)
            await restored.worker
            assert len(bank.sent) == 1
            assert restored.view().status == "completed"
            assert [r["model"] for r in sent] == [LUNA, TERRA]

    asyncio.run(scenario())


def test_explicit_mode_and_existing_checkpoints_are_not_upgraded(monkeypatch):
    assert not ModelRoutes.load("mock").automatic
    assert not ModelRoutes.load("bedrock").automatic
    assert not ModelRoutes.load("openai", legacy=True).automatic
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"chat":"nova"}')
    with pytest.raises(ValueError, match="auto"):
        ModelRoutes.load("openai")


@pytest.mark.parametrize("outcome", [ToolOutcome.PARTIAL, ToolOutcome.FAILED, ToolOutcome.UNKNOWN])
def test_only_confirmed_results_can_finish(client, api, monkeypatch, outcome):
    @tool(response_format="content_and_artifact")
    def lookup() -> tuple[str, ToolOutcome]:
        """가상 조회 결과를 반환한다."""
        return "확인 필요", outcome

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
    assert calculate("10 - 13") == "-3"
    for goal in ("2+3 후 전화해", "2+3+4", "2**3", "1000000000000+1", "2/0"):
        assert calculate(goal) is None
    with pytest.raises(ValueError, match="일반 조회"):
        replace(Bank().spec(), direct_answer=lambda *_: "완료")


def test_memory_disables_shortcut_and_retains_output_limit(client, api, monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    sent, replies = api
    replies.extend(
        [
            response(call("Extraction", remember=[], forget=[], asked=False)),
            response(call("get_schedule", day="화요일"), model=LUNA),
            response(message("기억을 반영한 답변"), model=LUNA),
        ]
    )
    result = execute(client, "화요일 일정")
    assert result["message"] == "기억을 반영한 답변"
    assert [r["model"] for r in sent] == [TERRA, LUNA, LUNA]
    assert [r["max_output_tokens"] for r in sent[1:]] == [MEMORY_ANSWER_MAX_TOKENS] * 2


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
