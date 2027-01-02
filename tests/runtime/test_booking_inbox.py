"""공용 서버의 실제 제안과 승인, 재기동 뒤의 문의 결과를 새 목록에서 확인한다."""

import time
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.contracts import IncomingNotification, TimeWindow
from app.integration import google_login
from app.interaction.booking import _device_facts
from app.playground import scope_for
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report

from .api_helpers import issue, shared_client
from .openai_helpers import call, response
from .test_booking_inquiries import (
    NUMBER,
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
from .test_clinic import Journey
from .test_google_login import APP, SIGNER, id_token, login
from .test_notice_proposals import (
    contact,
    judges,
    period,
    put_event,
    reads,
    soon,
    spoken,
)

pytestmark = [pytest.mark.runtime_db, pytest.mark.booking_phone_db]
_URL = "/api/runs/inbox"
_CENTER = "01000000000"
_SEOUL = ZoneInfo("Asia/Seoul")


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
        time.sleep(0.01)


def _offer(client, owner, *, single=True):
    title = "도예 수업"
    _, plan, _ = _plan(client, owner, title, single=single)
    notice = _notice(_device(client, owner), title)
    client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
    (card,) = _bookings(_page(client, owner))
    return card, plan["inquiry"]["windows"][0]["start"]


def _checkup_sms(client, owner, at):
    device = str(uuid4())
    client.put(
        "/api/devices/" + device, headers=owner, json={"platform": "android", "sequence": 1}
    ).raise_for_status()
    return dict(
        _notice(device, f"건강검진 예약 {at.astimezone(_SEOUL):%Y-%m-%d %H:%M}"),
        source="hearts-android-v1.messages",
    )


def _checkup_plan(client, owner, at, title="건강검진 예약", *, destination="가상 검진센터"):
    windows = [period(at + timedelta(days=day, minutes=30), 0.5) for day in (4, 5)]
    return put_event(
        client,
        owner,
        title,
        at,
        window=period(at, 0.5),
        inquiry={"destination": destination, "phone_number": _CENTER, "windows": windows},
    )


def _next_morning():
    return soon(24).astimezone(_SEOUL).replace(hour=10, minute=0)


def test_android_checkup_excerpt_keeps_the_new_year_and_local_time():
    notice = IncomingNotification(
        device_id=uuid4(),
        request_id=uuid4(),
        source="hearts-android-v1.messages",
        occurred_at=datetime(2026, 12, 31, 23, 55, tzinfo=_SEOUL),
        excerpt="건강검진 예약 2027-01-01 10:00",
    )
    facts = _device_facts(notice)
    assert facts.subject == "건강검진 예약" and facts.deadline is None
    assert facts.starts_at.isoformat() == "2027-01-01T10:00:00+09:00"


def test_demo_alert_is_only_input_and_never_an_offer_or_permission(proxy, live, monkeypatch):
    name = uuid4().hex
    at = _next_morning()
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", _CENTER)
    monkeypatch.setenv("HEARTS_DEMO_OWNER", name)
    monkeypatch.setenv("HEARTS_DEMO_ROUND", "button")
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", APP)
    monkeypatch.setenv("HEARTS_GOOGLE_LOGIN_ALLOW", f"teammate@example.com={name}")
    monkeypatch.setattr(
        google_login, "google_signing_key", lambda: lambda token: SIGNER.public_key()
    )
    with shared_client(proxy) as client:
        signed_in = login(client, id_token()).raise_for_status().json()
        owner = {"X-API-Key": signed_in["api_key"]}
        other = _owner(client)

        def send(user, **changes):
            body = _checkup_sms(client, user, at) | {"source": "hearts-android-v1.demo"}
            return client.post("/api/notifications", headers=user, json=body | changes)

        assert client.get("/api/config", headers=owner).json()["booking"]["demo_notices"]
        assert not client.get("/api/config", headers=other).json()["booking"].get("demo_notices")
        assert send(other).status_code == 404
        assert send(owner, source="hearts-android-v1.messages").status_code == 404
        assert send(owner, excerpt=f"치과 예약 {at:%Y-%m-%d %H:%M}").status_code == 422
        assert send(owner, excerpt="건강검진 예약 내일 오전 10시").status_code == 422
        assert send(owner, calendar_event_id=str(uuid4())).status_code == 422
        assert send(owner, action="booking_inquire_only").status_code == 422
        _checkup_plan(client, owner, at)
        meeting, draft, saved = put_event(client, owner, "발표", at + timedelta(hours=4))
        assert not send(owner).raise_for_status().json()["proposal_ids"]
        assert not _bookings(_page(client, owner))
        moved = dict(draft, window=period(at), expected_revision=saved["revision"])
        client.put(meeting, headers=owner, json=moved).raise_for_status()
        (pid,) = send(owner).raise_for_status().json()["proposal_ids"]
        (offer,) = _bookings(_page(client, owner))
        assert offer["reference_id"] == pid and _actions(offer) == {"booking_check"}
        assert "발표" in offer["message"]
        assert not send(owner).raise_for_status().json()["proposal_ids"]
        assert _bookings(_page(client, owner)) == [offer]
        assert not live[1].events
        with monkeypatch.context() as env:
            env.setenv("HEARTS_GOOGLE_LOGIN_ALLOW", "teammate@example.com=another")
            assert (
                not client.get("/api/config", headers=owner).json()["booking"].get("demo_notices")
            )
            assert send(owner).status_code == 404
        monkeypatch.delenv("HEARTS_DEMO_ROUND")
        assert send(owner).status_code == 404


def test_checkup_requires_one_exact_appointment_and_another_event(proxy, live, api, monkeypatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", _CENTER)
    at = _next_morning()
    with shared_client(proxy) as client:
        owner = _owner(client)
        body = _checkup_sms(client, owner, at)

        def submit(**changes):
            notice = body | {"request_id": str(uuid4())} | changes
            return client.post("/api/notifications", headers=owner, json=notice)

        for changes in (
            {"source": "hearts-ios-v1.messages"},
            {"source": "hearts-android-v1.mail"},
            {"calendar_event_id": str(uuid4())},
            {"excerpt": body["excerpt"] + " " + _CENTER},
            {"excerpt": "건강검진 예약"},
            {"excerpt": body["excerpt"] + " 11:00"},
        ):
            assert submit(**changes).status_code == 422
        put_event(client, owner, "발표", at)
        _checkup_plan(client, owner, at, "다른 사람 건강검진 예약")
        _checkup_plan(client, owner, at + timedelta(hours=2))
        assert not submit().raise_for_status().json()["proposal_ids"]
        assert not _bookings(_page(client, owner))
        # 일정은 있으나 문의처가 없을 때도 문자나 다른 일정의 번호를 쓰지 않는다.
        put_event(client, owner, "건강검진 예약", at)
        assert not submit().raise_for_status().json()["proposal_ids"]
        assert not _bookings(_page(client, owner))
        _checkup_plan(client, owner, at, "건강 검진 예약")
        assert not submit().raise_for_status().json()["proposal_ids"]
        assert not _bookings(_page(client, owner))
        assert not api[0] and not live[1].events


def test_checkup_self_duplicate_conflicts_and_moved_source(proxy, live, monkeypatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", _CENTER)
    at = _next_morning()
    with shared_client(proxy) as client:
        owner = _owner(client)
        body = _checkup_sms(client, owner, at)
        uri, plan, source = _checkup_plan(client, owner, at)

        def submit():
            response = client.post(
                "/api/notifications", headers=owner, json=dict(body, request_id=str(uuid4()))
            )
            return response.raise_for_status().json()["proposal_ids"]

        assert not submit()  # 검진 일정 자체
        meeting, draft, saved = put_event(client, owner, "발표", at - timedelta(minutes=15))
        (pid,) = submit()
        (offer,) = _bookings(_page(client, owner))
        assert offer["reference_id"] == pid
        assert "오전 10시" in offer["message"] and "발표" in offer["message"]
        assert "booking_stage" not in offer and _CENTER not in str(offer)
        assert _actions(offer) == {"booking_check"}
        # 더 일찍 시작하는 충돌이 추가돼도 같은 원본의 첫 제안을 중복 발송하지 않는다.
        other, _, earlier = put_event(client, owner, "준비", at - timedelta(minutes=25))
        assert not submit()
        assert _bookings(_page(client, owner)) == [offer]
        client.delete(
            other, headers=owner, params={"revision": earlier["revision"]}
        ).raise_for_status()
        moved = dict(
            draft, window=period(at + timedelta(hours=3)), expected_revision=saved["revision"]
        )
        client.put(meeting, headers=owner, json=moved).raise_for_status()
        assert not _bookings(_page(client, owner))
        _post(client, owner, offer, "booking_check", 409)
        assert not submit()
        put_event(client, owner, "재발표", at)
        (new,) = submit()
        assert new != pid
        moved = dict(
            plan, window=period(at + timedelta(hours=4)), expected_revision=source["revision"]
        )
        client.put(uri, headers=owner, json=moved).raise_for_status()
        assert not submit() and not _bookings(_page(client, owner))
        assert not live[1].events


@pytest.mark.parametrize("allowed", [None, NUMBER])
def test_checkup_requires_explicitly_allowed_center(proxy, live, monkeypatch, allowed):
    if allowed is None:
        monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS", raising=False)
    else:
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", allowed)
    at = _next_morning()
    with shared_client(proxy) as client:
        owner = _owner(client)
        _checkup_plan(client, owner, at)
        put_event(client, owner, "발표", at)
        body = _checkup_sms(client, owner, at)
        client.post("/api/notifications", headers=owner, json=body).raise_for_status()
        (card,) = _bookings(_page(client, owner))
        assert not card["actions"] and _CENTER not in str(card)
        assert "inquiry_needed" not in card
        _post(client, owner, card, "booking_check", 409)
        assert not live[1].events


def _dial_inquiry(client, owner, kat, card):
    """승인한 문의 한 건을 발신하고, 통화가 끝나기를 기다리는 실행의 경로와 발신 내용을 돌려준다."""
    v2 = owner | {BOOKING_HEADER: "2"}
    (view,) = client.get("/api/pending", headers=v2).raise_for_status().json()
    path = "/api/runs/" + view["approval"]["run_id"]
    _post(client, owner, card, "booking_inquire_only")
    _calling(client, path, v2)
    (dial,) = kat.dials
    return path, dial


@pytest.mark.parametrize("linked", ["title", "event_id", "contact", "partial_title"])
def test_other_checkup_notices_keep_the_confirmed_number_policy(
    proxy, live, api, monkeypatch, linked
):
    """제목이 같아도 Android 문자가 아니면 허용 목록을 요구하거나 확정 선택을 없애지 않는다."""
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS", raising=False)
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", _CENTER)
    at = _next_morning()
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner, android = _owner(client), _owner(client)
        put_event(client, owner, "발표", at - timedelta(minutes=10))
        device = _device(client, owner)
        if linked == "contact":
            # 문의처 없이 알린 뒤, 사용자가 확인한 번호를 제안에 더한다.
            put_event(client, owner, "건강검진 예약", at, window=period(at, 0.5))
            api[1].append(reads("건강검진 예약", starts=at))
            body = _notice(device, f"{spoken(at)} 건강검진 예약입니다")
        elif linked == "partial_title":
            # 일반 알림은 전체 일정 이름이 없어도 같은 시각의 유일한 문의처를 쓴다.
            _checkup_plan(client, owner, at, "가상병원 건강검진 예약")
            api[1].append(reads("건강검진 예약", starts=at))
            body = _notice(device, f"{spoken(at)} 건강검진 예약입니다")
        else:
            _, _, source = _checkup_plan(client, owner, at)
            body = _notice(device, "건강검진 예약 안내")
            if linked == "event_id":
                body |= {"excerpt": "안내", "calendar_event_id": source["event_id"]}
        reply = client.post("/api/notifications", headers=owner, json=body).raise_for_status()
        (pid,) = reply.json()["proposal_ids"]
        if linked == "contact":
            added = contact(period(at + timedelta(days=4), 0.5))
            added["inquiry"]["phone_number"] = _CENTER
            client.put(f"/api/proposals/{pid}", headers=owner, json=added).raise_for_status()
        (offer,) = _bookings(_page(client, owner))
        assert _actions(offer) == {"booking_check"}
        _post(client, owner, offer, "booking_check")
        approval = _wait(client, owner, "booking_inquire_only")
        assert "checkup_call" not in approval
        assert _actions(approval) == {
            "booking_inquire_only",
            "booking_confirm_within_limits",
            "booking_decline",
        }
        _, dial = _dial_inquiry(client, owner, kat, approval)
        assert dial["destination"] == _CENTER

        # 같은 서버와 같은 번호라도 Android 검진 문자에는 명시적인 허용 목록이 필요하다.
        _checkup_plan(client, android, at)
        put_event(client, android, "발표", at - timedelta(minutes=10))
        body = _checkup_sms(client, android, at)
        client.post("/api/notifications", headers=android, json=body).raise_for_status()
        (blocked,) = _bookings(_page(client, android))
        assert not blocked["actions"]
        _post(client, android, blocked, "booking_check", 409)
        assert len(kat.dials) == 1


@pytest.mark.parametrize("ending", ["declined", "answered"])
def test_handled_checkup_stays_quiet_but_a_new_visit_can_be_offered(
    proxy, live, monkeypatch, ending
):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", _CENTER)
    at = _next_morning()
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = _owner(client)
        meeting, _, saved = put_event(client, owner, "발표", at - timedelta(minutes=10))
        _, plan, _ = _checkup_plan(client, owner, at)

        def submit(when=at):
            reply = client.post(
                "/api/notifications", headers=owner, json=_checkup_sms(client, owner, when)
            )
            return reply.raise_for_status().json()["proposal_ids"]

        (pid,) = submit()
        (offer,) = _bookings(_page(client, owner))
        _post(client, owner, offer, "booking_check")
        approval = _wait(client, owner, "booking_inquire_only")
        if ending == "declined":
            _post(client, owner, approval, "booking_decline")
        else:
            path, dial = _dial_inquiry(client, owner, kat, approval)
            operation = dial["inputs"]["operationId"]
            kat.state = "COMPLETED"
            report = {
                "operationId": operation,
                "outcome": "ANSWERED",
                "alternatives": [_korean(plan["inquiry"]["windows"][0]["start"])],
            }
            client.post(
                "/kat/result", headers=sample_report(operation)[0], json=report
            ).raise_for_status()
            _outcome(client, path, owner | {BOOKING_HEADER: "2"}, "ANSWERED")

        assert not submit()  # 이미 처리한 같은 충돌
        client.delete(
            meeting, headers=owner, params={"revision": saved["revision"]}
        ).raise_for_status()
        assert not submit()  # 겹친 일정이 사라졌다.
        put_event(client, owner, "오전 회의", at - timedelta(minutes=10))
        assert not submit()  # 거절하거나 이미 문의한 같은 검진에 다시 전화하도록 권하지 않는다.
        later = at + timedelta(days=1)
        _checkup_plan(client, owner, later)
        put_event(client, owner, "출장", later - timedelta(minutes=10))
        (new,) = submit(later)
        assert new != pid
        (fresh,) = [c for c in _bookings(_page(client, owner)) if c.get("reference_id") == new]
        assert "출장" in fresh["message"] and _actions(fresh) == {"booking_check"}
        put_event(client, owner, "준비", later - timedelta(minutes=25))
        assert not submit(later)
        assert len(kat.dials) == (ending == "answered")


def test_checkup_approval_rechecks_ambiguity(proxy, live, monkeypatch):
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", _CENTER)
    at = _next_morning()
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = _owner(client)
        _checkup_plan(client, owner, at)
        put_event(client, owner, "발표", at)
        body = _checkup_sms(client, owner, at)
        client.post("/api/notifications", headers=owner, json=body).raise_for_status()
        (offer,) = _bookings(_page(client, owner))
        _post(client, owner, offer, "booking_check")
        approval = _wait(client, owner, "booking_inquire_only")
        _checkup_plan(client, owner, at)
        _post(client, owner, approval, "booking_inquire_only", 409)
        assert not kat.events


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
@pytest.mark.parametrize("listed", [True, False], ids=["may-confirm", "only-asks"])
def test_approval_names_its_booking_and_leads_to_the_choice_that_finishes_it(
    proxy, live, monkeypatch, listed, deadline
):
    """시각이 바뀐 안내 뒤에는 옛 제안도 남는다. 어느 예약인지, 시간만 물으면 어떻게 되는지 보고 고른다."""
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", NUMBER if listed else "")
    with shared_client(proxy) as client:
        _connect_kat(client, live[1])
        owner, title = _owner(client), "도예 수업"
        _plan(client, owner, title, deadline=deadline)
        notice = _notice(_device(client, owner), title)
        client.post("/api/notifications", headers=owner, json=notice).raise_for_status()
        (offer,) = _bookings(_page(client, owner))
        _post(client, owner, offer, "booking_check")
        card = _wait(client, owner, "booking_inquire_only")
        # 확인할지 묻는 말은 이미 답한 것이라 옮기지 않는다.
        told = offer["message"].removesuffix(" 처리할 방법을 확인할까요?")
        assert told.startswith(title) if deadline else told.endswith("겹쳐요.")
        assert card["details"][0] == "도울 일: " + told
        main = "booking_confirm_within_limits" if listed else "booking_inquire_only"
        assert [b["action"] for b in card["actions"] if b["style"] == "primary"] == [main]
        assert card["actions"][0]["action"] == main
        assert any("다시 전화하지 않아요" in line for line in card["details"]) == listed
        assert not live[1].events


def _wait_stage(client, owner, run_id, stage):
    deadline = time.monotonic() + 10
    while True:
        page = _page(client, owner)
        for card in _bookings(page):
            if card.get("reference_id") == run_id and card.get("booking_stage") == stage:
                assert not card["actions"] and page["refresh_after"] == 2
                assert _CENTER not in str(card)
                assert "checkup_call" not in card
                return
        assert time.monotonic() < deadline, page
        time.sleep(0.01)


@pytest.mark.parametrize(
    ("destination", "display"),
    [
        ("가상 검진센터", "가상 검진센터 · 끝 0000"),
        ("가상 검진센터 010-0000-0000", "가상 검진센터 *** · 끝 0000"),
        ("가상 검진센터 010/0000/0000", "예약 문의처 · 끝 0000"),
    ],
)
def test_checkup_inquiry_only_follows_same_call_and_never_offers_confirmation(
    proxy, live, api, monkeypatch, destination, display
):
    _, kat = live
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", _CENTER)
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", _CENTER)
    sent = _model(api)
    at = _next_morning()
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        name = uuid4().hex
        owner = {"X-API-Key": issue(client, name)["api_key"]}
        other = _owner(client)
        _, plan, source = _checkup_plan(client, owner, at, destination=destination)
        first, second = plan["inquiry"]["windows"]
        put_event(client, owner, "발표", at)
        put_event(client, owner, "다른 일정", datetime.fromisoformat(first["start"]))
        journey = Journey(
            client, scope_for("api", name), owner, source, TimeWindow.model_validate(second)
        )
        initial = journey.events()
        body = _checkup_sms(client, owner, at)
        receipt = client.post("/api/notifications", headers=owner, json=body).raise_for_status()
        again = client.post("/api/notifications", headers=owner, json=body).raise_for_status()
        assert receipt.json() == again.json()
        (offer,) = _bookings(_page(client, owner))
        assert not _bookings(_page(client, other))
        assert _CENTER not in str(offer) and not sent
        assert "checkup_call" not in offer
        _post(client, owner, offer, "booking_check")
        approval = _wait(client, owner, "booking_inquire_only")
        assert _actions(approval) == {"booking_inquire_only", "booking_decline"}
        assert "booking_stage" not in approval
        details = " ".join(approval["details"])
        assert approval["details"][:2] == ["도울 일: " + offer["message"], f"문의처: {display}"]
        assert details.count(_CENTER) == 1 and "개인정보" in details
        assert "확정·변경·취소" in details and not kat.events
        v2 = owner | {BOOKING_HEADER: "2"}
        pending = client.get("/api/pending", headers=v2).raise_for_status()
        assert _CENTER not in pending.text and _CENTER not in str(sent)
        (view,) = pending.json()
        assert view["approval"]["approval_id"] == approval["reference_id"]
        run_id = view["approval"]["run_id"]
        assert run_id != approval["reference_id"]
        assert approval["checkup_call"] == {"run_id": run_id, "destination": display}
        assert view["allowed_options"] == ["inquire_only"]
        (window,) = view["approval"]["allowed_windows"]
        assert _korean(window["start"]) == second["start"]
        assert not _bookings(_page(client, other))
        _post(client, other, approval, "booking_inquire_only", 409)
        _post(client, owner, approval, "booking_confirm_within_limits", 409)
        assert not kat.events
        _post(client, owner, approval, "booking_inquire_only")
        path = "/api/runs/" + run_id
        _calling(client, path, v2)
        _wait_stage(client, owner, run_id, "calling")
        _post(client, owner, approval, "booking_inquire_only", 409)
        (dial,) = kat.dials
        assert dial["destination"] == _CENTER
        assert second["start"] in dial["inputs"]["conditions"]
        assert first["start"] not in dial["inputs"]["conditions"]
        kat.state = "IN_PROGRESS"
        _wait_stage(client, owner, run_id, "in_call")
        kat.state = "COMPLETED"
        _wait_stage(client, owner, run_id, "reporting")
        operation = dial["inputs"]["operationId"]
        report = {
            "operationId": operation,
            "outcome": "ANSWERED",
            "alternatives": [second["start"]],
        }
        client.post(
            "/kat/result", headers=sample_report(operation)[0], json=report
        ).raise_for_status()
        result = _outcome(client, path, v2, "ANSWERED")
        (final,) = _bookings(_page(client, owner))
        assert "booking_stage" not in final and not final["actions"]
        assert "checkup_call" not in final and _CENTER not in str(final)
        assert final["details"][0] == f"문의처: {display}"
        assert final["reference_id"] == run_id and final["message"] == result["message"]
        assert result["booking_result"]["alternatives"] == [second["start"]]
        assert journey.cards() == [] and journey.events() == initial
        assert len(kat.dials) == 1 and not _bookings(_page(client, other))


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
        assert "checkup_call" not in card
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
        first = _calling(client, path, v2)
        waiting = _page(client, owner)
        (calling,) = _bookings(waiting)
        assert calling["message"] == first["message"] and not calling["actions"]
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
