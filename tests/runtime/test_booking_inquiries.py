"""기본 서버 조립과 키 인증을 거친 예약 문의. 외부 네트워크는 사용하지 않는다."""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from app.interaction import booking, phone
from app.interaction.apns import APNs
from app.proactivity.booking_store import BookingStore
from app.proactivity.store import metadata
from app.runtime import check_execution, check_store
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import FakeKat, sample_report

from .api_helpers import issue, shared_client, wait_for_run
from .openai_helpers import call, message, response
from .run_helpers import until
from .test_bedrock import aws_client as aws_client
from .test_bedrock import response as bedrock_response

TOKEN = "a" * 64
NUMBER = "020000000"


class PushSink:
    def __init__(self):
        self.messages = []
        self.deliveries = []
        self.owners = set()

    async def send(self, token, push):
        assert token in (TOKEN, "b" * 64)
        self.deliveries.append((token, push.kind, str(push.reference_id)))
        self.messages.append((push.kind, str(push.reference_id)))
        return True

    async def close(self):
        pass


def _outcome(client, path, headers, expected):
    deadline = time.monotonic() + 10
    while True:
        response = client.get(path, headers=headers)
        # 결정 저장과 종료 저장 중에는 중간 화면 대신 503을 준다. 승인 제출은 반복하지 않는다.
        if response.status_code == 503 and time.monotonic() < deadline:
            time.sleep(0.01)
            continue
        response.raise_for_status()
        assert response.headers[BOOKING_HEADER] == "2"
        view = response.json()
        if (view.get("booking_result") or {}).get("outcome") == expected:
            return view
        assert time.monotonic() < deadline, view
        time.sleep(0.01)


def _calling(client, path, headers):
    """전화를 걸어 답을 기다리는 화면. 통화가 끝나기 전에 결과가 보이면 바로 실패한다."""
    deadline = time.monotonic() + 10
    while True:
        reply = client.get(path, headers=headers)
        if reply.status_code != 503:
            view = reply.raise_for_status().json()
            assert view["status"] == "running" and not view.get("booking_result"), view
            if view["message"] == "전화를 걸었고 답을 기다리고 있어요.":
                return view
        assert time.monotonic() < deadline, reply.text
        time.sleep(0.01)


def _polled(client, kat, count=2):
    """발신부가 최소 조회 간격을 지나 상태 조회를 count회 이상 보낼 때까지 기다린다."""
    status = f"/group/1/ai-outbound/calls/{kat.request_id}"
    client.portal.call(until, lambda: kat.events.count(("GET", status)) >= count)


def _ended(client, path, headers):
    """승인 대기나 실행이 끝날 때까지 기다린다. 종료 저장 중의 503과 확인 대기는 다시 읽는다."""
    deadline = time.monotonic() + 15
    while True:
        reply = client.get(path, headers=headers)
        if reply.status_code == 200 and reply.json()["status"] not in (
            "pending",
            "running",
            "verification_pending",
            "waiting_approval",
        ):
            return reply.json()
        assert time.monotonic() < deadline, reply.text
        time.sleep(0.01)


@pytest.fixture
def live(request, monkeypatch, proxy, engine, reopen, api, check_records):
    # CI용 DB 계정은 runtime 스키마만 소유한다. 동일한 PostgreSQL에서 기존 표를 쓴다.
    address = sa.make_url(os.environ["HEARTS_TEST_DATABASE_URL"]).set(
        drivername="postgresql+psycopg"
    )
    pg = sa.create_engine(
        address, hide_parameters=True, connect_args={"options": "-c search_path=runtime"}
    )
    metadata.create_all(pg)
    monkeypatch.setattr(booking, "booking_database", lambda: pg)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("KAT_RESULT_URL", "https://example.org/kat/result")
    monkeypatch.setenv("KAT_RESULT_SECRET", "z" * 40)
    if request.node.get_closest_marker("booking_phone_db") is not None:
        monkeypatch.setattr(phone, "POLL_SECONDS", 0.02)
        offset = timedelta(0)
        real_now = booking.now
        real_sleep = check_execution.sleep
        real_get = check_store._Rows.get

        def clock():
            return real_now() + offset

        async def shifted_get(rows, namespace, key):
            before = rows.now
            value = await real_get(rows, namespace, key)
            if booking.now is clock and offset and rows.now != before:
                rows.now = rows.now + offset
            return value

        async def fast_sleep(seconds):
            nonlocal offset
            if seconds > 0 and booking.now is clock:
                # 호스트와 Docker PostgreSQL clock_timestamp() 간 미세한 시계 차이를 흡수한다.
                offset += timedelta(seconds=seconds + 0.2)
                await real_sleep(0.01)
            else:
                await real_sleep(seconds)

        monkeypatch.setattr(booking, "now", clock)
        monkeypatch.setattr(check_store._Rows, "get", shifted_get)
        monkeypatch.setattr(check_execution, "sleep", fast_sleep)
    sink, kat = PushSink(), FakeKat()
    original = BookingStore.register_device

    def track_device(store, scope, device_id, registration):
        sink.owners.add(scope)
        return original(store, scope, device_id, registration)

    monkeypatch.setattr(BookingStore, "register_device", track_device)
    monkeypatch.setattr(APNs, "from_env", classmethod(lambda cls: sink))
    monkeypatch.delenv("HEARTS_FCM_KEY_FILE", raising=False)
    try:
        yield sink, kat
    finally:
        # 각 테스트에서 발급한 계정의 미처리 알림을 다음 서버가 전송하지 않게 한다.
        with pg.begin() as conn:
            for owner in sink.owners:
                for table in metadata.sorted_tables:
                    conn.execute(
                        table.delete().where(
                            table.c.user_id == owner.user_id,
                            table.c.assistant_id == owner.assistant_id,
                        )
                    )
        pg.dispose()


def _connect_kat(client, kat):
    assert isinstance(client.app, FastAPI)
    service = client.app.state.phone
    service.client.transport = httpx.MockTransport(kat)
    return service


def _model(api):
    sent, replies = api
    replies.extend(
        [
            response(
                call("inspect_booking"),
                call("check_availability") | {"call_id": "call_2", "id": "fc_2"},
            ),
            response(
                call("propose_booking", option="inquire_only") | {"call_id": "call_3", "id": "fc_3"}
            ),
            response(message("문의 상태를 확인했습니다.")),
        ]
    )
    return sent


def _plan(
    client, owner, title, *, deadline=False, conflict=True, phone=NUMBER, single=False, at=None
):
    at = at or datetime.now(UTC).replace(microsecond=0)

    def period(hours):
        start = at + timedelta(hours=hours)
        return {"start": start.isoformat(), "end": (start + timedelta(minutes=30)).isoformat()}

    plan = {
        "title": title,
        "inquiry": {
            "destination": "시험 공방",
            "phone_number": phone,
            "windows": [period(5)] if single else [period(5), period(6)],
        },
    }
    if deadline:
        plan["deadline"] = (at + timedelta(hours=9)).isoformat()
    else:
        plan["window"] = period(3)
        if conflict:
            client.put(
                f"/api/calendar/events/{uuid4()}",
                headers=owner,
                json={"title": "발표 준비", "window": period(3)},
            ).raise_for_status()
    uri = f"/api/calendar/events/{uuid4()}"
    saved = client.put(uri, headers=owner, json=plan).raise_for_status().json()
    return uri, plan, saved


def _korean(stamp):
    """KAT의 보고에 적는 한국 시각. 화면에 보여 준 UTC 시각과 같은 순간이다."""
    return datetime.fromisoformat(stamp).astimezone(ZoneInfo("Asia/Seoul")).isoformat()


def _device(client, owner, token=TOKEN):
    device = str(uuid4())
    client.put(
        "/api/devices/" + device, headers=owner, json={"platform": "ios", "push_token": token}
    ).raise_for_status()
    return device


def _notice(device, title):
    return {
        "device_id": device,
        "request_id": str(uuid4()),
        "source": "notification",
        "occurred_at": datetime.now(UTC).isoformat(),
        "excerpt": title,
    }


def _assert_allowed_windows(approval, windows):
    for shown, wanted in zip(approval["allowed_windows"], windows, strict=True):
        for bound in ("start", "end"):
            assert datetime.fromisoformat(shown[bound]) == datetime.fromisoformat(wanted[bound])


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize("answer,slot", [("ANSWERED", 0), ("ALTERNATIVE", 1), ("DECLINED", None)])
def test_checkup_only_relays_the_answer_to_the_approved_inquiry(
    proxy, live, monkeypatch, answer, slot
):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", NUMBER)
    # 다른 예약에 확정 권한이 있어도 이 검진은 문의만 가능하다.
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", NUMBER)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        device = str(uuid4())
        client.put(
            "/api/devices/" + device, headers=owner, json={"platform": "android"}
        ).raise_for_status()
        at = datetime.now(ZoneInfo("Asia/Seoul")).replace(second=0, microsecond=0)
        title = "건강검진 예약"
        uri, plan, saved = _plan(client, owner, title, at=at)
        start = datetime.fromisoformat(plan["window"]["start"])
        notice = _notice(device, f"{title} {start:%Y-%m-%d %H:%M}")
        notice["source"] = "hearts-android-v1.messages"
        reply = client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
        (pid,) = reply.json()["proposal_ids"]
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        path = "/api/runs/" + check.json()["run_id"]
        waiting = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        view = waiting["booking_state"]["current"]
        assert view["allowed_options"] == ["inquire_only"]
        approval = view["approval"]
        assert approval["calendar_effect"] == "none" and not approval["disclosure_fields"]
        assert not kat.events
        decision = {
            "approval_id": approval["approval_id"],
            "approve": True,
            "option_id": "inquire_only",
        }
        client.post(path + "/decision", headers=owner, json=decision).raise_for_status()
        _calling(client, path, owner)
        (dial,) = kat.dials
        assert dial["destination"] == NUMBER
        assert dial["inputs"]["objective"] == "예약 가능한 시간만 문의합니다."
        operation = dial["inputs"]["operationId"]
        headers, _ = sample_report(operation)
        slots = plan["inquiry"]["windows"]
        times = [] if slot is None else [slots[slot]["start"]]
        report = {"operationId": operation, "outcome": answer, "alternatives": times}
        kat.state = "COMPLETED"
        wrong = report | {"operationId": str(uuid4())}
        assert client.post("/kat/result", headers=headers, json=wrong).status_code == 404
        client.post("/kat/result", headers=headers, json=report).raise_for_status()
        expected = "DECLINED" if answer == "DECLINED" else "ANSWERED"
        result = _outcome(client, path, owner, expected)["booking_result"]
        assert result["alternatives"] == times
        assert result["calendar"] == "not_requested"
        assert client.get(uri, headers=owner).raise_for_status().json() == saved
        assert len(kat.dials) == 1


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize("keyword,deadline", [("도예 수업", False), ("기술 교육 신청", True)])
@pytest.mark.parametrize(
    "route,single,requests", [("openai", False, 2), ("auto", True, 0), ("auto", False, 0)]
)
def test_shared_inquiry_from_notification_to_recovered_result(
    proxy, live, keyword, deadline, api, monkeypatch, route, single, requests
):
    sink, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", route)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    sent = _model(api)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        other = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        device = str(uuid4())
        registration = {"platform": "ios", "push_token": TOKEN}
        devices = "/api/devices/" + device
        assert client.put(devices, headers=owner, json=registration).status_code == 204

        _, plan, saved = _plan(client, owner, keyword, deadline=deadline, single=single)
        windows = plan["inquiry"]["windows"]
        now = datetime.now(UTC)
        period = {"start": now.isoformat(), "end": (now + timedelta(days=1)).isoformat()}

        def agenda():
            events = client.get("/api/calendar/events", headers=owner, params=period)
            return events.raise_for_status().json()

        original = agenda()
        assert saved in original
        notice = {
            "device_id": device,
            "request_id": str(uuid4()),
            "source": "notification",
            "occurred_at": datetime.now(UTC).isoformat(),
            "excerpt": keyword if deadline else keyword + "과 발표 준비 시간이 겹칩니다.",
        }
        url = "/api/notifications"
        assert client.post(url, json=notice).status_code == 401
        assert client.post(url, headers=other, json=notice).status_code == 404
        received = client.post(url, headers=owner, json=notice)
        assert received.status_code == 202, received.text
        assert UUID(received.json()["event_id"])
        replay = client.post(url, headers=owner, json=notice)
        assert replay.status_code == 202 and replay.json() == received.json()
        changed = notice | {"excerpt": "다른 항목"}
        assert client.post(url, headers=owner, json=changed).status_code == 409
        (proposal_id,) = received.json()["proposal_ids"]
        client.portal.call(until, lambda: ("proposal", proposal_id) in sink.messages)
        assert sink.messages.count(("proposal", proposal_id)) == 1

        proposal = "/api/proposals/" + proposal_id
        assert client.get(proposal, headers=other).status_code == 404
        item = client.get(proposal, headers=owner).raise_for_status().json()
        assert item["proposal_id"] == proposal_id
        assert item["kind"] == ("deadline_approaching" if deadline else "schedule_conflict")
        assert not sent and not kat.events
        check = client.post(proposal + "/check", headers=owner, json={"request_id": str(uuid4())})
        assert check.status_code == 202, check.text
        assert check.headers[BOOKING_HEADER] == "2"
        run_id = check.json()["run_id"]
        path = "/api/runs/" + run_id
        waiting = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        pending = client.get("/api/pending", headers=owner).raise_for_status()
        assert pending.headers[BOOKING_HEADER] == "2"
        (view,) = pending.json()
        assert view == waiting["booking_state"]["current"]
        assert view["allowed_options"] == ["inquire_only"]
        approval = view["approval"]
        assert approval["run_id"] == run_id and view["reason"] == "initial"
        assert approval["destination"] == "시험 공방 · 끝 0000"
        assert NUMBER not in pending.text and NUMBER not in json.dumps(waiting)
        assert approval["objective"] == (
            "한 번 전화해 가능한 시간만 묻습니다. 개인정보를 제공하거나 예약과 일정을 변경하지 않습니다."
        )
        assert approval["disclosure_fields"] == [] and approval["calendar_effect"] == "none"
        assert view.get("confirm_before") is None and view.get("calendar_before") is None
        assert datetime.fromisoformat(view["dial_before"]) == datetime.fromisoformat(
            item["expires_at"]
        )
        _assert_allowed_windows(approval, windows)
        assert NUMBER not in json.dumps(sent, ensure_ascii=False)
        assert "시험 공방" not in json.dumps(sent, ensure_ascii=False)
        assert len(sent) == requests
        aid = approval["approval_id"]
        client.portal.call(until, lambda: ("approval", aid) in sink.messages)
        decision = {"approval_id": aid, "approve": True, "option_id": "inquire_only"}
        assert client.post(path + "/decision", headers=other, json=decision).status_code == 404
        invalid = decision | {"option_id": "confirm_within_limits"}
        assert client.post(path + "/decision", headers=owner, json=invalid).status_code == 422
        assert client.get("/api/pending", headers=owner).json() == [view]
        assert not kat.events and len(sent) == requests
        accepted = client.post(path + "/decision", headers=owner, json=decision)
        assert accepted.status_code == 200, accepted.text
        assert accepted.headers[BOOKING_HEADER] == "2"
        _calling(client, path, owner)
        # 발신부의 최소 조회 간격이 지나 여러 번 조회해도 통화 중에는 결과를 알리지 않는다.
        _polled(client, kat, 2)
        _calling(client, path, owner)
        assert ("result", run_id) not in sink.messages
        (dial,) = kat.dials
        assert dial["destination"] == NUMBER
        assert dial["inputs"]["objective"] == "예약 가능한 시간만 문의합니다."
        assert dial["inputs"]["restrictions"] == "예약 확정·변경·취소와 개인정보 전달 금지"
        kat.state = "COMPLETED"
        operation = dial["inputs"]["operationId"]
        headers, _ = sample_report(operation)
        # 문의에는 모든 구간이 순서대로 실리고, 마지막 구간의 응답도 표시해야 한다.
        prefix = "한국 시간, 종료 시각 제외. "
        conditions = dial["inputs"]["conditions"]
        assert conditions.startswith(prefix)
        actual = conditions.removeprefix(prefix)
        for interval, window in zip(actual.split(" / "), windows, strict=True):
            begin, end = interval.split(" ~ ")
            assert datetime.fromisoformat(begin) == datetime.fromisoformat(window["start"])
            assert datetime.fromisoformat(end) == datetime.fromisoformat(window["end"])
        slot = _korean(approval["allowed_windows"][-1]["start"])
        report = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [slot]}
        for _ in range(2):
            assert client.post("/kat/result", headers=headers, json=report).status_code == 200
        result = _outcome(client, path, owner, "ANSWERED")
        assert result["result_version"] == 1
        assert result["status"] == "completed"
        assert result["message"] == result["booking_result"]["summary"]
        assert result["booking_result"]["alternatives"] == [slot]
        assert result["booking_result"]["calendar"] == "not_requested"
        client.portal.call(until, lambda: ("result", run_id) in sink.messages)
        client.portal.call(client.app_state["booking"].outbox._flush)
        assert sink.messages.count(("result", run_id)) == 1
        assert len(kat.dials) == 1
        assert agenda() == original
        assert client.delete(devices, headers=owner).status_code == 204
    # 통화의 답은 승인 전에 부르던 모델에도 보내지 않는다.
    assert len(sent) == requests


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize(
    "route,slots,requests",
    [("auto", "one", 0), ("openai", "one", 2), ("auto", "both", 0), ("auto", "narrowed", 2)],
)
def test_restored_inquiry_keeps_original_approval_until_cancel(
    proxy, live, api, monkeypatch, route, slots, requests
):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", route)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    sent = _model(api)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        device = _device(client, owner)
        _, plan, _ = _plan(client, owner, "공방 방문", deadline=True, single=slots == "one")
        windows = plan["inquiry"]["windows"]
        if slots == "narrowed":
            client.put(
                f"/api/calendar/events/{uuid4()}",
                headers=owner,
                json={"title": "다른 일정", "window": windows[0]},
            ).raise_for_status()
            windows = windows[1:]
        notice = _notice(device, "공방 방문")
        receipt = client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
        (pid,) = receipt.json()["proposal_ids"]
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        path = "/api/runs/" + check.json()["run_id"]
        waiting = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        view = waiting["booking_state"]["current"]
        _assert_allowed_windows(view["approval"], windows)
        assert len(sent) == requests and not kat.events

    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        assert client.get("/api/pending", headers=owner).raise_for_status().json() == [view]
        closed = client.post(path + "/cancel", headers=owner).raise_for_status().json()
        assert closed["status"] == "cancelled" and closed["booking_state"]["current"] is None
        assert client.get("/api/pending", headers=owner).json() == []
    assert len(sent) == requests and not kat.events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_delayed_notification_replay_after_restart_and_decline(proxy, live, api):
    sink, kat = live
    body = {
        "device_id": str(uuid4()),
        "request_id": str(uuid4()),
        "source": "notification",
        "occurred_at": (datetime.now(UTC) - timedelta(minutes=44)).isoformat(),
        "excerpt": "도예 수업과 신규 교육 신청",
    }
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        key = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        body["device_id"] = _device(client, key)
        _plan(client, key, "도예 수업")
        _plan(client, key, "신규 교육", deadline=True)
        chat = body | {"request_id": str(uuid4()), "excerpt": "친구와 대화"}
        bad = client.post("/api/notifications", headers=key, json=chat)
        # 때를 말하지 않는 글은 접수만 하고 모델에도 보내지 않는다.
        assert bad.status_code == 202 and bad.json()["proposal_ids"] == []
        receipt = (
            client.post("/api/notifications", headers=key, json=body).raise_for_status().json()
        )
        assert len(receipt["proposal_ids"]) == 2
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        assert (
            client.post("/api/notifications", headers=key, json=body).raise_for_status().json()
            == receipt
        )
        for pid in receipt["proposal_ids"]:
            url = "/api/proposals/" + pid
            item = client.get(url, headers=key).raise_for_status().json()
            assert not item["message"].startswith("[시연]")
            api[1].clear()
            _model(api)
            response = client.post(
                url + "/check", headers=key, json={"request_id": str(uuid4())}
            ).raise_for_status()
            path = "/api/runs/" + response.json()["run_id"]
            waiting = wait_for_run(client, path, "waiting_approval", headers=key, timeout=8)
            view = waiting["booking_state"]["current"]
            assert datetime.fromisoformat(view["dial_before"]) == datetime.fromisoformat(
                item["expires_at"]
            )
            declined = {"approval_id": view["approval"]["approval_id"], "approve": False}
            client.post(path + "/decision", headers=key, json=declined).raise_for_status()
        assert not kat.events


def test_shared_booking_schema_always_exists_without_storage(monkeypatch, proxy, engine):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        paths = client.get("/_hearts/openapi.json").json()["paths"]
        for route in (
            "proposals",
            "pending",
            "notifications",
            "proposals/{proposal_id}/check",
            "devices/{device_id}",
        ):
            assert "/api/" + route in paths
        assert client.get("/api/proposals", headers=key).status_code == 503
        assert client.get("/api/pending", headers=key).status_code == 503
        assert client.get("/api/proposals").status_code == 401


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_owner_linking_empty_ambiguous_changed_or_deleted_data(proxy, live):
    sink, kat = live
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        other = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        config = client.get("/api/config", headers=owner).json()["booking"]
        assert config == {"proposals": True, "inquiry": True, "push_platforms": ["ios"]}
        assert client.get("/api/proposals", headers=owner).json() == []
        device = _device(client, owner)
        notice = _notice(device, "도예 수업이 변경되었습니다.")

        def submit(body, headers=owner):
            return client.post("/api/notifications", headers=headers, json=body)

        assert submit(notice).json()["proposal_ids"] == []
        assert submit(notice, other).status_code == 404
        assert "도예" not in submit(notice | {"extra": "private"}).text
        uri, plan, item = _plan(client, owner, "도예 수업", conflict=False)
        no_conflict = submit(notice).raise_for_status().json()
        assert not no_conflict["proposal_ids"]
        _, _, second = _plan(client, owner, "도예 수업")
        ambiguous = _notice(device, "도예 수업")
        assert submit(ambiguous).status_code == 422
        explicit = ambiguous | {"calendar_event_id": second["event_id"]}
        assert submit(explicit | {"calendar_revision": item["revision"]}).status_code == 409
        confirmed = (
            submit(explicit | {"calendar_revision": second["revision"]}).raise_for_status().json()
        )
        (pid,) = confirmed["proposal_ids"]
        assert submit(notice).json() == no_conflict
        assert [p["proposal_id"] for p in client.get("/api/proposals", headers=owner).json()] == [
            pid
        ]
        assert client.get("/api/proposals", headers=other).json() == []
        assert (
            client.delete(
                f"/api/calendar/events/{second['event_id']}",
                headers=owner,
                params={"revision": second["revision"]},
            ).status_code
            == 204
        )
        assert client.get("/api/proposals", headers=owner).json() == []
        assert client.get(f"/api/proposals/{pid}", headers=owner).status_code == 409
        stale = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        )
        assert stale.status_code == 409
        assert client.delete("/api/devices/" + device, headers=other).status_code == 204
        assert submit(notice).json() == no_conflict
        assert client.delete("/api/devices/" + device, headers=owner).status_code == 204
        assert submit(notice).status_code == 404
        assert not kat.events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_bedrock_config_matches_check_acceptance_and_retry(proxy, live, aws_client, monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "invalid")

    def tool(name, **arguments):
        block = {"toolUse": {"toolUseId": name, "name": name, "input": arguments}}
        return bedrock_response(block, "tool_use")

    converse = aws_client.return_value.converse
    converse.side_effect = [
        tool("inspect_booking"),
        tool("check_availability"),
        tool("propose_booking", option="inquire_only"),
    ]
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        config = client.get("/api/config", headers=owner).raise_for_status().json()
        assert config["default_mode"] == "bedrock" and config["bedrock_model"] is None
        assert config["booking"]["proposals"] and not config["booking"]["inquiry"]
        device = _device(client, owner)
        _plan(client, owner, "공방 수업")
        notice = _notice(device, "공방 수업")
        received = client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
        (pid,) = received.json()["proposal_ids"]
        path = f"/api/proposals/{pid}"
        request = {"request_id": str(uuid4())}
        assert client.post(path + "/check", headers=owner, json=request).status_code == 503
        assert client.get(path, headers=owner).status_code == 200
        converse.assert_not_called()

        monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_unit")
        config = client.get("/api/config", headers=owner).raise_for_status().json()
        assert config["booking"]["inquiry"]
        run = client.post(path + "/check", headers=owner, json=request).raise_for_status().json()
        url = "/api/runs/" + run["run_id"]
        waiting = wait_for_run(client, url, "waiting_approval", headers=owner, timeout=20)
        view = waiting["booking_state"]["current"]
        assert view["allowed_options"] == ["inquire_only"]
        assert converse.call_args.kwargs["modelId"] == config["bedrock_model"]
        decision = {"approval_id": view["approval"]["approval_id"], "approve": False}
        client.post(url + "/decision", headers=owner, json=decision).raise_for_status()
        assert not live[1].events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_missing_phone_or_push_still_lists_real_proposals(proxy, live, monkeypatch):
    monkeypatch.setattr(APNs, "from_env", classmethod(lambda cls: None))
    for key in ("KAT_API_KEY", "KAT_RESULT_URL", "KAT_RESULT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        config = client.get("/api/config", headers=owner).json()["booking"]
        assert config == {"proposals": True, "inquiry": False, "push_platforms": []}
        device = str(uuid4())
        uri = "/api/devices/" + device
        bad = client.put(
            uri, headers=owner, json={"platform": "android", "push_token": owner["X-API-Key"]}
        )
        assert bad.status_code == 422 and owner["X-API-Key"] not in bad.text
        token = "test-only:" + "c" * 40
        assert (
            client.put(
                uri, headers=owner, json={"platform": "android", "push_token": token}
            ).status_code
            == 204
        )
        _plan(client, owner, "독서 모임")
        received = (
            client.post("/api/notifications", headers=owner, json=_notice(device, "독서 모임"))
            .raise_for_status()
            .json()
        )
        (pid,) = received["proposal_ids"]
        assert client.get("/api/proposals", headers=owner).json()[0]["proposal_id"] == pid
        assert (
            client.post(
                f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
            ).status_code
            == 503
        )
        assert not live[1].events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_booking_store_outage_is_not_blamed_on_the_key_store(proxy, live, monkeypatch):
    def down(*_, **__):
        raise sa.exc.OperationalError("select 1", {}, ConnectionError())

    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        for name in ("register_device", "registered", "open_proposals", "get_proposal"):
            monkeypatch.setattr(BookingStore, name, down)
        for method, path, body in (
            ("PUT", "/api/devices/" + device, {"platform": "ios", "push_token": TOKEN}),
            ("POST", "/api/notifications", _notice(device, "공방 방문")),
            ("GET", "/api/proposals", None),
            ("GET", f"/api/proposals/{uuid4()}", None),
        ):
            reply = client.request(method, path, headers=owner, json=body)
            # 키 저장소는 방금 이 요청을 인증했다.
            assert reply.status_code == 503, (path, reply.text)
            assert reply.json() == {"detail": "예약 저장소를 확인할 수 없습니다."}


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize(
    "change,by", [("title", "pending"), ("windows", "pending"), ("title", "decision")]
)
def test_own_edit_while_waiting_is_not_told_as_lost_access(
    proxy, live, api, monkeypatch, change, by
):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        device = _device(client, owner)
        uri, plan, saved = _plan(client, owner, "공방 방문")
        notice = _notice(device, "공방 방문")
        receipt = client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
        (pid,) = receipt.json()["proposal_ids"]
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        path = "/api/runs/" + check.json()["run_id"]
        waiting = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        if change == "title":
            edited = {"title": "공방 방문(재료 준비)"}
        else:
            edited = {"inquiry": plan["inquiry"] | {"windows": plan["inquiry"]["windows"][1:]}}
        body = plan | edited | {"expected_revision": saved["revision"]}
        client.put(uri, headers=owner, json=body).raise_for_status()
        if by == "pending":
            client.get("/api/pending", headers=owner)
        else:
            aid = waiting["booking_state"]["current"]["approval"]["approval_id"]
            decision = {"approval_id": aid, "option_id": "inquire_only", "approve": True}
            client.post(path + "/decision", headers=owner, json=decision)
        ended = _ended(client, path, owner)
        # 승인을 먼저 처리했으면 지금 조건으로 한 번 더 확인한 뒤에 끝난다.
        told = "제안의 조건이 달라져", "처리 조건을 확인하지 못했습니다."
        assert ended["message"].startswith(told if by == "decision" else told[0])
        # 본인이 고쳤을 뿐이다. 계정 연결을 확인하라고 하지 않는다.
        assert "접근 권한" not in ended["message"] and not kat.dials


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
@pytest.mark.parametrize(
    "change,single",
    [
        ("contact", False),
        ("conflict", False),
        ("delete", False),
        ("contact", True),
        ("last_conflict", False),
    ],
)
def test_recheck_between_approval_and_final_dial_blocks_changed_source(
    proxy, live, api, monkeypatch, change, single
):
    _, kat = live
    direct = single or change == "last_conflict"
    if direct:
        monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
        monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
        api[1].append(response(message("문의 상태를 확인했습니다.")))
    else:
        _model(api)
    with shared_client(proxy) as client:
        service = _connect_kat(client, kat)
        owner_name = uuid4().hex
        owner = {"X-API-Key": issue(client, owner_name)["api_key"], BOOKING_HEADER: "2"}
        device = _device(client, owner)
        uri, plan, saved = _plan(client, owner, "공방 방문", single=single)
        notice = _notice(device, "공방 방문")
        (pid,) = (
            client.post("/api/notifications", headers=owner, json=notice)
            .raise_for_status()
            .json()["proposal_ids"]
        )
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        ).raise_for_status()
        path = "/api/runs/" + check.json()["run_id"]
        view = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)[
            "booking_state"
        ]["current"]
        decision = {
            "approval_id": view["approval"]["approval_id"],
            "option_id": "inquire_only",
            "approve": True,
        }
        assert not kat.events
        if direct:
            assert not api[0]
        original_setup = service.client.setup
        changed = []

        async def setup(**kwargs):
            from app.contracts.agenda import AgendaWrite
            from app.integration.agenda import Agenda
            from app.playground import scope_for

            result = await original_setup(**kwargs)
            agenda = Agenda(service.store, scope_for("api", owner_name))
            if change == "contact":
                modified = plan | {
                    "expected_revision": saved["revision"],
                    "inquiry": plan["inquiry"] | {"phone_number": "020000001"},
                }
                await agenda.put(UUID(saved["event_id"]), AgendaWrite.model_validate(modified))
            elif change in ("conflict", "last_conflict"):
                slot = plan["inquiry"]["windows"][-1 if change == "last_conflict" else 0]
                await agenda.put(uuid4(), AgendaWrite(title="새 업무", window=slot))
            else:
                await agenda.delete(UUID(saved["event_id"]), UUID(saved["revision"]))
            changed.append(change)
            return result

        monkeypatch.setattr(service.client, "setup", setup)
        client.post(path + "/decision", headers=owner, json=decision).raise_for_status()
        client.portal.call(until, lambda: bool(changed))
        _ended(client, path, owner)
        assert changed == [change]
        assert not kat.dials


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_without_token_and_later_review_after_restart(proxy, live, monkeypatch):
    start = datetime.now(UTC).replace(microsecond=0)
    clock = start
    monkeypatch.setattr(booking, "now", lambda: clock)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        devices = [str(uuid4()) for _ in range(2)]
        for device in devices:
            client.put(
                "/api/devices/" + device, headers=owner, json={"platform": "ios"}
            ).raise_for_status()
        uri = f"/api/calendar/events/{uuid4()}"
        # 첫 희망 시간이 실제 마감보다 이르므로 그 시각에 맞춰 안내해야 한다.
        slot = start + timedelta(days=4)
        plan = {
            "title": "강좌 신청",
            "deadline": (start + timedelta(days=9)).isoformat(),
            "inquiry": {
                "destination": "시험 교실",
                "phone_number": NUMBER,
                "windows": [
                    {"start": slot.isoformat(), "end": (slot + timedelta(hours=1)).isoformat()}
                ],
            },
        }
        client.put(uri, headers=owner, json=plan).raise_for_status()
        body = _notice(devices[0], "강좌 신청")
        before = (
            client.post("/api/notifications", headers=owner, json=body).raise_for_status().json()
        )
        assert before["proposal_ids"] == []
        assert client.get("/api/proposals", headers=owner).json() == []
    clock = slot - timedelta(hours=3)
    with shared_client(proxy) as client:

        async def review():
            await client.app_state["booking"].review_due()

        client.portal.call(review)
        current = client.get("/api/proposals", headers=owner).raise_for_status().json()
        assert len(current) == 1 and current[0]["kind"] == "deadline_approaching"
        retry = (
            client.post("/api/notifications", headers=owner, json=body).raise_for_status().json()
        )
        assert retry["event_id"] == before["event_id"]
        assert retry["proposal_ids"] == [current[0]["proposal_id"]]
        service = client.app_state["booking"]
        (scope,) = live[0].owners
        devices = service.store.devices(scope)
        assert len(devices) == 2 and all(device.push_token is None for device in devices)
        client.portal.call(service.outbox._flush)
        assert ("proposal", current[0]["proposal_id"]) not in live[0].messages
        assert not live[1].events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_late_registration_does_not_undo_logout(proxy, live):
    with shared_client(proxy) as client:
        owner, other = ({"X-API-Key": issue(client, uuid4().hex)["api_key"]} for _ in range(2))
        uri, refused = f"/api/devices/{uuid4()}", []

        def register(headers, **values):
            body = {"platform": "ios", "push_token": TOKEN} | values
            response = client.put(uri, headers=headers, json=body)
            if response.status_code == 409:
                refused.append(response.json())
            return response.status_code

        def registered():
            store = client.app_state["booking"].store
            return [len(store.devices(scope)) for scope in live[0].owners]

        assert register(owner, sequence=1) == 204
        assert client.delete(uri + "?sequence=3", headers=owner).status_code == 204
        assert register(owner, sequence=2) == 409
        assert refused == [{"detail": "이 기기의 더 최근 요청을 이미 처리했습니다.", "sequence": 3}]
        assert registered() == [0]
        assert register(other, sequence=4) == 204
        # 기기를 넘긴 앞사람의 해제는 큰 순번이어도 새 주인에게 영향을 주지 않는다.
        assert client.delete(uri + "?sequence=99", headers=owner).status_code == 204
        # 그 사람이 해제하기 전에 보낸 등록은 막는다.
        assert register(owner, sequence=98) == 409
        assert sorted(registered()) == [0, 1]
        # 순번이 뒤처진 앱도 응답의 순번에서 이어 세면 로그아웃할 수 있다.
        behind = client.delete(uri + "?sequence=1", headers=other)
        assert behind.status_code == 409 and behind.json()["sequence"] == 4
        assert client.delete(uri + "?sequence=5", headers=other).status_code == 204
        assert registered() == [0, 0]
        assert register(other, sequence=6) == 204
        for wrong in (0, 2**53):
            assert register(other, sequence=wrong) == 422
            assert client.delete(f"{uri}?sequence={wrong}", headers=other).status_code == 422
        # 순번을 보내지 않는 앱은 도착한 순서대로 처리한다.
        assert client.delete(uri, headers=other).status_code == 204
        assert register(owner) == 204
        assert sorted(registered()) == [0, 1]


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_same_request_and_title_deliver_only_to_own_devices(proxy, live):
    sink, kat = live
    with shared_client(proxy) as client:
        first, second = ({"X-API-Key": issue(client, uuid4().hex)["api_key"]} for _ in range(2))
        tokens = [TOKEN, "b" * 64]
        ids = []
        request_id = str(uuid4())
        for headers, token in zip((first, second), tokens, strict=True):
            device = _device(client, headers, token)
            _plan(client, headers, "강좌 신청")
            body = _notice(device, "강좌 신청") | {"request_id": request_id}
            view = (
                client.post("/api/notifications", headers=headers, json=body)
                .raise_for_status()
                .json()
            )
            (pid,) = view["proposal_ids"]
            ids.append(pid)
            client.portal.call(until, lambda pid=pid: ("proposal", pid) in sink.messages)
        assert ids[0] != ids[1]
        assert [d for d in sink.deliveries if d[2] in ids] == [
            (tokens[0], "proposal", ids[0]),
            (tokens[1], "proposal", ids[1]),
        ]
        for headers, foreign in ((first, ids[1]), (second, ids[0])):
            path = "/api/proposals/" + foreign
            assert client.get(path, headers=headers).status_code == 404
            assert (
                client.post(
                    path + "/check", headers=headers, json={"request_id": str(uuid4())}
                ).status_code
                == 404
            )
        assert not kat.events


@pytest.mark.runtime_db
@pytest.mark.booking_phone_db
def test_deferred_offer_freezes_only_still_available_slots(proxy, live, monkeypatch):
    start = datetime.now(UTC).replace(microsecond=0)
    clock = start
    monkeypatch.setattr(booking, "now", lambda: clock)
    first = start + timedelta(days=4)
    windows = [
        {
            "start": (first + timedelta(hours=i)).isoformat(),
            "end": (first + timedelta(hours=i, minutes=30)).isoformat(),
        }
        for i in range(3)
    ]
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = str(uuid4())
        client.put(
            "/api/devices/" + device, headers=owner, json={"platform": "android"}
        ).raise_for_status()
        plan = {
            "title": "목공 강좌",
            "deadline": (first + timedelta(days=2)).isoformat(),
            "inquiry": {"destination": "시험 공방", "phone_number": NUMBER, "windows": windows},
        }
        client.put(f"/api/calendar/events/{uuid4()}", headers=owner, json=plan).raise_for_status()
        notice = _notice(device, "목공 강좌")
        result = (
            client.post("/api/notifications", headers=owner, json=notice).raise_for_status().json()
        )
        assert result["proposal_ids"] == []
        client.put(
            f"/api/calendar/events/{uuid4()}",
            headers=owner,
            json={"title": "다른 일정", "window": windows[1]},
        ).raise_for_status()
    clock = first + timedelta(minutes=35)
    with shared_client(proxy) as client:
        service = client.app_state["booking"]
        client.portal.call(service.review_due)
        (record,) = client.get("/api/proposals", headers=owner).raise_for_status().json()
        assert datetime.fromisoformat(record["expires_at"]) <= first + timedelta(hours=2)
        (scope,) = live[0].owners
        (receipt,) = service.store.receive(scope, UUID(result["event_id"]))
        assert [w.start for w in receipt.periods.windows] == [first + timedelta(hours=2)]
        assert not live[1].events
