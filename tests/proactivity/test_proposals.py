"""제안을 만들어 저장하고 같은 일을 다시 제안하지 않기. 모두 가상 자료이고 실제 모델을 부르지 않는다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from threading import Barrier
from time import sleep
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.contracts import CalendarEvent, Event, NotificationFacts, Scope, TimeWindow
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ConflictRef, StaleProblem
from app.core.config import ModelRole
from app.proactivity.detection import UnknownReason
from app.proactivity.grouping import Match
from app.proactivity.reasoning import Proposals
from app.proactivity.store import proposals, pushes

from .test_decision import reading
from .test_detection import BROKEN, aws_error, no_wait
from .test_reasoning import NOW, at, event, scene, synced

ME = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
OTHER = Scope(user_id=uuid4(), assistant_id=uuid4())
MEETING = event("팀 회의", "9 14:30", "9 16:00")
MINE = reading("yes")


class Model:
    """정해 둔 답을 차례로 돌려준다. 알릴지 묻는 것과 같은 일인지 묻는 것을 모두 받는다."""

    def __init__(self, *results):
        self.results = list(results)
        self.planned = len(self.results)
        self.prompts = []

    def with_structured_output(self, schema, include_raw):
        self.schema = schema
        return self

    async def ainvoke(self, prompt):
        self.prompts.append(prompt[1][1])
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        parsed, stop = result
        assert parsed is None or isinstance(parsed, self.schema)
        raw = type("Raw", (), {"response_metadata": {"stopReason": stop}})
        return {"parsed": parsed, "raw": raw}


def same(verdict="same", case=1):
    case = None if verdict == "new" else case
    return Match(reason="이유", verdict=verdict, case=case, ended=False), "tool_use"


def message(subject, starts=None, deadline=None, scope=ME, received=NOW, **fields):
    facts = NotificationFacts(
        subject=subject, starts_at=starts and at(starts), deadline=deadline and at(deadline)
    )
    values = {
        "event_id": uuid4(),
        "source": "messages",
        "event_type": "notification_received",
        "resource_id": "clinic-source",
        "revision": "s1",
        "occurred_at": received,
        "payload": facts.model_dump(mode="json"),
    }
    return Event(scope=scope, **(values | fields))


def inspect(service, proposal, scope=ME):
    return asyncio.run(service.inspect(scope, proposal.proposal_id))


def take(service, proposal, reason="accepted", scope=ME, ref=None):
    """Runtime이 이 일을 맡았다고 알린다."""
    ref = ref or inspect(service, proposal, scope).problem_ref
    return asyncio.run(service.hold(scope, proposal.proposal_id, ref, reason))


@pytest.fixture
def service(open_store):
    """부를 때마다 서버를 다시 켠 것처럼 같은 DB를 새로 연다."""

    def _open(*results, now=NOW):
        return Proposals(open_store(now), Model(*results), lambda: now, no_wait)

    return _open


def booked(one, title=None):
    """소식의 예약을 캘린더에 적어 둔 것. 있으면 사용자의 일인지 LLM에 묻지 않는다."""
    facts = NotificationFacts.model_validate(one.payload)
    window = TimeWindow(start=facts.starts_at, end=facts.starts_at + timedelta(minutes=30))
    title = title or facts.subject
    return CalendarEvent(event_id="own", revision="r1", title=title, window=window)


def receive(service, one, *events, now=NOW, listed=True):
    """일정을 방금 가져왔다고 보고 판단한다. 모델을 정한 횟수만큼만 불렀는지도 확인한다."""
    events = events or (MEETING,)
    if listed and one.payload["starts_at"]:
        events += (booked(one),)
    proposal = asyncio.run(service.evaluate(one, synced(now, *events)))
    assert len(service._model.prompts) == service._model.planned
    return proposal


def saved(service, scope=ME):
    """저장된 제안을 만든 순서대로."""
    with service._store._engine.connect() as conn:
        query = sa.select(proposals).where(proposals.c.user_id == scope.user_id)
        return conn.execute(query.order_by(proposals.c.expires_at)).mappings().all()


def test_the_name_the_user_wrote_is_used_for_the_same_visit(service):
    """LLM이 같은 예약이라고 답한 일정의 이름으로 제안한다. 다음 문자가 또 달리 불러도 한 번만 알린다."""
    first = message("치과 진료 예약", "9 15:00")
    own = booked(first, "가상치과 가기")
    answer = reading(events=[("yes", "yes")])
    offered = receive(service(answer), first, MEETING, own, listed=False)
    assert "가상치과 가기가 팀 회의와 겹쳐요" in offered.message
    assert inspect(service(), offered).source.facts.subject == "가상치과 가기"
    again = message("스케일링 예약", "9 15:00")
    assert receive(service(answer), again, MEETING, own, listed=False) is None
    # 같은 시각의 일정 두 개를 모두 같다고 답하면 어느 것인지 모른다.
    other = booked(first, "충치 치료").model_copy(update={"event_id": "other"})
    third = message("검진 안내", "9 15:00")
    both = reading(events=[("yes", "yes"), ("yes", "yes")])
    offered = receive(service(both, same("new")), third, MEETING, own, other, listed=False)
    assert "검진 안내가 팀 회의와" in offered.message


def test_a_deadline_keeps_the_name_in_the_message(service):
    """겹치는 약속이 없어 마감만 알린다. 일정의 이름으로 부르면 무엇의 마감인지 틀린 말이 된다."""
    one = message("건강검진", "9 15:00", "9 19:00")
    own, answer = booked(one, "가상병원 방문"), reading(events=[("yes", "yes")])
    offered = receive(service(answer), one, own, listed=False)
    assert offered.message.startswith("건강검진이 내일(9일) 오후 7시까지예요")


def test_the_same_words_are_the_same_visit_after_it_is_written_down(service):
    """제안한 뒤에 사용자가 그 예약을 다른 이름으로 일정에 적었다. 같은 말로 또 온 문자는 묻지 않아도 안다."""
    first = message("치과 진료 예약", "9 15:00")
    assert receive(service(MINE), first, MEETING, listed=False)
    own, again = booked(first, "가상치과 가기"), message("치과 진료 예약", "9 15:00")
    answer = reading(events=[("yes", "yes")])
    assert receive(service(answer), again, MEETING, own, listed=False) is None


def test_dental_example_is_offered_once(service):
    data, evidence, facts, received = scene("dental")
    evidence = evidence | evidence["proposal_evidence"]
    ref = ConflictRef.model_validate(evidence["conflict"])
    own = CalendarEvent.model_validate(evidence["candidate"]["event"])
    meeting = event("팀 회의", "9 15:00", "9 16:00").model_copy(
        update=ref.model_dump(include={"event_id", "revision"})
    )
    snapshot = synced(received, own, meeting).model_copy(update={"account_id": ref.account_id})
    first = Event(
        scope=ME,
        event_type="notification_received",
        payload=facts.model_dump(mode="json"),
        **{name: value for name, value in evidence["source"].items() if name != "facts"},
    )
    judge = service(now=received)
    proposal = asyncio.run(judge.evaluate(first, snapshot))
    assert proposal.message == "내일(9일) 오후 3시 가상치과 예약이 팀 회의와 겹쳐요."
    assert proposal.expires_at.isoformat() == data["proposal"]["expires_at"]
    stored = judge._store.get_proposal(ME, proposal.proposal_id)
    assert (stored.proposal, stored.event_id) == (proposal, first.event_id)
    assert (stored.conflict, stored.deadline) == (ref, None)
    [push] = judge._store.unsent_pushes()
    assert (push.push.kind, push.push.reference_id) == ("proposal", proposal.proposal_id)
    assert push.push.expires_at == proposal.expires_at

    again = first.model_copy(update={"event_id": uuid4()})
    assert asyncio.run(judge.evaluate(again, snapshot)) is None
    assert len(judge._store.unsent_pushes()) == 1


def test_checkup_example_is_offered_once(service):
    data, evidence, facts, received = scene("checkup")
    source = evidence["proposal_evidence"]["source"]
    fields = {name: value for name, value in source.items() if name != "facts"}
    first = Event(scope=ME, event_type="n", payload=facts.model_dump(mode="json"), **fields)
    judge = service(MINE, now=received)
    # 일정을 받지 못해도 마감은 알린다.
    proposal = asyncio.run(judge.evaluate(first, None))
    assert proposal.message == "가상 건강검진이 내일(31일)까지예요. 처리할 방법을 확인할까요?"
    assert proposal.expires_at.isoformat() == data["proposal"]["expires_at"]
    stored = judge._store.get_proposal(ME, proposal.proposal_id)
    assert (stored.conflict, stored.deadline) == (None, facts.deadline)

    again = first.model_copy(update={"event_id": uuid4()})
    assert asyncio.run(service(MINE, now=received).evaluate(again, None)) is None
    assert len(judge._store.unsent_pushes()) == 1


def test_a_resent_message_is_quiet_even_after_the_proposal_expired(service):
    first = message("도서 반납", deadline="9 23:59")
    assert receive(service(MINE), first)
    # 다시 온 같은 소식은 LLM에 묻지 않는다.
    assert receive(service(), first) is None
    late = at("9 09:00")
    assert receive(service(now=late), first, now=late) is None
    assert len(saved(service())) == 1


@pytest.mark.parametrize("subject", ["치과", "가상 치과 예약", "가상치과 예약 안내"])
def test_another_message_about_the_same_visit_is_quiet_without_the_model(service, subject):
    assert receive(
        service(), message("가상치과 예약", "9 15:00"), event("회의", "9 14:00", "9 16:00")
    )
    # 겹치는 일정이 다른 것으로 바뀌어도 옮길 예약은 같다.
    assert (
        receive(service(), message(subject, "9 15:00"), event("면담", "9 14:00", "9 16:00")) is None
    )


def test_a_differently_worded_message_is_compared_by_meaning(service):
    receive(service(), message("가상치과 예약", "9 15:00"))
    judge = service(same())
    assert receive(judge, message("가상치과 진료 예약 안내", "9 15:00")) is None
    assert "가상치과 예약" in judge._model.prompts[0]


@pytest.mark.parametrize(
    "answers",
    [
        [same("new")],
        [same("maybe")],
        [BROKEN],
        [aws_error("ExpiredTokenException")],
    ],
)
def test_a_visit_that_may_be_different_is_offered(service, answers):
    receive(service(), message("가상치과 예약", "9 15:00"))
    proposal = receive(service(*answers), message("가상미용실 예약", "9 15:00"))
    assert "가상미용실" in proposal.message
    assert len({row["problem_id"] for row in saved(service())}) == 2


def test_offer_write_conflict_does_not_repeat_the_same_match(service, monkeypatch):
    receive(service(), message("가상치과 예약", "9 15:00"))
    judge = service(BROKEN)
    save = judge._store.offer
    writes = []

    def conflict(*args, **kwargs):
        writes.append(True)
        return len(writes) > 1 and save(*args, **kwargs)

    monkeypatch.setattr(judge._store, "offer", conflict)
    assert receive(judge, message("가상미용실 예약", "9 15:00"))
    assert len(writes) == 2 and len(judge._model.prompts) == 1


def test_the_model_chooses_which_of_several_is_the_same(service):
    receive(service(MINE), message("도서 반납", deadline="9 23:59"))
    receive(service(MINE, same("new")), message("재산세 납부", deadline="9 23:59"))
    now = at("9 09:00")
    for case in (1, 2):
        judge = service(MINE, same(case=case), now=now)
        late = message(f"할 일 {case}", deadline="9 23:59")
        proposal = receive(judge, late, now=now)
        # 고른 번호의 일을 이어받는다.
        rows = {row["proposal_id"]: row for row in saved(judge)}
        problem = rows[proposal.proposal_id]["problem_id"]
        [first] = [r for r in rows.values() if r["problem_id"] == problem and r["expires_at"] < now]
        listed = judge._model.prompts[1].split(f"[사건 {case}]")[1].splitlines()[1]
        assert first["source"]["facts"]["subject"] in listed


@pytest.mark.parametrize("state", ["called", "confirmed", "missed"])
def test_a_problem_offered_under_two_numbers_is_one_case(service, state):
    """전화 없이 끝나 새 번호로 다시 제안한 일이다. 모델이 어느 제안을 골라도 맡긴 일을 또 알리지 않는다."""
    judge = service(MINE)
    first = receive(judge, message("건강검진", deadline="9 23:59"))
    take(judge, first)
    judge._store.release_proposal(ME, first.proposal_id)
    now = at("8 13:00")
    judge = service(MINE, now=now)
    second = receive(judge, message("건강검진", deadline="9 23:59", received=now), now=now)
    if state != "missed":
        take(judge, second)
    if state == "confirmed":
        asyncio.run(judge.resolve(ME, second.proposal_id))
    now = at("9 09:00")
    judge = service(MINE, same(case=1), now=now)
    later = message("국가검진", deadline="9 23:59", received=now)
    # 답하지 않고 기간만 지났으면 아직 돕지 못한 일이다.
    assert (receive(judge, later, now=now) is not None) == (state == "missed")
    assert judge._model.prompts[1].count("[사건 ") == 1


@pytest.mark.parametrize("state", ["called", "confirmed", "asked"])
def test_entries_registered_apart_are_separate_cases(service, state):
    """이름이 비슷해도 따로 등록한 항목은 다른 일이다. 하나를 맡겼다고 남은 하나의 마감을 놓치지 않는다."""
    judge = service()

    def offer(entry, subject, until):
        fields = {"source": "notification", "resource_id": entry, "revision": "r1"}
        one = message(subject, deadline="9 23:59", **fields)
        return asyncio.run(judge.evaluate_calendar(one, None, until=at(until)))

    spouse = offer("spouse", "배우자 건강검진", "8 12:00")
    own = offer("own", "건강검진", "8 13:00")
    take(judge, own)
    if state == "confirmed":
        asyncio.run(judge.resolve(ME, own.proposal_id))
    if state == "asked":
        # 둘 다 전화 없이 끝난 뒤 글만 읽고 다시 물었다. 어느 항목의 일인지 모르므로 둘을 잇지 않는다.
        take(judge, spouse)
        for one in (spouse, own):
            judge._store.release_proposal(ME, one.proposal_id)
        number = uuid4()
        fields = {"event_id": number, "resource_id": str(number)}
        assert receive(service(MINE), message("건강검진", deadline="9 23:59", **fields))
    now = at("8 14:00")
    judge = service(MINE, same(case=1), now=now)
    later = message("배우자 국가검진", deadline="9 23:59", received=now)
    assert receive(judge, later, now=now)
    assert judge._model.prompts[1].count("[사건 ") == (3 if state == "asked" else 2)


def test_a_visit_and_a_deadline_at_the_same_time_are_different(service):
    assert receive(service(), message("가상 자격시험", "9 15:00"))
    assert receive(service(MINE), message("가상 자격시험", deadline="9 15:00"))


def test_a_moved_visit_and_the_next_visit_are_new_without_the_model(service):
    receive(service(), message("가상치과 예약", "9 15:00"))
    assert receive(service(), message("가상치과 예약", "9 15:30"))
    later = event("주간 회의", "23 14:30", "23 16:00")
    assert receive(service(), message("가상치과 예약", "23 15:00"), later)
    assert len({row["problem_id"] for row in saved(service())}) == 3


def test_a_resolved_problem_is_never_offered_again(service):
    judge = service()
    proposal = receive(judge, message("가상치과 예약", "9 15:00"))
    asyncio.run(judge.resolve(ME, proposal.proposal_id))
    asyncio.run(judge.resolve(ME, proposal.proposal_id))
    for now in (NOW, at("9 14:10")):
        assert receive(service(now=now), message("치과", "9 15:00"), now=now) is None


def test_a_missed_problem_is_offered_again_as_the_same_problem(service):
    first = receive(service(MINE), message("가상 건강검진", deadline="9 23:59"))
    assert first.expires_at == at("8 17:00")
    before, after = at("8 16:59"), at("9 09:00")
    later = {"received": after}
    one = message("건강검진", deadline="9 23:59", received=before)
    assert receive(service(MINE, now=before), one, now=before) is None
    # 같은 소식을 다시 보낸 것이 아니라 새로 알린 것이므로 다시 제안한다.
    again = receive(
        service(MINE, now=after), message("건강검진", deadline="9 23:59", **later), now=after
    )
    assert again.message.startswith("건강검진이 오늘(9일)까지예요.")
    old, new = saved(service())
    assert old["problem_id"] == new["problem_id"]
    assert old["problem_started_at"] == new["problem_started_at"] == NOW
    # 새 제안이 유효하면 조용하다.
    third = message("가상 건강검진", deadline="9 18:00", **later)
    assert receive(service(MINE, now=after), third, now=after) is None


@pytest.mark.parametrize("hold", ["accepted", "uncertain"])
def test_a_problem_the_runtime_took_is_not_offered_again(service, hold):
    judge = service()
    take(judge, receive(judge, message("가상치과 예약", "9 15:00")), hold)
    now = at("9 14:10")
    assert receive(service(now=now), message("치과", "9 15:00"), now=now) is None


def test_an_earlier_message_that_arrives_late_moves_the_start_back(service):
    receive(service(MINE), message("도서 반납", deadline="9 23:59"))
    now, earlier = at("9 09:00"), NOW - timedelta(hours=2)
    receive(service(MINE, now=now), message("도서", deadline="9 23:59", received=earlier), now=now)
    assert [row["problem_started_at"] for row in saved(service())] == [NOW, earlier]


def test_each_person_is_told_about_the_same_visit(service):
    for scope in (ME, OTHER, ME.model_copy(update={"assistant_id": uuid4()})):
        assert receive(service(), message("가상치과 예약", "9 15:00", scope=scope))
    # 연결 계정은 소유자를 가르지 않는다.
    other_account = ME.model_copy(update={"account_id": uuid4()})
    assert receive(service(), message("가상치과 예약", "9 15:00", scope=other_account)) is None


@pytest.mark.parametrize("resent", [True, False])
def test_messages_that_arrive_together_make_one_proposal(service, resent):
    first = message("가상치과 예약", "9 15:00")
    second = first if resent else message("치과", "9 15:00")
    judges = [service(), service()]
    compared = Barrier(2)
    for judge in judges:
        _wait_after_reading(judge._store, compared)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(receive, judges, [first, second]))
    assert sorted(result is None for result in results) == [False, True]
    assert len(saved(judges[0])) == len(judges[0]._store.unsent_pushes()) == 1


def test_one_message_judged_differently_at_once_makes_one_proposal(service):
    one = message("영화 관람", "9 15:00", deadline="9 12:00")
    dinner = event("저녁 약속", "9 16:30", "9 18:00")
    judges = [service(reading("yes", minutes, [("no", "yes")])) for minutes in (120, 30)]
    compared = Barrier(2)
    for judge in judges:
        _wait_after_reading(judge._store, compared)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda judge: receive(judge, one, dinner, listed=False), judges))
    assert sorted(result is None for result in results) == [False, True]


def _wait_after_reading(store, barrier):
    """둘 다 "없음"을 확인한 뒤에 저장하게 한다. 다시 비교할 때는 기다리지 않는다."""
    related, waited = store.related, []

    def read(*args):
        found = related(*args)
        if not waited:
            waited.append(True)
            barrier.wait(5)
        return found

    store.related = read


def test_a_problem_resolved_while_comparing_is_not_offered(service):
    old = receive(service(MINE), message("도서 반납", deadline="9 23:59"))
    now = at("9 09:00")
    judge = service(MINE, now=now)
    related, done = judge._store.related, []

    def read(*args):
        found = related(*args)
        if not done:
            done.append(judge._store.resolve_proposal(ME, old.proposal_id))
        return found

    judge._store.related = read
    assert receive(judge, message("도서", deadline="9 23:59"), now=now) is None
    assert done == [True] and len(saved(judge)) == 1


def test_nothing_remains_when_saving_stops_halfway(service):
    one, judge = message("가상치과 예약", "9 15:00"), service()

    @sa.event.listens_for(judge._store._engine, "before_cursor_execute")
    def drop(conn, cursor, statement, *_):
        if statement.startswith(f"INSERT INTO {pushes.name}"):
            conn.connection.driver_connection.close()

    with pytest.raises(sa.exc.DBAPIError):
        receive(judge, one)
    again = service()
    assert saved(again) == [] and again._store.unsent_pushes() == []
    assert receive(again, one)


def test_unknown_calendar_is_not_silence(service):
    visit = message("가상치과 예약", "9 15:00")
    for snapshot in (None, synced(NOW - timedelta(minutes=6), MEETING)):
        with pytest.raises(ResourceReadError, match="incomplete"):
            asyncio.run(service().evaluate(visit, snapshot))
    # 다시 가져온 일정으로는 제안한다.
    assert receive(service(), visit)


def test_nothing_is_saved_when_there_is_nothing_to_tell(service):
    ad = message("(광고) 가상치과 할인", deadline="9 23:59")
    not_mine = message("가상 쿠폰", deadline="9 23:59")
    free = message("가상치과 예약", "10 15:00")
    for one, results in ((ad, ()), (not_mine, (reading("no"),)), (free, ())):
        assert receive(service(*results), one) is None
    assert saved(service()) == []


def test_an_ad_does_not_ask_for_the_calendar_again(service):
    ad = message("(광고) 가상치과 할인", "9 15:00", deadline="8 23:59")
    assert asyncio.run(service().evaluate(ad, None)) is None


def test_a_visit_that_started_while_waiting_is_not_offered(service):
    judge = service()
    times = iter([at("9 14:59"), at("9 15:00")])
    judge._now = lambda: next(times)
    one = message("가상치과 예약", "9 15:00")
    snapshot = synced(at("9 14:59"), MEETING, booked(one))
    assert asyncio.run(judge.evaluate(one, snapshot)) is None
    assert next(times, None) is None
    assert saved(judge) == []


def test_only_the_owner_can_read_or_resolve(service):
    judge = service()
    proposal = receive(judge, message("가상치과 예약", "9 15:00"))
    assert asyncio.run(judge.get_proposal(ME, proposal.proposal_id)) == proposal
    with pytest.raises(ResourceReadError, match="not_found"):
        asyncio.run(judge.get_proposal(OTHER, proposal.proposal_id))
    for scope, proposal_id in ((OTHER, proposal.proposal_id), (ME, uuid4())):
        with pytest.raises(StaleProblem):
            asyncio.run(judge.resolve(scope, proposal_id))
    assert judge._store.get_proposal(ME, proposal.proposal_id).resolved_at is None


@pytest.mark.parametrize(
    ("now", "starts", "expires"),
    [
        ("8 10:00", "9 15:00", "9 14:00"),
        ("9 13:30", "9 15:00", "9 14:00"),
        ("9 14:20", "9 15:00", "9 14:50"),
        ("9 14:40", "9 15:00", "9 15:00"),
    ],
)
def test_a_conflict_can_be_answered_until_it_is_too_late_to_move(service, now, starts, expires):
    now = at(now)
    proposal = receive(service(now=now), message("가상 수업", starts), now=now)
    assert proposal.expires_at == at(expires)


@pytest.mark.parametrize(
    ("now", "deadline", "expires"),
    [
        ("8 14:00", "9 23:59", "8 17:00"),
        ("8 16:30", "9 23:59", "8 17:00"),
        ("8 16:31", "9 23:59", "9 17:00"),
        ("8 20:00", "9 23:59", "9 17:00"),
        ("9 18:00", "9 23:59", "9 23:59"),
        ("9 10:00", "9 15:00", "9 15:00"),
        ("8 20:00", "10 00:00", "9 17:00"),
    ],
)
def test_a_deadline_can_be_answered_while_offices_are_open(service, now, deadline, expires):
    now = at(now)
    proposal = receive(service(MINE, now=now), message("재산세 납부", deadline=deadline), now=now)
    assert proposal.expires_at == at(expires)
    assert proposal.expires_at.astimezone(UTC) > now


@pytest.mark.parametrize(
    ("facts", "title", "text"),
    [
        (("요가 수업", "8 12:00"), "면접", "오늘(8일) 오후 12시 요가 수업이 면접과 겹쳐요."),
        (("KTX", "9 09:05"), "회의(본사)", "내일(9일) 오전 9시 5분 KTX이(가) 회의(본사)와 겹쳐요."),
        (("진료 2", "12 15:00"), "회의 1", "4월 12일 오후 3시 진료 2가 회의 1과 겹쳐요."),
        (("상담", "9 15:00"), "가" * 50, f"내일(9일) 오후 3시 상담이 {'가' * 40}…와 겹쳐요."),
    ],
)
def test_the_conflict_message_reads_naturally(service, facts, title, text):
    subject, starts = facts
    day = starts.split()[0]
    other = event(title, f"{day} 00:30", f"{day} 23:00")
    assert receive(service(), message(subject, starts), other).message == text


@pytest.mark.parametrize(
    ("deadline", "until"),
    [
        ("9 23:59", "내일(9일)"),
        ("10 00:00", "내일(9일)"),
        ("9 18:00", "내일(9일) 오후 6시"),
        ("8 23:59", "오늘(8일)"),
    ],
)
def test_the_deadline_message_tells_the_last_day(service, deadline, until):
    proposal = receive(service(MINE), message("과제 제출", deadline=deadline))
    assert proposal.message == f"과제 제출이 {until}까지예요. 처리할 방법을 확인할까요?"


def test_a_guessed_overlap_is_not_stated_as_certain(service):
    dinner = event("저녁 약속", "9 16:30", "9 18:00")
    long = reading("yes", 120, [("no", "yes")])
    proposal = receive(service(long), message("영화 관람", "9 15:00"), dinner, listed=False)
    assert proposal.message == "내일(9일) 오후 3시 영화 관람이 저녁 약속과 겹칠 수 있어요."


def test_calendar_offer_skips_touching_events_and_keeps_the_first_conflict(service):
    judge = service()
    one = message(
        "가상 수업",
        "9 15:00",
        source="notification",
        event_type="notification",
        resource_id="own",
        revision="r1",
    )
    first = event("상담", "9 15:20", "9 16:00").model_copy(update={"revision": "r2"})
    calendar = synced(
        NOW,
        booked(one),
        event("점심", "9 14:00", "9 15:00"),
        event("산책", "9 15:30", "9 16:00"),
        first,
        MEETING,
        period=("9 15:00", "9 15:30"),
    )
    proposal = asyncio.run(judge.evaluate_calendar(one, calendar, until=at("9 13:00")))
    assert first.title in proposal.message
    assert inspect(judge, proposal).conflict == ConflictRef(
        account_id=calendar.account_id, event_id=first.event_id, revision=first.revision
    )


@pytest.mark.parametrize(
    ("resolved", "deadline", "offered"),
    [(True, "9 18:00", False), (True, "9 20:00", True), (False, "9 18:00", True)],
)
def test_editing_a_finished_deadline_does_not_offer_it_again(service, resolved, deadline, offered):
    own = {"source": "notification", "event_type": "notification", "resource_id": "own"}
    one = message("건강검진", deadline="9 18:00", revision="r1", **own)
    judge = service()
    first = asyncio.run(judge.evaluate_calendar(one, None, until=at("9 13:00")))
    assert first.kind == "deadline_approaching"
    if resolved:
        asyncio.run(judge.resolve(ME, first.proposal_id))
    edited = message("건강검진 (예약함)", deadline=deadline, revision="r2", **own)
    again = asyncio.run(service().evaluate_calendar(edited, None, until=at("9 13:00")))
    assert (again is not None) == offered


@pytest.mark.parametrize("finished", ["8 12:00", "8 14:00"], ids=["waiting", "missed"])
@pytest.mark.parametrize("visit", [False, True], ids=["deadline", "visit"])
def test_finishing_a_problem_closes_what_was_offered_meanwhile(service, visit, finished):
    """통화하는 동안 일정을 고치고 같은 문자가 또 왔다. 끝낸 일만 닫고 다른 일과 이미 맡긴 확인은 그대로 둔다."""

    def offer(revision, entry="own", clock="15:00", now=NOW, until="8 13:00"):
        fields = {"source": "notification", "resource_id": entry, "revision": revision}
        when = {"starts" if visit else "deadline": f"9 {clock}"}
        one, calendar = message("건강검진", received=now, **when, **fields), None
        if visit:
            own = booked(one).model_copy(update={"event_id": entry, "revision": revision})
            calendar = synced(now, own, MEETING).model_copy(update={"period": own.window})
        judge = service(now=now)
        return asyncio.run(judge.evaluate_calendar(one, calendar, until=at(until)))

    calling, checking, meanwhile = offer("r1"), offer("r2"), offer("r3")
    another, moved = offer("r1", entry="another"), offer("r4", clock="15:30")
    take(service(), calling)
    take(service(), checking)
    now = at(finished)
    judge = service(now=now)
    asyncio.run(judge.resolve(ME, calling.proposal_id))
    assert inspect(judge, meanwhile).state == "resolved"
    for one in (checking, another, moved):
        assert inspect(judge, one).state == ("active" if now < one.expires_at else "expired")
    # 통화로 옮긴 시각을 일정에 적지 못했어도, 같은 문자가 또 왔다고 옛 시각으로 다시 알리지 않는다.
    assert offer("r3", now=now, until="9 13:00") is None


def test_the_notice_model_also_compares_two_offers(service, monkeypatch):
    """같은 일인지 물을 때도 업무명을 다른 업체의 모델에 보내지 않는다."""
    roles = []

    async def compare(new, candidates, model, sleep, *, role):
        roles.append(role)
        return UnknownReason.UNSURE

    monkeypatch.setattr("app.proactivity.reasoning.match", compare)
    receive(service(), message("가상치과 예약", "9 15:00"))
    receive(service(), message("스케일링", "9 15:00"))
    assert roles == [ModelRole.NOTICE_READ]


@pytest.mark.parametrize("by_phone", [False, True])
def test_a_conflict_that_was_resolved_is_offered_again_after_an_edit(service, by_phone):
    """옮겼던 회의가 되돌아오면 같은 시간에 다시 겹친다. 끝난 마감과 달리 막지 않는다.

    전화로 옮긴 예약도 같다. 본인이 원래 시각으로 되돌린 것인지, 옛 시각이 남은 것인지 구별할 수 없다.
    """
    judge = service()
    fields = {"source": "notification", "event_type": "notification", "resource_id": "own"}

    def offer(revision, title):
        one = message(title, "9 15:00", revision=revision, **fields)
        own = booked(one).model_copy(update={"revision": revision})
        calendar = synced(NOW, own, MEETING, period=("9 15:00", "9 15:30"))
        return asyncio.run(judge.evaluate_calendar(one, calendar, until=at("9 13:00")))

    first = offer("r1", "가상 수업")
    if by_phone:
        assert take(judge, first) == "held"
    asyncio.run(judge.resolve(ME, first.proposal_id))
    again = offer("r2", "가상 수업 (시간 확인)")
    assert again and again.kind == "schedule_conflict"
    assert inspect(judge, again).conflict == inspect(judge, first).conflict
    assert again.proposal_id != first.proposal_id and inspect(judge, again).state == "active"


@pytest.mark.parametrize("other", ["edited", "another"])
def test_a_moved_booking_left_at_its_old_time_is_not_offered_again(service, other):
    """전화로 옮겼지만 일정에는 옛 시각이 남았다. 겹친 회의를 고쳐도 이미 옮긴 예약을 또 옮기자고 하지 않는다."""
    fields = {"source": "notification", "resource_id": "own", "revision": "r1"}

    def offer(judge, meeting):
        one = message("가상 수업", "9 15:00", **fields)
        own = booked(one).model_copy(update={"revision": "r1"})
        calendar = synced(NOW, own, meeting, period=("9 15:00", "9 15:30"))
        return asyncio.run(judge.evaluate_calendar(one, calendar, until=at("9 13:00")))

    judge = service()
    first = offer(judge, MEETING)
    assert take(judge, first) == "held"
    asyncio.run(judge.resolve(ME, first.proposal_id))
    if other == "edited":
        meeting = MEETING.model_copy(update={"title": "팀 주간회의", "revision": "m2"})
    else:
        meeting = event("면담", "9 15:00", "9 16:00")
    assert offer(judge, meeting) is None


@pytest.mark.parametrize(
    ("answers", "meeting", "ending"),
    [
        # 생일이나 기념일은 시간을 차지하지 않는다. 도울 일이 없으면 조용히 있는다.
        ([reading(events=[("no", "no")])], False, None),
        ([reading(events=[("no", "unsure")])], False, None),
        ([reading(events=[("no", "yes")])], False, "엄마 생일과 겹칠 수 있어요."),
        # 겹친 약속이 있으면 묻지 않고 그 약속을 이유로 알린다.
        ([], True, "팀 회의와 겹쳐요."),
    ],
)
def test_an_all_day_entry_is_not_a_clash_by_itself(service, answers, meeting, ending):
    judge = service(*answers)
    one = message("치과 예약", "9 15:00", source="notification", resource_id="own", revision="r1")
    birthday = event("엄마 생일", "9 00:00", "10 00:00")
    events = (booked(one), birthday, *([MEETING] if meeting else []))
    calendar = synced(NOW, *events, period=("9 15:00", "9 15:30"))
    proposal = asyncio.run(judge.evaluate_calendar(one, calendar, until=at("9 13:00")))
    assert len(judge._model.prompts) == len(answers)
    assert (proposal and proposal.message.endswith(ending)) == (ending and True)


@pytest.mark.parametrize("changed", [False, True])
def test_only_the_all_day_entry_the_user_answered_is_not_asked_again(service, changed):
    judge = service(*([reading(events=[("no", "no")])] if changed else []))
    one = message("치과 예약", "9 15:00", source="notification", resource_id="own", revision="r1")
    trip = event("가족 여행", "9 00:00", "10 00:00")
    calendar = synced(NOW, booked(one), trip, period=("9 15:00", "9 15:30"))
    answered = ConflictRef(
        account_id=calendar.account_id,
        event_id=trip.event_id,
        revision="다른 버전" if changed else trip.revision,
    )
    proposal = asyncio.run(
        judge.evaluate_calendar(one, calendar, until=at("9 13:00"), answered=answered)
    )
    assert (proposal is None) is changed


def test_an_all_day_entry_is_unconfirmed_after_an_outage(service):
    judge = service(aws_error("ExpiredTokenException"))
    one = message("치과 예약", "9 15:00", resource_id="own", revision="r1")
    birthday = event("엄마 생일", "9 00:00", "10 00:00")
    calendar = synced(NOW, booked(one), birthday, period=("9 15:00", "9 15:30"))
    with pytest.raises(ResourceReadError, match="unavailable"):
        asyncio.run(judge.evaluate_calendar(one, calendar, until=at("9 13:00")))
    assert saved(judge) == []


@pytest.mark.parametrize("state", ["open", "held", "called", "closed", "released", "resolved"])
def test_one_appointment_has_one_offer_however_many_plans_it_overlaps(service, state):
    """앞 제안의 상대보다 먼저 시작하는 일정이 생겨 겹친 상대가 바뀌었다."""
    fields = {"source": "notification", "resource_id": "own", "revision": "r1"}

    def offer(judge, now, *events, until="9 13:00"):
        one = message("가상 수업", "9 15:00", received=now, **fields)
        calendar = synced(now, booked(one), *events, period=("9 15:00", "9 15:30"))
        return asyncio.run(judge.evaluate_calendar(one, calendar, until=at(until)))

    judge = service()
    first = offer(judge, NOW, MEETING)
    if state in ("held", "called", "released"):
        assert take(judge, first) == "held"
    if state == "closed":
        # 회의를 옮겨 숨은 제안은 다음 알림을 판단하기 전에 닫힌다.
        judge._store.expire_proposal(ME, first.proposal_id)
    elif state == "released":
        judge._store.release_proposal(ME, first.proposal_id)
    elif state == "resolved":
        asyncio.run(judge.resolve(ME, first.proposal_id))
    # 전화한 일은 제안의 기한이 지나도 다시 맡지 않는다.
    now = at("9 13:30") if state == "called" else NOW + timedelta(minutes=1)
    judge = service(now=now)
    interview = event("면담", "9 14:00", "9 15:30")
    second = offer(judge, now, interview, MEETING, until="9 14:00")
    assert (second is not None) == (state in ("closed", "released", "resolved"))
    assert len(judge._store.open_proposals(ME)) == (state != "called")


@pytest.mark.parametrize("linked", ["number", "name", "entry"])
def test_an_old_offer_goes_on_only_when_no_newer_one_is_waiting(service, linked):
    """등록한 일정으로 한 제안이 끝난 뒤 같은 예약을 다시 제안했다. 번호, 이름, 일정 가운데 하나만 이어진다."""
    fields = {"source": "notification", "resource_id": "own", "revision": "r1"}
    one, judge = message("가상 수업", "9 15:00", **fields), service()
    calendar = synced(NOW, booked(one), MEETING, period=("9 15:00", "9 15:30"))
    old = asyncio.run(judge.evaluate_calendar(one, calendar, until=at("8 13:00")))
    if linked != "number":
        # 다음 제안은 새 번호로 시작한다.
        take(judge, old)
        judge._store.release_proposal(ME, old.proposal_id)

    def lapsed(judge):
        return asyncio.run(judge.lapsed(ME, old.proposal_id))

    now = at("8 14:00")
    judge = service(*([same()] if linked == "number" else []), now=now)
    assert lapsed(judge)
    if linked == "entry":
        edited = message("피아노 레슨", "9 15:00", received=now, **fields | {"revision": "r2"})
        own = booked(edited).model_copy(update={"revision": "r2"})
        calendar = synced(now, own, MEETING, period=("9 15:00", "9 15:30"))
        newer = asyncio.run(judge.evaluate_calendar(edited, calendar, until=at("9 13:00")))
    else:
        # 이름이 다르면 모델이 같은 일이라고 답해 앞의 번호를 잇는다.
        subject = "피아노 레슨" if linked == "number" else "수업"
        newer = receive(judge, message(subject, "9 15:00", received=now), now=now)
    assert not lapsed(judge) and asyncio.run(judge.missed(ME, old.proposal_id))
    # 새 제안도 답 없이 끝났으면 앞 제안에서 이어 갈 수 있다. 맡긴 뒤에는 아니다.
    late = service(now=at("9 14:30"))
    assert lapsed(late)
    take(late, newer)
    assert not lapsed(late)


def test_an_offer_made_on_the_screen_is_saved_without_a_push(service):
    """사용자가 보고 있는 화면에서 만든 제안이다. 저장은 같고 푸시만 없다."""
    judge = service()
    fields = {"source": "notification", "resource_id": "own", "revision": "r1"}
    one = message("가상 수업", "9 15:00", **fields)
    calendar = synced(NOW, booked(one), MEETING, period=("9 15:00", "9 15:30"))

    def offer(event, **options):
        return asyncio.run(judge.evaluate_calendar(event, calendar, until=at("9 13:00"), **options))

    proposal = offer(one, announce=False)
    assert saved(judge) and judge._store.unsent_pushes() == []
    assert inspect(judge, proposal).state == "active"
    # 뒤에서 다시 보아도 이미 제안했으므로 푸시가 생기지 않는다.
    assert offer(one) is None and judge._store.unsent_pushes() == []


def test_a_question_left_unanswered_is_not_silence(service):
    """답을 받지 못한 판단은 미확인으로 구분한다. 모델이 모른다고 답한 것은 다시 물어도 같다."""
    dinner = event("저녁 약속", "9 16:30", "9 18:00")
    movie = message("영화 관람", "9 15:00")
    with pytest.raises(ResourceReadError) as failed:
        receive(service(aws_error("ExpiredTokenException")), movie, dinner, listed=False)
    assert failed.value.code == "unavailable"
    assert receive(service(reading("unsure")), movie, dinner, listed=False) is None


def test_a_conflict_is_chosen_over_a_deadline(service):
    both = message("가상치과 예약", "9 15:00", deadline="9 12:00")
    proposal = receive(service(), both)
    assert proposal.kind == "schedule_conflict"
    assert service()._store.get_proposal(ME, proposal.proposal_id).deadline is None


@pytest.mark.parametrize(
    ("again", "quiet"), [("10 00:00", True), ("9 18:00", True), ("8 23:59", False)]
)
def test_the_same_last_day_is_the_same_deadline(service, again, quiet):
    receive(service(MINE), message("도서 반납", deadline="9 23:59"))
    assert (receive(service(MINE), message("도서 반납", deadline=again)) is None) == quiet


def test_the_evidence_tells_why_the_visit_was_offered(service):
    one = message("가상치과 예약", "9 15:00")
    proposal = receive(service(), one)
    # 서버를 다시 켜도 같은 근거를 돌려준다.
    basis, again = inspect(service(), proposal), inspect(service(), proposal)
    assert basis == again
    assert (basis.proposal, basis.state, basis.hold_state) == (proposal, "active", "clear")
    assert basis.source.facts == NotificationFacts.model_validate(one.payload)
    for name in ("event_id", "resource_id", "revision", "source", "occurred_at"):
        assert getattr(basis.source, name) == getattr(one, name)
    assert basis.conflict.event_id == MEETING.event_id
    assert (basis.reoffer_until, basis.reference_until) == (at("9 15:00"), at("10 00:00"))
    assert basis.can_start(NOW)
    assert not basis.can_start(proposal.expires_at)


@pytest.mark.parametrize("deadline", ["9 23:59", "10 00:00"])
def test_the_evidence_of_a_deadline_lasts_until_the_day_ends(service, deadline):
    basis = inspect(service(), receive(service(MINE), message("도서 반납", deadline=deadline)))
    assert basis.conflict is None and basis.source.facts.deadline == at(deadline)
    assert basis.reference_until == at("10 00:00")
    assert basis.can_start(NOW)


def test_the_state_follows_what_happened(service):
    first = receive(service(MINE), message("도서 반납", deadline="9 23:59"))
    now = at("9 09:00")
    assert inspect(service(now=now), first).state == "expired"
    second = receive(service(MINE, now=now), message("도서", deadline="9 23:59"), now=now)
    late = service(now=now)
    old, new = inspect(late, first), inspect(late, second)
    assert (old.state, new.state) == ("superseded", "active")
    assert old.problem_ref == new.problem_ref and old.basis_revision != new.basis_revision
    assert new.problem_started_at == NOW and new.can_start(now)
    asyncio.run(late.resolve(ME, second.proposal_id))
    assert inspect(late, first).state == inspect(late, second).state == "resolved"


def test_holding_twice_changes_nothing(service):
    judge = service()
    proposal = receive(judge, message("가상치과 예약", "9 15:00"))
    assert take(judge, proposal) == "held"
    assert take(service(), proposal) == "already_held"
    basis = inspect(service(), proposal)
    assert (basis.state, basis.hold_state) == ("active", "accepted")
    assert not basis.can_start(NOW)
    # 맡았는지 모르게 된 뒤에는 늦게 온 답으로 풀지 않는다.
    assert take(judge, proposal, "uncertain") == "held"
    assert take(judge, proposal, "accepted") == "already_held"
    assert inspect(judge, proposal).hold_state == "uncertain"


def test_holding_an_old_proposal_holds_the_new_one_too(service):
    first = receive(service(MINE), message("도서 반납", deadline="9 23:59"))
    now = at("9 09:00")
    second = receive(service(MINE, now=now), message("도서", deadline="9 23:59"), now=now)
    late = service(now=now)
    assert take(late, first) == "held"
    assert take(late, second) == "already_held"
    assert inspect(late, second).hold_state == "accepted"
    assert take(late, second, "uncertain") == "held"
    assert inspect(late, first).hold_state == inspect(late, second).hold_state == "uncertain"


def test_a_problem_the_runtime_let_go_is_offered_again_as_a_new_one(service):
    """전화하지 않고 끝난 확인이다. 확인은 번호마다 한 번만 접수하므로 앞 제안의 번호를 잇지 않는다."""
    first = receive(service(), message("가상치과 예약", "9 15:00"))
    ref = inspect(service(), first).problem_ref
    assert take(service(), first) == "held"
    now = at("8 13:00")
    judge = service(now=now)
    again = message("가상치과", "9 15:00", received=now)
    assert receive(judge, again, now=now) is None
    judge._store.release_proposal(ME, first.proposal_id)
    basis = inspect(judge, first)
    assert (basis.state, basis.hold_state) == ("expired", "clear")
    # 끝나기 전에 보낸 보류가 뒤늦게 도착해도 다시 막지 못한다.
    assert take(judge, first, ref=ref) == "stale"

    later = at("8 14:00")
    judge = service(now=later)
    second = receive(judge, message("가상치과", "9 15:00", received=later), now=later)
    basis = inspect(judge, second)
    assert basis.problem_ref != ref and basis.problem_started_at == later
    assert basis.can_start(later)
    # 앞 제안을 다시 놓아도 새로 맡은 일은 그대로다.
    assert take(judge, second) == "held"
    judge._store.release_proposal(ME, first.proposal_id)
    assert inspect(judge, second).hold_state == "accepted"
    assert receive(judge, message("치과", "9 15:00", received=later), now=later) is None


@pytest.mark.parametrize("first", ["called", "confirmed", "moved", "let go", "other entry"])
def test_an_edited_entry_that_may_have_been_called_is_not_offered_again(service, first):
    """고친 일정의 확인이 전화 없이 끝났다. 고치기 전의 제안으로 이미 전화했을 수 있으면 조용히 있는다."""

    def offer(revision, entry="own", day="9", now=NOW):
        fields = {"source": "notification", "resource_id": entry, "revision": revision}
        one = message("가상 수업", f"{day} 15:00", received=now, **fields)
        own = booked(one).model_copy(update={"event_id": entry, "revision": revision})
        meeting = event("팀 회의", f"{day} 15:00", f"{day} 16:00")
        calendar = synced(now, own, meeting, period=(f"{day} 15:00", f"{day} 15:30"))
        until = at(f"{day} 13:00")
        return asyncio.run(service(now=now).evaluate_calendar(one, calendar, until=until))

    judge = service()
    before = offer("r1", "another" if first == "other entry" else "own")
    take(judge, before)
    if first == "confirmed":
        asyncio.run(judge.resolve(ME, before.proposal_id))
    elif first == "let go":
        judge._store.release_proposal(ME, before.proposal_id)
    # 사흘 뒤로 옮긴 예약도 같은 항목이다.
    edited = {"day": "12", "now": at("11 10:00")} if first == "moved" else {}
    second = offer("r2", **edited)
    take(judge, second)
    judge._store.release_proposal(ME, second.proposal_id)
    again = offer("r2", **edited)
    assert (again is not None) is (first in ("let go", "other entry"))


@pytest.mark.parametrize("ended", ["resolved", "uncertain", "other"])
def test_letting_go_never_reopens_what_may_be_done(service, ended):
    judge = service()
    proposal = receive(judge, message("가상치과 예약", "9 15:00"))
    take(judge, proposal, "uncertain" if ended == "uncertain" else "accepted")
    if ended == "resolved":
        asyncio.run(judge.resolve(ME, proposal.proposal_id))
    before = saved(judge)
    judge._store.release_proposal(OTHER if ended == "other" else ME, proposal.proposal_id)
    assert saved(judge) == before


def test_simultaneous_holds_are_accepted_once(service):
    proposal = receive(service(), message("가상치과 예약", "9 15:00"))
    ref = inspect(service(), proposal).problem_ref
    judges = [service() for _ in range(4)]
    for judge in judges:
        _pause_after_reading(judge._store)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda judge: take(judge, proposal, ref=ref), judges))
    assert sorted(results) == ["already_held"] * 3 + ["held"]


def _pause_after_reading(store):
    """확인하고 바꾸는 사이를 늘려, 차례로 하지 않으면 다른 요청이 반드시 끼어들게 한다."""
    problem = store._problem

    def read(*args):
        found = problem(*args)
        sleep(0.2)
        return found

    store._problem = read


def test_a_hold_that_does_not_fit_is_stale(service):
    judge = service()
    proposal = receive(judge, message("가상치과 예약", "9 15:00"))
    ref = inspect(judge, proposal).problem_ref
    assert take(judge, proposal, ref=str(uuid4())) == "stale"
    assert take(judge, proposal, ref="overlap-1") == "stale"
    assert take(judge, proposal, scope=OTHER, ref=ref) == "stale"
    assert take(service(now=at("10 00:00")), proposal, ref=ref) == "stale"
    with pytest.raises(ValueError):
        take(judge, proposal, "clear", ref=ref)
    assert inspect(judge, proposal).hold_state == "clear"
    asyncio.run(judge.resolve(ME, proposal.proposal_id))
    assert take(judge, proposal, ref=ref) == "stale"


def test_missing_evidence_is_told_apart(service, monkeypatch):
    judge = service()
    proposal = receive(judge, message("가상치과 예약", "9 15:00"))
    with pytest.raises(ResourceReadError, match="not_found"):
        inspect(judge, proposal, OTHER)
    with pytest.raises(ResourceReadError, match="incomplete"):
        inspect(service(now=at("10 00:00")), proposal)
    # 원인 소식 없이 저장한 제안으로는 근거를 지어내지 않는다.
    bare = proposal.model_copy(update={"proposal_id": uuid4()})
    judge._store.add_proposal(ME, bare, uuid4(), conflict=inspect(judge, proposal).conflict)
    with pytest.raises(ResourceReadError, match="incomplete"):
        inspect(judge, bare)
    assert take(judge, bare, ref=str(bare.proposal_id)) == "stale"

    def broken(*_):
        raise sa.exc.OperationalError("SELECT", {}, Exception("가상 장애"))

    ref = inspect(judge, proposal).problem_ref
    monkeypatch.setattr(judge._store, "_problem", broken)
    with pytest.raises(ResourceReadError, match="unavailable"):
        inspect(judge, proposal)
    with pytest.raises(ResourceReadError, match="unavailable"):
        take(judge, proposal, ref=ref)


def test_existing_proposals_become_separate_problems(open_store):
    engine, config = open_store()._engine, Config("alembic.ini")
    command.downgrade(config, "0002_proactivity_store")
    ids = {uuid4(), uuid4()}
    with engine.begin() as conn:
        for proposal_id in ids:
            conn.execute(
                proposals.insert().values(
                    proposal_id=proposal_id,
                    user_id=ME.user_id,
                    assistant_id=ME.assistant_id,
                    event_id=uuid4(),
                    kind="deadline_approaching",
                    message="가상 도서 반납",
                    expires_at=NOW,
                )
            )
    command.upgrade(config, "head")
    with engine.connect() as conn:
        found = conn.execute(sa.select(proposals.c.proposal_id, proposals.c.problem_id)).all()
    assert set(found) == {(one, one) for one in ids}


@pytest.mark.parametrize(
    ("now", "slot", "told"),
    [
        # 임박해지는 날은 마감이나 첫 희망 구간의 전날이다. 0시가 아니라 아침 9시에 알린다.
        ("8 10:00", "20 18:00", "19 09:00"),
        ("8 10:00", "12 14:00", "11 09:00"),
        ("18 23:59", "20 18:00", "19 09:00"),
        # 8일은 월요일이다. 전날이 주말이면 전화할 수 있는 앞의 금요일에 알린다.
        ("8 10:00", "15 10:00", "12 09:00"),
        ("8 10:00", "14 10:00", "12 09:00"),
        ("8 10:00", "13 10:00", "12 09:00"),
        ("13 10:00", "15 10:00", None),
        # 이미 임박했으면 밤이나 새벽에 온 소식이라도 기다리지 않는다.
        ("19 00:00", "20 18:00", None),
        ("19 03:00", "20 18:00", None),
        ("20 10:00", "20 18:00", None),
    ],
)
def test_a_far_deadline_waits_for_the_morning_before(now, slot, told):
    service = Proposals(None, now=lambda: at(now))
    facts = NotificationFacts(subject="세금 납부", deadline=at("20 18:00"))
    assert service.review_at(facts, at(slot)) == (told and at(told))


def test_a_plan_without_a_deadline_is_not_reviewed_later():
    facts = NotificationFacts(subject="치과", starts_at=at("20 18:00"))
    assert Proposals(None, now=lambda: NOW).review_at(facts, at("20 18:00")) is None
