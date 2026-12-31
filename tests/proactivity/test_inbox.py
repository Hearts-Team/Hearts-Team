import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import Event, Scope
from app.core.bedrock_limiter import BedrockQueueTimeout
from app.core.usage import track_request
from app.proactivity.detection import Meaning, Mute
from app.proactivity.inbox import PAYLOAD_RETENTION, Outcome, notices

from .conftest import NOW
from .test_detection import (
    BROKEN,
    MODEL_ERROR,
    OK,
    OUTAGES,
    REJECTED,
    TIMEOUT,
    ScriptedModel,
    aws_error,
    http_error,
    no_wait,
    openai_error,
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


@pytest.mark.parametrize(
    "result,reason",
    [
        (BROKEN, "답의 형식이 틀림"),
        ((OK[0], "max_tokens"), "답이 출력 한도에서 끊김"),
        (http_error(413), "요청 크기 한도 초과"),
        (MODEL_ERROR, "모델이 응답하지 않음"),
        (TIMEOUT, "모델이 응답하지 않음"),
    ],
)
def test_unknown_is_saved_once_and_the_batch_continues(open_inbox, url, caplog, result, reason):
    inbox = open_inbox()
    inbox.receive([make_event("비밀"), make_event("다음", at=NOW)])
    model = ScriptedModel(result, says("다음"))
    asyncio.run(inbox.judge(model, sleep=no_wait))
    first, second = model.prompts
    assert "비밀" in first[1][1] and "다음" in second[1][1]
    assert "비밀" not in caplog.text
    failed, done = rows(url)
    assert (failed["outcome"], failed["reason"]) == (Outcome.UNKNOWN, reason)
    assert failed["attempts"] == 1 and failed["what"] is None
    assert (done["outcome"], done["what"], done["attempts"]) == (Outcome.NEEDED, "다음", 1)
    assert judge(open_inbox()) == 0


def test_two_ticks_cannot_send_the_same_notice_while_it_is_pending(open_inbox, url):
    inbox = open_inbox()
    inbox.receive([make_event()])

    class Concurrent(ScriptedModel):
        async def ainvoke(self, prompt):
            await asyncio.sleep(0)
            return await super().ainvoke(prompt)

    async def run():
        model = Concurrent(TIMEOUT, OK)
        await asyncio.gather(inbox.judge(model), inbox.judge(model))
        assert len(model.prompts) == 1

    asyncio.run(run())
    assert rows(url)[0]["outcome"] == Outcome.UNKNOWN


@pytest.mark.parametrize("sent", [False, True])
def test_cancel_only_allows_a_later_first_send(open_inbox, url, sent):
    inbox = open_inbox()
    inbox.receive([make_event()])

    class Cancels(ScriptedModel):
        async def ainvoke(self, prompt):
            if sent:
                with track_request("openai", "gpt-6.1-terra"):
                    raise asyncio.CancelledError
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox.judge(Cancels()))
    (row,) = rows(url)
    assert row["attempts"] == int(sent)
    assert row["outcome"] == (Outcome.UNKNOWN if sent else None)
    assert judge(open_inbox(), OK) == (0 if sent else 1)


def test_failed_write_after_send_only_closes_the_previous_attempt(open_inbox, url):
    inbox = open_inbox()
    inbox.receive([make_event()])

    def fail_update(conn, cursor, statement, params, context, many):
        if context.isupdate:
            raise sa.exc.OperationalError("write", {}, Exception())

    sa.event.listen(inbox._engine, "before_cursor_execute", fail_update)
    try:
        with pytest.raises(sa.exc.OperationalError):
            judge(inbox, http_error(429))
    finally:
        sa.event.remove(inbox._engine, "before_cursor_execute", fail_update)
    assert rows(url)[0]["outcome"] is None
    assert judge(inbox, OK) == 0
    (row,) = rows(url)
    assert row["outcome"] == Outcome.UNKNOWN and row["attempts"] == 1


def test_attempts_left_by_an_older_version_are_not_sent_again(open_inbox, url):
    previous = make_event()
    open_inbox().receive([previous, make_event("새 소식", at=NOW)])
    # 구버전은 실패한 횟수만 저장하고 다음 회차에 다시 물었다.
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        update = notices.update().where(notices.c.event_id == previous.event_id)
        conn.execute(update.values(attempts=2))
    engine.dispose()

    before = rows(url)[0]
    assert judge(open_inbox(), says("새 소식")) == 1
    failed, done = rows(url)
    assert failed == before and failed["outcome"] is None
    assert (done["outcome"], done["what"]) == (Outcome.NEEDED, "새 소식")
    assert judge(open_inbox()) == 0


STOPPING_FAILURES = [
    (REJECTED, "모델 요청이 거절됨"),
    (http_error(400), "모델 요청이 거절됨"),
    (openai_error(422), "모델 요청이 거절됨"),
    (aws_error("ExpiredTokenException"), "모델 서비스 사용 불가"),
    *((error, "모델 서비스 사용 불가") for error in OUTAGES),
]


@pytest.mark.parametrize("error,reason", STOPPING_FAILURES)
def test_stopped_batch_defers_only_unsent_notices(open_inbox, url, caplog, error, reason):
    open_inbox().receive([make_event("비밀"), make_event("다음", at=NOW)])
    assert judge(open_inbox(), error) == 1
    failed, waiting = rows(url)
    assert (failed["outcome"], failed["attempts"]) == (Outcome.UNKNOWN, 1)
    assert failed["reason"] == reason
    assert (waiting["outcome"], waiting["attempts"]) == (None, 0)
    if reason == "모델 서비스 사용 불가":
        assert "소식 1개를 남겨 둠" in caplog.text
    assert "비밀" not in caplog.text and "synthetic-private" not in caplog.text

    assert judge(open_inbox(), says("다음")) == 1
    assert [row["outcome"] for row in rows(url)] == [Outcome.UNKNOWN, Outcome.NEEDED]
    assert judge(open_inbox()) == 0


def test_queue_timeout_before_send_keeps_all_notices_pending(open_inbox, url, caplog):
    open_inbox().receive([make_event(), make_event(at=NOW)])
    assert judge(open_inbox(), BedrockQueueTimeout()) == 1
    assert [(row["outcome"], row["attempts"]) for row in rows(url)] == [(None, 0)] * 2
    assert "소식 2개를 남겨 둠: BedrockQueueTimeout" in caplog.text
    assert judge(open_inbox(), OK, OK) == 2
    assert [row["outcome"] for row in rows(url)] == [Outcome.NEEDED] * 2


def test_initialization_failure_does_not_consume_an_attempt(open_inbox, url, caplog):
    class BrokenSetup(ScriptedModel):
        def with_structured_output(self, schema, include_raw):
            raise RuntimeError("가상 비밀")

    inbox = open_inbox()
    inbox.receive([make_event()])
    model = BrokenSetup()
    asyncio.run(inbox.judge(model, sleep=no_wait))
    assert model.prompts == []
    [row] = rows(url)
    assert (row["outcome"], row["attempts"]) == (None, 0)
    assert "RuntimeError" in caplog.text and "가상 비밀" not in caplog.text
    assert judge(open_inbox(), OK) == 1
    assert rows(url)[0]["outcome"] == Outcome.NEEDED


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
