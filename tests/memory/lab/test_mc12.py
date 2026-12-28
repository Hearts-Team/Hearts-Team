"""최종 시각이나 성공 응답으로는 알 수 없는 적용 횟수를 원본에서 센다."""

import asyncio
import multiprocessing
import signal

import pytest

from tests.integration.test_google_calendar import DENTAL, NOW, change
from tests.memory.lab.calendar_origin import CalendarOrigin, connector


@pytest.mark.parametrize(
    "loss,reply,verdict,history",
    [
        (None, "succeeded", "applied", ["read", "attempt", "apply", "response", "read"]),
        ("before", "unknown", "not_applied", ["read", "attempt", "lost", "read"]),
        ("after", "unknown", "applied", ["read", "attempt", "apply", "lost", "read"]),
    ],
)
def test_restart_observes_the_source_not_the_reply(loss, reply, verdict, history):
    action = change()

    def replay():
        source = CalendarOrigin(action, lose=loss)
        assert asyncio.run(source.connector().update(action)).outcome == reply
        # 두 번째 연결과 루프에는 원본 외에 첫 worker의 상태가 없다.
        check = asyncio.run(source.connector().verify(action))
        assert check.verdict == verdict
        assert source.history == history
        assert source.log[1].condition == DENTAL["etag"]
        assert check.evidence["revision"] == source.log[-1].revision
        if verdict == "applied":
            assert source.log[-1].marker == str(action.operation_id)
        else:
            assert source.event == DENTAL
        return source.log

    assert replay() == replay()


def _worker(pipe, action):
    def dispatch(*request):
        pipe.send(request)
        return pipe.recv()

    asyncio.run(connector(action.scope, dispatch, lambda: NOW).update(action))


@pytest.mark.parametrize("loss,applied", [("before", False), ("after", True), (None, True)])
def test_source_survives_worker_kill_before_reply(loss, applied):
    action = change()
    source = CalendarOrigin(action, lose=loss)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    with parent, child:
        process = ctx.Process(target=_worker, args=(child, action))
        process.start()
        try:
            assert parent.poll(30)
            parent.send(source.handle(*parent.recv()))
            assert parent.poll(10)
            reply = source.handle(*parent.recv())
            assert (reply is None) == (loss is not None)
            if reply is not None:
                source.record("withheld")
            assert "attempt" in source.history
            assert process.is_alive()
        finally:
            process.kill()
            process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
        process.close()
    check = asyncio.run(source.connector().verify(action))
    assert check.verdict == ("applied" if applied else "not_applied")
    assert source.history.count("apply") == int(applied)
    assert source.history.count("attempt") == 1
    assert source.history[-1] == "read"


def test_matching_final_time_does_not_hide_a_duplicate_or_outside_edit():
    action = change()
    source = CalendarOrigin(action)
    assert asyncio.run(source.connector().update(action)).outcome == "succeeded"
    once = source.event
    # 조건과 실행권을 무시한 대조군에서는 원본이 실제로 두 번째 요청도 적용해야 한다.
    assert source.handle("PUT", DENTAL["id"], None, once)[0] == 200
    assert source.history.count("attempt") == source.history.count("apply") == 2
    assert source.event["start"] == once["start"] and source.event["end"] == once["end"]
    assert source.event["etag"] != once["etag"]

    other = CalendarOrigin(action)
    other.edit(**action.arguments["changes"])
    assert asyncio.run(other.connector().verify(action)).verdict == "unknown"
    assert other.history == ["external", "read"]
    assert other.log[0].marker is None
    assert other.event["start"] == once["start"] and other.event["end"] == once["end"]


def test_missing_and_unavailable_are_not_empty_successes():
    action = change()
    origin = CalendarOrigin(action)
    missing = change(arguments=action.arguments | {"event_id": "absent"})
    assert asyncio.run(origin.connector().verify(missing)).verdict == "unknown"
    origin.offline = True
    assert asyncio.run(origin.connector().verify(action)).verdict == "unknown"
    assert origin.history == ["missing", "unavailable"]
    assert origin.event == DENTAL
