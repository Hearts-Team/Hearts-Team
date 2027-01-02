"""문의처를 등록하지 않은 알림의 일정 변경·종일 충돌과 문의처 등록·마감 시험."""

import json
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from app.contracts.agenda import AgendaWrite
from app.integration.notice_times import SEOUL
from app.interaction import booking
from app.proactivity.booking_store import BookingStore
from app.runtime.router import BOOKING_HEADER

from .api_helpers import issue, shared_client, wait_for_run
from .openai_helpers import call, response
from .run_helpers import until
from .test_booking_inquiries import NUMBER, _connect_kat, _device, _notice
from .test_booking_inquiries import live as live
from .test_notice_proposals import (
    contact,
    inquiry_at,
    judges,
    offered,
    period,
    plans,
    put_event,
    reads,
    review,
    soon,
    spoken,
    submit,
    tomorrow,
)

pytestmark = pytest.mark.runtime_db


@pytest.mark.parametrize(
    ("text", "answer", "told"),
    [
        ("도예 수업이 {at}에서 {moved}로 변경되었습니다", "moved", 0),
        ("도예 수업 예약 변경 전 {at} 변경 후 {moved}", "moved", 0),
        # 적힌 때가 하나뿐이면 새 시각이다. 그 시각으로 고쳐 둔 일정이므로 읽지 않고 잇는다.
        ("도예 수업이 {at}로 변경되었습니다", None, 1),
        # 함께 적힌 시각이 문의 시간이었다. 모델이 다른 이름으로 읽어도 등록한 문의처를 다시 묻지 않는다.
        ("도예 수업이 {at}로 변경되었습니다. 문의는 {hour}부터", "at", 1),
    ],
)
def test_a_text_with_the_old_and_new_times_is_read(proxy, live, api, text, answer, told):
    """옛 시각도 적혀 있다고 등록한 일정에 바로 이으면, 이미 옮긴 예약이 겹친다고 알리고 또 옮기자고 한다."""
    at, moved = soon(3), soon(27)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        if answer:
            starts = moved if answer == "moved" else at
            api[1].append(reads("공방 방문", starts=starts))
        hour = f"{(at.astimezone(SEOUL).hour + 2) % 24}시"
        text = text.format(at=spoken(at), moved=spoken(moved), hour=hour)
        body = _notice(_device(client, owner), text)
        assert len(submit(client, owner, body).raise_for_status().json()["proposal_ids"]) == told
        shown = offered(client, owner)
        assert len(shown) == told and not any("inquiry_needed" in item for item in shown)
        assert len(api[0]) == (answer is not None)


def test_an_extended_deadline_is_not_told_from_the_registered_one(proxy, live, api):
    """늘어난 기한과 옛 기한이 함께 적힌 글이다. 문의처를 등록한 옛 기한이 내일까지라고 알리지 않는다."""
    old = tomorrow(23, 59)
    new = old + timedelta(days=28)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        fields = {"window": None, "deadline": old.isoformat(), "inquiry": inquiry_at(tomorrow(14))}
        put_event(client, owner, "건강검진", old, **fields)
        api[1].append(reads("건강검진", deadline=new))
        text = f"건강검진 기한이 {spoken(old)}에서 {spoken(new)}로 연장되었습니다"
        body = _notice(_device(client, owner), text)
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        assert offered(client, owner) == [] and len(api[0]) == 1


@pytest.mark.parametrize("moved", [False, True])
def test_a_cancelled_visit_is_silent_unless_a_new_time_is_told(proxy, live, api, moved):
    at, later = soon(3), soon(27)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        put_event(client, owner, "저녁 모임", later - timedelta(minutes=10))
        text = f"{spoken(at)} 도예 수업이 취소되었습니다."
        if moved:
            text += f" {spoken(later)}에 다시 예약했습니다."
            api[1].extend([reads("도예 수업", starts=later), judges()])
        else:
            api[1].append(reads("도예 수업", starts=at, cancelled=True))
        body = _notice(_device(client, owner), text)
        told = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert len(told) == (1 if moved else 0)
        if moved:
            needed = offered(client, owner)[0]["inquiry_needed"]
            assert datetime.fromisoformat(needed["starts_at"]) == later


@pytest.mark.parametrize(
    "text",
    [
        "(광고) {at} 도예 수업 할인",
        "(광고) 도예 수업 할인",
        "{at} 도예 수업 예약 확인 인증번호 482913을 입력하세요",
        "도예 수업이 취소되었습니다",
    ],
)
def test_a_name_in_an_ad_or_a_code_is_not_news_about_the_plan(proxy, live, api, text):
    """이름과 날이 맞는 일정이 실제로 겹쳐 있어도, 그 일정을 알리는 글이 아니면 조용히 있는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        device = _device(client, owner)
        body = _notice(device, text.format(at=spoken(at)))
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        # 같은 시각의 실제 안내는 제안한다. 인증번호와 예약 확인번호도 구분한다.
        suffix = ". 확인번호 482913" if "인증번호" in text else ""
        body = _notice(device, f"{spoken(at)} 도예 수업 예약입니다{suffix}")
        assert len(submit(client, owner, body).raise_for_status().json()["proposal_ids"]) == 1
        assert api[0] == []


def test_an_edited_plan_is_offered_before_the_old_offer_ends(proxy, live, api):
    """고친 일정의 새 제안이, 더 늦게 끝나는 옛 제안에 가려지지 않는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        device = _device(client, owner)
        api[1].extend([reads("도예 수업", starts=at), judges()])
        first = submit(client, owner, _notice(device, f"{spoken(at)} 도예 수업")).json()
        (pid,) = first["proposal_ids"]
        ends = (at + timedelta(minutes=50)).isoformat()
        filled = contact(period(at - timedelta(minutes=90), 0.25), ends_at=ends)
        client.put(f"/api/proposals/{pid}", headers=owner, json=filled).raise_for_status()
        plan = plans(client, owner)["도예 수업"]
        inquiry = plan["inquiry"] | {"windows": [period(at - timedelta(minutes=120), 0.25)]}
        edited = {"title": plan["title"], "window": plan["window"], "inquiry": inquiry}
        edited["expected_revision"] = plan["revision"]
        uri = f"/api/calendar/events/{plan['event_id']}"
        client.put(uri, headers=owner, json=edited).raise_for_status()
        again = submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status().json()
        assert len(again["proposal_ids"]) == 1
        assert [p["proposal_id"] for p in offered(client, owner)] == again["proposal_ids"]


def test_a_contact_saved_halfway_is_finished_later(proxy, live, api, monkeypatch):
    at, broken, original = soon(3), iter([True]), BookingStore.expire_proposal

    def once(store, *args):
        if next(broken, False):
            raise sa.exc.OperationalError("stop", {}, Exception())
        return original(store, *args)

    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        api[1].extend([reads("도예 수업", starts=at), judges()])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        ends = (at + timedelta(minutes=50)).isoformat()
        filled = contact(period(at + timedelta(hours=3)), ends_at=ends)
        uri = f"/api/proposals/{pid}"
        monkeypatch.setattr(BookingStore, "expire_proposal", once)
        assert client.put(uri, headers=owner, json=filled).status_code == 503
        client.portal.call(client.app_state["booking"].review_due)
        ready = client.put(uri, headers=owner, json=filled)
        assert ready.status_code == 200, ready.text
        assert [p["proposal_id"] for p in offered(client, owner)] == [ready.json()["proposal_id"]]


def test_a_new_conflict_is_told_after_the_first_one_was_cleared(proxy, live, api):
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        uri, plan, meeting = put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        device, text = _device(client, owner), f"{spoken(at)} 도예 수업"
        api[1].extend([reads("도예 수업", starts=at), judges()])
        first = submit(client, owner, _notice(device, text)).raise_for_status().json()
        assert len(first["proposal_ids"]) == 1
        # 사용자가 회의를 두 시간 뒤로 옮겨 스스로 해결했다.
        moved = plan | {
            "window": period(at + timedelta(hours=2)),
            "expected_revision": meeting["revision"],
        }
        client.put(uri, headers=owner, json=moved).raise_for_status()
        assert offered(client, owner) == []
        # 같은 시간에 다른 일정이 생기면 다음 문자에서 다시 알린다.
        put_event(client, owner, "저녁 모임", at - timedelta(minutes=10))
        api[1].extend([reads("도예 수업", starts=at), judges()])
        later = submit(client, owner, _notice(device, text + " 안내")).raise_for_status().json()
        assert len(later["proposal_ids"]) == 1
        assert [p["proposal_id"] for p in offered(client, owner)] == later["proposal_ids"]


@pytest.mark.parametrize("known", [True, False])
def test_the_plan_the_model_calls_the_same_gets_the_contact(proxy, live, api, known):
    """이름은 다르지만 모델이 적어 둔 그 예약이라고 답했다. 일정을 새로 만들지 않고 그 일정에 잇는다."""
    at = soon(3)
    same = [{"number": 1, "same": "yes", "busy": "yes"}]
    answer = response(call("Reading", steering=False, mine="yes", minutes=60, events=same))
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "팀 회의", at - timedelta(minutes=10))
        fields = {"inquiry": inquiry_at(at + timedelta(hours=8))} if known else {}
        uri, _, plan = put_event(client, owner, "치과 예약", at, **fields)
        device = _device(client, owner)
        api[1].extend([reads("치과 진료 예약", starts=at), answer])
        text = f"[시험치과] {spoken(at)} 진료 예약되어 있습니다"
        body = _notice(device, text)
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        (shown,) = offered(client, owner)
        assert shown["message"].endswith("치과 예약이 팀 회의와 겹쳐요.")
        assert shown["inquiry_needed"]["ends_at"] is False
        # 지웠다가 같은 이름과 시각으로 다시 적어도, 문자가 부른 이름과 다를 뿐 그 예약이다.
        gone = client.delete(uri, headers=owner, params={"revision": plan["revision"]})
        assert gone.status_code == 204
        _, _, plan = put_event(client, owner, "치과 예약", at, **fields)
        (shown,) = offered(client, owner)
        assert shown["proposal_id"] == pid
        assert shown["inquiry_needed"]["subject"] == "치과 예약"
        assert shown["inquiry_needed"]["ends_at"] is False
        filled = contact(period(at + timedelta(hours=5)))
        ready = client.put(f"/api/proposals/{pid}", headers=owner, json=filled)
        assert ready.status_code == 200, ready.text
        assert "팀 회의와 겹쳐요" in ready.json()["message"]
        saved = plans(client, owner)
        assert set(saved) == {"팀 회의", "치과 예약"}
        assert saved["치과 예약"]["event_id"] == plan["event_id"]
        assert saved["치과 예약"]["window"] == plan["window"]
        assert datetime.fromisoformat(
            saved["치과 예약"]["inquiry"]["windows"][0]["start"]
        ) == at + timedelta(hours=5)
        # 같은 이름으로 부르는 문자가 또 와도 이미 도운 일이다.
        api[1].extend([reads("치과 진료 예약", starts=at), answer])
        again = submit(client, owner, _notice(device, text + ". 늦지 마세요")).raise_for_status()
        assert again.json()["proposal_ids"] == []
        assert [p["proposal_id"] for p in offered(client, owner)] == [ready.json()["proposal_id"]]
        # 전화로 옮긴 뒤 같은 말로 옛 시각을 또 알린다. 일정에 그 예약이 없고 모델에 묻지 않아도 안다.
        (owned,) = live[0].owners
        proposals = client.app_state["booking"].proposals
        client.portal.call(proposals.resolve, owned, UUID(ready.json()["proposal_id"]))
        moved = {"title": "치과 예약", "window": period(at + timedelta(hours=30))}
        moved["expected_revision"] = plans(client, owner)["치과 예약"]["revision"]
        uri = f"/api/calendar/events/{plan['event_id']}"
        client.put(uri, headers=owner, json=moved).raise_for_status()
        api[1].extend([reads("치과 진료 예약", starts=at), judges()])
        last = submit(client, owner, _notice(device, text + ". 꼭 오세요")).raise_for_status()
        assert last.json()["proposal_ids"] == [] and api[1] == []


@pytest.mark.parametrize(
    ("written", "contacted"),
    [("치과 진료 예약", False), ("치과 진료 예약", True), ("스케일링", False)],
)
def test_a_visit_written_again_under_another_name_is_still_offered(
    proxy, live, api, written, contacted
):
    """제안한 일정을 지우고 같은 시각에 문자가 부른 이름으로 다시 적었다. 아직 겹치니 해결한 일이 아니다."""
    at = soon(3)
    same = [{"number": 1, "same": "yes", "busy": "yes"}]
    answer = response(call("Reading", steering=False, mine="yes", minutes=60, events=same))
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "팀 회의", at - timedelta(minutes=10))
        uri, _, _ = put_event(client, owner, "치과 예약", at)
        device = _device(client, owner)
        api[1].extend([reads("치과 진료 예약", starts=at), answer])
        text = f"[시험치과] {spoken(at)} 진료 예약되어 있습니다"
        body = _notice(device, text)
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        if contacted:
            filled = contact(period(at + timedelta(hours=5)))
            client.put(f"/api/proposals/{pid}", headers=owner, json=filled).raise_for_status()
        version = plans(client, owner)["치과 예약"]["revision"]
        gone = client.delete(uri, headers=owner, params={"revision": version})
        assert gone.status_code == 204
        put_event(client, owner, written, at)
        # 앞의 문자가 부른 이름이면 그 예약으로 본다. 문의처까지 지웠거나 처음 보는 이름이면 제안을 내렸다가,
        # 그 이름의 안내가 오면 다시 묻는다.
        kept = [pid] if written == "치과 진료 예약" and not contacted else []
        assert [p["proposal_id"] for p in offered(client, owner)] == kept
        api[1].append(reads(written, starts=at))
        if written == "스케일링":
            api[1].append(response(call("Match", reason="", verdict="same", case=1, ended=False)))
        again = submit(client, owner, _notice(device, text + ". 늦지 마세요")).raise_for_status()
        (shown,) = offered(client, owner)
        assert again.json()["proposal_ids"] == ([] if kept else [shown["proposal_id"]])
        assert (shown["proposal_id"] == pid) is bool(kept)
        assert shown["inquiry_needed"]["ends_at"] is False and api[1] == []
        # 문의처는 다시 적은 그 일정에 저장한다.
        filled = contact(period(at + timedelta(hours=5)))
        ready = client.put(f"/api/proposals/{shown['proposal_id']}", headers=owner, json=filled)
        assert ready.status_code == 200, ready.text
        assert set(plans(client, owner)) == {"팀 회의", written}


def test_a_plan_with_another_name_can_be_asked_again(proxy, live, api, monkeypatch):
    """문자와 이름이 다른 일정에 문의처를 등록했지만 첫 희망 시간이 지났다. 그 일정에서 이어 간다."""
    clock, real = None, booking.now
    monkeypatch.setattr(booking, "now", lambda: clock or real())
    at, slot = soon(3), soon(0) + timedelta(minutes=2)
    same = [{"number": 1, "same": "yes", "busy": "yes"}]
    answer = response(call("Reading", steering=False, mine="yes", minutes=60, events=same))
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "팀 회의", at - timedelta(minutes=10))
        put_event(client, owner, "치과 예약", at)
        api[1].extend([reads("치과 진료 예약", starts=at), answer])
        body = _notice(_device(client, owner), f"[시험치과] {spoken(at)} 진료 예약되어 있습니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        uri = f"/api/proposals/{pid}"
        filled = contact(period(slot, 0.5), period(at + timedelta(hours=5)))
        first = client.put(uri, headers=owner, json=filled).raise_for_status().json()
        clock = slot + timedelta(minutes=1)
        assert offered(client, owner) == []
        again = client.put(uri, headers=owner, json=filled)
        assert again.status_code == 200, again.text
        (shown,) = offered(client, owner)
        assert shown["proposal_id"] == again.json()["proposal_id"] != first["proposal_id"]
        assert set(plans(client, owner)) == {"팀 회의", "치과 예약"}


@pytest.mark.parametrize("change", ["moved", "deleted", "renamed"])
def test_an_offer_ends_when_the_user_moves_the_visit(proxy, live, api, change):
    """적어 둔 예약을 스스로 옮기거나 지웠다. 이미 해결한 일을 알리거나 옛 시각으로 문의하지 않는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        uri, plan, saved = put_event(client, owner, "도예 수업", at)
        api[1].append(reads("도예 수업", starts=at))
        device = _device(client, owner)
        body = _notice(device, f"{spoken(at)} 도예 수업 예약입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert len(offered(client, owner)) == 1
        if change == "deleted":
            gone = client.delete(uri, headers=owner, params={"revision": saved["revision"]})
            assert gone.status_code == 204
        else:
            edited = {"title": "공방 예약"}
            if change == "moved":
                edited = {"window": period(at + timedelta(hours=20))}
            edited = plan | edited | {"expected_revision": saved["revision"]}
            client.put(uri, headers=owner, json=edited).raise_for_status()
        shown, before = offered(client, owner), plans(client, owner)
        filled = contact(period(at + timedelta(hours=5)))
        if change != "renamed":
            filled["ends_at"] = (at + timedelta(minutes=50)).isoformat()
        answer = client.put(f"/api/proposals/{pid}", headers=owner, json=filled)
        if change != "renamed":
            assert shown == [] and answer.status_code == 409
            assert plans(client, owner) == before
        else:
            # 이름만 고쳤으면 겹치는 것은 그대로다. 문의처도 고친 그 일정에 저장한다.
            assert shown[0]["inquiry_needed"]["ends_at"] is False
            assert answer.status_code == 200, answer.text
            assert set(plans(client, owner)) == {"발표 준비", "공방 예약"}
        # 같은 예약을 알리는 문자가 늦게 또 와도, 해결했거나 돕고 있는 일을 새로 제안하지 않는다. 옛 제안에
        # 답할 기간이 지난 뒤에도 그렇다.
        if change == "moved":
            (owned,) = live[0].owners
            client.app_state["booking"].store.expire_proposal(owned, UUID(pid))
        unsure = [{"number": 1, "same": "unsure", "busy": "yes"}]
        judged = response(call("Reading", steering=False, mine="yes", minutes=60, events=unsure))
        api[1].extend([reads("도예 수업", starts=at), judged])
        again = submit(client, owner, _notice(device, f"[알림톡] {spoken(at)} 도예 수업 안내"))
        assert again.raise_for_status().json()["proposal_ids"] == [] and api[1] == []
        left = [] if change != "renamed" else [answer.json()["proposal_id"]]
        assert [p["proposal_id"] for p in offered(client, owner)] == left


@pytest.mark.parametrize("change", ["moved", "deleted"])
def test_a_visit_moved_after_its_contact_is_not_told_again(proxy, live, api, change):
    """문의처까지 등록한 예약을 스스로 옮기거나 지웠다. 옛 시각의 안내가 늦게 와도 다시 제안하지 않는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        inquiry = inquiry_at(at + timedelta(hours=5))
        uri, plan, saved = put_event(client, owner, "도예 수업", at, inquiry=inquiry)
        device = _device(client, owner)
        submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status()
        (shown,) = offered(client, owner)
        assert "inquiry_needed" not in shown
        if change == "deleted":
            gone = client.delete(uri, headers=owner, params={"revision": saved["revision"]})
            assert gone.status_code == 204
        else:
            moved = {"window": period(at + timedelta(hours=20))}
            moved = plan | moved | {"expected_revision": saved["revision"]}
            client.put(uri, headers=owner, json=moved).raise_for_status()
        api[1].extend([reads("도예 수업", starts=at), judges()])
        late = submit(client, owner, _notice(device, f"[알림톡] {spoken(at)} 도예 수업 안내"))
        assert late.raise_for_status().json()["proposal_ids"] == [] and api[1] == []
        assert offered(client, owner) == []


@pytest.mark.parametrize(
    ("change", "unrelated"), [("moved", True), ("rewritten", True), ("rewritten", False)]
)
def test_a_visit_put_back_at_the_same_time_is_still_offered(proxy, live, api, change, unrelated):
    """잠깐 옮겼다가 되돌리거나, 지웠다가 같은 시각으로 다시 적었다. 여전히 겹치니 도울 일이 남아 있다."""
    at, due = soon(3), soon(24 * 9)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        uri, plan, saved = put_event(client, owner, "도예 수업", at)
        device = _device(client, owner)
        api[1].append(reads("도예 수업", starts=at))
        body = _notice(device, f"{spoken(at)} 도예 수업 예약입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        if change == "moved":
            away = {"window": period(at + timedelta(hours=20))}
            away = plan | away | {"expected_revision": saved["revision"]}
            saved = client.put(uri, headers=owner, json=away).raise_for_status().json()
        else:
            gone = client.delete(uri, headers=owner, params={"revision": saved["revision"]})
            assert gone.status_code == 204
        assert offered(client, owner) == []
        if unrelated:
            # 그사이 온 다른 알림은 이 예약이 해결됐다는 근거가 아니다.
            api[1].append(reads("도서 반납", deadline=due))
            other = _notice(device, f"도서 반납은 {spoken(due)}까지입니다")
            submit(client, owner, other).raise_for_status()
        if change == "moved":
            back = plan | {"expected_revision": saved["revision"]}
            client.put(uri, headers=owner, json=back).raise_for_status()
        else:
            put_event(client, owner, "도예 수업", at)
        api[1].append(reads("도예 수업", starts=at))
        again = submit(client, owner, _notice(device, f"[알림톡] {spoken(at)} 도예 수업 안내"))
        told = again.raise_for_status().json()["proposal_ids"]
        # 다른 알림이 옛 제안을 닫았으면 새로 제안하고, 아니면 옛 제안이 그대로 남는다.
        (shown,) = offered(client, owner)
        assert told == ([shown["proposal_id"]] if unrelated else [])
        assert (shown["proposal_id"] == pid) is not unrelated
        assert shown["inquiry_needed"]["ends_at"] is False and api[1] == []


@pytest.mark.parametrize("expired", [False, True])
def test_only_an_all_day_entry_is_asked_about_before_telling(proxy, live, api, expired):
    """종일 일정의 충돌을 확인하지 못해도 이후 새로 생긴 확실한 충돌은 알린다."""
    sent, replies = api
    at = soon(3)
    midnight = at.astimezone(SEOUL).replace(hour=0, minute=0)
    whole_day = {"start": midnight.isoformat(), "end": (midnight + timedelta(days=1)).isoformat()}
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "엄마 생일", at, window=whole_day)
        late = inquiry_at(midnight + timedelta(days=1, hours=2))
        put_event(client, owner, "도예 수업", at, inquiry=late)
        device = _device(client, owner)
        if expired:
            replies.append({"status_code": 401, "json": {"error": {"message": "expired"}}})
        else:
            answer = [{"number": 1, "same": "no", "busy": "no"}]
            asked = call("Reading", steering=False, mine="yes", minutes=None, events=answer)
            replies.append(response(asked))
        first = submit(client, owner, _notice(device, "도예 수업 안내"))
        assert first.status_code == 202 and first.json()["proposal_ids"] == []
        review(client)
        assert offered(client, owner) == [] and len(sent) == 1
        # 팀 약속이 생기면 묻지 않고 그 약속과 겹친다고 알린다.
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        again = submit(client, owner, _notice(device, "도예 수업 알림")).raise_for_status().json()
        (shown,) = offered(client, owner)
        assert again["proposal_ids"] == [shown["proposal_id"]]
        assert "발표 준비" in shown["message"] and len(sent) == 1


@pytest.mark.parametrize("renew_before_failure", [False, True])
def test_an_unanswered_all_day_entry_ends_the_review(
    proxy, live, api, monkeypatch, renew_before_failure
):
    """문의처를 등록한 예약도 이미 전송한 판단은 재확인과 중복 접수 때 다시 묻지 않는다."""
    at = soon(3)
    midnight = at.astimezone(SEOUL).replace(hour=0, minute=0)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "엄마 생일", at, window=period(midnight, 24))
        late = inquiry_at(midnight + timedelta(days=1, hours=2))
        _, plan, saved = put_event(client, owner, "도예 수업", at, inquiry=late)
        api[1].append({"status_code": 401, "json": {"error": {"message": "expired"}}})
        body = _notice(_device(client, owner), "도예 수업 안내")
        store = client.app_state["booking"].store
        with monkeypatch.context() as blocked:
            if renew_before_failure:
                accept = booking.Booking._accept
                plan["inquiry"]["phone_number"] = "020000001"
                change = AgendaWrite.model_validate(plan | {"expected_revision": saved["revision"]})

                async def edited(service, scope, *args):
                    receipts = await accept(service, scope, *args)
                    agenda = booking.Agenda(service.storage.store, scope)
                    await agenda.put(UUID(saved["event_id"]), change)
                    return receipts

                blocked.setattr(booking.Booking, "_accept", edited)
                close = Mock(side_effect=sa.exc.OperationalError("close", {}, Exception()))
                blocked.setattr(store, "reviewed", close)
            received = submit(client, owner, body).raise_for_status().json()
            if renew_before_failure:
                close.assert_called_once()
                assert str(close.call_args.args[1].revision) != saved["revision"]
        review(client)
        assert submit(client, owner, body).raise_for_status().json() == received
        assert len(api[0]) == 1 and not offered(client, owner)
        (scope,) = live[0].owners
        (closed,) = store.receive(scope, UUID(received["event_id"]))
        assert closed.review_at is None


@pytest.mark.parametrize("halfway", [False, True])
def test_an_answered_all_day_clash_is_not_judged_again(proxy, live, api, monkeypatch, halfway):
    """종일 여행과 겹칠 수 있다는 제안에 문의처를 적었다. 모델이 멈췄거나 답이 바뀌어도 그대로 잇는다."""
    at, expire = soon(3), BookingStore.expire_proposal
    midnight = at.astimezone(SEOUL).replace(hour=0, minute=0)
    broken = iter([halfway])

    def once(store, *args):
        if next(broken, False):
            raise sa.exc.OperationalError("stop", {}, Exception())
        return expire(store, *args)

    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "가족 여행", at, window=period(midnight, 24))
        busy = [{"number": 1, "same": "no", "busy": "yes"}]
        asked = call("Reading", steering=False, mine="yes", minutes=60, events=busy)
        api[1].extend([reads("도예 수업", starts=at), response(asked)])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        ends = (at + timedelta(minutes=50)).isoformat()
        filled = contact(period(midnight + timedelta(days=1, hours=10)), ends_at=ends)
        uri = f"/api/proposals/{pid}"
        monkeypatch.setattr(BookingStore, "expire_proposal", once)
        if halfway:
            assert client.put(uri, headers=owner, json=filled).status_code == 503
            review(client)
        ready = client.put(uri, headers=owner, json=filled)
        assert ready.status_code == 200, ready.text
        (shown,) = offered(client, owner)
        assert shown["proposal_id"] == ready.json()["proposal_id"] != pid
        assert shown["message"].endswith("도예 수업이 가족 여행과 겹칠 수 있어요.")
        assert len(api[0]) == 2


def test_one_visit_keeps_one_offer_until_its_conflict_is_gone(proxy, live, api):
    """앞 제안의 회의보다 먼저 시작하는 일정이 또 겹쳤다. 옮길 예약은 하나이므로 또 알리지 않는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        uri, _, meeting = put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        device = _device(client, owner)
        first = submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status().json()
        (pid,) = first["proposal_ids"]
        put_event(client, owner, "면담", at - timedelta(minutes=30))
        again = submit(client, owner, _notice(device, "도예 수업 알림")).raise_for_status().json()
        assert again["proposal_ids"] == []
        assert [item["proposal_id"] for item in offered(client, owner)] == [pid]
        # 회의를 지워 앞의 충돌이 사라졌으면 남은 면담과 겹친다고 알린다.
        client.delete(uri, headers=owner, params={"revision": meeting["revision"]})
        later = submit(client, owner, _notice(device, "도예 수업 소식")).raise_for_status().json()
        (shown,) = offered(client, owner)
        assert later["proposal_ids"] == [shown["proposal_id"]] and "면담" in shown["message"]


def test_a_meeting_edited_while_it_still_overlaps_is_told_again(proxy, live, api):
    """회의 이름만 바꿔도 숨지만, 다음 문자에서 새 이름으로 다시 알린다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        uri, plan, meeting = put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        device, text = _device(client, owner), f"{spoken(at)} 도예 수업"
        api[1].extend([reads("도예 수업", starts=at), judges()])
        submit(client, owner, _notice(device, text)).raise_for_status()
        renamed = plan | {"title": "발표 연습", "expected_revision": meeting["revision"]}
        client.put(uri, headers=owner, json=renamed).raise_for_status()
        api[1].extend([reads("도예 수업", starts=at), judges()])
        submit(client, owner, _notice(device, text + " 안내")).raise_for_status()
        (shown,) = offered(client, owner)
        assert "발표 연습" in shown["message"]


def test_an_unanswered_question_is_not_resent_on_review(proxy, live, api):
    """알림은 읽었지만 겹치는지 확인되지 않았다. 접수만 성공하고 같은 판단은 다시 보내지 않는다."""
    sent, replies = api
    at = soon(3)
    expired = {"status_code": 401, "json": {"error": {"message": "expired"}}}
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        # 예약의 길이를 알아야 겹치는지 정할 수 있다.
        put_event(client, owner, "발표 준비", at + timedelta(hours=1))
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        replies.extend([reads("도예 수업", starts=at), expired])
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []

        long = call("Reading", steering=False, mine="yes", minutes=120, events=[])
        replies.append(response(long))
        asked = len(sent)
        client.portal.call(client.app_state["booking"].review_due)
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        assert not offered(client, owner) and len(sent) == asked == 2


def test_a_long_trip_in_the_calendar_is_compared_to_its_end(proxy, live, api):
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        trip = {"start": at.isoformat(), "end": (at + timedelta(days=3)).isoformat()}
        put_event(client, owner, "가상 여행", at, window=trip)
        replies.append(reads("가상 여행", starts=at))
        body = _notice(_device(client, owner), f"{spoken(at)} 가상 여행 출발")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []

        async def due():
            return client.app_state["booking"].store.due()

        # 겹치는 것이 없다고 확인했으므로 다시 보지 않는다.
        (scope,) = live[0].owners
        assert [item for owned, item in client.portal.call(due) if owned == scope] == []
        assert len(sent) == 1


def test_a_message_that_need_not_be_read_never_reaches_the_model(proxy, live, api):
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        for text in ("잘 지내?", "[Web발신] 인증번호 123456을 오늘 15:00까지 입력하세요"):
            assert submit(client, owner, _notice(device, text)).json()["proposal_ids"] == []
    assert api[0] == []


def test_the_user_adds_a_contact_and_the_inquiry_can_start(proxy, live, api, monkeypatch):
    sink, kat = live
    sent, replies = api
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    at = soon(3)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        other = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        replies.extend([reads("도예 수업", starts=at), judges()])
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        needed = offered(client, owner)[0]["inquiry_needed"]
        assert needed["subject"] == "도예 수업" and needed["ends_at"] is True
        assert datetime.fromisoformat(needed["starts_at"]) == at and needed["deadline"] is None

        # 하나라도 맞지 않으면 일정을 만들지 않는다.
        uri = f"/api/proposals/{pid}"
        free, ends = period(at + timedelta(hours=3)), (at + timedelta(minutes=50)).isoformat()
        good = contact(free, ends_at=ends)
        assert client.put(uri, json=good).status_code == 401
        assert client.put(uri, headers=other, json=good).status_code == 404
        assert client.put(uri, headers=owner, json=contact(free)).status_code == 422
        early = contact(free, ends_at=at.isoformat())
        assert client.put(uri, headers=owner, json=early).status_code == 422
        busy = contact(period(at - timedelta(minutes=5), 0.5), ends_at=ends)
        assert client.put(uri, headers=owner, json=busy).status_code == 422
        # 다른 일정과 겹치지 않아도, 옮길 예약 자신의 시간으로는 옮길 수 없다.
        long = (at + timedelta(hours=4)).isoformat()
        same = contact(period(at + timedelta(hours=2)), ends_at=long)
        assert client.put(uri, headers=owner, json=same).status_code == 422
        month = contact(free, ends_at=(at + timedelta(days=30)).isoformat())
        assert client.put(uri, headers=owner, json=month).status_code == 422
        wrong = contact(free, ends_at=ends)
        wrong["inquiry"]["phone_number"] = "번호 없음"
        refused = client.put(uri, headers=owner, json=wrong)
        assert refused.status_code == 422 and "번호 없음" not in refused.text
        # 형식 검사에서 거절할 때도 보낸 번호를 응답에 싣지 않는다.
        broken = contact(period(at + timedelta(hours=5)), free, ends_at=ends)
        refused = client.put(uri, headers=owner, json=broken)
        assert refused.status_code == 422 and NUMBER not in refused.text
        assert set(plans(client, owner)) == {"발표 준비"}

        ready = client.put(uri, headers=owner, json=good)
        assert ready.status_code == 200, ready.text
        new = ready.json()["proposal_id"]
        assert new != pid and ready.json()["kind"] == "schedule_conflict"
        (shown,) = offered(client, owner)
        assert shown["proposal_id"] == new and "inquiry_needed" not in shown
        assert client.get(uri, headers=owner).status_code == 409
        saved = plans(client, owner)["도예 수업"]
        assert datetime.fromisoformat(saved["window"]["start"]) == at
        assert saved["inquiry"]["phone_number"] == NUMBER

        # 응답을 잃고 다시 보내도 같은 제안이고, 다른 내용으로 바꿔치기할 수 없다.
        assert client.put(uri, headers=owner, json=good).json() == ready.json()
        changed = contact(period(at + timedelta(hours=5)), ends_at=ends)
        assert client.put(uri, headers=owner, json=changed).status_code == 409
        assert plans(client, owner)["도예 수업"] == saved
        # 사용자가 보고 있는 화면에서 만든 제안은 푸시로 또 알리지 않는다.
        client.portal.call(client.app_state["booking"].outbox._flush)
        assert ("proposal", new) not in sink.messages
        # 같은 예약을 다른 문자가 알려도 새로 제안하지 않는다.
        again = _notice(body["device_id"], f"{spoken(at)} 수업 안내")
        replies.append(reads("도예 수업", starts=at))
        submit(client, owner, again).raise_for_status()
        assert [item["proposal_id"] for item in offered(client, owner)] == [new]

        check = client.post(
            f"/api/proposals/{new}/check", headers=owner, json={"request_id": str(uuid4())}
        )
        assert check.status_code == 202, check.text
        path = "/api/runs/" + check.json()["run_id"]
        waiting = wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        view = waiting["booking_state"]["current"]
        assert view["approval"]["destination"] == "시험 공방 · 끝 0000" and not kat.events
        decision = {
            "approval_id": view["approval"]["approval_id"],
            "approve": True,
            "option_id": "inquire_only",
        }
        client.post(path + "/decision", headers=owner, json=decision).raise_for_status()
        client.portal.call(until, lambda: len(kat.dials) == 1)
        assert kat.dials[0]["destination"] == NUMBER
        assert NUMBER not in json.dumps(sent, ensure_ascii=False)


def test_a_visit_that_turns_out_not_to_overlap_is_closed(proxy, live, api):
    replies = api[1]
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        # 길이를 짐작해 겹칠 수 있다고 알렸다.
        uri, plan, meeting = put_event(client, owner, "발표 준비", at + timedelta(hours=1))
        long = call("Reading", steering=False, mine="yes", minutes=120, events=[])
        replies.extend([reads("도예 수업", starts=at), response(long)])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        ends = (at + timedelta(minutes=50)).isoformat()
        filled = contact(period(at + timedelta(hours=5)), ends_at=ends)
        for _ in range(2):
            closed = client.put(f"/api/proposals/{pid}", headers=owner, json=filled)
            assert closed.status_code == 409 and "겹치지 않아" in closed.text
            assert offered(client, owner) == []
        # 나중에 회의가 옮겨져 정말 겹치면 다시 알린다.
        moved = plan | {
            "window": period(at + timedelta(minutes=30)),
            "expected_revision": meeting["revision"],
        }
        client.put(uri, headers=owner, json=moved).raise_for_status()
        later = submit(client, owner, _notice(body["device_id"], "도예 수업 안내"))
        assert len(later.raise_for_status().json()["proposal_ids"]) == 1


def test_a_plan_already_in_the_calendar_gets_the_contact(proxy, live, api):
    replies = api[1]
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        _, _, plan = put_event(client, owner, "도예", at)
        replies.append(reads("도예 수업", starts=at))
        body = _notice(_device(client, owner), f"{spoken(at)} 수업 안내")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert offered(client, owner)[0]["inquiry_needed"]["ends_at"] is False
        ready = client.put(
            f"/api/proposals/{pid}", headers=owner, json=contact(period(at + timedelta(hours=3)))
        )
        assert ready.status_code == 200, ready.text
        saved = plans(client, owner)
        assert set(saved) == {"발표 준비", "도예"}
        assert saved["도예"]["event_id"] == plan["event_id"]
        assert saved["도예"]["window"] == plan["window"] and saved["도예"]["inquiry"]


@pytest.mark.parametrize("precise_notice", [True, False])
def test_contact_obeys_the_earlier_deadline_without_changing_the_calendar(
    proxy, live, api, precise_notice
):
    early = datetime.now(SEOUL).replace(hour=18, minute=0, second=0, microsecond=0)
    if early <= datetime.now(SEOUL) + timedelta(hours=2):
        early += timedelta(days=1)
    rough = early.replace(hour=23, minute=59)
    old, told = (rough, early) if precise_notice else (early, rough)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        original = {"title": "건강검진", "deadline": old.isoformat()}
        uri = f"/api/calendar/events/{uuid4()}"
        saved = client.put(uri, headers=owner, json=original).raise_for_status().json()
        api[1].extend([reads("건강검진", deadline=told), judges()])
        body = _notice(_device(client, owner), f"건강검진은 {spoken(told)}까지입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        needed = offered(client, owner)[0]["inquiry_needed"]
        assert datetime.fromisoformat(needed["deadline"]) == early
        too_late = contact(period(early + timedelta(hours=1)))
        result = client.put(f"/api/proposals/{pid}", headers=owner, json=too_late)
        assert result.status_code == 422
        assert plans(client, owner)["건강검진"] == saved


@pytest.mark.parametrize("existing", [False, True])
def test_contact_rolls_back_when_the_last_window_starts_during_save(
    proxy, live, api, monkeypatch, existing
):
    at, preferred = soon(3), soon(1)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        fields = {}
        if existing:
            put_event(client, owner, "도예 수업", at)
        else:
            fields["ends_at"] = (at + timedelta(minutes=40)).isoformat()
        before = plans(client, owner)
        api[1].extend([reads("도예 수업", starts=at), judges()])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        put = booking.Agenda.put

        uri = f"/api/proposals/{pid}"
        # 재시도 때는 제안 평가와 일정 조회가 다시 같은 시계를 써야 한다.
        with monkeypatch.context() as clock:

            async def crossing(agenda, *args, **kwargs):
                saved = await put(agenda, *args, **kwargs)
                clock.setattr(booking, "now", lambda: preferred)
                return saved

            clock.setattr(booking, "now", lambda: preferred - timedelta(milliseconds=1))
            clock.setattr(booking.Agenda, "put", crossing)
            result = client.put(uri, headers=owner, json=contact(period(preferred), **fields))
        assert result.status_code == 422
        assert plans(client, owner) == before
        retry = contact(period(at + timedelta(hours=3)), **fields)
        assert client.put(uri, headers=owner, json=retry).status_code == 200
        assert plans(client, owner)["도예 수업"]["inquiry"]["phone_number"] == NUMBER
        assert not live[1].events


@pytest.mark.parametrize("kind", ["conflict", "deadline"])
def test_a_number_we_may_not_call_is_refused_before_it_is_saved(
    proxy, live, api, monkeypatch, kind
):
    """저장한 뒤에는 번호를 고칠 화면이 없다. 전화할 수 없는 번호면 같은 화면에서 다시 적게 한다."""
    kat, replies = live[1], api[1]
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", NUMBER)
    at = soon(8)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        if kind == "conflict":
            put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
            replies.extend([reads("도예 수업", starts=at), judges()])
            text = f"{spoken(at)} 도예 수업 예약입니다"
            slot, fields = at + timedelta(hours=3), {"ends_at": period(at)["end"]}
        else:
            replies.extend([reads("건강검진", deadline=at), judges()])
            text = f"건강검진은 {spoken(at)}까지입니다"
            slot, fields = at - timedelta(hours=4), {}
        body = _notice(_device(client, owner), text)
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        before, shown = plans(client, owner), offered(client, owner)
        uri, filled = f"/api/proposals/{pid}", contact(period(slot), **fields)
        typo = filled | {"inquiry": filled["inquiry"] | {"phone_number": "02-000-0001"}}
        refused = client.put(uri, headers=owner, json=typo)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"].startswith("지금은 이 번호로 전화할 수 없어요.")
        assert "0001" not in refused.text
        assert plans(client, owner) == before and offered(client, owner) == shown
        assert shown[0]["proposal_id"] == pid and shown[0]["inquiry_needed"]

        ready = client.put(uri, headers=owner, json=filled).raise_for_status().json()
        check = client.post(
            f"/api/proposals/{ready['proposal_id']}/check",
            headers=owner,
            json={"request_id": str(uuid4())},
        )
        path = "/api/runs/" + check.raise_for_status().json()["run_id"]
        wait_for_run(client, path, "waiting_approval", headers=owner, timeout=20)
        assert not kat.events


def test_a_deadline_gets_a_contact(proxy, live, api):
    replies = api[1]
    # 자정 바로 앞에서 시험해도 마감이 하루 안에 있다.
    due = soon(8)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        replies.extend([reads("건강검진", deadline=due), judges()])
        body = _notice(_device(client, owner), f"건강검진은 {spoken(due)}까지입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        uri = f"/api/proposals/{pid}"
        late = contact(period(due + timedelta(hours=1)))
        assert client.put(uri, headers=owner, json=late).status_code == 422
        assert plans(client, owner) == {}
        ready = client.put(uri, headers=owner, json=contact(period(due - timedelta(hours=4))))
        assert ready.status_code == 200, ready.text
        assert ready.json()["kind"] == "deadline_approaching"
        saved = plans(client, owner)["건강검진"]
        assert saved["window"] is None and datetime.fromisoformat(saved["deadline"]) == due
