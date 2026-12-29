"""공용 앱의 실제 키 인증을 거쳐 같은 제안을 두 기기에서 처리한다."""

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.contracts import BookingApprovalView, BookingDecision, BookingResult, BookingViewState
from app.contracts.operations import ResourceReadError
from app.core import gateway
from app.core.config import LUNA_MODEL_ID, ModelRoutes
from app.core.key_usage import UsageLedger
from app.developer_openapi import SCHEMA_PATH, developer_schema
from app.playground import install_playground, scope_for
from app.runtime import router, runs
from app.runtime.check_requests import CheckProviders

from .api_helpers import HOST, issue, shared_client, stream_result, wait_for_run
from .check_fakes import CheckExample
from .check_helpers import assert_handoffs, scenario_limits, scenario_options
from .openai_helpers import call as llm_call
from .openai_helpers import message, response
from .run_helpers import Bank, call, script, until, use
from .test_check_acceptance import body, inputs_for, path
from .test_check_execution import SLOT, prepare

CHECK = "/api/proposals/{proposal_id}/check"
PENDING = "/api/pending"


def test_booking_openapi_negotiation_and_examples():
    api = APIRouter(prefix="/api")
    api.include_router(router.router)
    api.include_router(router.check_router)
    paths = developer_schema(api)["paths"]
    run = "/api/runs/{run_id}"
    for url, method in (
        (CHECK, "post"),
        (PENDING, "get"),
        (run, "get"),
        (run + "/events", "get"),
        (run + "/decision", "post"),
        (run + "/answer", "post"),
        (run + "/cancel", "post"),
    ):
        operation = paths[url][method]
        (version,) = [p for p in operation["parameters"] if p["name"] == router.BOOKING_HEADER]
        assert version["in"] == "header" and not version["required"]
        responses = operation["responses"]
        success = responses["202" if url == CHECK else "200"]
        assert success["headers"][router.BOOKING_HEADER]["schema"]["enum"] == ["2"]
        if url in (CHECK, run + "/decision"):
            assert {"404", "409", "422", "429", "503"} <= responses.keys()

    pending = paths[PENDING]["get"]["responses"]["200"]["content"]["application/json"]
    view = BookingApprovalView.model_validate(pending["example"][0])
    decision = paths[run + "/decision"]["post"]
    examples = decision["requestBody"]["content"]["application/json"]["examples"]
    for option in (*view.allowed_options, "reject"):
        assert view.accepts(BookingDecision.model_validate(examples[option]["value"]))

    def fragment(operation):
        description = operation["responses"]["200"]["description"]
        return description.split("```json")[1].split("```")[0]

    approved = BookingViewState.model_validate_json(fragment(decision))
    assert approved.current is None and view.accepts(approved.latest_decision)
    partial = BookingResult.model_validate_json(fragment(paths[run]["get"]))
    assert partial.outcome == "CONFIRMED" and partial.calendar == "failed"


def test_inputs_are_fixed_per_owner_and_proposal_but_permissions_are_live():
    first = CheckExample()
    second = CheckExample("checkup", scope=first.scope)
    other = CheckExample()
    inputs = {
        (item.scope, item.basis.proposal.proposal_id): inputs_for(item)
        for item in (first, second, other)
    }
    providers = CheckProviders.for_proposals(inputs, now=first.now, mock_model=prepare)
    inputs.clear()
    owner, pid = first.scope, first.basis.proposal.proposal_id
    original = providers.inputs(owner, pid)
    assert original.resources is first.resources
    assert providers.inputs(other.scope, pid).resources is other.resources
    assert providers.inputs(owner, second.basis.proposal.proposal_id).phone is second.phone
    for key in (
        (owner, uuid4()),
        (owner.model_copy(update={"assistant_id": uuid4()}), pid),
        (owner.model_copy(update={"account_id": uuid4()}), pid),
        (other.scope, second.basis.proposal.proposal_id),
    ):
        with pytest.raises(ResourceReadError, match="not_found"):
            providers.inputs(*key)
    assert original.permissions() and original.limits.disclosures
    first.permissions = ()
    first.clock += timedelta(minutes=3)
    assert not original.permissions() and inputs_for(first).limits == original.limits


def _ordinary_approval(client, owner, monkeypatch):
    bank = Bank()
    use(monkeypatch, script([call(amount=3)], "완료"), bank.spec())
    started = client.post("/api/runs", json={"message": "보내 줘", "mode": "mock"}, headers=owner)
    url = "/api/runs/" + started.raise_for_status().json()["run_id"]
    view = wait_for_run(client, url, "waiting_approval", headers=owner)
    assert "booking_state" not in view and not bank.sent
    assert client.get(PENDING, headers=owner).json() == []
    decision = {"approval_id": view["approval"]["approval_id"], "approve": True}
    assert client.post(url + "/decision", headers=owner, json=decision).status_code == 200
    wait_for_run(client, url, "completed", headers=owner)
    assert len(bank.sent) == 1


def _check_replies():
    # SDK 전송 직전에서만 대체한다. 두 기기 사이에 호출 ID와 도구 결과가 이어져야 한다.
    read = llm_call("inspect_booking")
    free = dict(llm_call("check_availability"), call_id="call_2", id="fc_2")
    proposal = dict(
        llm_call("propose_booking", option="confirm_within_limits"), call_id="call_3", id="fc_3"
    )
    write = dict(llm_call("update_booking_calendar", **SLOT), call_id="call_4", id="fc_4")
    return [
        response(*outputs, model=LUNA_MODEL_ID)
        for outputs in ((read, free), (proposal,), (write,), (message("완료"),))
    ]


def _assert_isolated_requests(sent, scene):
    assert [request["model"] for request in sent] == [LUNA_MODEL_ID] * 4
    common = {"inspect_booking"}
    before = common | {"ask_user", "check_availability", "propose_booking"}
    tools = [{item["name"] for item in request["tools"]} for request in sent]
    assert tools == [before, before, common | {"update_booking_calendar"}, common]
    for kind in ("function_call", "function_call_output"):
        ids = [item["call_id"] for item in sent[2]["input"] if item["type"] == kind]
        assert ids == ["call_1", "call_2", "call_3"]
    payload = json.dumps(sent, ensure_ascii=False)
    for hidden in (
        scene.basis.proposal.message,
        scene.basis.source.facts.subject,
        scene.target.destination,
        scene.target.refs.contact_ref,
        scene.confirm.disclosures[0].value_ref,
        "virtual-only",
    ):
        assert hidden not in payload


def test_shared_keys_isolate_and_restore_approval(
    monkeypatch, proxy, engine, reopen, api, budget_path
):
    monkeypatch.delenv("KAT_API_KEY", raising=False)
    monkeypatch.delenv("HEARTS_BROWSER", raising=False)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    sent, replies = api
    replies.extend(_check_replies())
    original, build = ModelRoutes.load("openai"), gateway.build

    def pinned(role, routes):
        assert routes == original and routes.uses_openai(role)
        return build(role, routes)

    @asynccontextmanager
    async def metered():
        # 실행 저장소만 공유하고 키별 사용량은 재기동마다 같은 예산 경로에서 다시 연다.
        async with reopen() as storage:
            yield replace(storage, usage=UsageLedger())

    builds = Mock(side_effect=pinned)
    public, memory = AsyncMock(return_value=[]), AsyncMock()
    monkeypatch.setattr(router, "open_storage", metered)
    monkeypatch.setattr(gateway, "build", builds)
    monkeypatch.setattr(runs.public_tools, "select", public)
    monkeypatch.setattr(runs.conversation, "use_memory", memory)
    scene = CheckExample(scope=scope_for("api", "dev1"))
    proposal = path(scene)
    v2 = {router.BOOKING_HEADER: "2"}

    with shared_client(proxy) as default:
        key = {"X-API-Key": issue(default)["api_key"]}
        phone = key | v2
        tablet = {"X-API-Key": issue(default)["api_key"]} | v2
        other = {"X-API-Key": issue(default, "dev2")["api_key"]} | v2
        paths = default.get(SCHEMA_PATH).raise_for_status().json()["paths"]
        # 공용 API의 계약은 고정이다. 이 구성에는 실제 일정 저장소가 없다.
        assert {CHECK, PENDING} <= paths.keys()
        assert default.get(PENDING, headers=phone).status_code == 503
        assert default.post(proposal, headers=phone, json=body()).status_code == 503

    # 키 DB에 적용한 마이그레이션의 제안 표를 사용한다. 요청의 소유자는 키 인증으로만 정한다.
    options = scenario_options(engine, scene)
    mock = Mock(side_effect=AssertionError("저장한 모델을 대역으로 바꿀 수 없습니다."))

    def shared():
        # 앱을 다시 조립할 때 한도를 새로 계산해도 최초 제안의 기준 시각을 사용한다.
        inputs = inputs_for(scene, source=options["source"], limits=scenario_limits(scene))
        providers = CheckProviders.for_proposals(
            {(scene.scope, scene.basis.proposal.proposal_id): inputs},
            now=scene.now,
            model_mode="openai",
            mock_model=mock,
            execution=options["execution"],
            delivery=options["delivery"],
        )
        app = FastAPI()
        install_playground(app, shared=True, check_providers=providers)
        return TestClient(app, base_url=f"https://{HOST}", headers=proxy)

    with shared() as client:
        paths = client.get(SCHEMA_PATH).raise_for_status().json()["paths"]
        assert "post" in paths[CHECK] and "get" in paths[PENDING]
        assert client.get(PENDING).status_code == 401
        assert client.post(proposal, json=body()).status_code == 401
        assert client.post(proposal, headers=other, json=body()).status_code == 404
        assert (
            client.post(proposal, headers=phone, json=body() | {"mode": "mock"}).status_code == 422
        )
        first = client.post(proposal, headers=phone, json=body())
        second = client.post(proposal, headers=tablet, json=body())
        assert first.status_code == second.status_code == 202
        assert first.json() == second.json()
        run_id = first.json()["run_id"]
        url = f"/api/runs/{run_id}"
        client.portal.call(until, lambda: bool(options["delivery"].handoff.accepted))
        assert len(sent) == 2
        current = client.get(url, headers=phone).json()["booking_state"]["current"]
        assert client.get(PENDING, headers=phone).json() == [current]
        assert client.get(PENDING, headers=tablet).json() == []
        aid = current["approval"]["approval_id"]
        decision = {"approval_id": aid, "approve": True, "option_id": "confirm_within_limits"}
        assert client.post(url + "/decision", headers=key, json=decision).status_code == 409
        assert client.get(PENDING, headers=other).json() == []
        assert client.get(url, headers=other).status_code == 404
        answer = {"question_id": aid, "text": "네"}
        assert client.post(url + "/answer", headers=other, json=answer).status_code == 404
        assert client.post(url + "/decision", headers=other, json=decision).status_code == 404
        assert client.post(url + "/cancel", headers=other).status_code == 404
        scene.assert_read_only()

    # 새 앱·제공자로 복원해도 승인 대기의 범위와 기한은 바뀌지 않는다.
    scene.clock += timedelta(minutes=1)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"tool_select":"luna"}')
    with shared() as client:
        assert client.get(PENDING, headers=phone).json() == [current]
        assert client.get(url, headers=tablet).status_code == 403
        assert client.post(url + "/decision", headers=tablet, json=decision).status_code == 403
        assert client.get(url, headers=phone).json()["booking_state"]["current"] == current
        assert client.post(url + "/decision", headers=phone, json=decision).status_code == 200
        client.portal.call(assert_handoffs, options, scene, UUID(run_id), UUID(aid), 1)
        _assert_isolated_requests(sent, scene)
        public.assert_not_awaited()
        memory.assert_not_awaited()
        assert builds.call_count == 2
        saved = client.portal.call(client.app_state["checks"].ledger.body, UUID(run_id))
        assert set(saved) == {"closed_check"}
        closed = saved["closed_check"]
        assert closed["model_mode"] == "openai"
        assert not {
            "routes",
            "bedrock_preset",
            "usage_key_id",
            "log_key_id",
            "model_digest",
        }.intersection(closed)
        result = client.get(url, headers=phone).json()
        assert result["mode"] == "openai"
        assert result["status"] == "completed" and result["booking_result"]["calendar"] == "updated"
        assert client.get(url + "/events", headers=tablet).status_code == 403
        assert stream_result(client.get(url + "/events", headers=phone).text) == result
        assert client.get(url, headers=other).status_code == 404
        assert client.get(url + "/events", headers=other).status_code == 404
        assert scene.phone.dial_count == scene.resources.update_calls == 1
        assert builds.call_count == 2 and len(sent) == 4
        mock.assert_not_called()
        # 다른 키의 결정이 거부된 뒤에도 확인·실행은 최초 접수 키의 사용량과 일 예산에 기록한다.
        mine = client.get("/api/runs/usage", headers=phone).json()
        second_key = client.get("/api/runs/usage", headers=tablet).json()
        assert mine["total"]["requests"] == 4
        assert mine["daily_budget"]["spent_usd"] == mine["total"]["estimated_cost_usd"] > 0
        assert second_key["total"]["requests"] == second_key["daily_budget"]["spent_usd"] == 0
        _ordinary_approval(client, phone, monkeypatch)
