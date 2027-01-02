"""기기 조회는 실행 등록부를 점유하지 않고 이미 접수된 작업만 재시작 후 다시 연결한다."""

import asyncio
import time
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from app.contracts.operations import ResourceReadError
from app.integration.connectors.kat import KatClient
from app.interaction import booking
from app.playground import scope_for
from app.runtime import check_delivery, checks
from app.runtime.check_execution import CheckExecution
from app.runtime.check_registry import ProposalRegistry
from app.runtime.checks import ProposalNotRegistered
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report

from .api_helpers import issue, shared_client, wait_for_run
from .run_helpers import until
from .test_booking_inquiries import (
    NUMBER,
    TOKEN,
    _calling,
    _connect_kat,
    _device,
    _korean,
    _model,
    _notice,
    _outcome,
    _plan,
)
from .test_booking_inquiries import live as live


def _offer(client, token):
    name = uuid4().hex
    headers = {"X-API-Key": issue(client, name)["api_key"], BOOKING_HEADER: "2"}
    device = _device(client, headers, token)
    uri, _, item = _plan(client, headers, "개인 일정")
    notice = _notice(device, item["title"])
    accepted = client.post("/api/notifications", headers=headers, json=notice).raise_for_status()
    (pid,) = accepted.json()["proposal_ids"]
    return headers, scope_for("api", name), pid, uri, item["revision"]


def _waiting(client, owner, path):
    view = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
    return view["booking_state"]["current"]


def _approve_inquiry(client, owner, path, approval):
    decision = {
        "approval_id": approval["approval_id"],
        "approve": True,
        "option_id": "inquire_only",
    }
    client.post(path + "/decision", headers=owner, json=decision).raise_for_status()


def _answer(client, kat, approval):
    """통화가 끝나고 첫 희망 시각이 가능하다는 보고가 도착한다."""
    (dial,) = kat.dials
    kat.state = "COMPLETED"
    operation = dial["inputs"]["operationId"]
    slot = _korean(approval["allowed_windows"][0]["start"])
    report = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [slot]}
    headers, _ = sample_report(operation)
    client.post("/kat/result", headers=headers, json=report).raise_for_status()


def _absent(client, owner, pid):
    registry = client.app_state["booking"].registry
    with pytest.raises(ProposalNotRegistered):
        registry.lookup(owner, UUID(pid))


def _check_slow_list(client, headers, monkeypatch):
    runtime = client.app_state["checks"]
    client.portal.call(runtime.delivery.close)  # 목록 조회만 센다.
    attempts, release = [], asyncio.Event()

    async def late(*args):
        attempts.append(args)
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            await release.wait()
            raise ResourceReadError("unavailable") from None
        pytest.fail("복구 원본 조회에 제한 시간이 적용되지 않았습니다.")

    with monkeypatch.context() as patch:
        patch.setattr(checks, "READ_TIMEOUT_SECONDS", 0.1)
        patch.setattr(client.app_state["booking"], "_source", late)
        try:
            assert client.get("/api/pending", headers=headers).status_code == 503
            client.portal.call(until, lambda: bool(attempts) and not runtime._list_reads)
            assert client.get("/api/pending", headers=headers).status_code == 503
            assert len(attempts) == 1
        finally:
            client.portal.call(release.set)
        client.portal.call(until, lambda: not runtime._inflight)


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_only_an_accepted_check_uses_a_slot_across_restart(proxy, live, api, monkeypatch):
    sink, kat = live
    _model(api)
    # 두 사람의 제안을 저장하고 푸시·조회할 때 한 자리짜리 등록부가 차면 안 된다.
    monkeypatch.setattr(booking, "ProposalRegistry", lambda: ProposalRegistry(capacity=1))
    with shared_client(proxy) as client:
        first, owner, pid, _, _ = _offer(client, TOKEN)
        second, other, another, _, _ = _offer(client, "b" * 64)
        path = f"/api/proposals/{pid}"
        for token, key, scope, identifier in (
            (TOKEN, first, owner, pid),
            ("b" * 64, second, other, another),
        ):
            client.portal.call(
                until,
                lambda token=token, identifier=identifier: (
                    (token, "proposal", identifier) in sink.deliveries
                ),
            )
            assert client.get(f"/api/proposals/{identifier}", headers=key).status_code == 200
            assert len(client.get("/api/proposals", headers=key).json()) == 1
            _absent(client, scope, identifier)
        request = {"request_id": str(uuid4())}
        assert client.post(path + "/check", headers=second, json=request).status_code == 404
        run_id = (
            client.post(path + "/check", headers=first, json=request)
            .raise_for_status()
            .json()["run_id"]
        )
        run_path = f"/api/runs/{run_id}"
        view = wait_for_run(client, run_path, "waiting_approval", headers=first, timeout=20)
        approval = view["booking_state"]["current"]["approval"]
        started = client.get(path, headers=first)
        assert started.status_code == 409
        # 기한도 원본도 그대로다. 푸시를 늦게 연 기기에 확인 중일 수 있다고 알린다.
        assert started.json()["detail"].startswith("이미 확인을 시작했거나")
        assert client.get("/api/proposals", headers=first).json() == []
        inputs = client.app_state["booking"].registry.lookup(owner, UUID(pid))
        assert NUMBER not in repr(vars(inputs.phone))
        _absent(client, other, another)

    original = booking.Booking._source
    unavailable = True

    async def recovering(service, scope, proposal_id):
        if unavailable and scope == owner:
            raise ResourceReadError("unavailable")
        return await original(service, scope, proposal_id)

    monkeypatch.setattr(booking.Booking, "_source", recovering)
    with shared_client(proxy) as client:
        # 원본 복구가 늦어도 신규 요청에 이 자리를 넘기지 않는다.
        assert client.get("/api/pending", headers=first).status_code == 503
        _absent(client, owner, pid)
        _check_slow_list(client, first, monkeypatch)
        other_path = f"/api/proposals/{another}"
        assert client.post(other_path + "/check", headers=second, json=request).status_code == 503
        _absent(client, other, another)
        unavailable = False
        assert (
            client.get("/api/pending", headers=first).raise_for_status().json()[0]["approval"]
            == approval
        )
        assert client.get("/api/pending", headers=second).json() == []
        assert client.get(path, headers=first).status_code == 409
        for data in (request, {"request_id": str(uuid4())}):
            replay = client.post(path + "/check", headers=first, json=data).raise_for_status()
            assert replay.json()["run_id"] == run_id
        assert client.post(other_path + "/check", headers=second, json=request).status_code == 503
        assert client.get(other_path, headers=second).status_code == 200
        _absent(client, other, another)
        declined = {"approval_id": approval["approval_id"], "approve": False}
        client.post(run_path + "/decision", headers=first, json=declined).raise_for_status()
        assert not kat.events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_late_or_unverified_check_does_not_consume_a_slot(proxy, live, monkeypatch):
    sink, kat = live
    with shared_client(proxy) as client:
        key, owner, pid, uri, revision = _offer(client, TOKEN)
        client.portal.call(until, lambda: (TOKEN, "proposal", pid) in sink.deliveries)
        path = f"/api/proposals/{pid}/check"
        service = client.app_state["booking"]
        source = service._source
        request = {"request_id": str(uuid4())}
        returned_late = []

        async def delayed(*args):
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                result = await source(*args)
                returned_late.append(True)
                return result
            pytest.fail("원본 조회에 제한 시간이 적용되지 않았습니다.")

        with monkeypatch.context() as patch:
            patch.setattr(checks, "READ_TIMEOUT_SECONDS", 0.1)
            patch.setattr(service, "_source", delayed)
            assert client.post(path, headers=key, json=request).status_code == 503
            client.portal.call(until, lambda: bool(returned_late))
        _absent(client, owner, pid)

        async def unavailable(*args):
            raise ResourceReadError("unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(service.proposals, "inspect", unavailable)
            assert client.post(path, headers=key, json=request).status_code == 503
        _absent(client, owner, pid)
        client.delete(uri, headers=key, params={"revision": revision}).raise_for_status()
        assert client.post(path, headers=key, json=request).status_code == 409
        _absent(client, owner, pid)
        assert not kat.events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_restart_above_capacity_preserves_both_approvals(proxy, live, api, monkeypatch):
    _, kat = live
    records = []
    with shared_client(proxy) as client:
        for token in (TOKEN, "b" * 64):
            _model(api)
            api[1].pop()  # 승인 대기까지의 응답만 사용한다.
            key, _, pid, _, _ = _offer(client, token)
            checked = client.post(
                f"/api/proposals/{pid}/check", headers=key, json={"request_id": str(uuid4())}
            ).raise_for_status()
            run_id = checked.json()["run_id"]
            path = f"/api/runs/{run_id}"
            view = wait_for_run(client, path, "waiting_approval", headers=key, timeout=20)
            records.append((key, run_id, view["booking_state"]["current"]["approval"]))

    monkeypatch.setattr(booking, "ProposalRegistry", lambda: ProposalRegistry(capacity=1))
    with shared_client(proxy) as client:

        def pending(record):
            return client.get("/api/pending", headers=record[0])

        first, second = records
        if pending(first).status_code == 503:
            first, second = second, first
        assert pending(first).raise_for_status().json()[0]["approval"] == first[2]
        assert pending(second).status_code == 503
        decision = {"approval_id": first[2]["approval_id"], "approve": False}
        client.post(
            f"/api/runs/{first[1]}/decision", headers=first[0], json=decision
        ).raise_for_status()
        client.portal.call(until, lambda: UUID(first[1]) not in client.app_state["checks"].runs)
        assert pending(second).raise_for_status().json()[0]["approval"] == second[2]
        assert pending(first).json() == []
        assert not kat.events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_result_recovered_after_source_deleted_and_server_restarted(proxy, live, api, monkeypatch):
    sink, kat = live
    monkeypatch.setattr(
        "app.playground.KatClient", lambda settings: KatClient(settings, httpx.MockTransport(kat))
    )
    _model(api)
    with shared_client(proxy) as client:
        owner, _, pid, uri, revision = _offer(client, TOKEN)
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        path = "/api/runs/" + check.json()["run_id"]
        wait = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        approval = wait["booking_state"]["current"]["approval"]
        decision = {
            "approval_id": approval["approval_id"],
            "approve": True,
            "option_id": "inquire_only",
        }
        client.post(path + "/decision", headers=owner, json=decision).raise_for_status()
        _calling(client, path, owner)
        (dial,) = kat.dials
        assert dial["destination"] == NUMBER
        client.delete(uri, headers=owner, params={"revision": revision}).raise_for_status()
    result_push = "result", path.removeprefix("/api/runs/")
    with shared_client(proxy) as client:
        # 다시 켠 서버는 통화를 기다리지 않지만, 통화 중에 확인하지 못했다고 알리지도 않는다.
        _outcome(client, path, owner, "UNKNOWN")
        client.portal.call(client.app_state["checks"].delivery.drain_once)
        time.sleep(0.15)
        client.portal.call(client.app_state["checks"].delivery.drain_once)
        assert result_push not in sink.messages
        operation = dial["inputs"]["operationId"]
        headers, _ = sample_report(operation)
        kat.state = "COMPLETED"
        slot = _korean(approval["allowed_windows"][0]["start"])
        report = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [slot]}
        client.post("/kat/result", headers=headers, json=report).raise_for_status()
        result = _outcome(client, path, owner, "ANSWERED")
        assert result["booking_result"]["alternatives"] == [slot]
        client.portal.call(until, lambda: result_push in sink.messages)
        client.portal.call(client.app_state["booking"].outbox._flush)
        assert sink.messages.count(result_push) == 1
        assert len(kat.dials) == 1


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize("route", ["auto", "openai"])
def test_answer_of_a_reconfirmed_call_never_reaches_the_model(proxy, live, api, monkeypatch, route):
    """발신 전에 서버가 재시작해 다시 승인한 문의도 통화의 답을 모델에 보내지 않는다."""
    sink, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", route)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setattr(
        "app.playground.KatClient", lambda settings: KatClient(settings, httpx.MockTransport(kat))
    )
    sent = _model(api)
    entering = []

    async def hold(execution, action):
        entering.append(action.operation_id)
        await asyncio.Event().wait()

    with shared_client(proxy) as client:
        owner, _, pid, _, _ = _offer(client, TOKEN)
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        run_id = check.json()["run_id"]
        path = "/api/runs/" + run_id
        view = _waiting(client, owner, path)
        with monkeypatch.context() as patch:
            patch.setattr(CheckExecution, "_enter_phone", hold)
            _approve_inquiry(client, owner, path, view["approval"])
            client.portal.call(until, lambda: bool(entering))
    with shared_client(proxy) as client:
        view = _waiting(client, owner, path)
        assert view["reason"] == "reconfirm" and not kat.dials
        asked = len(sent)
        _approve_inquiry(client, owner, path, view["approval"])
        _calling(client, path, owner)
        _answer(client, kat, view["approval"])
        result = _outcome(client, path, owner, "ANSWERED")
        assert result["status"] == "completed" and result["result_version"] == 1
        client.portal.call(until, lambda: ("result", run_id) in sink.messages)
        assert sink.messages.count(("result", run_id)) == 1
        assert len(kat.dials) == 1
    assert len(sent) == asked


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize("ending", ["cancel", "restart"])
def test_run_closed_while_dialling_is_told_once_after_the_call(
    proxy, live, api, monkeypatch, ending
):
    """발신 요청의 응답을 기다리는 사이에 닫힌 실행도 벨이 울리는 동안 실패했다고 알리지 않는다."""
    sink, kat = live

    async def slow(request):
        reply = kat(request)
        if request.method == "POST" and request.url.path.endswith("/calls"):
            await asyncio.sleep(0.5)
        return reply

    monkeypatch.setattr(
        "app.playground.KatClient", lambda settings: KatClient(settings, httpx.MockTransport(slow))
    )
    _model(api)

    def ring_then_answer(client):
        _outcome(client, path, owner, "UNKNOWN")
        client.portal.call(client.app_state["checks"].delivery.drain_once)
        time.sleep(0.15)
        client.portal.call(client.app_state["checks"].delivery.drain_once)
        assert push not in sink.messages
        _answer(client, kat, approval)
        result = _outcome(client, path, owner, "ANSWERED")
        assert (result["status"] == "cancelled") == (ending == "cancel")
        client.portal.call(until, lambda: push in sink.messages)
        client.portal.call(client.app_state["booking"].outbox._flush)
        assert sink.messages.count(push) == 1
        assert len(kat.dials) == 1

    with shared_client(proxy) as client:
        owner, _, pid, _, _ = _offer(client, TOKEN)
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        run_id = check.json()["run_id"]
        path, push = "/api/runs/" + run_id, ("result", run_id)
        approval = _waiting(client, owner, path)["approval"]
        _approve_inquiry(client, owner, path, approval)
        client.portal.call(until, lambda: bool(kat.dials))
        if ending == "cancel":
            client.post(path + "/cancel", headers=owner).raise_for_status()
            ring_then_answer(client)
    if ending == "restart":
        with shared_client(proxy) as client:
            ring_then_answer(client)


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_unanswered_dial_request_is_not_told_while_the_phone_may_ring(
    proxy, live, api, monkeypatch
):
    """KAT가 발신 요청에 답하지 않아도 전화는 걸렸을 수 있다. 기다릴 기한이 지난 뒤 한 번 알린다."""
    sink, kat = live
    kat.timeout = True
    monkeypatch.setattr(check_delivery, "_RETRY", timedelta(seconds=0.5))
    monkeypatch.setattr(check_delivery, "_CALL_LIMIT", timedelta(seconds=2))
    _model(api)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner, _, pid, _, _ = _offer(client, TOKEN)
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        run_id = check.json()["run_id"]
        path, push = "/api/runs/" + run_id, ("result", run_id)
        _approve_inquiry(client, owner, path, _waiting(client, owner, path)["approval"])
        # 화면은 바로 미확인으로 끝나지만 알림은 미룬다.
        assert _outcome(client, path, owner, "UNKNOWN")["status"] == "failed"
        client.portal.call(client.app_state["checks"].delivery.drain_once)
        time.sleep(0.15)
        client.portal.call(client.app_state["checks"].delivery.drain_once)
        assert push not in sink.messages
        deadline = time.monotonic() + 15
        while push not in sink.messages:
            assert time.monotonic() < deadline, sink.messages
            time.sleep(0.01)
        client.portal.call(client.app_state["booking"].outbox._flush)
        assert sink.messages.count(push) == 1
        assert len(kat.dials) == 1
