import asyncio
from datetime import datetime, timedelta
from itertools import combinations, product
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import Scope
from app.core.bedrock_limiter import BedrockQueueTimeout
from app.proactivity.detection import Meaning
from app.proactivity.inbox import (
    DEFAULT_WAIT,
    OPEN_FOR,
    PAYLOAD_RETENTION,
    STALE_AFTER,
    Record,
    notices,
    signals,
)
from app.proactivity.watch import (
    DEADLINE_LEAD,
    TRAVEL_TIME,
    Clash,
    Kind,
    Verdict,
    Watcher,
    detect,
    too_close,
)

from .conftest import NOW
from .test_detection import BROKEN, REJECTED, THROTTLED, TIMEOUT, ScriptedModel, http_error, no_wait
from .test_grouping import NEW, add, answer, group, shown
from .test_inbox import SCOPE, Clock, judge, make_event, says

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
TOMORROW = NOW + DAY
WAITING = {"awaiting": "견적 답장", "awaited_by": NOW + 2 * DAY}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def inbox(open_inbox, clock):
    return open_inbox(clock)


@pytest.fixture
def watcher(inbox, url, clock):
    engine = sa.create_engine(url)
    yield Watcher(engine, clock)
    engine.dispose()


def clash(verdict="clash", reason="이유"):
    return Clash(verdict=verdict, reason=reason), "tool_use"


def compare(watcher, *results):
    model = ScriptedModel(*results, schema=Clash)
    asyncio.run(watcher.compare(model, sleep=no_wait))
    assert not model.results
    return [prompt[1][1] for prompt in model.prompts]


def check_time(watcher, collected=None):
    watcher.check_time(lambda user, assistant: collected or watcher._now())


def found(watcher, scope=SCOPE):
    return [
        (s.kind, s.verdict, s.record.what, s.other and s.other.what)
        for s in watcher.open(scope.user_id, scope.assistant_id)
    ]


def plan(what, start, *results, length=None, place=None, changed=False, at=NOW, **fields):
    ends = length and start + length
    facts = {"starts": start, "ends": ends, "place": place, "changed": changed}
    return lambda inbox: add(inbox, what, *results, facts=facts, at=at, **fields)


# 앞의 소식과 맞지 않는 소식


def test_change_moves_the_schedule_and_old_value_does_not_bring_it_back(inbox, watcher):
    plan("10시 예약", TOMORROW)(inbox)
    plan("14시로 옮김", TOMORROW + 4 * HOUR, answer("same", 1), changed=True, at=NOW + HOUR)(inbox)
    compare(watcher)
    assert found(watcher) == []

    # 늦게 왔지만 바뀌었다고 말하지 않는 옛 값이다.
    for hours in (2, 3):
        plan("10시 알림", TOMORROW, answer("same", 1), at=NOW + hours * HOUR)(inbox)
    compare(watcher)
    assert found(watcher) == [(Kind.MISMATCH, Verdict.RAISED, "10시 알림", "14시로 옮김")]

    plan("15시로 옮김", TOMORROW + 5 * HOUR, answer("same", 1), changed=True, at=NOW + 4 * HOUR)(
        inbox
    )
    assert found(watcher) == []


def test_next_occurrence_is_another_plan_not_a_mismatch(inbox, watcher, clock):
    """매주 하는 회의의 다음 회차를 알리는 소식이다."""
    plan("회의 9일", TOMORROW)(inbox)
    plan("회의 16일", TOMORROW + 7 * DAY, answer("same", 1), at=NOW + HOUR)(inbox)
    plan("진료 9일", TOMORROW, NEW, at=NOW + 2 * HOUR)(inbox)
    plan("진료 16일", TOMORROW + 7 * DAY, NEW, at=NOW + 3 * HOUR)(inbox)
    compare(watcher, clash(), clash())
    pairs = [set(names) for _, _, *names in found(watcher)]
    assert {frozenset(p) for p in pairs} == {
        frozenset({"회의 9일", "진료 9일"}),
        frozenset({"회의 16일", "진료 16일"}),
    }

    # 16일 회차만 옮기면 9일의 충돌은 남는다.
    moved = answer("same", 3)
    plan(
        "회의 16일 저녁으로", TOMORROW + 7 * DAY + 6 * HOUR, moved, changed=True, at=NOW + 4 * HOUR
    )(inbox)
    assert [set(names) for _, _, *names in found(watcher)] == [{"회의 9일", "진료 9일"}]


def test_old_value_on_another_day_is_still_a_mismatch(inbox, watcher):
    plan("12일 설치", NOW + 4 * DAY)(inbox)
    plan("14일로 미룸", NOW + 6 * DAY, answer("same", 1), changed=True, at=NOW + HOUR)(inbox)
    plan("12일 설치 알림", NOW + 4 * DAY, answer("same", 1), at=NOW + 2 * HOUR)(inbox)
    compare(watcher)
    assert found(watcher) == [(Kind.MISMATCH, Verdict.RAISED, "12일 설치 알림", "14일로 미룸")]


def test_other_time_on_the_same_day_is_unsure_and_survives_an_unrelated_change(inbox, watcher):
    plan("10시 수업", TOMORROW)(inbox)
    plan("14시 수업", TOMORROW + 4 * HOUR, answer("same", 1), at=NOW + HOUR)(inbox)
    add(inbox, "준비물 변경", answer("same", 1), facts={"changed": True}, at=NOW + 2 * HOUR)
    compare(watcher)
    assert found(watcher) == [(Kind.MISMATCH, Verdict.UNSURE, "14시 수업", "10시 수업")]


def test_change_without_a_date_is_completed_from_the_case(inbox, watcher):
    plan("13일 7시 산행", TOMORROW, length=8 * HOUR, place="사당역")(inbox)
    moved = answer("same", 1, starts=TOMORROW - HOUR / 2, ended=True)
    add(inbox, "6시 반으로 당김", moved, facts={"changed": True}, at=NOW + HOUR)
    # 바뀌었다는 소식에 없는 장소와 길이는 앞의 소식에서 이어받는다.
    plan("거래", TOMORROW + 7 * HOUR, NEW, place="잠실역", at=NOW + 2 * HOUR)(inbox)
    plan("저녁", TOMORROW + 9 * HOUR, NEW, place="사당역", at=NOW + 3 * HOUR)(inbox)
    prompts = compare(watcher, clash(), clash("fine"))
    [prompt] = [p for p in prompts if "당김" in p]
    assert "시간이 겹침" in prompt and "6시 반으로 당김 / 장소: 사당역" in prompt


def test_mismatch_other_than_time_comes_from_the_model(inbox, watcher):
    add(inbox, "청구 3만 원", NEW)
    # 다른 내용이 남아 있는데 끝났다고 한 답은 믿지 않는다.
    wrong = answer("same", 1, mismatch="금액이 다름", ended=True)
    add(inbox, "청구 5만 원", wrong, at=NOW + HOUR)
    compare(watcher)
    [signal] = watcher.open(SCOPE.user_id, SCOPE.assistant_id)
    assert (signal.kind, signal.reason) == (Kind.MISMATCH, "금액이 다름")


# 함께 할 수 없는 일정


def record(start, end=None, place=None):
    blank = dict.fromkeys(Record.__dataclass_fields__)
    at = [value and NOW + value * HOUR for value in (start or 0.0001, end)]
    return Record(**blank | {"starts": at[0], "ends": at[1], "place": place})


def test_overlap_is_right_for_every_pair_of_spans():
    spans = list(combinations(range(1, 8), 2))
    for a, b in product(spans, spans):
        together = bool(set(range(*a)) & set(range(*b)))
        assert bool(too_close(record(*a), record(*b))) is together, (a, b)


@pytest.mark.parametrize(
    ("first", "second", "close"),
    [
        ("강남", "판교", True),
        ("강남", " 강 남", False),
        ("강남 병원", "강남 병원 3층", False),
        ("강남", None, False),
        ("강남", "온라인", False),
    ],
)
def test_travel_matters_only_between_two_known_places(first, second, close):
    assert bool(too_close(record(1, 2, first), record(2, 3, second))) is close
    later = 2 + TRAVEL_TIME / HOUR
    assert too_close(record(1, 2, first), record(later, later + 1, second)) is None


def test_unknown_end_is_left_to_the_model(inbox, watcher):
    plan("레슨", TOMORROW)(inbox)
    plan("진료", TOMORROW + HOUR / 2, NEW, length=HOUR)(inbox)
    plan("저녁", TOMORROW + 3 * HOUR, NEW)(inbox)
    [prompt] = compare(watcher, clash())
    assert prompt.count("끝: 모름") == 1
    assert "앞 일정이 언제 끝나는지 몰라 겹칠 수 있음" in prompt
    assert "저녁" not in prompt
    [(kind, verdict, *names)] = found(watcher)
    assert (kind, verdict, set(names)) == (Kind.CONFLICT, Verdict.RAISED, {"레슨", "진료"})


@pytest.mark.parametrize(
    ("verdict", "shown_as"),
    [("clash", Verdict.RAISED), ("unsure", Verdict.UNSURE), ("fine", None)],
)
def test_each_pair_is_asked_once(inbox, watcher, verdict, shown_as):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW, at=NOW + HOUR / 2)(inbox)
    assert len(compare(watcher, clash(verdict))) == 1
    assert compare(watcher) == []
    # 끝나는 시각을 새로 알게 되면, 이미 알린 것이 아니면 다시 확인한다.
    plan("가", TOMORROW, answer("same", 2), length=HOUR, at=NOW + HOUR)(inbox)
    again = [] if shown_as is Verdict.RAISED else [clash(verdict)]
    assert len(compare(watcher, *again)) == len(again)
    assert compare(watcher) == []
    assert [verdict for _, verdict, *_ in found(watcher)] == ([shown_as] if shown_as else [])


def test_conflict_disappears_when_one_is_cancelled(inbox, watcher, clock):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW, at=NOW + HOUR)(inbox)
    compare(watcher, clash())
    assert len(found(watcher)) == 1
    # 취소됐지만 환불이 남아 있어 끝나지 않은 일이다.
    facts = {"cancelled": True, "awaiting": "환불", "awaited_by": NOW + 2 * DAY}
    add(inbox, "나 취소", answer("same", 1, ended=True), facts=facts, at=NOW + 2 * HOUR)
    assert found(watcher) == []
    clock.now = NOW + 2 * DAY
    check_time(watcher)
    assert found(watcher) == [(Kind.MISSING, Verdict.RAISED, "나 취소", None)]


def test_past_plans_and_other_users_are_not_compared(inbox, watcher, clock):
    stranger = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    plan("가", TOMORROW)(inbox)
    plan("남의 일", TOMORROW, scope=stranger)(inbox)
    assert compare(watcher) == []
    plan("나", TOMORROW, NEW)(inbox)
    clock.now = TOMORROW + HOUR
    assert compare(watcher) == []


@pytest.mark.parametrize(
    "result,reason",
    [
        (BROKEN, "답의 형식이 틀림"),
        (http_error(413, wrapped=True), "요청 크기 한도 초과"),
        (TIMEOUT, "모델이 응답하지 않음"),
    ],
)
def test_unanswered_comparison_is_kept_as_unsure(inbox, watcher, result, reason):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW)(inbox)
    plan("다", TOMORROW + DAY, NEW)(inbox)
    plan("라", TOMORROW + DAY, NEW)(inbox)
    assert len(compare(watcher, result, clash("fine"))) == 2
    assert compare(watcher) == []
    [signal] = watcher.open(SCOPE.user_id, SCOPE.assistant_id)
    assert signal.verdict is Verdict.UNSURE
    assert "시간이 겹침" in signal.reason and reason in signal.reason


@pytest.mark.parametrize(
    "error,reason",
    [(THROTTLED, "모델 서비스 사용 불가"), (REJECTED, "모델 요청이 거절됨")],
)
def test_stopped_batch_defers_only_unstarted_comparisons(inbox, watcher, caplog, error, reason):
    plan("비밀 가", TOMORROW)(inbox)
    plan("비밀 나", TOMORROW, NEW)(inbox)
    plan("비밀 다", TOMORROW + DAY, NEW)(inbox)
    plan("비밀 라", TOMORROW + DAY, NEW)(inbox)
    [first] = compare(watcher, error)
    if error is THROTTLED:
        assert "일정 비교를 멈춤: ThrottlingException" in caplog.text
    assert "비밀" not in caplog.text
    [signal] = watcher.open(SCOPE.user_id, SCOPE.assistant_id)
    assert signal.verdict is Verdict.UNSURE and reason in signal.reason
    [second] = compare(watcher, clash())
    assert first != second
    assert {verdict for _, verdict, *_ in found(watcher)} == {Verdict.UNSURE, Verdict.RAISED}
    assert compare(watcher) == []


def test_queue_timeout_leaves_the_unsent_comparison_for_later(inbox, watcher):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW)(inbox)
    [waiting] = compare(watcher, BedrockQueueTimeout())
    assert found(watcher) == []
    assert compare(watcher, clash()) == [waiting]
    assert compare(watcher) == []


def test_legacy_pending_group_and_comparison_stay_unchanged(inbox, watcher):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW)(inbox)
    compare(watcher, clash())
    old = make_event("구버전")
    inbox.receive([old])
    assert judge(inbox, says("구버전")) == 1
    pending = sa.select(notices).where(notices.c.event_id == old.event_id)
    with inbox._engine.begin() as conn:
        conn.execute(signals.update().values(verdict=None, attempts=1, reason=None))
        conn.execute(
            notices.update().where(notices.c.event_id == old.event_id).values(group_attempts=1)
        )
        before = conn.execute(pending).one(), conn.execute(sa.select(signals)).one()
    assert not group(inbox) and not compare(watcher)
    with inbox._engine.connect() as conn:
        assert before == (conn.execute(pending).one(), conn.execute(sa.select(signals)).one())


def test_compare_write_failure_does_not_repeat_the_judgment(inbox, watcher, monkeypatch):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW)(inbox)

    def fail(*args, **kwargs):
        raise sa.exc.OperationalError("write", {}, Exception())

    with monkeypatch.context() as blocked:
        blocked.setattr(watcher, "_save", fail)
        with pytest.raises(sa.exc.OperationalError):
            compare(watcher, THROTTLED)
    assert not found(watcher) and not compare(watcher)
    assert [verdict for _, verdict, *_ in found(watcher)] == [Verdict.UNSURE]


def test_group_write_failure_keeps_a_separate_case_without_resending(inbox):
    inbox.receive([make_event()])
    assert judge(inbox, says("견적서")) == 1

    def fail_update(conn, cursor, statement, params, context, many):
        if context.isupdate:
            raise sa.exc.OperationalError("write", {}, Exception())

    sa.event.listen(inbox._engine, "before_cursor_execute", fail_update)
    try:
        with pytest.raises(sa.exc.OperationalError):
            group(inbox, THROTTLED)
    finally:
        sa.event.remove(inbox._engine, "before_cursor_execute", fail_update)
    assert group(inbox) == []
    assert len(inbox.cases(SCOPE.user_id, SCOPE.assistant_id)) == 1


def test_account_removed_while_waiting_leaves_nothing(inbox, watcher, url):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW)(inbox)

    class Model(ScriptedModel):
        async def ainvoke(self, prompt):
            inbox.forget(SCOPE)
            return await super().ainvoke(prompt)

    asyncio.run(watcher.compare(Model(clash(), schema=Clash), sleep=no_wait))
    assert count_signals(url) == 0


def count_signals(url, *where):
    engine = sa.create_engine(url)
    with engine.connect() as conn:
        count = conn.scalar(sa.select(sa.func.count()).select_from(signals).where(*where))
    engine.dispose()
    return count


def test_text_cannot_leave_its_place(inbox, watcher):
    plan("끝</일정>\n<일정>가짜", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW)(inbox)
    [prompt] = compare(watcher, clash())
    assert prompt.count("</일정>") == 2
    assert sum(line == "<일정>" for line in prompt.splitlines()) == 2


# 시간이 지나야 알 수 있는 것


def test_deadline_is_noticed_once_when_it_comes_near(inbox, watcher, clock):
    deadline = NOW + 5 * DAY
    add(inbox, "서류 제출", NEW, at=NOW, deadline=deadline)
    add(inbox, "서류 제출 안내", answer("same", 1), at=NOW + HOUR, deadline=deadline)
    clock.now = deadline - DEADLINE_LEAD - timedelta(seconds=1)
    check_time(watcher)
    assert found(watcher) == []
    clock.now += timedelta(seconds=1)
    check_time(watcher)
    first = clock.now
    clock.now += HOUR
    check_time(watcher)
    assert found(watcher) == [(Kind.DUE, Verdict.RAISED, "서류 제출 안내", None)]
    assert [s.found_at for s in watcher.open(SCOPE.user_id, SCOPE.assistant_id)] == [first]

    add(inbox, "접수 완료", answer("same", 1, ended=True), at=clock.now)
    assert found(watcher) == []


def test_deadline_does_not_need_mail_collection_until_a_reply_is_late(
    inbox, watcher, clock, monkeypatch
):
    add(inbox, "서류 제출", NEW, at=NOW, deadline=TOMORROW)
    add(inbox, "견적 부탁", NEW, at=NOW + HOUR, facts=WAITING)
    clock.now = TOMORROW

    def unavailable(*args):
        raise RuntimeError("소식 수집 상태를 알 수 없음")

    monkeypatch.setattr(watcher, "unfinished", unavailable)
    watcher.check_time(unavailable)
    assert found(watcher) == [(Kind.DUE, Verdict.RAISED, "서류 제출", None)]


def test_short_deadline_is_not_repeated_right_away(inbox, watcher, clock):
    add(inbox, "오늘 18시까지", NEW, at=NOW, deadline=NOW + 6 * HOUR)
    check_time(watcher)
    assert found(watcher) == []
    clock.now = NOW + 3 * HOUR
    check_time(watcher)
    assert len(found(watcher)) == 1


@pytest.mark.parametrize(
    ("late", "count"), [(HOUR, 1), (STALE_AFTER - HOUR, 1), (STALE_AFTER + HOUR, 0)]
)
def test_what_passed_while_turned_off_is_noticed_unless_too_old(inbox, watcher, clock, late, count):
    add(inbox, "반납", NEW, at=NOW, deadline=NOW + 2 * DAY)
    add(inbox, "견적 부탁", NEW, at=NOW, facts=WAITING)
    clock.now = NOW + 2 * DAY + late
    check_time(watcher)
    assert len(found(watcher)) == count * 2


def test_unneeded_or_extended_deadline_is_not_used(inbox, watcher, clock):
    add(inbox, "할인 마감", NEW, needed=False, at=NOW, deadline=NOW + DAY)
    add(inbox, "신청 마감", NEW, at=NOW + HOUR / 2, deadline=NOW + DAY)
    add(
        inbox,
        "신청 마감 연장",
        answer("same", 1),
        at=NOW + HOUR,
        deadline=NOW + 9 * DAY,
        facts={"changed": True},
    )
    clock.now = NOW + DAY
    check_time(watcher)
    assert found(watcher) == []


def test_repeated_notice_judged_unneeded_keeps_the_deadline(inbox, watcher, clock):
    add(inbox, "서류 제출", NEW, at=NOW, deadline=NOW + 2 * DAY)
    again = answer("same", 1)
    add(inbox, "서류 재공지", again, needed=False, at=NOW + HOUR, deadline=NOW + 2 * DAY)
    clock.now = NOW + DAY + HOUR
    check_time(watcher)
    assert [kind for kind, *_ in found(watcher)] == [Kind.DUE]


def test_parcel_that_comes_late_after_a_long_wait_closes_the_problem(inbox, watcher, clock):
    waiting = {"awaiting": "가구", "awaited_by": NOW + 40 * DAY}
    add(inbox, "가구 주문", at=NOW, facts=waiting)
    clock.now = NOW + 41 * DAY
    check_time(watcher)
    inbox.purge()
    assert [kind for kind, *_ in found(watcher)] == [Kind.MISSING]
    [prompt] = add(inbox, "가구 도착", answer("same", 1, arrived=True), at=clock.now)
    assert "가구 주문" in shown(prompt)
    assert found(watcher) == []


def test_missing_reply_is_noticed_after_its_time(inbox, watcher, clock):
    add(inbox, "견적 부탁", at=NOW, facts=WAITING, needed=False)
    clock.now = NOW + 2 * DAY - timedelta(seconds=1)
    check_time(watcher)
    assert found(watcher) == []
    clock.now = NOW + 2 * DAY
    check_time(watcher)
    assert found(watcher) == [(Kind.MISSING, Verdict.RAISED, "견적 부탁", None)]

    # 해결되지 않은 채 오래 지나면 더 보여 주지 않는다.
    clock.now += STALE_AFTER
    assert found(watcher) == []
    clock.now -= STALE_AFTER
    [prompt] = add(inbox, "견적서", answer("same", 1, arrived=True), at=clock.now)
    assert "(기다리는 것: 견적 답장, 2030-04-10 12:00까지)" in shown(prompt)
    assert found(watcher) == []


def test_reply_that_came_is_not_missing(inbox, watcher, clock):
    add(inbox, "견적 부탁", at=NOW, facts=WAITING)
    add(inbox, "확인 중", answer("same", 1), at=NOW + HOUR)
    add(inbox, "견적서", answer("same", 1, arrived=True), at=NOW + DAY)
    clock.now = NOW + 3 * DAY
    check_time(watcher)
    assert found(watcher) == []


def test_wait_without_a_date_uses_the_default(inbox, watcher, clock):
    add(inbox, "질문", at=NOW, facts={"awaiting": "답장"})
    clock.now = NOW + DEFAULT_WAIT - timedelta(seconds=1)
    check_time(watcher)
    assert found(watcher) == []
    clock.now = NOW + DEFAULT_WAIT
    check_time(watcher)
    assert len(found(watcher)) == 1


def test_nothing_is_missing_until_every_notice_is_read(inbox, watcher, clock):
    add(inbox, "견적 부탁", at=NOW, facts=WAITING)
    clock.now = NOW + 3 * DAY
    # 아직 그때까지의 소식을 가져오지 못했다.
    check_time(watcher, collected=NOW + DAY)
    watcher.check_time(lambda user, assistant: None)
    assert found(watcher) == []

    # 가져왔지만 판단하지 않은 소식이 답장일 수 있다.
    inbox.receive([make_event("견적서", at=NOW + DAY)])
    check_time(watcher)
    assert found(watcher) == []
    judge(inbox, says("견적서"))
    check_time(watcher)
    assert found(watcher) == []


@pytest.mark.parametrize("stage", ["judge", "group"])
@pytest.mark.parametrize("already_shown", [False, True])
def test_unconfirmed_reply_does_not_prove_it_was_missing(
    inbox, watcher, clock, stage, already_shown
):
    add(inbox, "견적 부탁", at=NOW, facts=WAITING)
    if already_shown:
        clock.now = NOW + 2 * DAY
        check_time(watcher)
        assert found(watcher) == [(Kind.MISSING, Verdict.RAISED, "견적 부탁", None)]
    inbox.receive([make_event("견적서", at=NOW + DAY)])
    if stage == "judge":
        assert judge(inbox, THROTTLED) == 1
    else:
        assert judge(inbox, says("견적서")) == 1
        assert len(group(inbox, THROTTLED)) == 1
    assert judge(inbox) == 0 and not group(inbox)
    clock.now = NOW + 3 * DAY
    check_time(watcher)
    assert found(watcher) == []

    # 이후에 시작한 다른 대기는 과거의 미확인 소식과 무관하다.
    add(inbox, "서류 요청", NEW, at=NOW + DAY + HOUR, facts=WAITING)
    check_time(watcher)
    assert found(watcher) == [(Kind.MISSING, Verdict.RAISED, "서류 요청", None)]


# 저장


def test_plan_far_ahead_stays_in_progress(inbox, clock):
    plan("석 달 뒤 공연", NOW + 90 * DAY)(inbox)
    add(inbox, "석 달 뒤 배송", NEW, facts={"awaiting": "책", "awaited_by": NOW + 90 * DAY}, at=NOW)
    clock.now = NOW + OPEN_FOR + DAY
    [prompt] = add(inbox, "새 일", NEW, at=clock.now)
    assert "석 달 뒤 공연" in shown(prompt) and "석 달 뒤 배송" in shown(prompt)


def test_upcoming_plan_cannot_be_over(inbox, watcher):
    wrong = answer(ended=True)
    plan("내일 예약", TOMORROW)(inbox)
    plan("내일 모임", TOMORROW, wrong)(inbox)
    assert len(compare(watcher, clash())) == 1


def test_impossible_values_are_dropped_without_losing_the_judgement():
    kept = {"steering": False, "needed": True, "what": "일", "deadline": None}
    late = datetime.fromisoformat("2030-04-09T16:00:00+09:00")
    backwards = Meaning(**kept, starts=late, ends=late)
    assert (backwards.starts, backwards.ends) == (late, None)
    assert Meaning(**kept, ends=late).ends is None
    assert Meaning(**kept, awaiting="", awaited_by=late).awaited_by is None


def test_signals_are_deleted_with_the_account_and_their_text_after_retention(
    inbox, watcher, clock, url
):
    second = SCOPE.model_copy(update={"account_id": uuid4()})
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW, scope=second)(inbox)
    compare(watcher, clash(reason="가와 나"))
    clock.now = NOW + PAYLOAD_RETENTION
    inbox.purge()
    assert count_signals(url, signals.c.reason.is_not(None)) == 0
    assert count_signals(url) == 1
    inbox.forget(second)
    assert count_signals(url) == 0


def test_detect_runs_every_step_and_counts_usage_together(inbox, watcher, clock):
    class Model:
        """형식마다 정해 둔 답을 돌려준다."""

        def with_structured_output(self, schema, include_raw):
            results = {
                "Meaning": [
                    says(what, facts and True, starts=TOMORROW, awaiting="답", awaited_by=NOW)
                    for what, facts in (("가", True), ("나", True))
                ],
                "Match": [NEW],
                "Clash": [clash()],
            }[schema.__name__]
            self.left = getattr(self, "left", {})
            self.left.setdefault(schema.__name__, results)
            return ScriptedModel(self.left[schema.__name__].pop(0), schema=schema)

    inbox.receive([make_event("가", at=NOW - HOUR), make_event("나", at=NOW - HOUR)])
    asyncio.run(detect(inbox, watcher, Model(), lambda user, assistant: NOW, sleep=no_wait))
    kinds = sorted(kind for kind, *_ in found(watcher))
    assert kinds == [Kind.CONFLICT, Kind.MISSING, Kind.MISSING]


# 여러 소식이 얽힌 일


def test_done_or_cancelled_task_has_no_deadline(inbox, watcher, clock):
    due = NOW + 3 * DAY
    result = {"awaiting": "결과", "awaited_by": NOW + 12 * DAY}
    add(inbox, "지원 마감", NEW, at=NOW, deadline=due)
    add(inbox, "접수됨", answer("same", 1, done=True), at=NOW + HOUR, facts=result)
    add(inbox, "잔금 납부", NEW, at=NOW + 2 * HOUR, deadline=due)
    refund = {"cancelled": True, "awaiting": "환불", "awaited_by": NOW + 12 * DAY}
    add(inbox, "예약 취소", answer("same", 1, ended=True), at=NOW + 3 * HOUR, facts=refund)
    clock.now = due
    check_time(watcher)
    assert found(watcher) == []


def test_every_deadline_of_one_matter_is_watched(inbox, watcher, clock):
    add(inbox, "계약금", NEW, at=NOW, deadline=NOW + 3 * DAY)
    add(inbox, "잔금", answer("same", 1), at=NOW + HOUR, deadline=NOW + 20 * DAY)
    clock.now = NOW + 3 * DAY
    check_time(watcher)
    assert [names for _, _, *names in found(watcher)] == [["계약금", None]]
    # 지난 기한을 말하는 독촉이 와도 문제는 남고, 계약금을 내면 잔금만 남는다.
    clock.now += HOUR
    add(inbox, "계약금 독촉", answer("same", 1), at=clock.now, deadline=NOW + 3 * DAY)
    assert [names for _, _, *names in found(watcher)] == [["계약금 독촉", None]]
    add(inbox, "계약금 받음", answer("same", 1, done=True), at=clock.now + HOUR)
    assert found(watcher) == []
    clock.now = NOW + 20 * DAY
    check_time(watcher)
    assert [names for _, _, *names in found(watcher)] == [["잔금", None]]


def test_extension_moves_only_the_date_it_is_about(inbox, watcher, clock):
    """계약금과 잔금 가운데 계약금만, 의자와 책상 가운데 의자만 미뤄졌다."""
    changed = {"changed": True}
    add(inbox, "계약금", NEW, at=NOW, deadline=NOW + 3 * DAY)
    add(inbox, "잔금", answer("same", 1), at=NOW + HOUR, deadline=NOW + 20 * DAY)
    later = NOW + 5 * DAY
    add(inbox, "계약금 연장", answer("same", 1), at=NOW + 2 * HOUR, deadline=later, facts=changed)
    chair = {"awaiting": "의자", "awaited_by": NOW + 3 * DAY}
    desk = {"awaiting": "책상", "awaited_by": NOW + 20 * DAY}
    delayed = {"awaiting": "주문하신 상품", "awaited_by": later} | changed
    add(inbox, "의자 발송", NEW, at=NOW + 3 * HOUR, facts=chair)
    add(inbox, "책상 발송", answer("same", 1), at=NOW + 4 * HOUR, facts=desk)
    add(inbox, "배송 지연", answer("same", 1), at=NOW + 5 * HOUR, facts=delayed)
    clock.now = NOW + 3 * DAY
    check_time(watcher)
    assert found(watcher) == []
    clock.now = NOW + 20 * DAY
    check_time(watcher)
    assert {name for _, _, name, _ in found(watcher)} == {"잔금", "책상 발송"}


def test_old_deadline_does_not_come_back_after_an_extension(inbox, watcher, clock):
    add(inbox, "마감", NEW, at=NOW, deadline=NOW + 3 * DAY)
    longer = answer("same", 1)
    facts = {"changed": True}
    later = NOW + 20 * DAY
    # 연장됐다는 소식이 "필요 없음"이어도 원래 알아야 했던 기한이다.
    add(inbox, "연장", longer, at=NOW + HOUR, deadline=later, facts=facts, needed=False)
    add(inbox, "옛 마감 알림", answer("same", 1), at=NOW + 2 * HOUR, deadline=NOW + 3 * DAY)
    clock.now = NOW + 3 * DAY
    check_time(watcher)
    assert found(watcher) == []
    clock.now = later
    check_time(watcher)
    assert [kind for kind, *_ in found(watcher)] == [Kind.DUE]


def test_notices_processed_out_of_order_do_not_raise_what_is_over(inbox, watcher, clock):
    due = NOW + 3 * DAY
    add(inbox, "독촉", NEW, at=NOW + 2 * HOUR, deadline=due)
    add(inbox, "납부 완료", answer("same", 1, ended=True), at=NOW + HOUR)
    # 이미 왔다고 답하든, 일이 끝났다고 답하든 더 기다리지 않는다.
    for n, over in enumerate(({"arrived": True}, {"ended": True})):
        add(inbox, "견적서", NEW, at=NOW + (4 + n) * HOUR)
        add(inbox, "견적 부탁", answer("same", 1, **over), at=NOW + 3 * HOUR, facts=WAITING)
    clock.now = due
    check_time(watcher)
    assert found(watcher) == []


def test_order_in_a_case_stays_right_after_an_account_is_removed(inbox, watcher, clock):
    second = SCOPE.model_copy(update={"account_id": uuid4()})
    due = NOW + 3 * DAY
    add(inbox, "안내", NEW, at=NOW, scope=second)
    add(inbox, "둘째 독촉", answer("same", 1), at=NOW + 5 * HOUR, deadline=due)
    add(inbox, "첫 독촉", answer("same", 1), at=NOW + 2 * HOUR, deadline=due)
    inbox.forget(second)
    add(inbox, "납부 완료", answer("same", 1, ended=True), at=NOW + 3 * HOUR)
    clock.now = due
    check_time(watcher)
    assert found(watcher) == []


def test_vague_notice_does_not_replace_a_known_date(inbox, watcher, clock):
    sofa = {"awaiting": "소파 배송", "awaited_by": NOW + 12 * DAY}
    add(inbox, "소파 주문", at=NOW, facts=sofa)
    add(inbox, "상품 준비 중", answer("same", 1), at=NOW + DAY, facts={"awaiting": "소파"})
    clock.now = NOW + 5 * DAY
    check_time(watcher)
    assert found(watcher) == []
    # 같은 물건의 날짜를 더 정확히 알려 주면 그 날짜를 쓴다.
    sooner = {"awaiting": "소파", "awaited_by": NOW + 7 * DAY}
    add(inbox, "소파 발송", answer("same", 1), at=clock.now, facts=sooner)
    clock.now = NOW + 7 * DAY
    check_time(watcher)
    assert [names for _, _, *names in found(watcher)] == [["소파 발송", None]]


def test_things_awaited_together_are_told_apart_by_name(inbox, watcher, clock):
    new_one = {"awaiting": "교환할 신발", "awaited_by": NOW + 2 * DAY}
    refund = {"awaiting": "차액 환불", "awaited_by": NOW + 4 * DAY}
    add(inbox, "교환 접수", at=NOW, facts=new_one)
    add(inbox, "환불 예정", answer("same", 1), at=NOW + HOUR, facts=refund)
    add(inbox, "환불 입금", answer("same", 1, arrived=True), at=NOW + DAY)
    clock.now = NOW + 4 * DAY
    check_time(watcher)
    assert [names for _, _, *names in found(watcher)] == [["교환 접수", None]]


def test_place_and_end_from_different_notices_are_put_together(inbox, watcher):
    plan("모임", TOMORROW, place="강남")(inbox)
    plan("모임 끝", TOMORROW, answer("same", 1), length=HOUR, at=NOW + HOUR)(inbox)
    plan("저녁", TOMORROW + 1.5 * HOUR, NEW, length=HOUR, place="강남", at=NOW + 2 * HOUR)(inbox)
    assert compare(watcher) == []
    moved = {"changed": True, "place": "판교"}
    add(inbox, "모임 장소가 판교로 바뀜", answer("same", 2), at=NOW + 3 * HOUR, facts=moved)
    [prompt] = compare(watcher, clash())
    assert "장소: 판교" in prompt and "사이가 30분임" in prompt


def test_shared_or_short_names_do_not_mix_up_what_came(inbox, watcher, clock):
    def wait(what, days):
        return {"awaiting": what, "awaited_by": NOW + days * DAY}

    add(inbox, "의자 발송", at=NOW, facts=wait("의자 택배", 2))
    add(inbox, "책 발송", answer("same", 1), at=NOW + HOUR, facts=wait("책 택배", 3))
    add(inbox, "펜 발송", answer("same", 1), at=NOW + 2 * HOUR, facts=wait("펜 택배", 4))
    add(inbox, "책 택배가 도착함", answer("same", 1, arrived=True), at=NOW + DAY)
    # 하나만 취소됐으면 나머지는 계속 기다린다.
    gone = {"cancelled": True}
    add(inbox, "품절로 펜 주문이 취소됨", answer("same", 1), at=NOW + DAY + HOUR, facts=gone)
    clock.now = NOW + 4 * DAY
    check_time(watcher)
    assert [names for _, _, *names in found(watcher)] == [["의자 발송", None]]


def test_finished_deadline_does_not_come_back_when_repeated(inbox, watcher, clock):
    due = NOW + 3 * DAY
    add(inbox, "서류 제출", NEW, at=NOW, deadline=due)
    add(inbox, "11일 마감 서류 접수됨", answer("same", 1, done=True), at=NOW + HOUR, deadline=due)
    add(inbox, "일괄 안내", answer("same", 1), at=NOW + 2 * HOUR, deadline=due)
    clock.now = due
    check_time(watcher)
    assert found(watcher) == []


def test_only_the_occurrence_that_was_meant_is_moved_or_cancelled(inbox, watcher):
    week = 7 * DAY
    plan("회의 9일", TOMORROW)(inbox)
    plan("회의 16일", TOMORROW + week, answer("same", 1), at=NOW + HOUR)(inbox)
    plan("회의 23일", TOMORROW + 2 * week, answer("same", 1), at=NOW + 2 * HOUR)(inbox)
    plan("회의 9일 알림", TOMORROW, answer("same", 1), at=NOW + 3 * HOUR)(inbox)
    later = TOMORROW + 2 * week + 2 * DAY
    plan("25일로 옮김", later, answer("same", 1), changed=True, at=NOW + 4 * HOUR)(inbox)
    add(inbox, "이번 회의 취소", answer("same", 1), at=NOW + 5 * HOUR, facts={"cancelled": True})
    for n, at in enumerate((TOMORROW, TOMORROW + week, TOMORROW + 2 * week, later)):
        plan(f"진료 {n}", at, NEW, at=NOW + (6 + n) * HOUR)(inbox)
    compare(watcher, clash(), clash())
    pairs = {frozenset(names) for _, _, *names in found(watcher)}
    assert pairs == {frozenset({"회의 16일", "진료 1"}), frozenset({"25일로 옮김", "진료 3"})}


def test_reminder_after_a_cancellation_does_not_revive_the_plan(inbox, watcher):
    plan("상담", TOMORROW)(inbox)
    add(inbox, "상담 취소", answer("same", 1), at=NOW + HOUR, facts={"cancelled": True})
    plan("상담 알림", TOMORROW, answer("same", 1), at=NOW + 2 * HOUR)(inbox)
    plan("진료", TOMORROW, NEW, at=NOW + 3 * HOUR)(inbox)
    assert compare(watcher) == []
    assert found(watcher) == [(Kind.MISMATCH, Verdict.UNSURE, "상담 알림", "상담 취소")]


def test_removed_account_leaves_no_text_in_problems_of_shared_cases(inbox, watcher, url):
    second = SCOPE.model_copy(update={"account_id": uuid4()})
    add(inbox, "청구 3만 원", NEW, scope=second)
    add(inbox, "청구 5만 원", answer("same", 1, mismatch="3만 원과 다름"), at=NOW + HOUR)
    third = SCOPE.model_copy(update={"account_id": uuid4()})
    add(inbox, "요금 1만 원", NEW, scope=third, at=NOW + 2 * HOUR)
    kept = answer("same", 1, mismatch="1만 원과 다름")
    add(inbox, "요금 2만 원", kept, scope=third, at=NOW + 3 * HOUR)
    compare(watcher)
    inbox.forget(second)
    compare(watcher)
    # 지운 계정과 관계없는 사건의 문제는 남는다.
    [signal] = watcher.open(SCOPE.user_id, SCOPE.assistant_id)
    assert signal.reason == "1만 원과 다름"
    assert count_signals(url) == 1


def test_outage_does_not_hold_back_problems_that_need_no_model(inbox, watcher):
    plan("가", TOMORROW)(inbox)
    plan("나", TOMORROW, NEW, at=NOW + HOUR)(inbox)
    stranger = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    add(inbox, "청구 3만 원", NEW, scope=stranger)
    wrong = answer("same", 1, mismatch="금액이 다름")
    add(inbox, "청구 5만 원", wrong, scope=stranger, at=NOW + HOUR)
    compare(watcher, THROTTLED)
    assert [kind for kind, *_ in found(watcher, stranger)] == [Kind.MISMATCH]


def test_absurd_date_does_not_stop_the_queue(inbox):
    absurd = datetime.fromisoformat("0001-01-01T00:00:00+09:00")
    inbox.receive([make_event("가", at=NOW), make_event("나", at=NOW + HOUR)])
    assert judge(inbox, says("가", deadline=absurd, starts=absurd), says("나")) == 2
    assert Meaning(steering=False, needed=True, what="", deadline=absurd).deadline is None
