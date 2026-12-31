"""메일 알림의 저장, 교체, 삭제. 알림은 모두 지어낸 값이고 AWS에 연결하지 않는다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import PushNotification
from app.integration.connections import (
    GMAIL,
    TokenUnavailable,
    mail_notices,
)
from app.integration.mail_notices import KEEP_FOR, MailNotices, SavedNotice
from app.proactivity.store import Store
from app.proactivity.store import metadata as proactivity
from tests.integration.test_connections import CLIENT, ME, OTHER, FakeKms, engine, error, kms, store  # noqa: F401

NOW = datetime(2030, 1, 1, 9, tzinfo=UTC)
SENDER = "운영팀 <staff@meetup.example>"


@pytest.fixture
def clock():
    return [NOW]


@pytest.fixture
def notices(store, engine, clock):  # noqa: F811
    proactivity.create_all(engine)
    for owner in (ME, OTHER):
        store.save(owner, GMAIL, CLIENT, "fake-token")
    return MailNotices(store, b"k" * 32, now=lambda: clock[0])


@pytest.fixture
def pushes(engine):  # noqa: F811
    return Store(engine, now=lambda: NOW)


def saved(message, sender=SENDER, minutes=0):
    return SavedNotice(uuid4(), NOW + timedelta(minutes=minutes), message, "행사 안내", sender)


def add(notices, store, pushes, notice, owner=ME, **options):  # noqa: F811
    push = PushNotification(
        kind="mail", reference_id=notice.notice_id, expires_at=NOW + timedelta(hours=2)
    )
    return notices.add(
        owner,
        store.load(owner, GMAIL),
        notice,
        lambda conn: pushes.queue_push(conn, owner, push),
        **options,
    )


def queued(pushes):
    return {item.push.reference_id for item in pushes.unsent_pushes()}


def rows(engine):  # noqa: F811
    with engine.connect() as conn:
        return conn.execute(sa.select(mail_notices).order_by(mail_notices.c.received_at)).all()


def test_correction_leaves_only_the_latest_notice(notices, store, pushes, engine):  # noqa: F811
    first, second = saved("B홀로 바뀌었어요."), saved("C홀로 정정됐어요.", minutes=20)
    assert add(notices, store, pushes, first)
    # 서버를 다시 켜도 같은 주소의 앞 알림을 찾는다.
    restarted = MailNotices(store, b"k" * 32, now=lambda: NOW)
    (found,) = restarted.from_sender(ME, "STAFF@meetup.example")
    assert found == first
    assert restarted.from_sender(ME, "other@meetup.example") == []

    assert add(restarted, store, pushes, second, replaces=[found.notice_id])
    assert restarted.from_sender(ME, SENDER) == [second]
    assert restarted.get(ME, first.notice_id) is None and not restarted.valid(ME, first.notice_id)
    old, new = rows(engine)
    assert old.replaced_by == new.notice_id and old.matter_id == new.matter_id
    assert queued(pushes) == {first.notice_id, second.notice_id}


def test_latest_notice_lists_every_earlier_one(notices, store, pushes, engine):  # noqa: F811
    first, second, other, last = (saved(str(n), minutes=n) for n in range(4))
    add(notices, store, pushes, first)
    add(notices, store, pushes, second, replaces=[first.notice_id])
    add(notices, store, pushes, other)
    # 따로 알린 두 가지가 한 일로 밝혀지면 하나로 잇는다.
    add(notices, store, pushes, last, replaces=[second.notice_id, other.notice_id])
    assert notices.get(ME, last.notice_id).replaces == (
        first.notice_id,
        second.notice_id,
        other.notice_id,
    )
    assert len({row.matter_id for row in rows(engine)}) == 1


def test_recent_shows_valid_notices_from_every_sender_newest_first(
    notices,
    store,  # noqa: F811
    pushes,
    clock,
    monkeypatch,
):
    monkeypatch.setattr("app.integration.mail_notices.RECENT", 2)
    first, second, other, last = (
        saved(str(n), sender=f"s{n}@meetup.example", minutes=n) for n in range(4)
    )
    for notice in (last, first, other):
        add(notices, store, pushes, notice)
    add(notices, store, pushes, second, replaces=[first.notice_id])
    add(notices, store, pushes, saved("남의 알림", minutes=9), owner=OTHER)
    assert notices.recent(ME) == ([last, other], 1)
    clock[0] += KEEP_FOR
    assert notices.recent(ME) == ([], 0)


def test_only_the_exact_address_is_the_same_sender(notices, store, pushes):  # noqa: F811
    add(notices, store, pushes, saved("B홀"))
    add(notices, store, pushes, saved("주소 없음", sender="", minutes=1))
    for sender in ("운영팀 <staff@other.example>", '"staff@meetup.example" <ad@other.example>', ""):
        assert notices.from_sender(ME, sender) == []


def test_failed_push_request_keeps_the_earlier_notice(notices, store, pushes):  # noqa: F811
    first, second = saved("B홀"), saved("C홀", minutes=1)
    add(notices, store, pushes, first)

    def broken(conn):
        raise sa.exc.OperationalError("insert", {}, Exception())

    with pytest.raises(sa.exc.OperationalError):
        notices.add(ME, store.load(ME, GMAIL), second, broken, replaces=[first.notice_id])
    assert notices.from_sender(ME, SENDER) == [first]
    assert queued(pushes) == {first.notice_id}


def test_same_mail_again_changes_nothing(notices, store, pushes, engine):  # noqa: F811
    first, second = saved("B홀"), saved("C홀", minutes=1)
    add(notices, store, pushes, first)
    add(notices, store, pushes, second, replaces=[first.notice_id])
    before = rows(engine)
    assert add(notices, store, pushes, first, replaces=[second.notice_id])
    assert rows(engine) == before and notices.from_sender(ME, SENDER) == [second]


@pytest.mark.parametrize("change", ["disconnect", "reconnect"])
def test_connection_change_erases_notices_and_refuses_late_ones(
    notices,
    store,  # noqa: F811
    pushes,
    engine,  # noqa: F811
    change,
):
    kept = saved("남의 알림")
    add(notices, store, pushes, saved("B홀"))
    add(notices, store, pushes, kept, owner=OTHER)
    before = store.load(ME, GMAIL)
    if change == "disconnect":
        store.delete(ME, GMAIL)
    else:
        store.save(ME, GMAIL, CLIENT, "fake-token-2")
    late = saved("늦은 판단")
    assert not notices.add(ME, before, late, lambda conn: pytest.fail("발송 요청"))
    assert [row.notice_id for row in rows(engine)] == [kept.notice_id]


def test_disconnecting_during_a_save_leaves_nothing(notices, store, pushes, engine):  # noqa: F811
    notice = saved("B홀")
    with ThreadPoolExecutor(1) as pool:

        def queue(conn):
            deleting.append(pool.submit(store.delete, ME, GMAIL))
            with pytest.raises(TimeoutError):
                deleting[0].result(timeout=0.3)

        deleting = []
        assert notices.add(ME, store.load(ME, GMAIL), notice, queue)
        assert deleting[0].result(timeout=10)
    assert rows(engine) == []


def test_other_people_can_neither_read_nor_replace(notices, store, pushes):  # noqa: F811
    mine = saved("B홀")
    add(notices, store, pushes, mine)
    assert notices.get(OTHER, mine.notice_id) is None and notices.from_sender(OTHER, SENDER) == []
    add(notices, store, pushes, saved("C홀", minutes=1), owner=OTHER, replaces=[mine.notice_id])
    assert notices.valid(ME, mine.notice_id)


def test_notices_expire_after_thirty_days(notices, store, pushes, engine, clock):  # noqa: F811
    notice = saved("B홀")
    add(notices, store, pushes, notice)
    clock[0] = NOW + KEEP_FOR - timedelta(seconds=1)
    assert notices.valid(ME, notice.notice_id) and notices.purge() == 0
    clock[0] = NOW + KEEP_FOR
    assert not notices.valid(ME, notice.notice_id) and notices.from_sender(ME, SENDER) == []
    assert notices.purge() == 1 and rows(engine) == []


def test_long_text_fits_one_kms_request(notices, store, pushes, kms):  # noqa: F811
    notice = SavedNotice(uuid4(), NOW, '가"\x1f' * 3000, "나" * 300, "🙂" * 300)
    add(notices, store, pushes, notice)
    assert max(len(text) for *_, text in kms._sealed.values()) <= 4096
    read = notices.get(ME, notice.notice_id)
    assert read.message.startswith('가" 가"') and read.subject and read.sender


def test_kms_outage_saves_nothing(notices, store, pushes, kms, engine):  # noqa: F811
    kms.failure = error("ThrottlingException", "Encrypt")
    with pytest.raises(TokenUnavailable):
        add(notices, store, pushes, saved("B홀"))
    assert rows(engine) == [] and queued(pushes) == set()
