"""문의처를 등록하지 않은 알림의 기본 판별, 마감 알림과 공유 도우미. 외부 네트워크는 사용하지 않는다."""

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

from .api_helpers import issue, shared_client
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
