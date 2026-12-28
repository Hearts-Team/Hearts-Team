import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import Event, Scope
from app.proactivity.detection import Meaning, Mute
from app.proactivity.inbox import MAX_ATTEMPTS, PAYLOAD_RETENTION, Outcome, notices

from .conftest import NOW
from .test_detection import (
    BROKEN,
    MODEL_ERROR,
    OK,
    OUTAGES,
    REJECTED,
    ScriptedModel,
    aws_error,
    no_wait,
)

SCOPE = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


class Clock:
    now = NOW

    def __call__(self):
        return self.now


class Stopped(BaseException):
    """프로그램이 도중에 꺼진 것을 흉내 낸다. 코드가 잡아서 처리하지 못한다."""


def rows(url):
    engine = sa.create_engine(url)
    with engine.connect() as conn:
        found = conn.execute(sa.select(notices).order_by(notices.c.occurred_at)).mappings().all()
    engine.dispose()
    return found


def make_event(what="운동화 반송 예정", at="2030-04-08T11:00:00+09:00", scope=SCOPE, **fields):
    return Event(
        **{
            "event_id": uuid4(),
            "scope": scope,
            "source": "delivery",
            "event_type": "updated",
            "resource_id": "r1",
            "revision": "1",
            "occurred_at": at,
            "payload": {"status": what},
        }
        | fields
    )


def says(what, needed=True, clues="", deadline=None, **facts):
    meaning = Meaning(
        steering=False, needed=needed, what=what, clues=clues, deadline=deadline, **facts
    )
    return meaning, "tool_use"


def judge(inbox, *results, **kwargs):
    model = ScriptedModel(*results)
    asyncio.run(inbox.judge(model, sleep=no_wait, **kwargs))
    return len(model.prompts)


def test_same_notice_is_stored_and_judged_once_however_often_it_comes(open_inbox, url):
    event, other = make_event(), make_event(resource_id="r2")
    inbox = open_inbox()

    assert inbox.receive([event, event]) == 1
    assert judge(inbox, OK) == 1
    assert inbox.receive([event, other]) == 1
    assert judge(open_inbox(), OK) == 1
    assert open_inbox().receive([event, other]) == 0
    assert judge(open_inbox()) == 0
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED] * 2


def test_empty_collection_advances_only_the_current_cursor(open_inbox):
    inbox = open_inbox()
    later = NOW + timedelta(minutes=1)
    assert inbox.advance(SCOPE, "delivery", [], None, "first", NOW) == 0
    assert inbox.advance(SCOPE, "delivery", iter(()), "first", "next", later) == 0
    assert inbox.advance(SCOPE, "delivery", [], "first", "stale", NOW) is None
    assert inbox.cursor(SCOPE, "delivery") == "next"
    assert inbox.collected_until(SCOPE, "delivery") == later


def test_receiving_does_not_wait_for_the_model(open_inbox, url):
    open_inbox().receive([make_event()])
    assert [row["outcome"] for row in rows(url)] == [None]


def test_old_notice_that_comes_late_is_judged_but_does_not_become_the_latest(open_inbox, url):
    newer = make_event("16시로 변경", "2030-04-08T10:05:00+09:00")
    older = make_event("15시로 변경", "2030-04-08T10:00:00+09:00")
    inbox = open_inbox()
    inbox.receive([newer])
    judge(inbox, says("16시"))
    inbox.receive([older])
    judge(inbox, says("15시"))

    assert [record.what for record in inbox.latest(SCOPE, "delivery", "r1")] == ["16시"]
    assert [row["what"] for row in rows(url)] == ["15시", "16시"]


def test_order_is_right_across_time_zones(open_inbox):
    korean_noon = make_event("먼저", "2030-04-08T12:00:00+09:00")
    utc_four = make_event("나중", "2030-04-08T04:00:00+00:00")
    inbox = open_inbox()
    inbox.receive([utc_four, korean_noon])

    [record] = inbox.latest(SCOPE, "delivery", "r1")
    assert record.event_id == utc_four.event_id
    assert record.occurred_at == utc_four.occurred_at
    assert record.outcome is None


def test_same_time_means_the_order_is_unknown(open_inbox):
    pair = [make_event("15시로 변경"), make_event("16시로 변경")]
    inbox = open_inbox()
    inbox.receive([make_event("14시로 변경", "2030-04-08T10:00:00+09:00"), *pair])
    found = {record.event_id for record in inbox.latest(SCOPE, "delivery", "r1")}
    assert found == {event.event_id for event in pair}


def test_latest_does_not_mix_users_services_or_things(open_inbox):
    mine = make_event()
    later = "2030-04-09T11:00:00+09:00"
    another_user = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    inbox = open_inbox()
    inbox.receive(
        [
            mine,
            make_event(at=later, scope=another_user),
            make_event(at=later, source="calendar"),
            make_event(at=later, resource_id="r2"),
        ]
    )
    assert [r.event_id for r in inbox.latest(SCOPE, "delivery", "r1")] == [mine.event_id]


def test_restart_continues_with_what_was_not_finished(open_inbox, url):
    inbox = open_inbox()
    inbox.receive([make_event(at=f"2030-04-08T1{n}:00:00+09:00") for n in range(3)])
    with pytest.raises(Stopped):
        judge(inbox, OK, Stopped())
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED, None, None]

    assert judge(open_inbox(), OK, OK) == 2
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED] * 3


def test_answer_that_may_come_later_is_asked_again_only_a_few_times(open_inbox, url):
    open_inbox().receive([make_event()])
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert rows(url)[0]["outcome"] is None
        assert judge(open_inbox(), BROKEN, BROKEN) == 2
        assert rows(url)[0]["attempts"] == attempt
    [row] = rows(url)
    assert (row["outcome"], row["reason"]) == (Outcome.UNKNOWN, "답의 형식이 틀림")
    assert judge(open_inbox()) == 0


def test_notice_that_failed_once_can_still_succeed(open_inbox, url):
    open_inbox().receive([make_event()])
    judge(open_inbox(), BROKEN, BROKEN)
    judge(open_inbox(), OK)
    assert rows(url)[0]["outcome"] == Outcome.NEEDED


def test_unavailable_model_leaves_notices_without_using_up_attempts(open_inbox, url, caplog):
    open_inbox().receive([make_event("비밀"), make_event("비밀", "2030-04-08T12:00:00+09:00")])
    for _ in range(MAX_ATTEMPTS + 1):
        assert judge(open_inbox(), aws_error("ExpiredTokenException")) == 1
    assert [(row["outcome"], row["attempts"]) for row in rows(url)] == [(None, 0)] * 2
    assert "소식 2개를 남겨 둠: ExpiredTokenException" in caplog.text
    assert "비밀" not in caplog.text

    judge(open_inbox(), OK, OK)
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED] * 2


def test_wrong_model_setting_leaves_every_notice_to_be_judged_after_the_fix(
    open_inbox, url, caplog
):
    open_inbox().receive([make_event("비밀"), make_event("비밀", "2030-04-08T12:00:00+09:00")])
    for _ in range(MAX_ATTEMPTS + 1):
        assert judge(open_inbox(), REJECTED, REJECTED) == 2
    assert [(row["outcome"], row["attempts"]) for row in rows(url)] == [(None, 0)] * 2
    assert "소식 2개를 남겨 둠: ValidationException" in caplog.text
    assert "비밀" not in caplog.text

    judge(open_inbox(), OK, OK)
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED] * 2


@pytest.mark.parametrize("error", OUTAGES)
def test_long_outage_leaves_every_notice_to_be_judged_after_the_recovery(open_inbox, url, error):
    open_inbox().receive([make_event(), make_event(at="2030-04-08T12:00:00+09:00")])
    for _ in range(MAX_ATTEMPTS + 1):
        assert judge(open_inbox(), *[error] * 4) == 4
    assert [(row["outcome"], row["attempts"]) for row in rows(url)] == [(None, 0)] * 2

    judge(open_inbox(), OK, OK)
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED] * 2


def test_notice_that_always_breaks_the_model_does_not_block_the_rest(open_inbox, url):
    open_inbox().receive([make_event(), make_event(at="2030-04-08T12:00:00+09:00")])
    assert judge(open_inbox(), *[MODEL_ERROR] * 4, OK, OK) == 6
    assert [(row["outcome"], row["attempts"]) for row in rows(url)] == [
        (None, 1),
        (Outcome.NEEDED, 1),
    ]
    for _ in range(MAX_ATTEMPTS - 1):
        judge(open_inbox(), *[MODEL_ERROR] * 4, OK)
    assert (rows(url)[0]["outcome"], rows(url)[0]["reason"]) == (
        Outcome.UNKNOWN,
        "모델이 응답하지 않음",
    )


def test_account_can_be_disconnected_while_waiting_for_the_model(open_inbox, url):
    other = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    inbox = open_inbox()
    inbox.receive([make_event(at=f"2030-04-08T1{n}:00:00+09:00") for n in range(2)])
    kept = make_event(at="2030-04-08T12:00:00+09:00", scope=other)
    inbox.receive([kept])

    class Model(ScriptedModel):
        async def ainvoke(self, prompt):
            inbox.forget(SCOPE)
            return await super().ainvoke(prompt)

    asyncio.run(inbox.judge(Model(OK, OK), sleep=no_wait))
    assert [(row["event_id"], row["outcome"]) for row in rows(url)] == [
        (kept.event_id, Outcome.NEEDED)
    ]


def test_one_rejected_notice_does_not_block_the_rest(open_inbox, url):
    open_inbox().receive([make_event(), make_event(at="2030-04-08T12:00:00+09:00")])
    assert judge(open_inbox(), REJECTED, OK, OK) == 3
    assert [(row["outcome"], row["reason"]) for row in rows(url)] == [
        (Outcome.UNKNOWN, "모델이 입력을 거절함"),
        (Outcome.NEEDED, None),
    ]


def test_result_and_deadline_are_stored(open_inbox, url):
    deadline = datetime.fromisoformat("2030-04-08T18:00:00+09:00")
    meaning = Meaning(steering=False, needed=True, what="서류 제출", deadline=deadline)
    open_inbox().receive([make_event()])
    judge(open_inbox(), (meaning, "tool_use"))
    [record] = open_inbox().latest(SCOPE, "delivery", "r1")
    assert (record.outcome, record.what, record.deadline) == (Outcome.NEEDED, "서류 제출", deadline)


def test_muted_notice_is_recorded_without_asking_the_model(open_inbox, url):
    inbox = open_inbox()
    inbox.receive([make_event()])
    mutes = {SCOPE: [Mute("delivery")]}
    assert judge(inbox, mutes_of=lambda scope: mutes[scope]) == 0
    [row] = rows(url)
    assert (row["outcome"], row["reason"]) == (Outcome.SKIPPED, "사용자가 끔")


def test_content_is_deleted_after_retention_but_the_notice_is_still_known(open_inbox, url):
    clock = Clock()
    inbox = open_inbox(clock)
    judged, waiting = make_event(), make_event(at="2030-04-08T12:00:00+09:00")
    inbox.receive([judged])
    judge(inbox, OK)
    inbox.receive([waiting])

    clock.now = NOW + PAYLOAD_RETENTION - timedelta(seconds=1)
    assert inbox.purge() == 0
    clock.now = NOW + PAYLOAD_RETENTION
    assert inbox.purge() == 1
    assert [row["payload"] for row in rows(url)] == [None, waiting.payload]
    assert inbox.receive([judged]) == 0
    assert judge(inbox, OK) == 1


def test_disconnected_account_leaves_nothing(open_inbox, url):
    other = Scope(user_id=SCOPE.user_id, assistant_id=SCOPE.assistant_id, account_id=None)
    kept = make_event(scope=other)
    inbox = open_inbox()
    inbox.receive([make_event(), kept])
    assert inbox.forget(SCOPE) == 1
    assert [row["event_id"] for row in rows(url)] == [kept.event_id]
