"""Playground의 실행별 선택을 실제 HTTP 라우터와 OpenAI SDK 전송 직전에서 확인한다."""

import json
from uuid import uuid4

import pytest

from app.core.config import LUNA_MODEL_ID as LUNA
from app.core.config import OPENAI_MODEL_ID as TERRA
from app.developer_openapi import SCHEMA_PATH
from app.runtime.checkpoint import RUNS

from .api_helpers import HOST, issue, login, shared_client, stream_result, wait_for_run
from .openai_helpers import call, message, response

GATEWAY = "/runs/gateway"
CHAT = "안녕하세요, 오늘은 어때요?"
REASON = "두 정책의 장단점을 심층 분석해 줘"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)


def request(text=CHAT, **options):
    return {"message": text, "mode": "openai", "request_id": str(uuid4()), **options}


def begin(client, body, **kwargs):
    reply = client.post(GATEWAY, json=body, **kwargs)
    assert reply.status_code == 202
    view = reply.json()
    assert view["llm_gateway"] == body["llm_gateway"]
    assert view.get("agent_loop") == body.get("agent_loop")
    return "/runs/" + view["run_id"]


@pytest.mark.parametrize(
    ("default", "gateway", "prompt", "model", "role", "default_model"),
    [
        ("openai", "auto", CHAT, LUNA, "chat", TERRA),
        ("luna", "auto", REASON, TERRA, "reason", LUNA),
        ("auto", "luna", REASON, LUNA, "agent", TERRA),
        ("auto", "terra", CHAT, TERRA, "agent", LUNA),
    ],
)
def test_gateway_routes_only_the_selected_run(
    client, api, monkeypatch, default, gateway, prompt, model, role, default_model
):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", default)
    sent, replies = api
    replies.append(response(message("선택한 설정"), model=model))
    path = begin(client, request(prompt, llm_gateway=gateway))
    result = wait_for_run(client, path, "completed")
    assert result["llm_gateway"] == gateway and "agent_loop" not in result
    assert stream_result(client.get(path + "/events").text) == result
    usage = result["summary"]["bedrock"]
    assert usage["total_requests"] == 1
    assert [(r["role"], r["model_id"]) for r in usage["roles"]] == [(role, model)]

    replies.append(response(message("서버 설정"), model=default_model))
    regular = client.post("/runs", json=request(prompt))
    assert regular.status_code == 202 and "llm_gateway" not in regular.json()
    result = wait_for_run(client, "/runs/" + regular.json()["run_id"], "completed")
    assert "llm_gateway" not in result
    assert [r["model"] for r in sent] == [model, default_model]


def test_gateway_preserves_conversation_and_request_identity(client, api, monkeypatch):
    # 서버 기본값과 선택한 주 모델이 같아도 선택 방식은 요청의 일부다.
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
    sent, replies = api
    replies.append(response(message("가상 도서관은 월요일에 쉬어요."), model=LUNA))
    regular = request("가상 도서관 휴관일은?")
    body = regular | {"llm_gateway": "luna"}
    path = begin(client, body)
    first = wait_for_run(client, path, "completed")
    with monkeypatch.context() as patch:
        patch.delenv("OPENAI_API_KEY")
        assert begin(client, body) == path
    for change in ({"llm_gateway": "auto"}, {"llm_gateway": "terra"}, {"agent_loop": "7c"}):
        assert client.post(GATEWAY, json=body | change).status_code == 409
    assert client.post("/runs", json=regular).status_code == 409

    replies.append(response(message("화요일에 방문하세요."), model=TERRA))
    follow = request("그럼 언제 갈까요?", llm_gateway="terra", previous_run_id=first["run_id"])
    wait_for_run(client, begin(client, follow), "completed")
    assert [r["model"] for r in sent] == [LUNA, TERRA]
    assert first["message"] in json.dumps(sent[1]["input"], ensure_ascii=False)


@pytest.mark.parametrize("policy", [None, "luna"])
def test_unconfirmed_start_keeps_the_first_gateway_choice(client, api, monkeypatch, policy):
    body = request()
    path = GATEWAY if policy else "/runs"
    original = body | {"llm_gateway": policy} if policy else body
    store = type(client.app_state["storage"].store)
    put, get = store.aput, store.aget
    saved = []

    async def lose_reply(self, namespace, key, *args, **kwargs):
        result = await put(self, namespace, key, *args, **kwargs)
        if namespace == RUNS:
            saved.append(key)
            raise TimeoutError
        return result

    async def offline(self, namespace, key, *args, **kwargs):
        if namespace == RUNS:
            raise TimeoutError
        return await get(self, namespace, key, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "aput", lose_reply)
        patch.setattr(store, "aget", offline)
        assert client.post(path, json=original).status_code == 503

    sent, replies = api
    assert client.post(GATEWAY, json=body | {"llm_gateway": "terra"}).status_code == 409
    if policy:
        assert client.post("/runs", json=body).status_code == 409
    assert not sent and not client.app_state["runs"]
    model = LUNA if policy else TERRA
    replies.append(response(message("한 번만 실행"), model=model))
    retry = client.post(path, json=original)
    assert retry.status_code == 202 and saved == [retry.json()["run_id"]]
    wait_for_run(client, "/runs/" + saved[0], "completed")
    assert [r["model"] for r in sent] == [model]
    assert not client.app_state["storage"].unconfirmed


def test_gateway_read_loop_charges_the_web_session_once(proxy, engine, api, budget_path):
    sent, replies = api
    body = request("월요일 일정", llm_gateway="auto", agent_loop="7c")
    part = {"text": body["message"], "choices": ["월요일 일정"], "remainder": "none"}
    replies.append(response(call("ReadPlan", parts=[part]), model=LUNA))
    with shared_client(proxy) as client:
        login(client, issue(client))
        origin = {"Origin": f"https://{HOST}"}
        path = begin(client, body, headers=origin)
        result = wait_for_run(client, path, "completed")
        assert result["agent_loop"] == "7c" and result["llm_gateway"] == "auto"
        assert result["summary"]["bedrock"]["roles"][0]["role"] == "tool_select"
        assert "면접" in result["message"]
        assert begin(client, body, headers=origin) == path
        assert [r["model"] for r in sent] == [LUNA]
        assert [t["name"] for t in sent[0]["tools"]] == ["ReadPlan"]
        usage = client.get("/runs/usage").json()
        assert usage["total"]["requests"] == 1 and usage["total"]["total_tokens"] == 16
        assert usage["models"][0]["model_id"] == LUNA


def test_gateway_is_web_only(proxy, engine, api):
    body = request(llm_gateway="luna")
    with shared_client(proxy) as client:
        auth = {"X-API-Key": issue(client)["api_key"]}
        assert "/api" + GATEWAY not in client.get(SCHEMA_PATH).json()["paths"]
        reply = client.post("/api" + GATEWAY, headers=auth, json=body)
        assert reply.status_code in {404, 405}
        assert client.post("/api/runs", headers=auth, json=body).status_code == 422
        assert not client.app_state["runs"] and not api[0]


def test_gateway_rejects_unsupported_requests_before_starting(client, api, monkeypatch):
    body = request(llm_gateway="auto")
    for field in ("mode", "request_id", "llm_gateway"):
        incomplete = body.copy()
        del incomplete[field]
        assert client.post(GATEWAY, json=incomplete).status_code == 422
    for change in (
        {"mode": "mock"},
        {"mode": "bedrock"},
        {"llm_gateway": "custom-model"},
        {"agent_loop": "unknown"},
        {"agent_loop": "7c", "previous_run_id": str(uuid4())},
        {"voice": True},
        {"files": [str(uuid4())]},
    ):
        assert client.post(GATEWAY, json=body | change).status_code == 422
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"reason":"luna"}')
    assert client.post(GATEWAY, json=body).status_code == 422
    monkeypatch.delenv("HEARTS_LLM_MODELS")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert client.post(GATEWAY, json=body).status_code == 422
    assert not client.app_state["runs"] and not api[0]


def test_hybrid_requires_7c_and_a_compatible_ledger(client, api, monkeypatch, budget_path):
    body = request("월요일 일정", llm_gateway="hybrid")
    assert client.post(GATEWAY, json=body).status_code == 422
    body["agent_loop"] = "7c"
    for invalid in (
        {"mode": "mock"},
        {"mode": "bedrock"},
        {"previous_run_id": str(uuid4())},
        {"review": {"code": "dependent_constraints"}},
        {"model_id": TERRA},
        {"voice": True},
    ):
        assert client.post(GATEWAY, json=body | invalid).status_code == 422
    with monkeypatch.context() as context:
        context.setenv("HEARTS_LLM_MODELS", '{"reason":"luna"}')
        assert client.post(GATEWAY, json=body).status_code == 422
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH")
    assert client.post(GATEWAY, json=body).status_code == 422
    assert not client.app_state["runs"] and not api[0]
    # 혼합 전용 접수가 막혀도 같은 요청 ID로 원래의 7c 실행을 시작할 수 있다.
    part = {"text": body["message"], "choices": ["월요일 일정"], "remainder": "none"}
    api[1].append(response(call("ReadPlan", parts=[part]), model=LUNA))
    path = begin(client, body | {"llm_gateway": "luna"})
    assert "면접" in wait_for_run(client, path, "completed")["message"]
    assert len(api[0]) == 1


@pytest.mark.parametrize("cancel", [True, False])
def test_hybrid_clarification_stays_in_the_same_run(client, api, budget_path, cancel):
    sent, replies = api
    body = request("일정 알려줘", llm_gateway="hybrid", agent_loop="7c")
    part = {"text": body["message"], "choices": [], "remainder": "unclear"}
    plan = call("ReadPlan", parts=[part], review={"code": "none", "targets": []})
    replies.append(response(plan, model=LUNA))
    path = begin(client, body)
    pending = wait_for_run(client, path, "waiting_clarification")
    assert begin(client, body) == path and pending["llm_gateway"] == "hybrid"
    question = pending["clarification"]
    option = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
    answer = {"question_id": question["question_id"], "option_id": option["id"]}
    if cancel:
        result = client.post(path + "/cancel").json()
        assert result["status"] == "cancelled" and result["summary"]["tool_calls"] == 0
    else:
        assert client.post(path + "/answer", json=answer).status_code == 200
        result = wait_for_run(client, path, "completed")
        assert "팀 회의" in result["message"]
        assert result["summary"]["tool_calls"] == 1
    assert client.post(path + "/answer", json=answer).status_code == 409
    assert result["run_id"] == pending["run_id"] and result["llm_gateway"] == "hybrid"
    assert [r["model"] for r in sent] == [LUNA]


def test_hybrid_wont_retry_or_switch_model_on_provider_error(client, api, budget_path):
    sent, replies = api
    body = request("월요일 일정", llm_gateway="hybrid", agent_loop="7c")
    replies.append({"status_code": 503, "json": {"error": {"message": "offline"}}})
    result = wait_for_run(client, begin(client, body), "failed")
    assert result["summary"]["tool_calls"] == 0
    assert [r["model"] for r in sent] == [LUNA]
