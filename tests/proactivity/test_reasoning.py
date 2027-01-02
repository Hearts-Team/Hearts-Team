"""문자 정보와 일정에서 충돌과 임박한 마감 찾기. 모두 가상 자료다."""

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import (
    CalendarEvent,
    CalendarSnapshot,
    IncomingNotification,
    NotificationFacts,
    Proposal,
    Scope,
    TimeWindow,
)
from app.contracts.proactivity import ConflictRef
from app.proactivity.reasoning import CALENDAR_MAX_AGE, Doubt, Findings, Gap, assess, find
from app.proactivity.store import Store, metadata

EXAMPLES = Path(__file__).parents[2] / "examples" / "notifications"
KST = timezone(timedelta(hours=9))
NOW = datetime(2030, 4, 8, 10, tzinfo=KST)
ACCOUNT = uuid4()


def at(text, tz=KST):
    """'9 15:00'은 4월 9일 15시."""
    day, clock = text.split()
    hour, minute = map(int, clock.split(":"))
    return datetime(2030, 4, int(day), hour, minute, tzinfo=tz)


def event(title, start, end, tz=KST):
    window = TimeWindow(start=at(start, tz), end=at(end, tz))
    return CalendarEvent(event_id=f"id-{title}", revision="r1", title=title, window=window)


def calendar(*events, period=("8 00:00", "30 00:00")):
    window = TimeWindow(start=at(period[0]), end=at(period[1]))
    return CalendarSnapshot(account_id=ACCOUNT, synced_at=NOW, period=window, events=events)


def synced(synced_at, *events, **options):
    return calendar(*events, **options).model_copy(update={"synced_at": synced_at})


def visit(start="9 15:00", subject="가상미용실 예약", tz=KST):
    return NotificationFacts(subject=subject, starts_at=at(start, tz))


def found(facts, *events, **options):
    findings = find(facts, calendar(*events, **options), NOW)
    return {overlap.title: overlap.doubts for overlap in findings.overlaps}


def scene(name):
    data = json.loads((EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    evidence = (EXAMPLES / "booking" / f"{name}-evidence.json").read_text(encoding="utf-8")
    source = json.loads(evidence)["proposal_evidence"]["source"]
    received = IncomingNotification.model_validate(data["notification"]).occurred_at
    return data, json.loads(evidence), NotificationFacts.model_validate(source["facts"]), received


def test_dental_example_finds_the_meeting_and_not_the_visit_itself():
    data, evidence, facts, received = scene("dental")
    own = CalendarEvent.model_validate(evidence["candidate"]["event"])
    ref = ConflictRef.model_validate(evidence["proposal_evidence"]["conflict"])
    meeting = event("팀 회의", "9 15:00", "9 16:00").model_copy(
        update=ref.model_dump(include={"event_id", "revision"})
    )
    snapshot = calendar(own, meeting).model_copy(update={"account_id": ref.account_id})
    findings = find(facts, snapshot, received)
    [overlap] = findings.overlaps
    assert (overlap.title, overlap.doubts) == ("팀 회의", ())
    assert overlap.conflict == ref
    assert findings.covered and findings.deadline is None

    # 찾은 근거를 그대로 저장할 수 있다.
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    metadata.create_all(engine)
    store, me = Store(engine, lambda: received), Scope(user_id=uuid4(), assistant_id=uuid4())
    proposal = Proposal.model_validate(data["proposal"])
    store.add_proposal(me, proposal, uuid4(), conflict=overlap.conflict)
    assert store.get_proposal(me, proposal.proposal_id).conflict == ref


def test_checkup_example_is_near_although_more_than_24_hours_remain():
    _, _, facts, received = scene("checkup")
    assert facts.deadline - received > timedelta(hours=24)
    findings = find(facts, calendar(), received)
    assert findings == Findings(deadline=facts.deadline)


@pytest.mark.parametrize(
    ("start", "end", "clashes"),
    [
        ("9 14:00", "9 15:00", False),  # 예약이 시작할 때 끝난다
        ("9 14:00", "9 15:01", True),
        ("9 14:30", "9 15:30", True),
        ("9 15:10", "9 15:20", True),  # 예약 안에 들어 있다
        ("9 14:00", "9 17:00", True),  # 예약을 감싼다
        ("9 15:59", "9 17:00", True),
        ("9 16:00", "9 17:00", False),  # 예약이 끝날 때 시작한다
        ("10 15:00", "10 16:00", False),  # 시각은 같고 날짜가 다르다
    ],
)
def test_edges_of_a_visit_whose_length_is_known(start, end, clashes):
    own = event("미용실", "9 15:00", "9 16:00")
    other = event("팀 회의", start, end)
    assert found(visit(), own, other) == ({"팀 회의": ()} if clashes else {})


def test_times_in_different_zones_are_compared_as_the_same_moment():
    # 한국 15시는 UTC 6시다. 숫자만 비교하면 앞의 것을 놓치고 뒤의 것을 잘못 찾는다.
    same_moment = event("화상 회의", "9 05:30", "9 06:30", tz=UTC)
    same_digits = event("해외 발표", "9 14:30", "9 15:30", tz=UTC)
    assert found(visit(), same_moment, same_digits) == {"화상 회의": ()}


def test_events_that_cross_midnight():
    night = event("야간 근무", "9 22:00", "10 06:00")
    assert found(visit("10 05:30", "공항 버스"), night) == {"야간 근무": ()}
    assert found(visit("10 06:00", "공항 버스"), night) == {}
    # 예약이 자정을 넘는 경우
    dawn = event("새벽 배송 받기", "10 00:30", "10 01:00")
    assert found(visit("9 23:00", "심야 영화"), dawn) == {"새벽 배송 받기": (Doubt.LENGTH,)}


def test_unknown_length_is_doubtful_only_when_the_length_matters():
    running = event("팀 회의", "9 14:30", "9 15:30")
    soon = event("저녁 약속", "9 17:30", "9 19:00")
    late = event("야간 수업", "9 18:00", "9 20:00")
    # 확실한 것이 앞에 온다. 짐작한 길이인 3시간 뒤에 시작하는 것은 찾지 않는다.
    findings = find(visit(), calendar(soon, late, running), NOW)
    assert [(o.title, o.doubts) for o in findings.overlaps] == [
        ("팀 회의", ()),
        ("저녁 약속", (Doubt.LENGTH,)),
    ]


@pytest.mark.parametrize("title", ["가상미용실 예약", "미용실", "미용실 예약"])
def test_the_visit_itself_is_not_a_conflict(title):
    assert found(visit(), event(title, "9 15:00", "9 16:00")) == {}


def test_what_may_be_the_visit_itself_is_reported_with_doubt():
    # 이름으로는 같은 일인지 알 수 없다.
    assert found(visit(), event("머리 자르기", "9 15:00", "9 16:00")) == {
        "머리 자르기": (Doubt.SAME,)
    }
    # 이름의 일부만 같은 다른 예약을 자신으로 보고 버리면 충돌을 놓친다.
    clinic = event("가상치과 예약 안내", "9 15:00", "9 16:00")
    assert found(visit(subject="가상미용실 예약 안내"), clinic) == {
        "가상치과 예약 안내": (Doubt.SAME,)
    }
    # 바뀌기 전의 시각으로 적혀 있을 수 있다.
    assert found(visit(), event("미용실", "9 14:30", "9 15:30")) == {"미용실": (Doubt.SAME,)}
    # 예약 자신을 찾았으면 같은 시각의 다른 일정은 확실히 다른 일이다.
    own = event("미용실", "9 15:00", "9 16:00")
    assert found(visit(), own, event("머리 자르기", "9 15:00", "9 16:00")) == {"머리 자르기": ()}


def test_all_day_events_are_reported_with_doubt():
    trip = event("제주 여행", "9 00:00", "11 00:00")
    assert found(visit(), trip) == {"제주 여행": (Doubt.ALL_DAY,)}


@pytest.mark.parametrize(
    ("period", "covered"),
    [
        (("9 15:00", "9 18:00"), True),  # 짐작한 길이까지 딱 맞게 덮는다
        (("9 15:00", "9 17:59"), False),
        (("9 15:01", "10 00:00"), False),
        (("10 00:00", "11 00:00"), False),
    ],
)
def test_a_time_outside_the_period_is_not_called_free(period, covered):
    findings = find(visit(), calendar(period=period), NOW)
    assert (findings.overlaps, findings.covered) == ((), covered)


def test_a_conflict_is_reported_even_if_the_period_is_cut_short():
    meeting = event("팀 회의", "9 14:30", "9 15:30")
    findings = find(visit(), calendar(meeting, period=("9 00:00", "9 16:00")), NOW)
    assert [overlap.title for overlap in findings.overlaps] == ["팀 회의"]
    assert not findings.covered


def test_a_visit_that_already_started_is_not_reported():
    meeting = event("팀 회의", "8 09:00", "8 12:00")
    assert found(visit("8 10:00"), meeting) == {}
    assert found(visit("8 10:01"), meeting) == {"팀 회의": ()}


@pytest.mark.parametrize(
    ("subject", "deadline", "now", "near"),
    [
        ("도서 반납", "10 23:59", "8 23:59", False),  # 이틀 전의 마지막 순간
        ("도서 반납", "10 23:59", "9 00:00", True),  # 하루 전이 되는 순간
        ("자동차 검사", "10 00:00", "8 00:00", True),  # 0시 마감은 9일의 끝이다
        ("자동차 검사", "10 00:01", "8 23:59", False),
        ("세금 납부", "8 18:00", "8 17:59", True),  # 오늘 마감
    ],
)
def test_a_deadline_is_near_from_the_day_before(subject, deadline, now, near):
    facts = NotificationFacts(subject=subject, deadline=at(deadline))
    findings = find(facts, calendar(), at(now))
    assert findings.deadline == (facts.deadline if near else None)
    # 아직 이르면 언제 다시 볼지 알려 주고, 그때 보면 임박한 것으로 찾는다.
    if near:
        assert findings.look_again_at is None
    else:
        assert find(facts, calendar(), findings.look_again_at).deadline == facts.deadline


@pytest.mark.parametrize("now", ["8 18:00", "8 18:01", "9 18:00"])
def test_a_passed_deadline_is_not_near(now):
    facts = NotificationFacts(subject="반품 신청", deadline=at("8 18:00"))
    assert find(facts, calendar(), at(now)) == Findings()


def test_the_day_is_counted_in_the_zone_of_the_user():
    # UTC로는 9일 20시까지지만 한국에서는 10일 5시까지다. UTC 날짜로 세면 하루 일찍 알린다.
    facts = NotificationFacts(subject="해외 등록", deadline=at("9 20:00", UTC))
    assert find(facts, calendar(), at("8 23:59")).deadline is None
    assert find(facts, calendar(), at("9 00:00")).deadline == facts.deadline


def test_a_start_and_a_deadline_are_both_checked():
    facts = NotificationFacts(
        subject="가상공연 예매", starts_at=at("9 19:00"), deadline=at("8 23:59")
    )
    findings = find(facts, calendar(event("저녁 약속", "9 18:00", "9 20:00")), NOW)
    assert [overlap.title for overlap in findings.overlaps] == ["저녁 약속"]
    assert findings.deadline == facts.deadline


def test_nothing_to_compare():
    meeting = event("팀 회의", "9 15:00", "9 16:00")
    facts = NotificationFacts(subject="포인트 적립 안내")
    assert find(facts, calendar(meeting), NOW) == Findings()


def test_a_clock_without_a_zone_is_refused():
    with pytest.raises(TypeError):
        find(visit(), calendar(), NOW.replace(tzinfo=None))


MOMENT = timedelta(microseconds=1)
MEETING = event("팀 회의", "9 14:30", "9 15:30")


def test_an_empty_calendar_is_free_but_a_missing_one_is_unknown():
    assert assess(visit(), calendar(), NOW) == Findings()
    assert assess(visit(), None, NOW) == Findings(gap=Gap.MISSING)


@pytest.mark.parametrize(
    ("synced_at", "gap"),
    [
        (NOW, None),
        (NOW - CALENDAR_MAX_AGE, None),  # 한도까지는 믿는다
        (NOW - CALENDAR_MAX_AGE - MOMENT, Gap.STALE),
        (NOW - timedelta(days=1), Gap.STALE),
        (NOW + MOMENT, Gap.FUTURE),
        (NOW + timedelta(days=1), Gap.FUTURE),
        # 한국 10시는 UTC 1시고 뉴욕의 전날 20시다. 숫자만 비교하면 셋 다 반대로 판단한다.
        (at("8 01:00", UTC), None),
        (at("7 20:00", timezone(timedelta(hours=-5))), None),
        (at("8 09:58", UTC), Gap.FUTURE),
    ],
)
def test_a_calendar_is_trusted_only_for_a_while(synced_at, gap):
    findings = assess(visit(), synced(synced_at, MEETING), NOW)
    # 이미 옮겨졌을 수 있는 충돌은 돌려주지 않는다.
    assert [o.title for o in findings.overlaps] == ([] if gap else ["팀 회의"])
    assert findings.gap == gap
    # 비어 있어도 겹치지 않는다고 하지 않는다.
    assert assess(visit(), synced(synced_at), NOW).gap == gap


@pytest.mark.parametrize(
    ("subject", "start"),
    [("가상공연 관람", "9 19:00"), ("자동차 정비", "12 09:00"), ("고속버스 탑승", "8 10:01")],
)
def test_a_fresh_calendar_that_does_not_reach_the_visit_is_unknown(subject, start):
    facts = visit(start, subject)
    short = calendar(period=("8 00:00", "8 10:30"))
    assert assess(facts, short, NOW) == Findings(gap=Gap.PERIOD)
    assert assess(facts, calendar(), NOW) == Findings()


def test_a_conflict_in_a_fresh_calendar_stands_even_if_the_period_is_cut_short():
    # 나머지 시간은 모르지만 찾은 충돌은 사실이다.
    findings = assess(visit(), calendar(MEETING, period=("9 00:00", "9 16:00")), NOW)
    assert [overlap.title for overlap in findings.overlaps] == ["팀 회의"]
    assert findings.gap == Gap.PERIOD


UNUSABLE = [None, synced(NOW - timedelta(days=1), MEETING), synced(NOW + timedelta(hours=1))]


@pytest.mark.parametrize("broken", UNUSABLE, ids=["missing", "stale", "future"])
def test_calendar_trouble_does_not_hide_a_deadline(broken):
    due = NotificationFacts(subject="도서 반납", deadline=at("9 18:00"))
    assert assess(due, broken, NOW) == Findings(deadline=due.deadline)
    early = NotificationFacts(subject="세금 납부", deadline=at("20 18:00"))
    assert assess(early, broken, NOW) == Findings(look_again_at=at("19 00:00"))
    # 예약과 마감이 함께 있으면 마감은 찾고, 예약은 확인하지 못했다고 한다.
    both = NotificationFacts(subject="공연 예매", starts_at=at("9 19:00"), deadline=at("8 23:59"))
    findings = assess(both, broken, NOW)
    assert findings.deadline == both.deadline
    assert (findings.overlaps, findings.covered) == ((), False)


@pytest.mark.parametrize("broken", UNUSABLE, ids=["missing", "stale", "future"])
def test_a_calendar_that_is_not_needed_is_not_asked_for_again(broken):
    assert assess(NotificationFacts(subject="포인트 적립 안내"), broken, NOW) == Findings()
    assert assess(visit("8 10:00"), broken, NOW) == Findings()  # 이미 시작했다
    assert assess(visit("8 10:01"), broken, NOW).gap


def test_examples_with_a_calendar_that_cannot_be_trusted():
    _, _, dental, received = scene("dental")
    meeting = event("팀 회의", "9 15:00", "9 16:00")
    own = event("치과", "9 15:00", "9 15:30")
    fresh = assess(dental, synced(received, own, meeting), received)
    assert [overlap.title for overlap in fresh.overlaps] == ["팀 회의"] and fresh.covered
    yesterday = synced(received - timedelta(days=1), own, meeting)
    assert assess(dental, yesterday, received) == Findings(gap=Gap.STALE)
    # 건강검진은 마감만 있어 일정을 받지 못해도 알릴 수 있다.
    _, _, checkup, received = scene("checkup")
    assert assess(checkup, None, received) == Findings(deadline=checkup.deadline)


def test_find_leaves_the_age_to_the_caller():
    # Runtime은 자신의 기준으로 확인한 일정을 넘기므로 같은 한도를 두 번 적용하지 않는다.
    old = synced(NOW - timedelta(days=1), MEETING)
    findings = find(visit(), old, NOW)
    assert [overlap.title for overlap in findings.overlaps] == ["팀 회의"] and findings.covered


def test_clinic_and_team_meeting_at_same_instant_are_distinct():
    visit_at_three = visit(subject="치과 예약")
    assert found(visit_at_three, event("팀 회의", "9 15:00", "9 16:00")) == {"팀 회의": ()}
    ambiguous = "치과 팀 회의"
    assert found(visit_at_three, event(ambiguous, "9 15:00", "9 16:00")) == {
        ambiguous: (Doubt.SAME,)
    }
    assert found(visit_at_three, event("치과 예약", "9 15:00", "9 16:00")) == {}
