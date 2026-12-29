"""공용 서버의 실제 제안과 승인, 재기동 뒤의 문의 결과를 새 목록에서 확인한다."""

import time
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report

from .api_helpers import issue, shared_client
from .openai_helpers import call, response
from .test_booking_inquiries import (
    NUMBER,
    _connect_kat,
    _device,
    _korean,
    _model,
    _notice,
    _outcome,
    _plan,
)
from .test_booking_inquiries import live as live
from .test_notice_proposals import contact, judges, period, put_event, reads, soon, spoken

pytestmark = pytest.mark.runtime_db
_URL = "/api/runs/inbox"


def _owner(client):
    return {"X-API-Key": issue(client, uuid4().hex)["api_key"]}


def _page(client, owner):
    page = client.get(_URL, headers=owner).raise_for_status()
    assert NUMBER not in page.text
    return page.json()


def _bookings(page):
    return [card for card in page["cards"] if card["kind"] == "booking"]


def _actions(card):
    return {button["action"] for button in card["actions"]}


def _post(client, owner, card, action, status=200):
    body = {"request_id": str(uuid4()), "target_id": card["id"], "action": action}
    reply = client.post(_URL + "/actions", headers=owner, json=body)
    assert reply.status_code == status, reply.text
    assert NUMBER not in reply.text
    return reply.json()


def _wait(client, owner, action):
    deadline = time.monotonic() + 10
    while True:
        page = _page(client, owner)
        for card in _bookings(page):
            if action in _actions(card):
                return card
        assert page["refresh_after"] and time.monotonic() < deadline, page
        time.sleep(0.05)


def _offer(client, owner, *, single=True):
    title = "도예 수업"
    _, plan, _ = _plan(client, owner, title, single=single)
    notice = _notice(_device(client, owner), title)
    client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
    (card,) = _bookings(_page(client, owner))
    return card, plan["inquiry"]["windows"][0]["start"]


def test_all_offers_stale_commands_and_decline_after_restart(proxy, live, monkeypatch):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner, other = _owner(client), _owner(client)
        assert client.get(_URL).status_code == 401
        _plan(client, owner, "도예 수업", single=True)
        _plan(client, owner, "신규 교육", single=True, deadline=True)
        notice = _notice(_device(client, owner), "도예 수업과 신규 교육 신청")
        client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
        first, second = _bookings(_page(client, owner))
        assert first["id"] != second["id"]
        assert _actions(first) == _actions(second) == {"booking_check"}
        assert not _bookings(_page(client, other))
        _post(client, other, first, "booking_check", 409)
        _post(client, owner, first, "booking_inquire_only", 409)
        _post(client, owner, first, "booking_check")
        pending = _wait(client, owner, "booking_decline")
        assert _actions(pending) == {"booking_decline", "booking_inquire_only"}
        _post(client, owner, first, "booking_check", 409)
        _post(client, other, pending, "booking_inquire_only", 409)
        _post(client, owner, pending, "booking_confirm_within_limits", 409)
        assert not kat.events

    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        assert pending in _bookings(_page(client, owner))
        declined = _post(client, owner, pending, "booking_decline")
        assert second in _bookings(declined)
        assert any("거절" in card["message"] for card in _bookings(declined))
        _post(client, owner, pending, "booking_inquire_only", 409)
        _post(client, owner, pending, "booking_decline", 409)
        assert not _bookings(_page(client, other))
        assert not kat.events


@pytest.mark.parametrize("route", ["openai", "auto"])
def test_only_explicit_inquiry_dials_once_and_projects_late_result(
    proxy, live, api, monkeypatch, route
):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", route)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    sent = _model(api)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner, other = _owner(client), _owner(client)
        offer, slot = _offer(client, owner, single=False)
        _post(client, owner, offer, "booking_check")
        card = _wait(client, owner, "booking_inquire_only")
        v2 = owner | {BOOKING_HEADER: "2"}
        (current,) = client.get("/api/pending", headers=v2).raise_for_status().json()
        approval = current["approval"]
        assert card["message"] == approval["objective"]
        assert len(approval["allowed_windows"]) == 2
        assert len(sent) == (0 if route == "auto" else 2)
        details = " ".join(card["details"])
        assert approval["destination"] in details
        assert "개인정보" in details and "발신 마감" in details
        for value in [current["dial_before"], approval["expires_at"]] + [
            stamp for window in approval["allowed_windows"] for stamp in window.values()
        ]:
            local = datetime.fromisoformat(value).astimezone(ZoneInfo("Asia/Seoul"))
            assert local.strftime("%Y-%m-%d %H:%M:%S") in details
        assert not kat.events
        _post(client, owner, card, "booking_inquire_only")
        path = "/api/runs/" + approval["run_id"]
        first = _outcome(client, path, v2, "UNKNOWN")
        waiting = _page(client, owner)
        (unverified,) = _bookings(waiting)
        assert unverified["message"] == first["message"] and not unverified["actions"]
        _post(client, owner, card, "booking_inquire_only", 409)
        (dial,) = kat.dials
        operation = dial["inputs"]["operationId"]
        kat.state = "COMPLETED"
        headers, _ = sample_report(operation)
        report = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [_korean(slot)]}
        client.post("/kat/result", headers=headers, json=report).raise_for_status()
        final = _outcome(client, path, v2, "ANSWERED")
        (result,) = _bookings(_page(client, owner))
        assert result["message"] == final["booking_result"]["summary"]
        assert not result["actions"] and operation not in str(result)
        assert "별도" in " ".join(result["details"])
        assert not _bookings(_page(client, other))

    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        assert _bookings(_page(client, owner)) == [result]
        assert not _bookings(_page(client, other))
        assert len(kat.dials) == 1


def test_question_is_not_approval_or_arbitrary_model_text(proxy, live, api):
    _, kat = live
    api[1].append(response(call("ask_user", question="임의 모델 문구", candidate_refs=[])))
    _model(api)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = _owner(client)
        offer, _ = _offer(client, owner, single=False)
        _post(client, owner, offer, "booking_check")
        question = _wait(client, owner, "booking_checked")
        assert "임의 모델 문구" not in str(question)
        _post(client, owner, question, "booking_inquire_only", 409)
        _post(client, owner, question, "booking_checked")
        _wait(client, owner, "booking_decline")
        _post(client, owner, question, "booking_checked", 409)
        assert not kat.events


def test_unregistered_notice_requires_contact_before_checking(proxy, live, api, monkeypatch):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    at = soon(3)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner, other = _owner(client), _owner(client)
        put_event(client, owner, "팀 회의", at - timedelta(minutes=10))
        api[1].extend([reads("도예 수업", starts=at), judges()])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        reply = client.post("/api/notifications", headers=owner, json=body).raise_for_status()
        (pid,) = reply.json()["proposal_ids"]
        (draft,) = _bookings(_page(client, owner))
        need = draft["inquiry_needed"]
        assert need["proposal_id"] == pid and need["subject"] == "도예 수업"
        assert need["ends_at"] and datetime.fromisoformat(need["starts_at"]) == at
        assert not draft["actions"] and "문의처" in " ".join(draft["details"])
        assert not _bookings(_page(client, other))
        _post(client, owner, draft, "booking_check", 409)

        uri = f"/api/proposals/{pid}"
        free = period(at + timedelta(hours=3))
        body = contact(free, ends_at=(at + timedelta(hours=1)).isoformat())
        assert client.put(uri, headers=other, json=body).status_code == 404
        assert client.put(uri, headers=owner, json=contact(free)).status_code == 422
        assert _bookings(_page(client, owner)) == [draft]
        client.put(uri, headers=owner, json=body).raise_for_status()
        (ready,) = _bookings(_page(client, owner))
        assert "inquiry_needed" not in ready and _actions(ready) == {"booking_check"}
        _post(client, owner, draft, "booking_check", 409)
        _post(client, owner, ready, "booking_check")
        _wait(client, owner, "booking_inquire_only")
        assert not kat.events


def test_offer_without_phone_is_not_an_executable_action(proxy, live, monkeypatch):
    for key in ("KAT_API_KEY", "KAT_RESULT_URL", "KAT_RESULT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    with shared_client(proxy) as client:
        owner = _owner(client)
        offer, _ = _offer(client, owner)
        assert not offer["actions"] and "직접 문의" in " ".join(offer["details"])
        _post(client, owner, offer, "booking_check", 409)
        assert not live[1].events


@pytest.mark.parametrize(
    ("label", "subject", "field"),
    [("치과 예약", "치과 예약", "starts_at"), ("건강검진 마감", "건강검진", "deadline")],
)
@pytest.mark.parametrize("platform", ["ios", "android"])
def test_device_without_push_to_inbox(
    proxy, live, api, monkeypatch, label, subject, field, platform
):
    """The device's private excerpt is never submitted to the free-form notice reader."""
    sink, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    at = soon(24).astimezone(ZoneInfo("Asia/Seoul")).replace(hour=15, minute=0)
    if field == "deadline":
        at = soon(24).astimezone(ZoneInfo("Asia/Seoul")).replace(hour=23, minute=59)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner, other = _owner(client), _owner(client)
        config = client.get("/api/config", headers=owner).raise_for_status().json()
        assert config["inbox"]["lab"] is False and config["booking"]["proposals"]
        device = str(uuid4())
        url = "/api/devices/" + device
        client.put(
            url, headers=owner, json={"platform": platform, "sequence": 1}
        ).raise_for_status()
        if field == "starts_at":
            put_event(client, owner, "팀 회의", at)
        excerpt = f"{label} {at.astimezone(ZoneInfo('Asia/Seoul')):%Y-%m-%d %H:%M}"
        body = dict(_notice(device, excerpt), source=f"hearts-{platform}-v1.messages")
        for invalid in ["치과", excerpt + " 인증번호", "건강검진 마감 2030-02-30 10:30"]:
            reply = client.post(
                "/api/notifications", headers=owner, json=dict(body, excerpt=invalid)
            )
            assert reply.status_code == 422
        api[1].append(judges())
        first = (
            client.post("/api/notifications", headers=owner, json=body).raise_for_status().json()
        )
        second = (
            client.post("/api/notifications", headers=owner, json=body).raise_for_status().json()
        )
        assert first == second
        (card,) = _bookings(_page(client, owner))
        needed = card["inquiry_needed"]
        assert needed["proposal_id"] in first["proposal_ids"]
        assert card["reference_id"] == needed["proposal_id"] != card["id"]
        assert needed["subject"] == subject and datetime.fromisoformat(needed[field]) == at
        assert not _bookings(_page(client, other))
        api[1].append(judges())
        repeated = client.post(
            "/api/notifications", headers=owner, json=dict(body, request_id=str(uuid4()))
        )
        repeated.raise_for_status()
        (again,) = _bookings(_page(client, owner))
        assert again["reference_id"] == card["reference_id"]
        if field == "deadline":
            for option, hour in [("first", 10), ("second", 14)]:
                answer = {
                    "question_id": "76ba0ce4-3273-589f-9e5b-7c659cd1df75",
                    "option_id": option,
                    "answered_at": soon(-2 if option == "first" else -1).isoformat(),
                }
                client.post(
                    "/api/runs/memory/answers", headers=owner, json=answer
                ).raise_for_status()
                (latest,) = _bookings(_page(client, owner))
                window = latest["inquiry_needed"]["preferred_window"]
                when = datetime.fromisoformat(window["start"]).astimezone(ZoneInfo("Asia/Seoul"))
                assert (when.hour, when.minute) == (hour, 30)
        assert not sink.messages and not kat.events
        client.delete(url + "?sequence=2", headers=owner).raise_for_status()
        assert (
            client.put(url, headers=owner, json={"platform": platform, "sequence": 1}).status_code
            == 409
        )
