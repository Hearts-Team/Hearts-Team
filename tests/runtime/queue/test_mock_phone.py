"""모의 회선은 실제 7a를 사용하고 KAT와 외부 모델 응답은 대역으로 차단한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from app.interaction.phone import PhoneService

from ..api_helpers import HOST, issue, local_client, login, shared_client, wait_for_run, web
from ..openai_helpers import call, message, response
from ..test_playground_queue import QUEUE, assert_completed_turns, begin, request
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres

pytestmark = pytest.mark.runtime_db
PHONE = QUEUE + "/phone"
SPEC = {"phone_number": "01000000000", "objective": "모의 문의"}
ACCEPT = {"approve": True}


@pytest.fixture
def kat(monkeypatch):
    from app.playground import app

    client = Mock(
        setup=AsyncMock(),
        make_phone_call=AsyncMock(),
        get_call_status=AsyncMock(),
        end_call=AsyncMock(),
    )
    service = PhoneService(client)
    counter = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "count_dial", counter)
    # Starlette State는 속성을 인스턴스 __dict__가 아닌 별도 매핑에 저장한다.
    original = app.state.phone
    app.state.phone = service
    try:
        yield client
    finally:
        app.state.phone = original
    counter.assert_not_awaited()
    assert not client.method_calls


def draft(client):
    view = client.post(PHONE, json=SPEC).raise_for_status().json()
    assert view["phone_route"] == "14-8-2" and view["approval"] == "pending"
    return PHONE + "/" + view["id"]


def advance(client, sql, args=()):
    async def write():
        async with client.app_state["storage"].store.conn.connection() as conn:
            await conn.execute(sql, args)

    client.portal.call(write)


def lines(postgres):
    return postgres.execute("""
        SELECT r.claim_id,r.started,r.closed_at,r.proof_id,m.receipt_id,m.cancelled
          FROM runtime.rt_mock_line m JOIN runtime.rt_resource r USING(call_id)
    """).fetchall()


def test_manual_approval_shared_capacity_and_end_survive_reload(postgres, kat):
    with local_client() as client:
        assert client.get("/config").json()["mock_phone"]
        assert client.post(PHONE, json=SPEC | {"phone_number": "bad"}).status_code == 422
        first, second = draft(client), draft(client)
        edits = ACCEPT | {"edits": {"phone_number": "01000000001"}}
        assert client.post(first + "/decision", json=edits).status_code == 422
        assert not lines(postgres)
        with ThreadPoolExecutor(2) as pool:
            accepted = list(
                pool.map(
                    lambda _: client.post(
                        first + "/decision", json=ACCEPT | {"edits": {"objective": "수정한 문의"}}
                    ),
                    range(2),
                )
            )
        assert sorted(r.status_code for r in accepted) == [200, 409]
        assert client.post(second + "/decision", json=ACCEPT).status_code == 503
        ((claim, started, closed, proof, receipt, cancelled),) = lines(postgres)
        assert not claim and started and not (closed or proof or cancelled)
        advance(
            client, "UPDATE runtime.rt_mock_line SET end_at=clock_timestamp()+interval '1 minute'"
        )
        assert client.get(second).json()["status"] == "PENDING"
        assert client.post(second + "/decision", json={"approve": False}).json()["finished"]
        assert client.post(second + "/decision", json=ACCEPT).status_code == 409
    with local_client() as client:
        view = client.get(first).raise_for_status().json()
        assert view["details"]["objective"] == "수정한 문의"
        assert client.get("/phone-calls/" + view["id"]).status_code == 404
        ended = client.post(first + "/end").raise_for_status().json()
        assert ended["status"] == "CANCELED" and ended["finished"] and not ended["result"]
        assert client.post(first + "/end").json() == ended
        ((claim, _, closed, proof, same, cancelled),) = lines(postgres)
        assert closed and proof and cancelled and same == receipt and claim is None


def test_manual_without_kat_and_scope_checks(postgres, proxy, engine):
    origin = {"Origin": f"https://{HOST}"}
    with shared_client(proxy) as client:
        client.app.state.phone = None
        first, second = issue(client), issue(client)
        auth = {"X-API-Key": first["api_key"]}
        assert "mock_phone" not in client.get("/api/config", headers=auth).json()
        assert client.post("/api" + PHONE, headers=auth, json=SPEC).status_code in (404, 405)
        login(client, first)
        view = client.post(PHONE, headers=origin, json=SPEC).raise_for_status().json()
        path = PHONE + "/" + view["id"]
        login(client, second)
        for headers in (origin, web("dev2")):
            assert client.get(path, headers=headers).status_code == 404
            assert client.post(path + "/decision", headers=headers, json=ACCEPT).status_code == 404
            assert client.post(path + "/end", headers=headers).status_code == 404
        assert not lines(postgres)
        login(client, first)
        assert (
            client.post(path + "/decision", headers=origin, json=ACCEPT).json()["status"]
            == "IN_PROGRESS"
        )
        # 모의 보고가 도착해도 서버 종료 시각 전에는 회선을 반납하지 않는다.
        advance(client, "UPDATE runtime.rt_mock_line SET report_at=now()-interval '1 second'")
        assert not client.get(path, headers=origin).json()["result"]
        advance(client, "UPDATE runtime.rt_mock_line SET end_at=clock_timestamp()")
        final = client.get(path, headers=origin).raise_for_status().json()
        assert final["result"]["outcome"] == "ANSWERED" and final["finished"]
        assert client.post(path + "/end", headers=origin).json() == final


def test_manual_draft_expiry_and_missing_report(postgres):
    with local_client() as client:
        old = draft(client)
        advance(
            client,
            """UPDATE runtime.store SET value=jsonb_set(value,'{approval,expires_at}',
            to_jsonb(clock_timestamp()-interval '10 seconds')) WHERE prefix LIKE 'mock_phone_v1.%%' AND key=%s""",
            (old.rsplit("/", 1)[1],),
        )
        assert client.get(old).json()["status"] == "EXPIRED"
        assert client.post(old + "/decision", json=ACCEPT).status_code == 409
        assert not lines(postgres)
        path = draft(client)
        client.post(path + "/decision", json=ACCEPT).raise_for_status()
        advance(
            client,
            """UPDATE runtime.rt_mock_line SET end_at=clock_timestamp(),
            report_at=clock_timestamp()+interval '10 seconds'""",
        )
        final = client.get(path).raise_for_status().json()
        assert final["finished"] and final["status"] == "COMPLETED" and not final["result"]
        assert lines(postgres)[0][3]


def test_agent_uses_original_approved_turn_after_restart(postgres, gateway_api, kat):
    sent, replies = gateway_api
    replies.extend(
        [response(call("simulate_phone_call", **SPEC)), response(message("모의 전화 완료"))]
    )
    body = request("모의 전화로 문의해 줘", mode="openai", phone_route="14-8-2")
    with local_client() as client:
        path = begin(client, body)
        view = wait_for_run(client, path, "waiting_approval", timeout=10)
        approval = view["approval"]
        assert "모의" in approval["preview"]["title"] and not lines(postgres)
        assert "simulate_phone_call" in str(sent[0]["tools"])
        assert "make_phone_call" not in str(sent[0]["tools"])
        assert begin(client, body) == path
        assert client.post(QUEUE, json=body | {"phone_route": None}).status_code == 409
    with local_client() as client:
        restored = wait_for_run(client, path, "waiting_approval", timeout=10)
        assert restored["phone_route"] == "14-8-2" and restored["approval"] == approval
        decision = {"approval_id": approval["approval_id"], "approve": True}
        client.post(path + "/decision", json=decision).raise_for_status()
        final = wait_for_run(client, path, "completed", timeout=20, interval=0.1)
        assert final["phone_route"] == "14-8-2"
        assert "simulated" in str(sent[-1]["input"])
        assert len(sent) == 2
        key = approval["action"]["operation_id"]
        record = client.get(PHONE + "/" + key).raise_for_status().json()
        assert record["result"]["operationId"] == key
        assert not kat.method_calls
        assert client.post(PHONE + "/" + key + "/decision", json=ACCEPT).status_code == 409
    assert_completed_turns(postgres, body, 2)
    ((claim, started, closed, proof, receipt, cancelled),) = lines(postgres)
    assert claim and started and closed and proof and receipt and not cancelled
    assert postgres.execute(
        "SELECT operation_id FROM runtime.rt_resource WHERE claim_id=%s", (claim,)
    ).fetchone() == (UUID(key),)


@pytest.mark.parametrize("reported", [True, False])
def test_interrupted_agent_only_looks_up_the_same_line_on_cold_start(
    postgres, gateway_api, kat, monkeypatch, reported
):
    sent, replies = gateway_api
    replies.append(response(call("simulate_phone_call", **SPEC)))
    started = Event()

    async def pause(*args, **kwargs):
        started.set()
        await asyncio.Future()

    with local_client() as client:
        phones = client.app_state["storage"].turns.mock_phones
        monkeypatch.setattr(phones, "lookup", pause)
        path = begin(client, request("모의 전화", mode="openai", phone_route="14-8-2"))
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        client.post(
            path + "/decision", json=ACCEPT | {"approval_id": approval["approval_id"]}
        ).raise_for_status()
        assert started.wait(5)
        advance(
            client,
            """UPDATE runtime.rt_mock_line SET end_at=clock_timestamp(),
            report_at=clock_timestamp()+make_interval(secs => %s)""",
            (-1 if reported else 10,),
        )
        receipt = lines(postgres)[0][4]
    with local_client() as client:
        # 별도 접수나 수동 조회로 큐를 미리 열지 않는다.
        view = wait_for_run(client, path, "partial_failed", timeout=15)
        assert "실제 발신은 없습니다" in view["message"]
        assert ("성공했습니다" if reported else "확인할 수 없습니다") in view["message"]
        assert len(sent) == 1
    (line,) = lines(postgres)
    assert line[3] and line[4] == receipt


def test_agent_stop_preserves_the_line_until_ended_separately(
    postgres, gateway_api, kat, monkeypatch
):
    sent, replies = gateway_api
    replies.append(response(call("simulate_phone_call", **SPEC)))
    started = Event()
    with local_client() as client:
        phones = client.app_state["storage"].turns.mock_phones
        begin_agent = phones.begin_agent

        async def announced(*args):
            await begin_agent(*args)
            started.set()

        monkeypatch.setattr(phones, "begin_agent", announced)
        path = begin(client, request("모의 전화", mode="openai", phone_route="14-8-2"))
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        client.post(
            path + "/decision", json=ACCEPT | {"approval_id": approval["approval_id"]}
        ).raise_for_status()
        assert started.wait(5)
        advance(
            client, "UPDATE runtime.rt_mock_line SET end_at=clock_timestamp()+interval '1 minute'"
        )
        assert client.post(path + "/cancel").json()["status"] == "cancelled"
        key = PHONE + "/" + approval["action"]["operation_id"]
        assert client.get(key).json()["status"] == "IN_PROGRESS"
        manual = draft(client)
        assert client.post(manual + "/decision", json=ACCEPT).status_code == 503
        assert client.post(key + "/end").json()["status"] == "CANCELED"
        assert client.post(manual + "/decision", json=ACCEPT).json()["status"] == "IN_PROGRESS"
        assert client.post(manual + "/end").json()["finished"]
    assert len(sent) == 1
    records = lines(postgres)
    assert len(records) == 2 and all(row[3] and row[5] for row in records)


def test_agent_rejection_does_not_use_a_line(postgres, gateway_api, kat):
    sent, replies = gateway_api
    replies.extend(
        [response(call("simulate_phone_call", **SPEC)), response(message("모의 전화 거절"))]
    )
    with local_client() as client:
        path = begin(client, request("모의 문의", mode="openai", phone_route="14-8-2"))
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        client.post(
            path + "/decision", json={"approval_id": approval["approval_id"], "approve": False}
        ).raise_for_status()
        final = wait_for_run(client, path, "completed", timeout=10)
        assert final["phone_route"] == "14-8-2"
        assert not lines(postgres)
        assert "rejected" in str(sent[-1]["input"])


def test_unsupported_route_never_reaches_a_real_tool(postgres, gateway_api, kat):
    body = request("문의", mode="openai", phone_route="14-8-2")
    with local_client() as client:
        for unsupported in (
            {"phone_route": "real"},
            {"mode": "mock"},
            {"agent_loop": "7c"},
            {"agent_loop": "7c-tools"},
        ):
            assert client.post(QUEUE, json=body | unsupported).status_code == 422
        assert (
            client.post("/runs", json={k: v for k, v in body.items() if k != "runtime"}).status_code
            == 422
        )
    assert not gateway_api[0]
