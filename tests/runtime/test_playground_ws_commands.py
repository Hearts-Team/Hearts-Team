"""7b 명령의 접수, 실행 결과와 재접속을 기존 Playground 경로에 대조한다."""

import asyncio
from dataclasses import replace
from threading import Event
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.contracts import ApprovalField, ApprovalInput, ApprovalPreview
from app.interaction import account
from app.playground import install_playground
from app.runtime.checkpoint import RUNS, RuntimeStore
from app.runtime.runs import AnswerSaveError

from .api_helpers import issue, login, shared_client, stream_result, wait_for_run, web
from .run_helpers import Bank, call, new_scope, script, until, use
from .test_playground_websocket import SESSION, SHARED, connect, result, start, unsubscribe


def negotiate(socket, *, details=False):
    hello = socket.receive_json()
    assert hello["type"] == "hello" and hello["feature_negotiation"] is True
    assert hello["features"] == ["playground.timeline"]
    features = ["playground.commands"]
    if details:
        features.append("playground.details")
    socket.send_json({"type": "client.features", "features": features})
    reply = socket.receive_json()
    assert reply["type"] == "features.accepted" and reply["features"] == features
    assert reply["features_id"]
    return reply["features_id"]


def subscribe(socket, run_id, features_id):
    ids = {"run_id": run_id, "sub_id": str(uuid4())}
    socket.send_json({"type": "subscribe", **ids, "features_id": features_id})
    return ids, socket.receive_json()


def session(socket, view, *, details=False):
    ids, sync = subscribe(socket, view["run_id"], negotiate(socket, details=details))
    assert sync["type"] == "sync" and sync["through"] == 0 and sync["revision"] == 1
    assert ids.items() <= sync.items() and sync["view"]["status"] == view["status"]
    if details:
        assert sync["timeline"]["view"] == view
    else:
        assert "timeline" not in sync
    if view["status"].startswith("waiting_"):
        socket.send_json({"type": "applied", **ids, "seq": 0})
    return ids


def command(action, **data):
    return {
        "type": "command",
        "command_id": str(uuid4()),
        "expected_revision": 1,
        "action": action,
        "data": data,
    }


def status(request):
    return {"type": "command.status", "command_id": request["command_id"]}


def expect(socket, ids, request, verdict):
    socket.send_json(ids | request)
    target = ids | {"command_id": request["command_id"]}
    if verdict in ("accepted", "already_ended"):
        assert socket.receive_json() == {**target, "type": "ack", "status": verdict}
    else:
        assert socket.receive_json() == {
            **target,
            "type": "error",
            "code": verdict,
            "retryable": False,
        }


@pytest.mark.parametrize("details", [False, True])
def test_feature_grant_is_bound_to_connection_and_owner(proxy, details):
    with shared_client(proxy) as client:
        path, view, _ = start(client, headers=web())
        with connect(client, SHARED, web()) as first:
            grant = negotiate(first, details=details)
            for user in ("dev1", "dev2"):
                with connect(client, SHARED, web(user)) as other:
                    other_grant = negotiate(other, details=details)
                    assert other_grant != grant
                    # 타인의 실행에 유효한 기능 ID를 제시해도 구독은 열리지 않는다.
                    feature_id = grant if user == "dev1" else other_grant
                    _, error = subscribe(other, view["run_id"], feature_id)
                    assert error == {
                        "type": "error",
                        "code": "subscription_unavailable",
                        "retryable": False,
                    }
                    assert other.receive()["type"] == "websocket.close"
        assert client.get(path, headers=web()).json() == view


@pytest.mark.parametrize("route", ["/runs", "/runs/read"])
def test_details_streams_the_public_view_and_each_trace_once(client, route):
    path, view, _ = start(client, route)
    run_id = view["run_id"]
    first = client.get(path + "/timeline").raise_for_status().json()
    with connect(client) as socket, connect(client) as legacy:
        ids, sync = subscribe(socket, run_id, negotiate(socket, details=True))
        assert sync["type"] == "sync" and sync["through"] == 0
        assert sync["timeline"] == first and first["events"]
        events = list(first["events"])
        socket.send_json({"type": "applied", **ids, "seq": 0})
        # 같은 실행을 동시에 구독하더라도 상세 본문은 협상한 연결에서만 받는다.
        other = session(legacy, view)
        question = sync["timeline"]["view"]["clarification"]
        answer = command(
            "answer",
            question_id=question["question_id"],
            option_id=next(
                o["id"] for o in question["preview"]["options"] if "화요일" in o["label"]
            ),
        )
        expect(socket, ids, answer, "accepted")
        for seq in range(1, 65):
            frame = socket.receive_json()
            assert frame["type"] == "event" and frame["seq"] == seq
            assert ids.items() <= frame.items() and frame["revision"] == 1
            detail = frame["timeline"]
            assert detail["view"]["run_id"] == run_id
            events.extend(detail["events"])
            socket.send_json({"type": "applied", **ids, "seq": seq})
            if frame["kind"] == "result":
                assert frame["data"]["status"] == "completed"
                assert socket.receive()["type"] == "websocket.close"
                break
        else:
            pytest.fail("상세 결과가 없습니다.")
        result(legacy, other, "completed")
    final = client.get(path + "/timeline").raise_for_status().json()
    assert events == final["events"] and len(events) > len(first["events"])
    assert detail["view"] == final["view"] == stream_result(client.get(path + "/events").text)
    assert detail["view"]["message"] and detail["view"]["summary"]["tool_calls"] == 1
    with connect(client) as restored:
        current, snapshot = subscribe(restored, run_id, negotiate(restored, details=True))
        assert snapshot["type"] == "sync" and snapshot["timeline"] == final
        restored.send_json({"type": "applied", **current, "seq": 0})
        assert restored.receive()["type"] == "websocket.close"
    assert len(client.app_state["runs"]) == 1


def test_detail_requires_first_screen_before_commands_and_bounds_unapplied_views(
    client, monkeypatch
):
    from app.websocket_v1 import playground

    monkeypatch.setattr(playground, "WINDOW", 1)
    path, view, _ = start(client)
    run_id = view["run_id"]
    with connect(client) as socket:
        ids, sync = subscribe(socket, run_id, negotiate(socket, details=True))
        assert sync["timeline"]["view"] == view
        socket.send_json(ids | command("cancel"))
        assert socket.receive_json()["code"] == "subscription_unavailable"
        assert socket.receive()["type"] == "websocket.close"
    assert client.get(path).json() == view
    with connect(client) as socket:
        ids, sync = subscribe(socket, run_id, negotiate(socket, details=True))
        assert sync["timeline"]["events"]
        client.portal.call(client.app_state["runs"][UUID(run_id)].changed.set)
        assert client.post(path + "/cancel").status_code == 200
        socket.send_json({"type": "applied", **ids, "seq": 0})
        final = socket.receive_json()
        assert final["kind"] == "result" and final["seq"] == 1
        assert final["timeline"]["view"] == client.get(path).json()
        assert final["timeline"]["view"]["status"] == "cancelled"
        trace = sync["timeline"]["events"] + final["timeline"]["events"]
        assert trace == client.get(path + "/timeline").json()["events"]
        socket.send_json({"type": "applied", **ids, "seq": 1})
        assert socket.receive()["type"] == "websocket.close"


def test_detail_grant_requires_commands_and_excludes_logged_out_viewers(proxy, engine):
    with shared_client(proxy) as client:
        login(client, issue(client))
        path, view, _ = start(client, headers=SESSION)
        with connect(client, SHARED, SESSION) as socket:
            assert socket.receive_json()["type"] == "hello"
            socket.send_json({"type": "client.features", "features": ["playground.details"]})
            assert socket.receive_json()["code"] == "subscription_unavailable"
            assert socket.receive()["type"] == "websocket.close"
        with connect(client, SHARED, SESSION) as socket:
            session(socket, view, details=True)
            assert client.post("/logout", headers=SESSION).status_code == 204
            client.portal.call(client.app_state["runs"][UUID(view["run_id"])].changed.set)
            assert socket.receive()["type"] == "websocket.close"
        assert client.get(path + "/timeline").status_code == 401


def test_command_id_cannot_cancel_another_run_or_reveal_other_receipts(client):
    _, first, _ = start(client)
    path, other, _ = start(client)
    cancel = command("cancel")
    with connect(client) as socket:
        ids = session(socket, first)
        expect(socket, ids, cancel, "accepted")
        result(socket, ids, "cancelled")
    with connect(client) as socket:
        ids = session(socket, other)
        expect(socket, ids, status(cancel), "unknown_outcome")
        expect(socket, ids, cancel, "conflict")
        socket.send_json(ids | command("cancel") | {"sub_id": "other"})
        assert socket.receive_json() == {
            "type": "error",
            "code": "subscription_unavailable",
            "retryable": False,
        }
        assert socket.receive()["type"] == "websocket.close"
    assert client.get(path).json() == other


@pytest.mark.parametrize("lookup", [False, True])
def test_logout_blocks_command_and_receipt_lookup(proxy, engine, lookup):
    with shared_client(proxy) as client:
        item = issue(client)
        login(client, item)
        path, view, _ = start(client, headers=SESSION)
        with connect(client, SHARED, SESSION) as socket:
            ids = session(socket, view)
            assert client.post("/logout", headers=SESSION).status_code == 204
            cancel = command("cancel")
            socket.send_json(ids | (status(cancel) if lookup else cancel))
            assert socket.receive()["type"] == "websocket.close"
        login(client, item)
        assert client.get(path).json() == view


@pytest.mark.parametrize("route", ["/runs", "/runs/read"])
def test_answer_is_consumed_once_and_reconnect_only_reads_receipt(client, route):
    path, view, _ = start(client, route)
    question = view["clarification"]
    option = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
    data = {"question_id": question["question_id"], "option_id": option["id"]}
    answer = command("answer", **data)
    with connect(client) as socket:
        ids = session(socket, view)
        expect(socket, ids, status(answer), "unknown_outcome")
        wrong = command("answer", **(data | {"option_id": "unknown"}))
        expect(socket, ids, wrong, "invalid_input")
        stale = command("answer", **data) | {"expected_revision": 2}
        expect(socket, ids, stale, "conflict")
        assert client.get(path).json() == view
        expect(socket, ids, answer, "accepted")
        assert client.post(path + "/answer", json=data).status_code == 409
        result(socket, ids, "completed")
    final = wait_for_run(client, path, "completed")
    assert "팀 회의" in final["message"] and final["summary"]["tool_calls"] == 1
    with connect(client) as socket:
        # 종료 화면 반영 전에 원 접수만 대조한다. 구독 ID는 연결마다 달라진다.
        current = session(socket, final)
        expect(socket, current, status(answer), "accepted")
        expect(socket, current, answer, "accepted")
        changed = answer | {"data": data | {"option_id": "different"}}
        expect(socket, current, changed, "conflict")
        expect(socket, current, command("cancel"), "already_ended")
        socket.send_json({"type": "applied", **current, "seq": 0})
        assert socket.receive()["type"] == "websocket.close"
    assert client.get(path).json() == stream_result(client.get(path + "/events").text) == final
    assert len(client.app_state["runs"]) == 1


@pytest.mark.parametrize("approval", [False, True])
def test_same_socket_stops_worker_before_delayed_storage_completes(client, monkeypatch, approval):
    bank = Bank()
    if approval:
        use(monkeypatch, script([call(amount=1)], "처리 완료"), bank.spec())
        body = {"message": "가상 이체", "mode": "mock"}
        path = "/runs/" + client.post("/runs", json=body).raise_for_status().json()["run_id"]
        view = wait_for_run(client, path, "waiting_approval")
        request = command("decision", approval_id=view["approval"]["approval_id"], intent="approve")
    else:
        path, view, _ = start(client)
        question = view["clarification"]
        request = command(
            "answer",
            question_id=question["question_id"],
            option_id=question["preview"]["options"][0]["id"],
        )
    run = client.app_state["runs"][UUID(view["run_id"])]
    started, release = Event(), asyncio.Event()
    put = type(run.storage.store).aput

    async def delay(store, namespace, key, value, *args, **kwargs):
        if namespace == ("runs",) and key == str(run.id) and "terminal" not in value:
            started.set()
            await asyncio.wait_for(release.wait(), timeout=10)
        await put(store, namespace, key, value, *args, **kwargs)

    monkeypatch.setattr(type(run.storage.store), "aput", delay)
    cancel = command("cancel")
    with connect(client) as socket:
        ids = session(socket, view)
        socket.send_json(ids | request)
        try:
            assert started.wait(5)
            socket.send_json(ids | cancel)
            client.portal.call(until, lambda: run.worker.cancelling())
        finally:
            client.portal.call(release.set)
        replies = [socket.receive_json(), socket.receive_json()]
        assert all(ids.items() <= reply.items() for reply in replies)
        assert {
            reply["command_id"]: reply.get("status", reply.get("code")) for reply in replies
        } == {
            request["command_id"]: "unknown_outcome",
            cancel["command_id"]: "accepted",
        }
        result(socket, ids, "cancelled")
    assert not run.lookups and not bank.sent and client.get(path).json()["status"] == "cancelled"


def test_in_flight_text_answer_excludes_http_until_storage_confirms(client, monkeypatch):
    body = {"mode": "mock", "message": "요일을 직접 입력해서 일정 알려줘"}
    path = "/runs/" + client.post("/runs", json=body).raise_for_status().json()["run_id"]
    view = wait_for_run(client, path, "waiting_clarification")
    run = client.app_state["runs"][UUID(view["run_id"])]
    started, release = Event(), asyncio.Event()
    save = run._save_answer

    async def hold(answer):
        started.set()
        await asyncio.wait_for(release.wait(), timeout=10)
        return await save(answer)

    monkeypatch.setattr(run, "_save_answer", hold)
    question_id = view["clarification"]["question_id"]
    answer = command("answer", question_id=question_id, text="화요일")
    with connect(client) as socket:
        ids = session(socket, view)
        socket.send_json(ids | answer)
        try:
            assert started.wait(5)
            other = {"question_id": question_id, "text": "월요일"}
            assert client.post(path + "/answer", json=other).status_code == 409
            with connect(client) as viewer:
                _, error = subscribe(viewer, view["run_id"], negotiate(viewer, details=True))
                assert error == {
                    "type": "error",
                    "code": "subscription_unavailable",
                    "retryable": False,
                }
                assert viewer.receive()["type"] == "websocket.close"
            assert not run.lookups
        finally:
            client.portal.call(release.set)
        assert socket.receive_json() == {
            **ids,
            "command_id": answer["command_id"],
            "type": "ack",
            "status": "accepted",
        }
        result(socket, ids, "completed")
    assert [lookup.input for lookup in run.lookups] == [{"day": "화요일"}]


@pytest.mark.parametrize("intent", ["approve", "approve_with_edits", "reject"])
def test_only_explicit_approval_can_send_and_only_displayed_fields_can_change(
    client, monkeypatch, intent
):
    bank = Bank()
    preview = ApprovalPreview(
        title="가상 이체",
        fields=(ApprovalField(label="금액", value="3원"),),
        inputs=(ApprovalInput(key="memo", label="메모", max_length=4000),),
    )
    spec = replace(
        bank.spec(),
        preview=lambda action: preview,
        revise=lambda arguments, edits: arguments | edits,
    )
    use(monkeypatch, script([call(amount=3, memo="초안")], "검토 완료"), spec)
    body = {"mode": "mock", "message": "가상 요청", "request_id": str(uuid4())}
    path = "/runs/" + client.post("/runs", json=body).raise_for_status().json()["run_id"]
    view = wait_for_run(client, path, "waiting_approval")
    approval_id = view["approval"]["approval_id"]
    with connect(client) as socket:
        ids = session(socket, view)
        for action, edits in (("edit", {"memo": "수정"}), ("approve_with_edits", {"amount": "5"})):
            invalid = command("decision", approval_id=approval_id, intent=action, edits=edits)
            expect(socket, ids, invalid, "invalid_input")
        assert not bank.sent and client.get(path).json() == view
        data = {"approval_id": approval_id, "intent": intent}
        # 수신 전용 소켓의 4 KiB 제한보다 크지만 카드에서 허용한 크기다.
        if intent == "approve_with_edits":
            data["edits"] = {"memo": "가" * 1600}
        expect(socket, ids, command("decision", **data), "accepted")
        result(socket, ids, "completed")
    duplicate = {"approval_id": approval_id, "approve": True}
    assert client.post(path + "/decision", json=duplicate).status_code == 409
    expected = [] if intent == "reject" else [{"amount": 3, **data.get("edits", {"memo": "초안"})}]
    assert [action.arguments for action in bank.sent] == expected


def test_save_failure_never_acknowledges_or_submits_the_same_command_again(client, monkeypatch):
    path, view, _ = start(client)
    run = client.app_state["runs"][UUID(view["run_id"])]
    submit = AsyncMock(side_effect=AnswerSaveError)
    monkeypatch.setattr(run, "submit_answer", submit)
    question = view["clarification"]
    request = command(
        "answer",
        question_id=question["question_id"],
        option_id=question["preview"]["options"][0]["id"],
    )
    with connect(client) as first, connect(client) as other:
        ids = session(first, view)
        current = session(other, view)
        expect(first, ids, request, "unknown_outcome")
        unsubscribe(first, ids)
        expect(other, current, status(request), "unknown_outcome")
        expect(other, current, request, "unknown_outcome")
        submit.assert_awaited_once()
        assert client.get(path).json() == view
        expect(other, current, command("cancel"), "accepted")
        result(other, current, "cancelled")
    assert client.get(path).json()["status"] == "cancelled"


@pytest.mark.runtime_db
def test_erasure_removes_only_the_owners_websocket_receipts(reopen, monkeypatch):
    # 이 일회용 DB에는 가입·외부 연동 테이블이 없다. runtime.store 삭제 범위만 대조한다.
    monkeypatch.setattr(account, "TABLES", ())

    async def scenario():
        target, other = new_scope(), new_scope()
        key = str(uuid4())
        async with reopen() as storage, storage.store.conn.connection() as conn:
            async with conn.transaction(force_rollback=True):
                for scope in (target, other):
                    prefix = (
                        f"ws_commands_v1.{scope.user_id}.{scope.assistant_id}.{scope.account_id}"
                    )
                    await conn.execute(
                        "INSERT INTO runtime.store(prefix, key, value) VALUES (%s, %s, '{}')",
                        (prefix, key),
                    )
                await account.erase_scope(conn, target)
                rows = await conn.execute("SELECT prefix FROM runtime.store WHERE key=%s", (key,))
                assert await rows.fetchall() == [
                    {
                        "prefix": f"ws_commands_v1.{other.user_id}.{other.assistant_id}.{other.account_id}"
                    }
                ]

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_receipt_outage_reports_unknown_and_keeps_http_stop_available(reopen, monkeypatch):
    app = FastAPI()
    install_playground(app, shared=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        path, view, _ = start(client)
        get = RuntimeStore.aget

        async def outage(store, namespace, *args, **kwargs):
            if namespace[0] == "ws_commands_v1":
                raise TimeoutError
            return await get(store, namespace, *args, **kwargs)

        monkeypatch.setattr(RuntimeStore, "aget", outage)
        with connect(client) as socket:
            ids = session(socket, view)
            expect(socket, ids, command("cancel"), "unknown_outcome")
            unsubscribe(socket, ids)
        assert client.get(path).json() == view
        assert client.post(path + "/cancel").raise_for_status().json()["status"] == "cancelled"


def unsubscribe_after_decision(socket, ids):
    # HTTP로 다음 승인을 확인하는 동안 쌓인 알림을 읽고 서버의 정상 종료까지 기다린다.
    socket.send_json({"type": "unsubscribe", **ids})
    with pytest.raises(WebSocketDisconnect) as closed:
        for seq in range(1, 66):  # 미반영 알림 최대 64개와 종료 프레임
            update = socket.receive_json()
            assert update["type"] == "event" and update["seq"] == seq
            assert ids.items() <= update.items() and update["kind"] in ("agent", "approval")
    assert closed.value.code == 1000


@pytest.mark.runtime_db
def test_new_server_reads_first_receipt_without_repeating_or_approving_next_action(
    reopen, monkeypatch, request
):
    def fresh_server():
        # 매번 앱을 다시 만들어 이전 소켓의 메모리 대조표는 재사용하지 않는다.
        app = FastAPI()
        install_playground(app, shared=False)
        return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234))

    bank = Bank()
    pay = replace(bank.spec(), revise=lambda original, edits: original | edits)
    refund = replace(pay, tool=pay.tool.model_copy(update={"name": "refund"}))
    model = script([call(amount=3)], [call("refund", "p2", amount=1)], "검토 완료")
    use(monkeypatch, model, pay, refund)
    with fresh_server() as client:
        body = {"mode": "mock", "message": "가상 이체 후 일부 환불", "request_id": str(uuid4())}
        run_id = client.post("/runs", json=body).raise_for_status().json()["run_id"]
        path = "/runs/" + run_id
        scope = client.app_state["runs"][UUID(run_id)].task.scope
        namespace = (
            "ws_commands_v1",
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id),
        )
        command_ids = []

        async def cleanup():
            # 두 서버가 닫힌 뒤에만 정리한다. 중간 실패도 다음 시험의 복원 목록에 남기지 않는다.
            async with reopen() as storage:
                await storage.saver.adelete_thread(run_id)
                await storage.store.adelete(RUNS, run_id)
                for key in command_ids:
                    await storage.store.adelete(namespace, key)

        request.addfinalizer(lambda: asyncio.run(cleanup()))
        first = wait_for_run(client, path, "waiting_approval", timeout=10)
        decision = command(
            "decision",
            approval_id=first["approval"]["approval_id"],
            intent="approve_with_edits",
            edits={"memo": "영수증에 남기지 않는 가상 문구"},
        )
        command_ids.append(decision["command_id"])
        with connect(client) as socket:
            ids = session(socket, first)
            expect(socket, ids, decision, "accepted")
            second = wait_for_run(client, path, "waiting_approval", timeout=10)
            assert second["approval"]["action"]["tool_name"] == "refund"
            assert [a.tool_name for a in bank.sent] == ["pay"]
            unsubscribe_after_decision(socket, ids)
        with connect(client) as socket:
            ids = session(socket, second)
            expect(socket, ids, status(decision), "accepted")
            expect(socket, ids, decision, "accepted")
            changed = decision | {"data": decision["data"] | {"edits": {"memo": "변경"}}}
            expect(socket, ids, changed, "conflict")
            assert [a.tool_name for a in bank.sent] == ["pay"]
            unsubscribe(socket, ids)
    with fresh_server() as client:
        store = client.app_state["storage"].store
        assert isinstance(store, RuntimeStore)
        record = client.portal.call(store.aget, namespace, decision["command_id"])
        assert record.value == {"run_id": first["run_id"], "code": "accepted"}
        resumed = wait_for_run(client, path, "waiting_approval", timeout=10)
        assert resumed["approval"] == second["approval"]
        with connect(client) as socket:
            ids = session(socket, resumed)
            expect(socket, ids, status(decision), "accepted")
            # 재기동하면 원문 대조 근거가 없으므로 본문을 다시 보내도 접수하지 않는다.
            expect(socket, ids, decision, "unknown_outcome")
            assert [a.tool_name for a in bank.sent] == ["pay"] and model.ainvoke.await_count == 2
            approve = command(
                "decision", approval_id=resumed["approval"]["approval_id"], intent="approve"
            )
            command_ids.append(approve["command_id"])
            expect(socket, ids, approve, "accepted")
            result(socket, ids, "completed")
        assert [a.tool_name for a in bank.sent] == ["pay", "refund"]
        assert bank.sent[0].arguments["memo"] == decision["data"]["edits"]["memo"]
