"""문의처를 등록하지 않은 알림을 읽어 제안하기. 외부 네트워크는 사용하지 않는다."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from app.contracts.agenda import AgendaWrite
from app.contracts.operations import ResourceReadError
from app.integration.notice_times import SEOUL
from app.interaction import booking
from app.proactivity.booking_store import BookingStore
from app.runtime.router import BOOKING_HEADER

from .api_helpers import issue, shared_client, wait_for_run
from .openai_helpers import call, response
from .run_helpers import until
from .test_booking_inquiries import NUMBER, _connect_kat, _device, _notice
from .test_booking_inquiries import live as live

pytestmark = pytest.mark.runtime_db


def soon(hours):
    return (datetime.now(UTC) + timedelta(hours=hours)).replace(second=0, microsecond=0)


def spoken(at):
    at = at.astimezone(SEOUL)
    return f"{at.month}월 {at.day}일 {at.hour}시 {at.minute}분"


def reads(subject, *, starts=None, deadline=None, cancelled=False):
    """알림을 읽은 모델의 답."""
    return response(
        call(
            "NoticeReading",
            steering=False,
            subject=subject,
            starts=starts and starts.isoformat(),
            starts_words=[spoken(starts)] if starts else [],
            deadline=deadline and deadline.isoformat(),
            deadline_words=[spoken(deadline)] if deadline else [],
            cancelled=cancelled,
        )
    )


def judges(mine="yes"):
    """알릴 일인지 판단한 모델의 답."""
    return response(call("Reading", steering=False, mine=mine, minutes=None, events=[]))


def put_event(client, owner, title, start, **fields):
    window = {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()}
    uri = f"/api/calendar/events/{uuid4()}"
    body = {"title": title, "window": window} | fields
    return uri, body, client.put(uri, headers=owner, json=body).raise_for_status().json()


def submit(client, owner, body):
    return client.post("/api/notifications", headers=owner, json=body)


def submit_before_calendar(client, owner, body, monkeypatch):
    """글은 읽고 접수했지만 일정 조회가 실패해 겹치는지 묻지 못한 상태를 만든다."""
    snapshot = AsyncMock(side_effect=ResourceReadError("unavailable"))
    with monkeypatch.context() as blocked:
        blocked.setattr(booking.Agenda, "snapshot", snapshot)
        received = submit(client, owner, body).raise_for_status().json()
    snapshot.assert_awaited_once()
    assert received["proposal_ids"] == []
    return received


def offered(client, owner):
    return client.get("/api/proposals", headers=owner).raise_for_status().json()


def test_a_message_alone_becomes_one_proposal(proxy, live, api):
    sink, kat = live
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        _connect_kat(client, kat)
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        other = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        # 예약이 시작할 때 이미 진행 중인 일정이라 길이를 몰라도 확실히 겹친다.
        uri, plan, meeting = put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        text = f"가상 공방입니다. {spoken(at)} 도예 수업 예약입니다. 문의 02-000-0000"
        body = _notice(_device(client, owner), text)
        replies.extend([reads("도예 수업", starts=at), judges()])
        received = submit(client, owner, body)
        assert received.status_code == 202, received.text
        (pid,) = received.json()["proposal_ids"]
        assert len(sent) == 2
        assert "02-000-0000" not in json.dumps(sent, ensure_ascii=False)

        (proposal,) = offered(client, owner)
        assert proposal["proposal_id"] == pid and proposal["kind"] == "schedule_conflict"
        assert proposal["message"].endswith("도예 수업이 발표 준비와 겹쳐요.")
        assert offered(client, other) == []
        client.portal.call(until, lambda: ("proposal", pid) in sink.messages)

        # 재전송은 모델을 다시 부르지 않고, 같은 예약을 다른 문자가 알려도 또 제안하지 않는다.
        assert submit(client, owner, body).json() == received.json()
        assert len(sent) == 2
        again = _notice(body["device_id"], f"{spoken(at)} 도예 수업이 곧 시작합니다")
        replies.extend([reads("도예 수업", starts=at), judges()])
        assert submit(client, owner, again).json()["proposal_ids"] == []
        assert len(offered(client, owner)) == 1

        # 문의처를 모르면 전화 준비를 시작하지 않는다.
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        )
        assert check.status_code == 409 and "문의처" in check.text

        # 겹친 일정을 옮기면 더 보여 주지 않는다.
        later = (at + timedelta(hours=5)).isoformat(), (at + timedelta(hours=6)).isoformat()
        moved = plan | {
            "window": dict(zip(("start", "end"), later, strict=True)),
            "expected_revision": meeting["revision"],
        }
        client.put(uri, headers=owner, json=moved).raise_for_status()
        assert offered(client, owner) == []
        assert sink.messages.count(("proposal", pid)) == 1 and not kat.events


@pytest.mark.parametrize("reason", ["free", "advertisement"])
def test_nothing_to_help_with_stays_silent(proxy, live, api, reason):
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        busy = at - timedelta(minutes=10) if reason == "advertisement" else at + timedelta(hours=9)
        put_event(client, owner, "발표 준비", busy)
        replies.extend([reads("가상쇼핑 판매 방송", starts=at), judges("no")])
        body = _notice(_device(client, owner), f"{spoken(at)} 가상쇼핑 판매 방송")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        assert offered(client, owner) == []
        # 겹치는 일정이 없으면 뜻을 물을 필요도 없다.
        assert len(sent) == (2 if reason == "advertisement" else 1)
        assert not live[0].messages


@pytest.mark.parametrize("fail_write", [False, True])
def test_an_unconfirmed_read_keeps_the_failure_without_resending(
    proxy, live, api, monkeypatch, fail_write
):
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        text = f"{spoken(at)} 도예 수업"
        body = _notice(_device(client, owner), text)
        replies.append({"status_code": 401, "json": {"error": {"message": "expired"}}})
        with monkeypatch.context() as blocked:
            if fail_write:
                store = client.app_state["booking"].store
                receive = store.receive

                def refuse_write(scope, nid, items=()):
                    if items:
                        raise sa.exc.OperationalError("write", {}, Exception())
                    return receive(scope, nid)

                blocked.setattr(store, "receive", refuse_write)
            failed = submit(client, owner, body)
        assert failed.status_code == 503 and "도예" not in failed.text
        # 같은 ID로 재접수해도 실패 결과만 돌려준다. 다른 본문으로 바꾸면 거부한다.
        replies.extend([reads("도예 수업", starts=at), judges()])
        assert submit(client, owner, body | {"excerpt": text + " 변경"}).status_code == 409
        assert submit(client, owner, body).status_code == 503
        assert submit(client, owner, body | {"excerpt": text + " 안내"}).status_code == 409
        assert len(sent) == 1 and not offered(client, owner)


@pytest.mark.parametrize("status", [409, 422, 503])
def test_failed_calendar_lookup_after_read_does_not_repeat_the_read(
    proxy, live, api, monkeypatch, status
):
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        replies.append(reads("도예 수업", starts=at))
        error = (
            ResourceReadError("unavailable")
            if status == 503
            else HTTPException(status, booking._READ_ERRORS[status])
        )
        lookup = AsyncMock(side_effect=error)
        with monkeypatch.context() as blocked:
            blocked.setattr(booking, "_registered", lookup)
            failed = submit(client, owner, body)
        lookup.assert_awaited_once()
        assert lookup.await_args.args[1].starts_at == at
        assert failed.status_code == status and "도예" not in failed.text
        assert len(sent) == 1 and not replies

        replies.append(reads("도예 수업", starts=at))
        retried = submit(client, owner, body)
        assert retried.status_code == status and retried.json() == failed.json()
        changed = body | {"excerpt": body["excerpt"] + " 안내"}
        assert submit(client, owner, changed).status_code == 409
        assert len(sent) == 1 and not offered(client, owner)


@pytest.mark.parametrize("status", [409, 422])
def test_calendar_error_before_read_leaves_first_send_available(
    proxy, live, api, monkeypatch, status
):
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        replies.append(reads("도예 수업", starts=at))
        with monkeypatch.context() as blocked:
            blocked.setattr(
                booking.Booking, "_accept", AsyncMock(side_effect=HTTPException(status))
            )
            assert submit(client, owner, body).status_code == status
        assert not sent
        assert submit(client, owner, body).status_code == 202
        assert len(sent) == 1 and not replies


@pytest.mark.parametrize("fail_close", [False, True])
def test_failed_offer_after_background_judgment_ends_the_review(
    proxy, live, api, monkeypatch, fail_close
):
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        replies.append(reads("도예 수업", starts=at))
        received = submit_before_calendar(client, owner, body, monkeypatch)
        (scope,) = live[0].owners
        store = client.app_state["booking"].store
        event_id = UUID(received["event_id"])
        (waiting,) = store.receive(scope, event_id)
        assert waiting.review_at is not None and len(sent) == 1

        replies.append(judges())
        write = Mock(side_effect=sa.exc.OperationalError("stop", {}, Exception()))
        with monkeypatch.context() as blocked:
            blocked.setattr(store, "offer", write)
            if fail_close:
                blocked.setattr(
                    store,
                    "reviewed",
                    Mock(side_effect=sa.exc.OperationalError("close", {}, Exception())),
                )
            review(client)
        write.assert_called_once()
        if fail_close:
            (pending,) = store.receive(scope, event_id)
            assert pending.review_at == waiting.review_at
            review(client)
        (closed,) = store.receive(scope, event_id)
        assert closed.review_at is None and len(sent) == 2 and not replies

        replies.append(judges())
        review(client)
        assert submit(client, owner, body).raise_for_status().json() == received
        assert len(sent) == 2 and not offered(client, owner)


def test_reading_is_charged_to_the_key_that_sent_it(budget_path, proxy, live, api, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    sent, replies = api
    at = soon(3)
    with shared_client(proxy) as client:
        key = issue(client, uuid4().hex)
        owner = {"X-API-Key": key["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업")
        replies.extend([reads("도예 수업", starts=at), judges()])
        submit(client, owner, body).raise_for_status()
        assert client.get("/api/runs/usage", headers=owner).json()["total"]["requests"] == 2
        monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_OVERRIDES", json.dumps({key["id"]: "0"}))
        refused = submit(client, owner, _notice(body["device_id"], f"{spoken(at)} 목공 수업"))
        assert refused.status_code == 503 and len(sent) == 2


def test_a_far_deadline_is_told_when_it_gets_near(proxy, live, api, monkeypatch):
    sent, replies = api
    start = clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = (start + timedelta(days=6)).replace(second=0)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        body = _notice(_device(client, owner), f"도서 반납은 {spoken(due)}까지입니다")
        replies.append(reads("도서 반납", deadline=due))
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        assert len(sent) == 1
    clock = due - timedelta(hours=5)
    replies.append(judges())
    with shared_client(proxy) as client:

        async def review():
            await client.app_state["booking"].review_due()

        client.portal.call(review)
        (proposal,) = offered(client, owner)
        assert proposal["kind"] == "deadline_approaching" and "도서 반납" in proposal["message"]


@pytest.mark.parametrize(
    ("moved", "extended", "registered"),
    [
        ("로 연장되었습니다", True, False),
        ("로 연장되었습니다", True, True),
        ("입니다. 연장은 앱에서 가능합니다", False, False),
        ("입니다. 앱에서 신청하면 반납일이 7일 연장됩니다", False, False),
        ("입니다. 이미 대출기간을 연장하셨거나 반납하신 경우 무시하세요", False, False),
        ("입니다. 예약자가 없는 도서는 대출 기간이 7일 연장됩니다", False, False),
    ],
)
def test_an_extended_deadline_is_told_only_near_the_new_one(
    proxy, live, api, monkeypatch, moved, extended, registered
):
    """기한이 연장됐으면 옛 마감 전날에는 조용하다. 이름이 같은 다른 마감이면 각각 알린다.

    기다리는 사이 옛 마감으로 문의처를 등록해 두었어도 연장 안내를 따른다.
    """
    clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    first, second = ((clock + timedelta(days=n)).replace(second=0) for n in (6, 28))
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)
        for due, ending in ((first, "입니다"), (second, moved)):
            api[1].append(reads("도서 반납", deadline=due))
            body = _notice(device, f"도서 반납 기한은 {spoken(due)}까지{ending}")
            assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
            if registered and due == first:
                fields = {"window": None, "deadline": due.isoformat()}
                fields["inquiry"] = inquiry_at(due - timedelta(hours=3))
                put_event(client, owner, "도서 반납", due, **fields)
                review(client)
        for due, told in ((first, not extended), (second, True)):
            api[1].extend([judges()] * told)
            clock = due - timedelta(hours=5)
            review(client)
            assert len(offered(client, owner)) == told
            assert api[1] == []


def test_extending_the_told_deadline_keeps_the_other_one(proxy, live, api, monkeypatch):
    """책 두 권 가운데 알림을 받은 한 권만 연장했다. 다른 한 권의 마감도 전날에 알린다."""
    clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    first = soon(24 * 3)
    # 앞의 마감을 목요일로 맞춘다. 주말이 끼면 뒤의 마감도 금요일부터 알려 둘이 겹칠 수 있다.
    first += timedelta(days=(3 - first.astimezone(SEOUL).weekday()) % 7)
    second, longer = first + timedelta(days=5), first + timedelta(days=19)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        device = _device(client, owner)

        def heard(due, ending):
            api[1].append(reads("도서 반납", deadline=due))
            body = _notice(device, f"도서 반납 기한이 {spoken(due)}까지{ending}")
            assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []

        heard(first, "입니다")
        heard(second, "입니다")
        for due in (first, second):
            clock = due - timedelta(hours=5)
            api[1].append(judges())
            review(client)
            (shown,) = offered(client, owner)
            assert f"({due.astimezone(SEOUL).day}일)" in shown["message"] and api[1] == []
            if due == first:
                heard(longer, "로 연장되었습니다")


def review(client):
    """서버가 30초마다 하는 재확인."""
    client.portal.call(client.app_state["booking"].review_due)


@pytest.mark.parametrize("edit", ["nothing", "same", "phone", "title", "slot", "sooner"])
def test_editing_a_waiting_deadline_keeps_its_reminder(proxy, live, api, monkeypatch, edit):
    """아직 이른 마감을 미뤄 둔 사이 일정을 고쳤다. 고친 내용으로 임박했을 때 한 번 알린다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    slot = soon(24 * 6)
    # 희망 시간을 목요일로 맞춘다. 주말이 끼면 처음 정한 때가 당겨져, 앞당긴 마감을 따로 보지 않아도 통과한다.
    slot += timedelta(days=(3 - slot.astimezone(SEOUL).weekday()) % 7)
    due = slot + timedelta(days=1)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        fields = {"window": None, "deadline": due.isoformat(), "inquiry": inquiry_at(slot)}
        uri, plan, saved = put_event(client, owner, "건강검진", slot, **fields)
        body = _notice(_device(client, owner), "건강검진 안내")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        if edit == "phone":
            plan["inquiry"]["phone_number"] = "020000001"
        elif edit == "title":
            plan["title"] = "가상 건강검진"
        elif edit == "slot":
            slot += timedelta(hours=2)
            plan["inquiry"] = inquiry_at(slot)
        elif edit == "sooner":
            slot, due = slot - timedelta(days=2), due - timedelta(days=2)
            plan |= {"deadline": due.isoformat(), "inquiry": inquiry_at(slot)}
        if edit != "nothing":
            change = plan | {"expected_revision": saved["revision"]}
            saved = client.put(uri, headers=owner, json=change).raise_for_status().json()
        if edit == "sooner":
            # 처음 정해 둔 때는 고친 마감이 지난 뒤다. 고친 직후에 다시 볼 때를 앞당긴다.
            review(client)
            assert offered(client, owner) == []
        clock = slot - timedelta(hours=3)
        for _ in range(2):
            review(client)
        (shown,) = offered(client, owner)
        assert shown["message"].startswith(plan["title"]) and "inquiry_needed" not in shown
        (scope,) = live[0].owners
        service = client.app_state["booking"]
        _, receipt = client.portal.call(service._row, scope, UUID(shown["proposal_id"]))
        assert str(receipt.revision) == saved["revision"]
        assert [window.start for window in receipt.periods.windows] == [slot]
        assert api[0] == []


def test_a_waiting_deadline_without_its_contact_asks_for_it(proxy, live, api, monkeypatch):
    """문의처를 지웠어도 마감은 그대로다. 임박하면 알리고 문의처를 다시 묻는다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    slot, due = soon(24 * 6), soon(24 * 7)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        fields = {"window": None, "deadline": due.isoformat(), "inquiry": inquiry_at(slot)}
        uri, plan, saved = put_event(client, owner, "건강검진", slot, **fields)
        body = _notice(_device(client, owner), "건강검진 안내")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        change = plan | {"inquiry": None, "expected_revision": saved["revision"]}
        client.put(uri, headers=owner, json=change).raise_for_status()
        clock = due - timedelta(hours=3)
        api[1].append(judges())
        review(client)
        (shown,) = offered(client, owner)
        assert shown["inquiry_needed"]["subject"] == "건강검진"


@pytest.mark.parametrize("early", [False, True])
def test_a_contact_added_while_waiting_is_not_asked_again(proxy, live, api, monkeypatch, early):
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = soon(24 * 9)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        api[1].append(reads("건강검진", deadline=due))
        body = _notice(_device(client, owner), f"건강검진은 {spoken(due)}까지입니다")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        # 첫 희망 시간이 마감보다 훨씬 이르면 그 전날에 알려야 한다.
        slot = due - timedelta(days=4 if early else 0, hours=3)
        fields = {"window": None, "deadline": due.isoformat(), "inquiry": inquiry_at(slot)}
        put_event(client, owner, "건강검진", slot, **fields)
        review(client)
        assert offered(client, owner) == []
        clock = slot - timedelta(hours=3)
        review(client)
        (shown,) = offered(client, owner)
        assert "inquiry_needed" not in shown and shown["kind"] == "deadline_approaching"
        # 글을 읽을 때만 모델을 불렀다. 등록한 일정으로 이어 뜻을 다시 묻지 않는다.
        assert len(api[0]) == 1


@pytest.mark.parametrize("again", [False, True])
def test_a_deadline_known_from_a_message_outlives_its_entry(proxy, live, api, monkeypatch, again):
    """기다리는 사이 등록한 항목을 지웠다. 문자로 안 마감은 남아 있으므로, 새로 등록했으면 그것으로 알린다."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = soon(24 * 9)
    slot = due - timedelta(hours=3)
    fields = {"window": None, "deadline": due.isoformat(), "inquiry": inquiry_at(slot)}
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        api[1].append(reads("건강검진", deadline=due))
        body = _notice(_device(client, owner), f"건강검진은 {spoken(due)}까지입니다")
        assert submit(client, owner, body).raise_for_status().json()["proposal_ids"] == []
        uri, _, saved = put_event(client, owner, "건강검진", slot, **fields)
        review(client)
        client.delete(uri, headers=owner, params={"revision": saved["revision"]}).raise_for_status()
        if again:
            _, _, saved = put_event(client, owner, "건강검진", slot, **fields)
        else:
            api[1].append(judges())
        review(client)
        assert offered(client, owner) == []
        clock = slot - timedelta(hours=3)
        for _ in range(2):
            review(client)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching" and api[1] == []
        assert ("inquiry_needed" in shown) is not again
        (scope,) = live[0].owners
        service = client.app_state["booking"]
        _, receipt = client.portal.call(service._row, scope, UUID(shown["proposal_id"]))
        assert (str(receipt.calendar_id) == saved["event_id"]) is again


def test_an_edit_is_looked_at_again_after_a_database_error(proxy, live, api, monkeypatch):
    asked = []

    def due(store, edited=()):
        asked.append(set(edited))
        if len(asked) == 1:
            raise sa.exc.OperationalError("stop", {}, Exception())
        return []

    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        _device(client, owner)
        monkeypatch.setattr(BookingStore, "due", due)
        put_event(client, owner, "발표 준비", soon(3))
        with pytest.raises(sa.exc.OperationalError):
            review(client)
        for _ in range(2):
            review(client)
    assert asked[:3] == [live[0].owners, live[0].owners, set()]


@pytest.mark.parametrize("moved", [False, True])
def test_an_entry_edited_while_the_message_waits_is_still_offered(
    proxy, live, api, monkeypatch, moved
):
    """문자를 접수하고 판단하기 직전에 번호를 고쳤다. 예약을 옮겼으면 문자가 말한 일이 아니므로 잇지 않는다."""
    at, accept = soon(3), booking.Booking._accept
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        inquiry = inquiry_at(at + timedelta(hours=5))
        _, plan, saved = put_event(client, owner, "도예 수업", at, inquiry=inquiry)
        plan["inquiry"]["phone_number"] = "020000001"
        if moved:
            put_event(client, owner, "저녁 모임", at + timedelta(hours=8))
            plan["window"] = period(at + timedelta(hours=8))
        change = AgendaWrite.model_validate(plan | {"expected_revision": saved["revision"]})

        async def edited(service, scope, *args):
            receipts = await accept(service, scope, *args)
            agenda = booking.Agenda(service.storage.store, scope)
            await agenda.put(UUID(saved["event_id"]), change)
            return receipts

        monkeypatch.setattr(booking.Booking, "_accept", edited)
        body = _notice(_device(client, owner), "도예 수업 안내")
        told = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert len(told) == len(offered(client, owner)) == (0 if moved else 1)


def test_a_registered_plan_with_another_wording_keeps_its_contact(proxy, live, api):
    sent, replies = api
    at = soon(3)
    slot = {
        "start": (at + timedelta(hours=2)).isoformat(),
        "end": (at + timedelta(hours=3)).isoformat(),
    }
    inquiry = {"destination": "시험 공방", "phone_number": NUMBER, "windows": [slot]}
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "도예", at - timedelta(minutes=10))
        # 이름이 같아도 시각이 다르거나, 시각이 같아도 이름이 다르면 그 문의처를 쓰지 않는다.
        put_event(client, owner, "도예 수업 상담", at, inquiry=inquiry)
        replies.append(reads("도예 수업 상담", starts=at))
        body = _notice(_device(client, owner), f"{spoken(at)} 수업 상담이 있습니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        # 등록한 일정으로 이어졌으므로 뜻을 묻지 않고, 문의까지 이어 갈 수 있다.
        assert len(sent) == 1

        async def source():
            service = client.app_state["booking"]
            (owned,) = live[0].owners
            return await service._row(owned, pid)

        _, receipt = client.portal.call(source)
        assert receipt.periods.windows and receipt.periods.facts is None


def test_the_same_name_at_another_time_is_another_visit(proxy, live, api):
    """'치과 예약'처럼 흔한 이름의 일정이 있어도, 다른 날의 예약을 그 일정에 잇지 않는다."""
    sent, replies = api
    at = soon(3)
    slot = {
        "start": (at + timedelta(days=9)).isoformat(),
        "end": (at + timedelta(days=9, hours=1)).isoformat(),
    }
    inquiry = {"destination": "다른 병원", "phone_number": NUMBER, "windows": [slot]}
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "치과 예약", at + timedelta(days=8), inquiry=inquiry)
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        replies.extend([reads("치과 예약", starts=at), judges()])
        body = _notice(_device(client, owner), f"{spoken(at)} 치과 예약입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert len(sent) == 2
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        )
        assert check.status_code == 409 and "문의처" in check.text


def inquiry_at(start, destination="시험 공방"):
    slot = {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()}
    return {"destination": destination, "phone_number": NUMBER, "windows": [slot]}


@pytest.mark.parametrize("hour", [17, 19, None], ids=["registered", "moved", "day-only"])
def test_the_told_time_picks_one_of_two_similar_names(proxy, live, api, hour):
    """이름이 서로 들어 있는 예약이 같은 날 둘이다. 적힌 시각으로 정할 수 있으면 거절하지 않고 겹침을 알린다."""
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        for title, at in (("치과 예약", tomorrow(15)), ("아이 치과 예약", tomorrow(17))):
            put_event(client, owner, title, at, inquiry=inquiry_at(tomorrow(10)))
        put_event(client, owner, "팀 회의", tomorrow(hour or 17) - timedelta(minutes=10))
        day = tomorrow(17)
        when = spoken(tomorrow(hour)) if hour else f"{day.month}월 {day.day}일"
        if hour == 19:
            # 등록한 어느 시각도 아니면 글을 읽어 그 시각으로 판단한다.
            api[1].extend([reads("아이 치과 예약", starts=tomorrow(19)), judges()])
        body = _notice(_device(client, owner), f"{when} 아이 치과 예약 안내입니다")
        reply = submit(client, owner, body)
        if hour is None:
            assert reply.status_code == 422 and offered(client, owner) == []
            return
        assert reply.status_code == 202, reply.text
        (shown,) = offered(client, owner)
        assert reply.json()["proposal_ids"] == [shown["proposal_id"]]
        assert f"오후 {hour - 12}시 아이 치과 예약이 팀 회의와 겹쳐요" in shown["message"]
        assert ("inquiry_needed" in shown) == (hour == 19) and api[1] == []


def test_a_visit_is_told_apart_from_the_deadline_with_the_same_name(proxy, live, api):
    """'건강검진'의 마감과 '건강검진 예약'을 같은 날에 적어 두었다. 예약 시각이 적힌 글은 예약을 말한다."""
    at, due = tomorrow(15), tomorrow(23, 59)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "팀 회의", at)
        fields = {"window": None, "deadline": due.isoformat()}
        put_event(client, owner, "건강검진", due, inquiry=inquiry_at(tomorrow(10)), **fields)
        put_event(client, owner, "건강검진 예약", at, inquiry=inquiry_at(tomorrow(10)))
        body = _notice(_device(client, owner), f"{spoken(at)} 건강검진 예약 안내입니다")
        assert submit(client, owner, body).status_code == 202
        (shown,) = offered(client, owner)
        assert "오후 3시 건강검진 예약이 팀 회의와 겹쳐요" in shown["message"] and api[0] == []


def test_another_plan_at_the_same_time_never_lends_its_contact(proxy, live, api):
    at = soon(3)
    other = [{"number": 1, "same": "no", "busy": "yes"}]
    answer = call("Reading", steering=False, mine="yes", minutes=60, events=other)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        inquiry = inquiry_at(at + timedelta(hours=5), "다른 업체")
        put_event(client, owner, "자동차 점검", at, inquiry=inquiry)
        api[1].extend([reads("도예 수업", starts=at), response(answer)])
        body = _notice(_device(client, owner), f"{spoken(at)} 도예 수업 예약입니다")
        (pid,) = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        check = client.post(
            f"/api/proposals/{pid}/check", headers=owner, json={"request_id": str(uuid4())}
        )
        assert check.status_code == 409 and "문의처" in check.text


@pytest.mark.parametrize(
    "message, cancelled",
    [("도예 수업 예약이 있습니다", False), ("도예 수업은 열리지 않습니다", True)],
)
def test_office_hours_are_not_the_visit_time(proxy, live, api, message, cancelled):
    at = soon(3)
    day = at.astimezone(SEOUL)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        api[1].append(reads("도예 수업", cancelled=cancelled))
        hours = f"{(day.hour + 2) % 24}시~{(day.hour + 5) % 24}시"
        text = f"{day.month}월 {day.day}일 {message}. 운영시간 {hours}"
        body = _notice(_device(client, owner), text)
        ids = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert len(ids) == (0 if cancelled else 1)


@pytest.mark.parametrize(
    ("text", "answer", "told"),
    [
        # 원래 시각을 되풀이해도 옮겼다는 글일 수 있어 모델이 읽는다.
        ("{at} 도예 수업 예약입니다", {"starts": True}, 1),
        ("{at} 도예 수업 준비물을 확인하세요", {}, 1),
        # 적힌 시각이 수업 시각이 아니다. 모델이 때를 찾지 못하면 이름과 날로 잇는다.
        ("{day} 도예 수업이 있습니다. 운영시간 {hours}", {}, 1),
        ("{day} 도예 수업은 열리지 않습니다. 운영시간 {hours}", {"cancelled": True}, 0),
        ("{at} 도예 수업은 열리지 않습니다", {"starts": True, "cancelled": True}, 0),
        ("{at} 도예 수업은 열리지 않습니다", {"cancelled": True}, 0),
        ("도예 수업이 취소되었습니다", None, 0),
        ("도예 수업 예약 상태: 취소", None, 0),
        ("도예 수업 예약 상태: 확정 (취소는 전화로)", None, 1),
        # 정규식이 놓친 취소는 한 번 알린다. 진짜 충돌을 놓치는 것보다 낫다.
        ("도예 수업이 휴강되었습니다", None, 1),
        ("(광고) 도예 수업 할인", None, 0),
        ("(광고) {at} 도예 수업 할인", None, 0),
        ("도예 수업 예약 확인 인증번호 482913을 입력하세요", None, 0),
    ],
)
def test_only_news_about_a_plan_without_preferred_times_is_told(
    proxy, live, api, text, answer, told
):
    """희망 시간이 모두 찬 일정이다. 그 일정을 알리는 글이면 적어 둔 시각으로 제안하고, 아니면 조용히 있는다.

    answer가 None인 글은 모델에 보내지 않는다.
    """
    at = soon(3)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        put_event(client, owner, "도예 수업", at, inquiry=inquiry_at(at + timedelta(hours=5)))
        put_event(client, owner, "저녁 모임", at + timedelta(hours=5))
        if answer is not None:
            starts = at if answer.get("starts") else None
            cancelled = answer.get("cancelled", False)
            api[1].append(reads("도예 수업", starts=starts, cancelled=cancelled))
        day = at.astimezone(SEOUL)
        hours = f"{(day.hour + 2) % 24}시~{(day.hour + 5) % 24}시"
        text = text.format(at=spoken(at), day=f"{day.month}월 {day.day}일", hours=hours)
        body = _notice(_device(client, owner), text)
        assert len(submit(client, owner, body).raise_for_status().json()["proposal_ids"]) == told
        assert len(offered(client, owner)) == told
        assert len(api[0]) == (answer is not None)


def test_a_visit_told_for_a_deadline_plan_is_judged_by_its_time(proxy, live, api):
    """마감만 적어 둔 일정의 예약 시각을 알리면, 마감이 아니라 그 시각의 충돌을 본다."""
    at, due = soon(3), soon(11)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "발표 준비", at - timedelta(minutes=10))
        inquiry = inquiry_at(at + timedelta(hours=5))
        fields = {"window": None, "deadline": due.isoformat(), "inquiry": inquiry}
        put_event(client, owner, "건강검진", at, **fields)
        put_event(client, owner, "저녁 모임", at + timedelta(hours=5))
        api[1].extend([reads("건강검진", starts=at), judges()])
        text = f"건강검진은 {spoken(due)}까지입니다. 예약은 {spoken(at)}입니다"
        submit(client, owner, _notice(_device(client, owner), text)).raise_for_status()
        (shown,) = offered(client, owner)
        assert shown["kind"] == "schedule_conflict"


def tomorrow(hour, minute=0):
    day = datetime.now(SEOUL) + timedelta(days=1)
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


@pytest.mark.parametrize("busy", [True, False])
def test_a_booked_time_is_not_told_as_the_deadline_of_the_plan(proxy, live, api, busy):
    """예약이 잡혔다는 글이다. 겹치면 그 시각을 알리고, 아니면 적어 둔 마감으로 재촉하지 않는다."""
    at = tomorrow(10, 30)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        if busy:
            put_event(client, owner, "팀 회의", tomorrow(10))
        inquiry = inquiry_at(tomorrow(14))
        fields = {"window": None, "deadline": tomorrow(23, 59).isoformat(), "inquiry": inquiry}
        put_event(client, owner, "건강검진", at, **fields)
        device = _device(client, owner)
        api[1].extend([reads("건강검진", starts=at)] + [judges()] * busy)
        text = f"건강검진 예약이 {spoken(at)}으로 확정되었습니다"
        submit(client, owner, _notice(device, text)).raise_for_status()
        assert [p["kind"] for p in offered(client, owner)] == ["schedule_conflict"] * busy
        if not busy:
            # 접수 시간이 적힌 마감 안내는 적어 둔 마감에 잇는다. 예약을 알린 글이 없는 계정에서 본다.
            owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
            put_event(client, owner, "건강검진", at, **fields)
            device = _device(client, owner)
            day = f"{at.month}월 {at.day}일"
            api[1].append(reads("건강검진"))
            text = f"건강검진은 {day}까지입니다. 접수 시간 09:00~17:00"
            submit(client, owner, _notice(device, text)).raise_for_status()
            (shown,) = offered(client, owner)
            assert shown["kind"] == "deadline_approaching" and "inquiry_needed" not in shown


@pytest.mark.parametrize(
    ("subject", "title", "told"),
    [
        ("건강검진", "건강 검진", 0),
        ("건강검진", "건강검진 예약", 0),
        ("건강검진", "건강검진 결과 상담", 1),
        ("건강검진", "팀 회의", 1),
        # 앞으로 잡을 예약의 마감이다. 이미 잡힌 수업을 갈 날로 보지 않는다.
        ("필라테스 예약", "필라테스", 1),
    ],
)
def test_a_visit_already_planned_is_not_hurried(proxy, live, api, subject, title, told):
    """마감 전에 갈 날을 적어 두었으면 조용히 있는다. 이름이 비슷하기만 한 일정은 그 일이 아니다."""
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, title, tomorrow(10, 30))
        due = tomorrow(23, 59)
        api[1].extend([reads(subject, deadline=due)] + [judges()] * told)
        body = _notice(_device(client, owner), f"{subject} 기한은 {spoken(due)}까지입니다")
        assert len(submit(client, owner, body).raise_for_status().json()["proposal_ids"]) == told
        assert len(offered(client, owner)) == told


@pytest.mark.parametrize("days", [1, 6])
def test_a_cancelled_visit_does_not_hide_the_deadline(proxy, live, api, monkeypatch, days):
    """취소됐으니 다시 예약하라는 글이다. 일정에 그 방문이 남아 있어도 마감 전날에는 알린다."""
    clock = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(booking, "now", lambda: clock)
    due = (clock + timedelta(days=days)).replace(second=0)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        put_event(client, owner, "건강검진", due - timedelta(hours=9))
        api[1].extend([reads("건강검진", deadline=due), judges()])
        text = f"의료진 사정으로 건강검진 예약이 취소되었습니다. {spoken(due)}까지 다시 예약하세요"
        body = _notice(_device(client, owner), text)
        told = submit(client, owner, body).raise_for_status().json()["proposal_ids"]
        assert len(told) == (days == 1)
        if days > 1:
            clock = due - timedelta(hours=5)
            client.portal.call(client.app_state["booking"].review_due)
        (shown,) = offered(client, owner)
        assert shown["kind"] == "deadline_approaching" and api[1] == []


# Android 앱이 문자에서 추려 보내는 정해진 형식.
ANDROID = "건강검진 예약 {when}"


def booked(at, subject="건강검진"):
    return f"{subject} 예약이 {spoken(at)}으로 확정되었습니다"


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


def hear_booking(client, api, owner, due, visit, registered, subject="건강검진"):
    """마감 안내를 받고 그 전으로 예약했다는 확정 문자를 받았다. registered면 문의처도 등록했다."""
    device, first = _device(client, owner), reads(subject, deadline=due)
    if registered:
        fields = {"window": None, "deadline": due.isoformat()}
        fields["inquiry"] = inquiry_at(due - timedelta(hours=1))
        put_event(client, owner, subject, due, **fields)
    api[1].extend([first] * (not registered) + [reads(subject, starts=visit)])
    for text in (f"{subject} 기한은 {spoken(due)}까지입니다", booked(visit, subject)):
        submit(client, owner, _notice(device, text)).raise_for_status()
    assert offered(client, owner) == [] and api[1] == []
    return device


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


def period(start, hours=1):
    return {"start": start.isoformat(), "end": (start + timedelta(hours=hours)).isoformat()}


def contact(*windows, **fields):
    inquiry = {"destination": "시험 공방", "phone_number": NUMBER, "windows": list(windows)}
    return {"inquiry": inquiry} | fields


def plans(client, owner):
    now = datetime.now(UTC)
    found = client.get(
        "/api/calendar/events", headers=owner, params=period(now - timedelta(hours=1), 48)
    )
    return {item["title"]: item for item in found.raise_for_status().json()}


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
