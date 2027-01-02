"""문의처를 등록하지 않은 알림의 예약 감지·취소·이동과 선호 시간대 재안내 시험."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.integration.notice_times import SEOUL
from app.interaction import booking

from .api_helpers import issue, shared_client
from .test_booking_inquiries import _device, _notice
from .test_booking_inquiries import live as live
from .test_notice_proposals import (
    ANDROID,
    booked,
    contact,
    hear_booking,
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
    submit_before_calendar,
    tomorrow,
)

pytestmark = pytest.mark.runtime_db


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("booked_first", [False, True])
@pytest.mark.parametrize("way", ["text", "registered", "android"])
def test_a_booking_told_by_a_message_quiets_the_far_deadline(
    proxy, live, api, monkeypatch, way, booked_first, cancelled
):
    """확정 문자를 읽었으면 다녀온 뒤에도 그 마감을 재촉하지 않는다. 날짜 없이 취소만 알려도 다시 챙긴다."""
    clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = (clock + timedelta(days=6)).replace(second=0)
    visit = due - timedelta(days=3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        deadline = f"건강검진 기한은 {spoken(due)}까지입니다", reads("건강검진", deadline=due)
        reservation = booked(visit), reads("건강검진", starts=visit)
        if way == "registered":
            fields = {"window": None, "deadline": due.isoformat()}
            fields["inquiry"] = inquiry_at(due - timedelta(hours=3))
            put_event(client, owner, "건강검진", due, **fields)
            deadline = deadline[0], None
        elif way == "android":
            deadline, reservation = (
                (f"건강검진 {kind} {at.astimezone(SEOUL):%Y-%m-%d %H:%M}", None)
                for kind, at in (("마감", due), ("예약", visit))
            )
        told = [reservation, deadline] if booked_first else [deadline, reservation]
        for text, answer in told + [("건강검진 예약이 취소되었습니다", None)] * cancelled:
            api[1].extend([answer] * (answer is not None))
            body = _notice(device, text)
            if way == "android" and "취소" not in text:
                body["source"] = "hearts-android-v1.messages"
            assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
            assert api[1] == []
        clock = due - timedelta(hours=5)
        # 처음 안내와 취소를 알린 글의 접수를 모두 다시 보지만 제안은 하나다.
        api[1].extend([judges()] * (2 * cancelled * (way != "registered")))
        review(client)
        assert len(offered(client, owner)) == cancelled and api[1] == []


def test_a_booking_moved_past_the_deadline_does_not_quiet_it(proxy, live, api, monkeypatch):
    """마감 전으로 잡았던 예약을 병원이 마감 뒤로 옮겼다. 마지막에 알린 때를 보고 마감 전날에 알린다."""
    clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = (clock + timedelta(days=6)).replace(second=0)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        api[1].append(reads("건강검진", deadline=due))
        text = f"건강검진 기한은 {spoken(due)}까지입니다"
        submit(client, owner, _notice(device, text)).raise_for_status()
        for visit in (due - timedelta(days=3), due + timedelta(days=3)):
            clock += timedelta(minutes=1)
            api[1].append(reads("건강검진", starts=visit))
            submit(client, owner, _notice(device, booked(visit))).raise_for_status()
        clock = due - timedelta(hours=5)
        # 처음 안내와, 마감 뒤로 옮겼다는 글이 다시 남긴 마감을 모두 보지만 제안은 하나다.
        api[1].extend([judges(), judges()])
        review(client)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching" and api[1] == []


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize(
    ("text", "answer"),
    [
        # 말로는 끝맺지 않아 모델이 취소로 읽는다.
        ("[가상병원] 병원 사정으로 {visit} 건강검진 예약을 취소합니다", "cancelled"),
        ("[가상병원] {visit} 건강검진 예약 취소 안내", "cancelled"),
        ("[가상병원] {day} 예약이 취소되었습니다", "cancelled"),
        # 때가 없어 모델에 보내지 않는다.
        ("건강검진 예약을 취소합니다", None),
        ("[가상병원] 고객님의 예약이 취소되었습니다", None),
        ("건강검진 예약이 변경되었습니다. 앱에서 확인하세요", None),
        # 옮긴 날만 적혀 있어 시작하는 때를 읽지 못한다.
        ("건강검진 예약이 {later}로 변경되었습니다", "unread"),
        ("건강검진 예약이 {later}로 확정되었습니다", "unread"),
        ("[가상병원] 고객님의 예약이 {later}로 변경되었습니다", "unread"),
        ("건강검진이 {moved}로 변경되었습니다", "건강검진"),
        ("[가상병원] 고객님의 예약이 {moved}로 변경되었습니다", "병원 예약"),
    ],
)
def test_a_lost_booking_brings_the_far_deadline_back(
    proxy, live, api, monkeypatch, text, answer, registered
):
    """확정 문자로 안 예약이 취소되거나 마감 뒤로 옮겨졌다. 어떻게 적혀 있어도 마감 전날에 한 번 알린다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(18) + timedelta(days=5)
    visit, moved = due - timedelta(days=3), due + timedelta(days=9)
    days = {name: f"{at.month}월 {at.day}일" for name, at in (("day", visit), ("later", moved))}
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = hear_booking(client, api, owner, due, visit, registered)
        if registered:
            put_event(client, owner, "건강검진", visit)  # 일정에는 옛 방문이 남아 있다.
        clock += timedelta(minutes=1)
        if answer == "cancelled":
            api[1].append(reads("건강검진", starts=visit, cancelled=True))
        elif answer:
            starts = None if answer == "unread" else moved
            api[1].append(reads("병원 예약" if answer == "unread" else answer, starts=starts))
        body = _notice(device, text.format(visit=spoken(visit), moved=spoken(moved), **days))
        submit(client, owner, body).raise_for_status()
        assert offered(client, owner) == [] and api[1] == []
        clock = due - timedelta(hours=26)
        api[1].extend([judges(), judges()])
        review(client)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching"
        assert ("inquiry_needed" in shown) is not registered


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize(
    ("text", "subject", "moved"),
    [
        ("건강검진이 {at}로 변경되었습니다", "건강검진", -1),
        ("커트 예약이 {at}로 변경되었습니다", "커트 예약", 9),
        ("커트 예약이 {day}로 변경되었습니다", None, 9),
        ("건강검진 장소가 변경되었습니다. 앱에서 확인하세요", None, None),
    ],
)
def test_a_booking_still_before_the_deadline_stays_quiet(
    proxy, live, api, monkeypatch, text, subject, moved, registered
):
    """마감 전의 다른 날로 옮겼거나 다른 예약의 소식이다. 갈 날이 있으므로 재촉하지 않는다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(18) + timedelta(days=5)
    at = due + timedelta(days=moved or 0)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = hear_booking(client, api, owner, due, due - timedelta(days=3), registered)
        clock += timedelta(minutes=1)
        if moved:
            api[1].append(reads(subject or "커트 예약", starts=at if subject else None))
        body = _notice(device, text.format(at=spoken(at), day=f"{at.month}월 {at.day}일"))
        submit(client, owner, body).raise_for_status()
        assert api[1] == []
        clock = due - timedelta(hours=26)
        review(client)
        assert offered(client, owner) == []


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize(
    ("text", "subject"),
    [
        ("건강검진 예약이 {at}으로 확정되었습니다", "건강검진"),
        ("[가상병원] 고객님의 예약이 {at}로 변경되었습니다", "병원 예약"),
        (ANDROID, None),
    ],
)
def test_a_booking_moved_on_the_day_before_brings_the_deadline_back(
    proxy, live, api, monkeypatch, text, subject, registered
):
    """마감 전날 아침에는 갈 날이 있어 조용했다. 그날 병원이 예약을 마감 뒤로 옮겼다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(18) + timedelta(days=5)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = hear_booking(client, api, owner, due, due - timedelta(hours=2), registered)
        clock = due - timedelta(hours=26)
        review(client)
        assert offered(client, owner) == []
        clock += timedelta(hours=3)
        moved = due + timedelta(days=9)
        if subject:
            api[1].append(reads(subject, starts=moved))
        api[1].extend([judges(), judges()])
        body = _notice(device, text.format(at=spoken(moved), when=f"{moved:%Y-%m-%d %H:%M}"))
        if text == ANDROID:
            body["source"] = "hearts-android-v1.messages"
        submit(client, owner, body).raise_for_status()
        review(client)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching"


def test_a_cancellation_without_a_name_brings_back_every_deadline_it_may_mean(
    proxy, live, api, monkeypatch
):
    """예약 두 건을 들어 둔 채 마감 전날을 조용히 넘겼다. 어느 예약인지 적지 않고 취소를 알리면 둘 다 알린다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(18) + timedelta(days=5)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        for subject in ("건강검진", "정기 점검"):
            visit = due - timedelta(hours=2)
            device = hear_booking(client, api, owner, due, visit, True, subject)
        clock = due - timedelta(hours=26)
        review(client)
        assert offered(client, owner) == []
        clock += timedelta(hours=3)
        body = _notice(device, "[가상병원] 고객님의 예약이 취소되었습니다")
        submit(client, owner, body).raise_for_status()
        review(client)
        assert len(offered(client, owner)) == 2 and api[1] == []


@pytest.mark.parametrize("android", [False, True])
@pytest.mark.parametrize("registered", [False, True])
def test_an_offer_closed_by_a_booking_returns_when_it_moves_past_the_deadline(
    proxy, live, api, registered, android
):
    due, visit = tomorrow(23, 59), tomorrow(18)
    moved = visit + timedelta(days=9)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        api[1].extend([reads("건강검진", deadline=due), judges()])
        body = _notice(device, f"건강검진 마감은 {spoken(due)}까지입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        if registered:
            filled = contact(period(tomorrow(10), 2), period(tomorrow(14), 2))
            client.put(f"/api/proposals/{pid}", headers=owner, json=filled).raise_for_status()
        api[1].append(reads("건강검진", starts=visit))
        submit(client, owner, _notice(device, booked(visit))).raise_for_status()
        assert offered(client, owner) == [] and api[1] == []
        body = _notice(device, f"건강검진 예약이 {spoken(moved)}로 변경되었습니다")
        if android:
            body["excerpt"] = ANDROID.format(when=f"{moved:%Y-%m-%d %H:%M}")
            body["source"] = "hearts-android-v1.messages"
        api[1].extend([reads("건강검진", starts=moved)] * (not android) + [judges()])
        submit(client, owner, body).raise_for_status()
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching"
        assert ("inquiry_needed" in shown) is not registered


@pytest.mark.parametrize("registered", [False, True])
def test_a_told_booking_moved_in_the_calendar_does_not_quiet_the_deadline(
    proxy, live, api, monkeypatch, registered
):
    """확정 문자로 안 예약을 본인이 마감 뒤로 옮겨 일정에 적었다. 글보다 일정을 따른다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(18) + timedelta(days=5)
    visit = due - timedelta(days=3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        hear_booking(client, api, owner, due, visit, registered)
        uri, plan, saved = put_event(client, owner, "건강검진", visit)
        change = plan | {
            "window": period(due + timedelta(days=9)),
            "expected_revision": saved["revision"],
        }
        client.put(uri, headers=owner, json=change).raise_for_status()
        clock = due - timedelta(hours=26)
        api[1].extend([judges()] * (not registered))
        review(client)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching" and api[1] == []


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize(
    ("cancel", "answer"),
    [
        ("건강검진 예약이 취소되었습니다. {due}까지 다시 예약하세요", "deadline"),
        ("건강검진 예약이 취소되었습니다", None),
        # 병원 이름만 적힌 글은 방문한 날짜와 시각으로 어느 예약인지 안다.
        ("[가상병원] {visit} 예약이 취소되었습니다", "cancelled"),
    ],
)
def test_a_told_booking_ends_the_offer_until_it_is_cancelled(
    proxy, live, api, cancel, answer, repeated, registered
):
    """확정 문자를 받으면 제안을 내리고 같은 마감 안내에도 조용하다. 취소됐다고 하면 다시 돕는다."""
    due, visit = tomorrow(23, 59), tomorrow(18)
    text = f"건강검진 마감은 {spoken(due)}까지입니다"
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        api[1].extend([reads("건강검진", deadline=due), judges()])
        (pid,) = submit(client, owner, _notice(device, text)).json()["proposal_ids"]
        if registered:
            filled = contact(period(tomorrow(10), 2), period(tomorrow(14), 2))
            client.put(f"/api/proposals/{pid}", headers=owner, json=filled).raise_for_status()
        assert len(offered(client, owner)) == 1

        def silent(text, *answers):
            api[1].extend(answers)
            found = submit(client, owner, _notice(device, text)).raise_for_status().json()
            assert found["proposal_ids"] == [] and offered(client, owner) == [] and api[1] == []

        silent(booked(visit), reads("건강검진", starts=visit))
        if repeated:
            silent(text, *[reads("건강검진", deadline=due)] * (not registered))
        if answer == "deadline":
            api[1].append(reads("건강검진", deadline=due))
        elif answer == "cancelled":
            api[1].append(reads("건강검진", starts=visit, cancelled=True))
        api[1].extend([judges()] * (not registered))
        body = _notice(device, cancel.format(due=spoken(due), visit=spoken(visit)))
        submit(client, owner, body).raise_for_status()
        (shown,) = offered(client, owner)
        assert ("inquiry_needed" in shown) is not registered and api[1] == []


@pytest.mark.parametrize(
    ("text", "subject"),
    [
        ("치과 예약이 {at}으로 확정되었습니다", "치과 예약"),
        ("건강검진 결과 상담 예약이 {at}으로 확정되었습니다", "건강검진 결과 상담"),
        # 접수가 시작되는 때이지 가기로 한 때가 아니다.
        ("건강검진 접수가 {at}에 시작됩니다", "건강검진"),
    ],
)
def test_another_booking_does_not_quiet_the_deadline(proxy, live, api, text, subject):
    due, at = tomorrow(23, 59), tomorrow(18)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        api[1].extend([reads("건강검진", deadline=due), judges()])
        body = _notice(device, f"건강검진 마감은 {spoken(due)}까지입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        api[1].append(reads(subject, starts=at))
        body = _notice(device, text.format(at=spoken(at)))
        submit(client, owner, body).raise_for_status()
        assert [item["proposal_id"] for item in offered(client, owner)] == [pid]


@pytest.mark.parametrize("registered", [False, True])
def test_a_visit_planned_after_the_offer_ends_it(proxy, live, api, registered):
    """제안을 받고 본인이 직접 예약했다. 문의처를 등록했어도 제안을 내리고, 같은 안내가 또 와도 조용하다."""
    due = tomorrow(23, 59)
    text = f"건강검진 마감은 {spoken(due)}까지입니다"
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        api[1].extend([reads("건강검진", deadline=due), judges()])
        (pid,) = submit(client, owner, _notice(device, text)).json()["proposal_ids"]
        uri = f"/api/proposals/{pid}"
        filled = contact(period(tomorrow(10), 2), period(tomorrow(14), 2))
        if registered:
            client.put(uri, headers=owner, json=filled).raise_for_status()
        assert len(offered(client, owner)) == 1
        put_event(client, owner, "건강검진", tomorrow(18))
        assert offered(client, owner) == []
        if not registered:
            assert client.put(uri, headers=owner, json=filled).status_code == 409
            api[1].append(reads("건강검진", deadline=due))
        again = submit(client, owner, _notice(device, text)).raise_for_status()
        assert again.json()["proposal_ids"] == [] and offered(client, owner) == []
        assert api[1] == []


@pytest.mark.parametrize("registered", [False, True])
def test_a_cancelled_visit_does_not_hide_the_deadline_with_a_contact(
    proxy, live, api, monkeypatch, registered
):
    """취소된 방문이 일정에 남아 있다. 문의처가 있어도 알리고, 답 없이 끝나면 다음 안내에서 다시 돕는다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(23, 59)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        put_event(client, owner, "건강검진", tomorrow(20))
        filled = contact(period(tomorrow(10)), period(tomorrow(21)))
        api[1].append(reads("건강검진", deadline=due))
        if registered:
            put_event(
                client, owner, "건강검진", due, window=None, deadline=due.isoformat(), **filled
            )
        else:
            api[1].append(judges())
        text = f"병원 사정으로 건강검진 예약이 취소되었습니다. {spoken(due)}까지 다시 예약하세요"
        (pid,) = submit(client, owner, _notice(device, text)).json()["proposal_ids"]
        if not registered:
            ready = client.put(f"/api/proposals/{pid}", headers=owner, json=filled)
            assert ready.status_code == 200, ready.text
        assert len(offered(client, owner)) == 1
        clock = tomorrow(18)
        assert offered(client, owner) == []
        body = _notice(device, f"건강검진 기한은 {spoken(due)}까지입니다")
        assert len(submit(client, owner, body).raise_for_status().json()["proposal_ids"]) == 1
        assert api[1] == []


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("planned", [True, False])
def test_a_visit_made_after_the_message_is_not_hurried_later(
    proxy, live, api, monkeypatch, planned, registered
):
    """마감이 먼 안내를 받은 뒤 스스로 예약해 다녀왔다. 마감 전날이 되어도 알리지 않는다."""
    clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = (clock + timedelta(days=6)).replace(second=0)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        if registered:
            fields = {"window": None, "deadline": due.isoformat()}
            fields["inquiry"] = inquiry_at(due - timedelta(hours=3))
            put_event(client, owner, "건강검진", due, **fields)
        else:
            api[1].append(reads("건강검진", deadline=due))
        body = _notice(_device(client, owner), f"건강검진 기한은 {spoken(due)}까지입니다")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        put_event(client, owner, "건강검진" if planned else "팀 회의", due - timedelta(days=3))
        clock = due - timedelta(hours=5)
        api[1].extend([judges()] * (not planned and not registered))
        client.portal.call(client.app_state["booking"].review_due)
        assert len(offered(client, owner)) == (0 if planned else 1)


@pytest.mark.parametrize("registered", [False, True])
def test_a_visit_moved_past_the_deadline_brings_it_back(proxy, live, api, monkeypatch, registered):
    """마감 전날에는 갈 날이 있어 조용했다. 그 방문을 마감 뒤로 옮기면 남은 마감을 알린다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = tomorrow(18) + timedelta(days=5)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        if registered:
            fields = {"window": None, "deadline": due.isoformat()}
            fields["inquiry"] = inquiry_at(due - timedelta(hours=1))
            put_event(client, owner, "건강검진", due, **fields)
        else:
            api[1].append(reads("건강검진", deadline=due))
        body = _notice(_device(client, owner), f"건강검진 기한은 {spoken(due)}까지입니다")
        submit(client, owner, body).raise_for_status()
        uri, plan, saved = put_event(client, owner, "건강검진", due - timedelta(hours=2))
        clock = due - timedelta(hours=26)
        for _ in range(2):
            review(client)
        assert offered(client, owner) == [] and api[1] == []
        moved = period(due + timedelta(days=3))
        change = plan | {"window": moved, "expected_revision": saved["revision"]}
        client.put(uri, headers=owner, json=change).raise_for_status()
        clock += timedelta(hours=3)
        api[1].extend([judges()] * (not registered))
        review(client)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching" and api[1] == []


@pytest.mark.parametrize("named", [True, False])
def test_a_plan_due_at_midnight_is_found_by_the_day_before(proxy, live, api, named):
    """'31일 자정까지'로 적어 둔 일이다. '31일까지'라는 글에도 문의처를 다시 묻지 않는다."""
    due = tomorrow(23, 59)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        midnight = (due + timedelta(minutes=1)).isoformat()
        fields = {"window": None, "deadline": midnight, "inquiry": inquiry_at(tomorrow(14))}
        put_event(client, owner, "건강검진", due, **fields)
        # 이름이 그대로 적혀 있지 않으면 모델이 읽은 이름으로 찾는다.
        text = f"건강검진은 {due.month}월 {due.day}일까지입니다"
        if not named:
            api[1].append(reads("건강검진", deadline=due))
            text = f"검진 기한은 {spoken(due)}까지입니다"
        submit(client, owner, _notice(_device(client, owner), text)).raise_for_status()
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching" and "inquiry_needed" not in shown
        assert len(api[0]) == (0 if named else 1)


def test_a_problem_in_progress_is_not_offered_again_from_the_text(proxy, live, api):
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        device, text = _device(client, owner), f"{spoken(at)} 도예 수업"
        first = submit(client, owner, _notice(device, text)).raise_for_status().json()
        (pid,) = map(UUID, first["proposal_ids"])
        (scope,) = live[0].owners

        async def take():
            service = client.app_state["booking"].proposals
            basis = await service.inspect(scope, pid)
            return await service.hold(scope, pid, basis.problem_ref, "accepted")

        assert client.portal.call(take) == "held"
        put_event(client, owner, "저녁 모임", at + timedelta(hours=5))
        api[1].append(reads("도예 수업", starts=at))
        again = submit(client, owner, _notice(device, text + " 안내")).raise_for_status().json()
        assert again["proposal_ids"] == [] and offered(client, owner) == []


@pytest.mark.parametrize("held", [False, True])
def test_a_taken_preferred_time_does_not_hide_the_visit_forever(proxy, live, api, held):
    """희망 시간 하나에 다른 일정이 생겨 제안이 숨었다. 맡긴 확인이 없으면 남은 시간으로 다시 돕는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        inquiry = inquiry_at(at + timedelta(hours=5))
        left = period(at + timedelta(hours=7))
        inquiry["windows"].append(left)
        put_event(client, owner, "도예 수업", at, inquiry=inquiry)
        device = _device(client, owner)
        first = submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status().json()
        (pid,) = map(UUID, first["proposal_ids"])
        service, (scope,) = client.app_state["booking"], live[0].owners

        async def take():
            basis = await service.proposals.inspect(scope, pid)
            return await service.proposals.hold(scope, pid, basis.problem_ref, "accepted")

        if held:
            assert client.portal.call(take) == "held"
        put_event(client, owner, "저녁 모임", at + timedelta(hours=5))
        assert offered(client, owner) == []
        again = submit(client, owner, _notice(device, "도예 수업 알림")).raise_for_status().json()
        still_open = [record.proposal.proposal_id for record in service.store.open_proposals(scope)]
        if held:
            # 확인이나 전화가 진행 중이면 그 제안을 닫지도, 또 제안하지도 않는다.
            assert again["proposal_ids"] == [] and still_open == [pid]
            return
        (new,) = map(UUID, again["proposal_ids"])
        assert new != pid and still_open == [new]
        assert [UUID(item["proposal_id"]) for item in offered(client, owner)] == [new]
        _, receipt = client.portal.call(service._row, scope, new)
        assert [slot.model_dump(mode="json") for slot in receipt.periods.windows] == [
            {key: value.replace("+00:00", "Z") for key, value in left.items()}
        ]
        assert not live[1].events and api[0] == []


@pytest.mark.parametrize("between", ["message", "review"])
def test_a_hidden_visit_comes_back_when_its_time_is_free_again(
    proxy, live, api, between, monkeypatch
):
    """희망 시간에 넣은 점심을 곧 지웠다. 그사이 다른 일을 판단했어도 제안이 그대로 돌아온다."""
    at, another = soon(3), soon(26)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "면담", another + timedelta(minutes=30))
        inquiry = inquiry_at(at + timedelta(hours=5))
        inquiry["windows"].append(period(at + timedelta(hours=7)))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry)
        device = _device(client, owner)
        first = submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status().json()
        other = _notice(device, f"{spoken(another)} 목공 수업 예약입니다")
        if between == "review":
            api[1].append(reads("목공 수업", starts=another))
            submit_before_calendar(client, owner, other, monkeypatch)
            assert len(api[0]) == 1
        uri, _, lunch = put_event(client, owner, "점심", at + timedelta(hours=5))
        assert offered(client, owner) == []
        if between == "message":
            api[1].extend([reads("목공 수업", starts=another), judges("no")])
            submit(client, owner, other).raise_for_status()
        else:
            api[1].append(judges("no"))
            client.portal.call(client.app_state["booking"].review_due)
        assert api[1] == [] and len(api[0]) == 2
        client.delete(uri, headers=owner, params={"revision": lunch["revision"]}).raise_for_status()
        assert [item["proposal_id"] for item in offered(client, owner)] == first["proposal_ids"]


@pytest.mark.parametrize("deadline", [False, True], ids=["visit", "deadline"])
def test_the_next_message_asks_for_new_times_when_all_are_taken(proxy, live, api, deadline):
    """희망 시간이 모두 차서 제안이 숨었다. 같은 일을 다시 알리면 적어 둔 시각으로 잇고 시간을 다시 묻는다."""
    at, due = soon(3), soon(8)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        fields = {"window": None, "deadline": due.isoformat()} if deadline else {}
        slot = at + timedelta(hours=2)
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(slot), **fields)
        device = _device(client, owner)
        first = submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status().json()
        put_event(client, owner, "저녁 모임", slot)
        assert offered(client, owner) == []
        if deadline:
            api[1].append(judges())
        again = submit(client, owner, _notice(device, "도예 수업 알림")).raise_for_status().json()
        (shown,) = offered(client, owner)
        assert again["proposal_ids"] == [shown["proposal_id"]] != first["proposal_ids"]
        assert shown["inquiry_needed"]["subject"] == "도예 수업"


def test_freeing_the_preferred_time_does_not_offer_the_same_visit_twice(proxy, live, api):
    """글로 먼저 알린 예약이다. 희망 시간이 비어 문의할 수 있게 되어도 푸시를 또 보내지 않는다."""
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        uri, _, busy = put_event(client, owner, "저녁 모임", at + timedelta(hours=5))
        device = _device(client, owner)
        first = submit(client, owner, _notice(device, "도예 수업 안내")).raise_for_status().json()
        # 희망 시간이 찼어도 기존 예약은 찾아서 새 시간만 묻는다.
        (shown,) = offered(client, owner)
        assert first["proposal_ids"] == [shown["proposal_id"]]
        assert shown["inquiry_needed"]["subject"] == "도예 수업"
        assert api[0] == []
        gone = client.delete(uri, headers=owner, params={"revision": busy["revision"]})
        assert gone.status_code == 204
        again = submit(client, owner, _notice(device, "도예 수업 알림")).raise_for_status().json()
        assert again["proposal_ids"] == []
        assert [p["proposal_id"] for p in offered(client, owner)] == first["proposal_ids"]


def test_an_unfinished_inquiry_can_be_offered_again(proxy, live, api, monkeypatch):
    """문의처를 확인하고도 승인하지 않은 채 희망 시간이 지났다. 다음 문자에서 다시 돕는다."""
    replies = api[1]
    clock = None
    real = booking.now
    monkeypatch.setattr(booking, "now", lambda: clock or real())
    # 일정은 가져온 지 5분까지만 믿으므로, 희망 시간을 바로 앞에 두고 시계를 조금만 앞당긴다.
    at, slot = soon(3), soon(0) + timedelta(minutes=2)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        device = _device(client, owner)
        replies.extend([reads("도예 수업", starts=at), judges()])
        first = submit(client, owner, _notice(device, f"{spoken(at)} 도예 수업")).json()
        (pid,) = first["proposal_ids"]
        filled = contact(period(slot, 0.5), ends_at=(at + timedelta(minutes=50)).isoformat())
        ready = client.put(f"/api/proposals/{pid}", headers=owner, json=filled)
        assert ready.status_code == 200, ready.text
        clock = slot + timedelta(minutes=1)
        assert offered(client, owner) == []
        later = _notice(device, "도예 수업이 곧 시작합니다")
        later["occurred_at"] = clock.isoformat()
        again = submit(client, owner, later).raise_for_status().json()
        assert len(again["proposal_ids"]) == 1 and again["proposal_ids"] != [pid]
        assert offered(client, owner)[0]["inquiry_needed"]["ends_at"] is False


@pytest.mark.parametrize("changed", [False, True])
def test_a_lapsed_first_window_can_be_asked_again(proxy, live, api, monkeypatch, changed):
    """승인하기 전에 첫 희망 시간이 지났다. 예약까지 시간이 남았으면 남은 희망 시간으로 이어 간다."""
    clock, real = None, booking.now
    monkeypatch.setattr(booking, "now", lambda: clock or real())
    at, slot = soon(3), soon(0) + timedelta(minutes=2)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        api[1].extend([reads("도예 수업", starts=at), judges()])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        uri, ends = f"/api/proposals/{pid}", (at + timedelta(minutes=50)).isoformat()
        later = period(at + timedelta(hours=5))
        both, rest = contact(period(slot, 0.5), later, ends_at=ends), contact(later, ends_at=ends)
        first = client.put(uri, headers=owner, json=both).raise_for_status().json()
        assert client.put(uri, headers=owner, json=rest).status_code == 409
        clock = slot + timedelta(minutes=1)
        assert offered(client, owner) == []
        again = client.put(uri, headers=owner, json=rest if changed else both)
        assert again.status_code == 200, again.text
        new = again.json()
        assert new["proposal_id"] != first["proposal_id"]
        # 옮길 수 있는 마지막 때까지 답할 수 있다.
        assert datetime.fromisoformat(new["expires_at"]) == at - timedelta(hours=1)
        assert [item["proposal_id"] for item in offered(client, owner)] == [new["proposal_id"]]
        # 응답을 잃고 다시 보내면 같은 제안이고, 유효한 동안 다른 내용으로 바꿔치기할 수 없다.
        same, other = (rest, both) if changed else (both, rest)
        assert client.put(uri, headers=owner, json=same).json() == new
        assert client.put(uri, headers=owner, json=other).status_code == 409
        assert set(plans(client, owner)) == {"발표 준비", "도예 수업"}
        check = client.post(
            f"/api/proposals/{new['proposal_id']}/check",
            headers=owner,
            json={"request_id": str(uuid4())},
        )
        assert check.status_code == 202, check.text


@pytest.mark.parametrize("change", ["moved", "renamed", "deleted", "meeting", "told"])
def test_an_old_screen_does_not_bring_back_a_changed_visit(proxy, live, api, monkeypatch, change):
    """첫 희망 시간이 지난 뒤, 그사이 일정이 바뀐 줄 모르는 등록 화면에서 같은 내용을 다시 보냈다."""
    clock, real = None, booking.now
    monkeypatch.setattr(booking, "now", lambda: clock or real())
    at, slot = soon(3), soon(0) + timedelta(minutes=2)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        meeting_uri, _, meeting = put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        device = _device(client, owner)
        api[1].extend([reads("도예 수업", starts=at), judges()])
        first = submit(client, owner, _notice(device, f"{spoken(at)} 도예 수업")).json()
        uri = f"/api/proposals/{first['proposal_ids'][0]}"
        ends, later = (at + timedelta(minutes=50)).isoformat(), period(at + timedelta(hours=5))
        filled = contact(period(slot, 0.5), later, ends_at=ends)
        client.put(uri, headers=owner, json=filled).raise_for_status()
        clock = slot + timedelta(minutes=1)
        visit = plans(client, owner)["도예 수업"]
        visit_uri = f"/api/calendar/events/{visit['event_id']}"
        edited = {name: visit[name] for name in ("title", "window", "inquiry")}
        edited["expected_revision"] = visit["revision"]
        if change == "deleted":
            client.delete(visit_uri, headers=owner, params={"revision": visit["revision"]})
        elif change == "meeting":
            client.delete(meeting_uri, headers=owner, params={"revision": meeting["revision"]})
        elif change == "told":
            # 다음 문자가 남은 희망 시간으로 이미 다시 제안했다.
            body = _notice(device, "도예 수업이 곧 시작합니다") | {"occurred_at": clock.isoformat()}
            assert len(submit(client, owner, body).json()["proposal_ids"]) == 1
        else:
            moved = {"window": period(at + timedelta(hours=10))}
            edited |= moved if change == "moved" else {"title": "주말 물레 체험"}
            client.put(visit_uri, headers=owner, json=edited).raise_for_status()
        before, shown = plans(client, owner), offered(client, owner)
        assert len(shown) == (change == "told")
        again = client.put(uri, headers=owner, json=filled)
        assert again.status_code == 409, again.text
        assert plans(client, owner) == before and offered(client, owner) == shown
        assert len(api[0]) == 2


@pytest.mark.parametrize("deadline", [False, True], ids=["visit", "deadline"])
def test_an_old_screen_does_not_change_the_contact_of_a_newer_offer(proxy, live, api, deadline):
    """희망 시간이 차서 다시 물은 뒤, 앞 제안의 화면에서 문의처를 보냈다. 거절하면서 일정을 바꾸지 않는다."""
    at, due = soon(3), soon(8)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        device, when = _device(client, owner), {"deadline": due} if deadline else {"starts": at}
        api[1].extend([reads("도예 수업", **when), judges()])
        text = f"도예 수업은 {spoken(due)}까지입니다" if deadline else f"{spoken(at)} 도예 수업"
        (pid,) = submit(client, owner, _notice(device, text)).json()["proposal_ids"]
        uri, taken = f"/api/proposals/{pid}", at + timedelta(hours=2)
        ends = {} if deadline else {"ends_at": (at + timedelta(minutes=50)).isoformat()}
        filled = contact(period(taken), **ends)
        client.put(uri, headers=owner, json=filled).raise_for_status()
        put_event(client, owner, "저녁 모임", taken)
        api[1].extend([judges()] * deadline)
        submit(client, owner, _notice(device, "도예 수업 알림")).raise_for_status()
        (shown,), before = offered(client, owner), plans(client, owner)
        assert shown["inquiry_needed"]["subject"] == "도예 수업"
        other = contact(period(at + timedelta(hours=4), 0.5), **ends)
        for body in (other, filled):
            refused = client.put(uri, headers=owner, json=body)
            assert refused.status_code == 409 and "겹치지 않아" not in refused.text
            assert plans(client, owner) == before and offered(client, owner) == [shown]
        # 지금 보이는 제안에서는 이어 갈 수 있다.
        ready = client.put(f"/api/proposals/{shown['proposal_id']}", headers=owner, json=other)
        assert ready.status_code == 200, ready.text
        assert [p["proposal_id"] for p in offered(client, owner)] == [ready.json()["proposal_id"]]


def test_a_moved_visit_is_read_even_when_the_preferred_times_are_gone(proxy, live, api):
    """옮긴 예약을 적어 둔 옛 시각으로 판단하면 새 시각의 충돌을 놓친다."""
    at, moved = soon(3), soon(27)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        put_event(client, owner, "저녁 모임", at + timedelta(hours=5))
        put_event(client, owner, "발표 준비", moved - timedelta(minutes=10))
        api[1].extend([reads("도예 수업", starts=moved), judges()])
        text = f"도예 수업이 {spoken(at)}에서 {spoken(moved)}로 변경되었습니다"
        body = _notice(_device(client, owner), text)
        assert len(submit(client, owner, body).raise_for_status().json()["proposal_ids"]) == 1
        needed = offered(client, owner)[0]["inquiry_needed"]
        assert datetime.fromisoformat(needed["starts_at"]) == moved
