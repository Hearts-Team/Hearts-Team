"""기본 서버 조립과 키 인증을 거친 예약 시연. 통화와 APNs 전송망만 대체한다."""

import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from app.interaction.demo_apns import DemoAPNs
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import FakeKat, sample_report

from .api_helpers import issue, shared_client, wait_for_run
from .run_helpers import until

TOKEN = "a" * 64
NUMBER = "020000000"


class PushSink:
    def __init__(self):
        self.messages = []

    async def send(self, token, push):
        assert token == TOKEN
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
            time.sleep(0.05)
            continue
        response.raise_for_status()
        assert response.headers[BOOKING_HEADER] == "2"
        view = response.json()
        if (view.get("booking_result") or {}).get("outcome") == expected:
            return view
        assert time.monotonic() < deadline, view
        time.sleep(0.05)


@pytest.fixture
def demo(monkeypatch, tmp_path, proxy, engine):
    monkeypatch.setenv("HEARTS_BOOKING_DEMO_OWNER", "dev1")
    monkeypatch.setenv("HEARTS_BOOKING_DEMO_NUMBER", NUMBER)
    monkeypatch.setenv("HEARTS_BOOKING_DEMO_DB", str(tmp_path / "inquiries.sqlite"))
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("KAT_RESULT_URL", "https://example.org/kat/result")
    monkeypatch.setenv("KAT_RESULT_SECRET", "z" * 40)
    sink, kat = PushSink(), FakeKat()
    monkeypatch.setattr(DemoAPNs, "from_env", classmethod(lambda cls: sink))

    return sink, kat


@pytest.mark.parametrize("keyword", ["치과", "건강검진"])
def test_shared_demo_inquiry_from_notification_to_recovered_result(proxy, demo, keyword):
    sink, kat = demo
    with shared_client(proxy) as client:
        client.app.state.phone.client.transport = httpx.MockTransport(kat)
        owner = {"X-API-Key": issue(client)["api_key"], BOOKING_HEADER: "2"}
        other = {"X-API-Key": issue(client, "dev2")["api_key"], BOOKING_HEADER: "2"}
        device = str(uuid4())
        registration = {"platform": "ios", "push_token": TOKEN}
        devices = "/api/devices/" + device
        assert client.put(devices, headers=owner, json=registration).status_code == 204

        notice = {
            "device_id": device,
            "request_id": str(uuid4()),
            "source": "notification",
            "occurred_at": datetime.now(UTC).isoformat(),
            "excerpt": keyword,
        }
        url = "/api/notifications"
        assert client.post(url, json=notice).status_code == 401
        assert client.post(url, headers=other, json=notice).status_code == 404
        received = client.post(url, headers=owner, json=notice)
        assert received.status_code == 202, received.text
        assert UUID(received.json()["event_id"])
        replay = client.post(url, headers=owner, json=notice)
        assert replay.status_code == 202 and replay.json() == received.json()
        changed = notice | {"excerpt": "건강검진" if keyword == "치과" else "치과"}
        assert client.post(url, headers=owner, json=changed).status_code == 409
        (proposal_id,) = received.json()["proposal_ids"]
        client.portal.call(until, lambda: ("proposal", proposal_id) in sink.messages)
        assert sink.messages.count(("proposal", proposal_id)) == 1

        proposal = "/api/proposals/" + proposal_id
        assert client.get(proposal, headers=other).status_code == 404
        assert (
            client.get(proposal, headers=owner).raise_for_status().json()["proposal_id"]
            == proposal_id
        )
        check = client.post(proposal + "/check", headers=owner, json={"request_id": str(uuid4())})
        assert check.status_code == 202, check.text
        assert check.headers[BOOKING_HEADER] == "2"
        run_id = check.json()["run_id"]
        path = "/api/runs/" + run_id
        waiting = wait_for_run(client, path, "waiting_approval", headers=owner)
        pending = client.get("/api/pending", headers=owner).raise_for_status()
        assert pending.headers[BOOKING_HEADER] == "2"
        (view,) = pending.json()
        assert view == waiting["booking_state"]["current"]
        assert view["allowed_options"] == ["inquire_only"]
        approval = view["approval"]
        assert not approval["disclosure_fields"] and approval["calendar_effect"] == "none"
        aid = approval["approval_id"]
        client.portal.call(until, lambda: ("approval", aid) in sink.messages)
        decision = {"approval_id": aid, "approve": True, "option_id": "inquire_only"}
        assert client.post(path + "/decision", headers=other, json=decision).status_code == 404
        assert not kat.events
        accepted = client.post(path + "/decision", headers=owner, json=decision)
        assert accepted.status_code == 200, accepted.text
        assert accepted.headers[BOOKING_HEADER] == "2"
        first = _outcome(client, path, owner, "UNKNOWN")
        (dial,) = kat.dials
        assert dial["destination"] == NUMBER
        kat.state = "COMPLETED"
        operation = dial["inputs"]["operationId"]
        headers, _ = sample_report(operation)
        slot = approval["allowed_windows"][0]["start"]
        report = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [slot]}
        for _ in range(2):
            assert client.post("/kat/result", headers=headers, json=report).status_code == 200
        result = _outcome(client, path, owner, "ANSWERED")
        assert result["result_version"] == first["result_version"] + 1
        assert result["booking_result"]["alternatives"] == [slot]
        assert result["booking_result"]["calendar"] == "not_requested"
        client.portal.call(until, lambda: ("result", run_id) in sink.messages)
        assert len(kat.dials) == 1
        assert client.delete(devices, headers=owner).status_code == 204


def test_delayed_notification_replay_after_restart_and_decline(proxy, demo):
    sink, kat = demo
    body = {
        "device_id": str(uuid4()),
        "request_id": str(uuid4()),
        "source": "notification",
        "occurred_at": (datetime.now(UTC) - timedelta(minutes=44)).isoformat(),
        "excerpt": "치과 건강검진",
    }
    with shared_client(proxy) as client:
        client.app.state.phone.client.transport = httpx.MockTransport(kat)
        key = {"X-API-Key": issue(client)["api_key"], BOOKING_HEADER: "2"}
        bad = client.post("/api/notifications", headers=key, json=body | {"excerpt": "친구와 대화"})
        assert bad.status_code == 422 and "친구" not in bad.text
        receipt = (
            client.post("/api/notifications", headers=key, json=body).raise_for_status().json()
        )
        assert len(receipt["proposal_ids"]) == 2
    with shared_client(proxy) as client:
        client.app.state.phone.client.transport = httpx.MockTransport(kat)
        assert (
            client.post("/api/notifications", headers=key, json=body).raise_for_status().json()
            == receipt
        )
        for pid in receipt["proposal_ids"]:
            url = "/api/proposals/" + pid
            item = client.get(url, headers=key).raise_for_status().json()
            assert item["message"].startswith("[시연]")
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
        assert not kat.events and not sink.messages


def test_demo_requires_server_configuration(monkeypatch, proxy, engine):
    for name in ("OWNER", "NUMBER", "DB"):
        monkeypatch.delenv("HEARTS_BOOKING_DEMO_" + name, raising=False)
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        assert client.post("/api/notifications", headers=key, json={}).status_code in (404, 405)
    monkeypatch.setenv("HEARTS_BOOKING_DEMO_OWNER", "dev1")
    with pytest.raises(ValueError, match="예약 시연"):
        shared_client(proxy)
