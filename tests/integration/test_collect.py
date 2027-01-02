from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.contracts import Event, Scope
from app.integration.collect import collect
from app.integration.connectors.gmail import GmailChanges
from mocks.integration import FakeMailbox

# 2030-04-08 11:10 KST = 02:10 UTC
RECEIVED = int(datetime(2030, 4, 8, 2, 10, tzinfo=UTC).timestamp() * 1000)


@pytest.fixture
def scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


@pytest.fixture
def mailbox():
    box = FakeMailbox()
    box.deliver("old", "지난주 메일", "a@example.com", RECEIVED)
    return box


def interview_mail(mailbox, message_id="m1"):
    mailbox.deliver(message_id, "면접 시간 변경 안내", "hr@example.com", RECEIVED)


def test_first_connection_starts_from_now(mailbox, scope):
    """처음 연결할 때 기존 메일을 새 일로 보고하지 않는다."""
    events, cursor = collect(GmailChanges(mailbox), scope, None)
    assert events == []
    assert cursor == str(mailbox.latest_history_id())


def test_new_mail_becomes_one_event(mailbox, scope):
    gmail = GmailChanges(mailbox)
    _, cursor = collect(gmail, scope, None)
    interview_mail(mailbox)

    events, cursor = collect(gmail, scope, cursor)

    assert len(events) == 1
    event = events[0]
    assert (event.source, event.event_type, event.resource_id) == (
        "gmail",
        "message_received",
        "m1",
    )
    assert event.payload == {"subject": "면접 시간 변경 안내", "from": "hr@example.com"}
    assert event.occurred_at == datetime(2030, 4, 8, 2, 10, tzinfo=UTC)
    assert Event.model_validate_json(event.model_dump_json()) == event


def test_collecting_again_returns_nothing_new(mailbox, scope):
    gmail = GmailChanges(mailbox)
    _, cursor = collect(gmail, scope, None)
    interview_mail(mailbox)
    _, cursor = collect(gmail, scope, cursor)

    events, same_cursor = collect(gmail, scope, cursor)
    assert events == []
    assert same_cursor == cursor


def test_reading_a_mail_is_not_a_new_mail(mailbox, scope):
    """메일을 열면 '안 읽음' 라벨이 빠지며 이력에 남지만 Event가 아니다."""
    gmail = GmailChanges(mailbox)
    _, cursor = collect(gmail, scope, None)
    mailbox.mark_read("old")

    events, next_cursor = collect(gmail, scope, cursor)
    assert events == []
    assert int(next_cursor) > int(cursor)


def test_lost_cursor_gives_the_same_event_id(mailbox, scope):
    """cursor 저장에 실패해 같은 메일을 다시 가져와도 받는 쪽이 중복을 알아챌 수 있다."""
    gmail = GmailChanges(mailbox)
    _, cursor = collect(gmail, scope, None)
    interview_mail(mailbox)

    first, _ = collect(gmail, scope, cursor)
    again, _ = collect(gmail, scope, cursor)
    assert [e.event_id for e in again] == [e.event_id for e in first]


def test_history_ids_with_gaps_lose_no_mail(mailbox, scope):
    """이력 번호가 1씩 오르지 않아도 사이의 메일을 놓치지 않는다."""
    gmail = GmailChanges(mailbox)
    _, cursor = collect(gmail, scope, None)
    interview_mail(mailbox, "m1")
    mailbox.mark_read("m1")
    interview_mail(mailbox, "m2")

    events, _ = collect(gmail, scope, cursor)
    assert [e.resource_id for e in events] == ["m1", "m2"]


def test_same_mail_in_another_account_is_another_event(mailbox, scope):
    gmail = GmailChanges(mailbox)
    _, cursor = collect(gmail, scope, None)
    interview_mail(mailbox)
    other = scope.model_copy(update={"account_id": uuid4()})

    mine, _ = collect(gmail, scope, cursor)
    theirs, _ = collect(gmail, other, cursor)
    assert mine[0].event_id != theirs[0].event_id
