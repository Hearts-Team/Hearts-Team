"""알림의 접수를 저장하고 다시 읽기. 모두 가상 자료다."""

from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import NotificationFacts, Proposal, Scope, TimeWindow
from app.proactivity.booking_store import BookingStore, Periods, Receipt
from app.proactivity.store import ProposalRecord, StoredProposal, metadata, receipts

from .conftest import NOW

ME = Scope(user_id=uuid4(), assistant_id=uuid4())
WINDOW = TimeWindow(start=NOW + timedelta(hours=3), end=NOW + timedelta(hours=4))


@pytest.fixture
def store(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'booking.db'}")
    metadata.create_all(engine)
    yield BookingStore(engine, lambda: NOW)
    engine.dispose()


def receipt(periods):
    number = uuid4()
    return Receipt(
        event_id=number,
        notification_id=number,
        digest="0" * 64,
        occurred_at=NOW,
        calendar_id=uuid4(),
        revision=uuid4(),
        periods=periods,
        review_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )


def saved(store):
    with store._engine.connect() as conn:
        return conn.scalar(sa.select(receipts.c.periods))


def test_what_was_read_from_a_message_survives_a_restart(store):
    facts = NotificationFacts(subject="도예 수업", starts_at=NOW + timedelta(hours=5))
    item = receipt(Periods(original=None, windows=(), facts=facts))
    assert store.receive(ME, item.notification_id, (item,)) == [item]
    assert store.receive(ME, item.notification_id) == [item]
    [(owner, due)] = store.due()
    assert owner == ME and due.periods.facts == facts


def test_a_moved_deadline_replaces_only_the_one_it_can_mean(store):
    def told(subject, days, *, review=1, owner=ME):
        facts = NotificationFacts(subject=subject, deadline=NOW + timedelta(days=days))
        item = receipt(Periods(original=None, windows=(), facts=facts))
        item = item.model_copy(update={"review_at": NOW + timedelta(days=review)})
        store.receive(owner, item.notification_id, (item,))
        return item

    def waiting(item, owner=ME):
        return store.receive(owner, item.notification_id)[0].review_at is not None

    other = Scope(user_id=uuid4(), assistant_id=uuid4())
    old, repeated = told("건강검진", 9), told("건강 검진", 9)
    different, theirs = told("건강검진 결과 상담", 9), told("건강검진", 9, owner=other)
    new = told("건강검진", 30)
    store.replace_deadline(ME, new)
    assert not waiting(old) and not waiting(repeated)
    assert waiting(new) and waiting(different) and waiting(theirs, other)
    # 이름이 같은 마감이 둘이면 어느 것이 바뀌었는지 모른다.
    first, second = told("도서 반납", 5), told("도서 반납", 8)
    store.replace_deadline(ME, told("도서 반납", 20))
    assert waiting(first) and waiting(second)
    # 하나를 이미 알렸어도 둘이다. 알림을 보고 연장한 것은 알린 쪽일 수 있다.
    soon, later = told("책 반납", 2), told("책 반납", 5)
    due = NOW + timedelta(days=2)
    proposal = Proposal(
        proposal_id=uuid4(), kind="deadline_approaching", message="책 반납", expires_at=due
    )
    store.add_proposal(ME, proposal, soon.event_id, deadline=due)
    store.reviewed(ME, soon, None)
    store.replace_deadline(ME, told("책 반납", 20))
    assert waiting(later)


def test_the_plan_a_message_told_about_is_remembered(store):
    facts = NotificationFacts(subject="도예 수업", starts_at=NOW + timedelta(hours=5))
    item = receipt(Periods(original=None, windows=(), facts=facts))
    other = receipt(Periods(original=None, windows=(), facts=facts))
    for one in (item, other):
        store.receive(ME, one.notification_id, (one,))
    plan, version = uuid4(), uuid4()
    store.link(Scope(user_id=uuid4(), assistant_id=ME.assistant_id), item, plan, version)
    assert store.receive(ME, item.notification_id) == [item]
    store.link(ME, item, plan, version)
    linked = item.model_copy(update={"calendar_id": plan, "revision": version})
    assert store.receive(ME, item.notification_id) == [linked]
    assert store.receive(ME, other.notification_id) == [other]


def test_a_registered_plan_is_saved_as_before(store):
    """앞 버전의 서버로 되돌려도 읽을 수 있게, 쓰지 않는 값은 적지 않는다."""
    item = receipt(Periods(original=WINDOW, windows=(WINDOW,)))
    store.receive(ME, item.notification_id, (item,))
    assert set(saved(store)) == {"original", "windows"}
    changed = Periods(original=None, windows=(WINDOW,))
    assert store.prepare_offer(ME, item, changed)
    assert saved(store)["original"] is None and set(saved(store)) == {"original", "windows"}
    assert store.receive(ME, item.notification_id)[0].periods == changed


def test_an_edited_entry_is_looked_at_even_when_many_are_waiting(store):
    windows = Periods(original=None, windows=(WINDOW,))
    later, done = (
        receipt(windows).model_copy(update={"review_at": at}) for at in (WINDOW.start, None)
    )
    for item in (later, done, *(receipt(windows) for _ in range(101))):
        store.receive(ME, item.notification_id, (item,))
    assert len(store.due()) == 100
    assert store.due({Scope(user_id=uuid4(), assistant_id=ME.assistant_id)}) == store.due()
    assert store.due({ME}) == [*store.due(), (ME, later)]


def test_a_receipt_follows_the_entry_only_until_it_is_offered(store):
    """제안한 뒤에 바꾸면 사용자가 본 것과 다른 조건으로 확인하게 된다."""
    item = receipt(Periods(original=WINDOW, windows=(WINDOW,)))
    store.receive(ME, item.notification_id, (item,))
    edited = item.model_copy(update={"revision": uuid4()})
    assert store.renew(ME, item, edited)
    assert store.receive(ME, item.notification_id) == [edited]
    proposal = Proposal(
        proposal_id=uuid4(), kind="schedule_conflict", message="가상 제안", expires_at=WINDOW.start
    )
    store.add_proposal(ME, proposal, item.event_id)
    assert not store.renew(ME, edited, edited.model_copy(update={"revision": uuid4()}))
    assert store.receive(ME, item.notification_id) == [edited]


@pytest.mark.parametrize("state", ["valid", "expired", "accepted", "uncertain", "resolved"])
def test_a_problem_is_free_again_only_when_nobody_answered(store, state):
    """답하지 않은 채 기간만 지났으면 아직 돕지 못한 일이므로 다시 제안할 수 있다."""
    number, problem = uuid4(), uuid4()
    proposal = Proposal(
        proposal_id=number, kind="schedule_conflict", message="가상 제안", expires_at=WINDOW.start
    )
    saved = StoredProposal(proposal, uuid4(), None, None, None)
    record = ProposalRecord(
        saved, problem, starts_at=WINDOW.end, reference_until=NOW + timedelta(days=1)
    )
    assert store.offer(ME, record, [])
    if state in ("accepted", "uncertain"):
        assert store.hold_problem(ME, number, problem, state) == "held"
    elif state == "resolved":
        assert store.resolve_proposal(ME, number)
    if state != "valid":
        store._now = lambda: WINDOW.start
    found = [one.saved.proposal.proposal_id for one in store.taken(ME)]
    assert found == ([] if state == "expired" else [number])
    assert store.taken(Scope(user_id=uuid4(), assistant_id=ME.assistant_id)) == []
