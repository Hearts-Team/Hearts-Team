"""소식 판단과 사건 묶기가 공통 Bedrock 경로의 제한과 사용량 집계를 지키는지 확인한다.

모델은 app/core/llm.py의 것을 그대로 쓰고 AWS SDK의 전송만 대체한다.
"""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import boto3
import pytest
import sqlalchemy as sa
from botocore.exceptions import ClientError

from app.core.bedrock_limiter import shared_limiter
from app.core.config import BEDROCK_CONCURRENCY, ModelRole
from app.core.llm import create_bedrock_model
from app.core.usage import active_usage
from app.proactivity.detection import Meaning, UnknownReason, ask, track_usage
from app.proactivity.grouping import Match
from app.proactivity.inbox import Inbox, Outcome, metadata
from app.proactivity.reasoning import assess, decide

from .test_detection import no_wait
from .test_inbox import Stopped, make_event, rows
from .test_reasoning import NOW, calendar, event, visit

MEANING = {"steering": False, "needed": True, "what": "일", "clues": "", "deadline": None}
MATCH = {"reason": "이유", "verdict": "new", "case": None, "ended": False}
READING = {
    "steering": False,
    "mine": "yes",
    "minutes": 60,
    "events": [{"number": 1, "same": "no", "busy": "yes"}],
}


def answer(kwargs):
    """요청한 형식에 맞는 답. 형식이 없는 채팅에는 글로 답한다."""
    stop, block = "end_turn", {"text": "ok"}
    if tools := kwargs.get("toolConfig"):
        name = tools["tools"][0]["toolSpec"]["name"]
        values = {"Meaning": MEANING, "Match": MATCH, "Reading": READING}[name]
        stop, block = "tool_use", {"toolUse": {"toolUseId": "t1", "name": name, "input": values}}
    return {
        "output": {"message": {"role": "assistant", "content": [block]}},
        "stopReason": stop,
        "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        "metrics": {"latencyMs": 1},
    }


def throttled():
    return ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")


@pytest.fixture
def converse(monkeypatch):
    """AWS로 보내는 함수의 대역. side_effect를 바꾸지 않으면 모두 성공한다."""
    client = Mock()
    client.meta.region_name = "ap-northeast-2"
    client.converse.side_effect = lambda **kwargs: answer(kwargs)
    monkeypatch.setattr(boto3.Session, "client", Mock(return_value=client))
    for name in ("AWS_PROFILE", "AWS_REGION", "BEDROCK_MODEL_ID", "BEDROCK_BROWSER_MODEL_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    return client.converse


def fail_once(error):
    """첫 전송만 실패하게 한다."""
    errors = [error]

    def send(**kwargs):
        if errors:
            raise errors.pop()
        return answer(kwargs)

    return send


def inbox_with(open_inbox, count):
    inbox = open_inbox()
    inbox.receive([make_event(at=f"2030-04-08T1{n}:00:00+09:00") for n in range(count)])
    return inbox


def run(scenario):
    async def with_limiter():
        shared_limiter().interval = 0
        await scenario()

    asyncio.run(with_limiter())


@pytest.mark.parametrize("work", ["judge", "group"])
def test_waits_for_a_slot_while_chat_and_browser_fill_capacity(open_inbox, converse, work):
    inbox = inbox_with(open_inbox, 1)
    release = threading.Event()

    def send(**kwargs):
        if "toolConfig" not in kwargs:
            assert release.wait(5)
        return answer(kwargs)

    async def scenario():
        if work == "group":
            await inbox.judge(create_bedrock_model())
        converse.reset_mock()
        converse.side_effect = send
        # CI에서도 SDK 대역을 실행할 스레드가 충분해야 공통 제한기의 대기를 검증할 수 있다.
        limit = BEDROCK_CONCURRENCY
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=limit + 1))
        others = [
            asyncio.create_task(create_bedrock_model(browser=i % 2 == 1).ainvoke("hi"))
            for i in range(limit)
        ]
        try:
            async with asyncio.timeout(3):
                while converse.call_count < limit:
                    await asyncio.sleep(0.001)
            ours = asyncio.create_task(getattr(inbox, work)(create_bedrock_model()))
            # 우리가 기다리는 동안에도 다른 비동기 작업은 계속 진행된다.
            for _ in range(20):
                await asyncio.sleep(0.001)
            assert converse.call_count == limit and not ours.done()
        finally:
            release.set()
        await asyncio.gather(*others, ours)
        assert converse.call_count == limit + 1

    run(scenario)


@pytest.mark.parametrize("ours_first", [True, False])
def test_429_on_either_side_makes_the_other_wait(open_inbox, converse, monkeypatch, ours_first):
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0.2,))
    inbox = inbox_with(open_inbox, 1)
    send, sent = fail_once(throttled()), []

    def record(**kwargs):
        sent.append(time.monotonic())
        return send(**kwargs)

    async def scenario():
        converse.side_effect = record
        chat = create_bedrock_model()
        if ours_first:
            await inbox.judge(create_bedrock_model())
            await chat.ainvoke("hi")
        else:
            with pytest.raises(ClientError):
                await chat.ainvoke("hi")
            await inbox.judge(create_bedrock_model())

    run(scenario)
    assert len(sent) == 2
    assert sent[1] - sent[0] >= 0.15


def test_same_client_concurrent_match_keeps_each_role_and_result(converse):
    def send(**kwargs):
        reply = answer(kwargs)
        tool = reply["output"]["message"]["content"][0]["toolUse"]
        text = kwargs["messages"][0]["content"][0]["text"]
        tool["input"] = tool["input"] | {"reason": text}
        return reply

    converse.side_effect = send

    async def scenario():
        model = create_bedrock_model()
        with track_usage() as usage:
            mail, notice = await asyncio.gather(
                ask(model, Match, [("human", "메일")], role=ModelRole.MAIL_GROUP),
                ask(model, Match, [("human", "알림")], role=ModelRole.NOTICE_READ),
            )
        assert (mail.reason, notice.reason) == ("메일", "알림")
        summary = usage.summary()
        assert (summary.total_requests, summary.retries) == (2, 0)
        assert {row.role: row.requests for row in summary.roles} == {
            "mail_group": 1,
            "notice_read": 1,
        }

    run(scenario)


def test_mail_batch_keeps_distinct_inputs_answers_and_roles(converse, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"mail_group":"nova","notice_read":"ergo"}')

    def send(**kwargs):
        reply = answer(kwargs)
        tool = reply["output"]["message"]["content"][0]["toolUse"]
        text = kwargs["messages"][0]["content"][0]["text"]
        field = {"Meaning": "what", "Match": "reason"}[tool["name"]]
        tool["input"] = tool["input"] | {field: text}
        return reply

    converse.side_effect = send

    async def scenario():
        with track_usage() as usage:
            for text in ("첫 소식", "다음 소식"):
                meaning = await ask(None, Meaning, [("human", text)])
                assert isinstance(meaning, Meaning) and meaning.what == text
            assert len(usage.structured_outputs) == 1
            # 같은 Match 형식이어도 메일과 알림은 모델과 결과를 구별한다.
            for text, role in (
                ("메일 묶기", ModelRole.MAIL_GROUP),
                ("알림 대조", ModelRole.NOTICE_READ),
            ):
                match = await ask(None, Match, [("human", text)], role=role)
                assert isinstance(match, Match) and match.verdict == "new"
                assert match.reason == text
        summary = usage.summary()
        assert (summary.agent_calls, summary.total_requests, summary.retries) == (4, 4, 0)
        assert (summary.input_tokens, summary.output_tokens) == (40, 20)
        assert {row.role: row.requests for row in summary.roles} == {
            "mail_classify": 2,
            "mail_group": 1,
            "notice_read": 1,
        }

    run(scenario)
    first, second, third, fourth = (c.kwargs for c in converse.call_args_list)
    assert first["modelId"] == second["modelId"] == fourth["modelId"] != third["modelId"]
    assert all(c["inferenceConfig"]["maxTokens"] == 8192 for c in (first, second, third, fourth))


@pytest.mark.parametrize(
    ("stop", "fields", "reason"),
    [
        ("max_tokens", MEANING, UnknownReason.CUT_OFF),
        ("tool_use", {}, UnknownReason.BAD_FORMAT),
    ],
)
def test_unusable_mail_answer_is_counted_once(converse, stop, fields, reason):
    def send(**kwargs):
        reply = answer(kwargs)
        reply["stopReason"] = stop
        reply["output"]["message"]["content"][0]["toolUse"]["input"] = fields
        return reply

    converse.side_effect = send

    async def scenario():
        with track_usage() as usage:
            assert await ask(None, Meaning, [("human", "메일")]) is reason
        summary = usage.summary()
        assert (summary.agent_calls, summary.total_requests, summary.retries) == (1, 1, 0)
        assert (summary.input_tokens, summary.output_tokens) == (10, 5)

    run(scenario)
    assert converse.call_count == 1


def test_throttled_mail_is_counted_once_and_only_unstarted_mail_resumes(
    open_inbox, converse, monkeypatch, url
):
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0,))
    inbox = inbox_with(open_inbox, 2)
    converse.side_effect = fail_once(throttled())

    async def scenario():
        tracker = await inbox.judge(create_bedrock_model(), sleep=no_wait)
        judged = tracker.summary()
        assert (judged.agent_calls, judged.total_requests, judged.retries) == (1, 1, 0)
        assert judged.input_tokens is None and judged.output_tokens is None
        assert judged.estimated_cost_usd is None
        (row,) = tracker.models.values()
        assert (row.inputs, row.outputs, row.missing) == (0, 0, 1)
        assert [row["outcome"] for row in rows(url)] == [Outcome.UNKNOWN, None]

        resumed = (await open_inbox().judge(create_bedrock_model())).summary()
        assert (resumed.agent_calls, resumed.total_requests, resumed.retries) == (1, 1, 0)
        assert (resumed.input_tokens, resumed.output_tokens) == (10, 5)
        first, second = converse.call_args_list
        assert first.kwargs["messages"] != second.kwargs["messages"]

        grouped = (await inbox.group(create_bedrock_model())).summary()
        assert (grouped.agent_calls, grouped.total_requests, grouped.retries) == (1, 1, 0)

    run(scenario)
    assert [row["outcome"] for row in rows(url)] == [Outcome.UNKNOWN, Outcome.NEEDED]


def test_queue_timeout_leaves_unsent_mail_pending(open_inbox, converse, monkeypatch, url):
    inbox = inbox_with(open_inbox, 1)

    async def scenario():
        with monkeypatch.context() as blocked:
            blocked.setattr(shared_limiter(), "timeout", 0)
            usage = await inbox.judge(create_bedrock_model())
        assert usage.summary() is None and not converse.called
        assert rows(url)[0]["outcome"] is None
        await inbox.judge(create_bedrock_model())

    run(scenario)
    assert converse.call_count == 1 and rows(url)[0]["outcome"] == Outcome.NEEDED


def test_invalid_allocation_keeps_the_first_mail_send_available(
    open_inbox, converse, monkeypatch, url
):
    inbox = inbox_with(open_inbox, 1)

    async def scenario():
        monkeypatch.setenv("HEARTS_LLM_ALLOCATION", "unknown")
        usage = await inbox.judge(create_bedrock_model())
        assert usage.summary() is None and not converse.called
        assert rows(url)[0]["outcome"] is None
        monkeypatch.setenv("HEARTS_LLM_ALLOCATION", "shared")
        await inbox.judge(create_bedrock_model())

    asyncio.run(scenario())
    assert converse.call_count == 1 and rows(url)[0]["outcome"] == Outcome.NEEDED


def test_usage_goes_to_the_run_that_is_already_counting(open_inbox, converse):
    inbox = inbox_with(open_inbox, 1)

    async def scenario():
        with track_usage() as usage:
            assert await inbox.judge(create_bedrock_model()) is usage
            assert await inbox.group(create_bedrock_model()) is usage
            assert active_usage.get() is usage
        assert usage.summary().agent_calls == 2
        assert active_usage.get() is None

    run(scenario)


def test_usage_of_runs_at_the_same_time_is_not_mixed(tmp_path, converse):
    engines = [sa.create_engine(f"sqlite:///{tmp_path / f'{n}.db'}") for n in range(2)]
    inboxes = []
    for count, engine in enumerate(engines, 1):
        metadata.create_all(engine)
        inboxes.append(inbox_with(lambda engine=engine: Inbox(engine), count))

    async def scenario():
        found = await asyncio.gather(*(inbox.judge(create_bedrock_model()) for inbox in inboxes))
        assert [usage.summary().total_requests for usage in found] == [1, 2]
        assert [usage.summary().input_tokens for usage in found] == [10, 20]

    run(scenario)
    for engine in engines:
        engine.dispose()


def test_usage_context_is_restored_when_the_work_is_cut_short(open_inbox, converse):
    inbox = inbox_with(open_inbox, 1)

    class Broken:
        def with_structured_output(self, schema, include_raw):
            raise Stopped

    async def scenario():
        with pytest.raises(Stopped):
            await inbox.judge(Broken())
        assert active_usage.get() is None

    run(scenario)


def test_database_connection_is_not_held_while_waiting_for_the_model(open_inbox, converse):
    inbox = inbox_with(open_inbox, 1)
    held = []

    def send(**kwargs):
        held.append(inbox._engine.pool.checkedout())
        return answer(kwargs)

    converse.side_effect = send

    async def scenario():
        await inbox.judge(create_bedrock_model())
        await inbox.group(create_bedrock_model())

    run(scenario)
    assert held == [0, 0]


def test_daily_budget_reserves_chat_and_keeps_deferred_mail(
    open_inbox, converse, monkeypatch, tmp_path, url, caplog
):
    from app.core import gateway

    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "0")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget.sqlite"))
    inbox = inbox_with(open_inbox, 1)

    async def scenario():
        model = create_bedrock_model()
        usage = await inbox.judge(model)
        assert not converse.called and usage.summary() is None
        assert rows(url)[0]["outcome"] is None
        assert "budget_background" in caplog.text
        await gateway.invoke(role=ModelRole.AGENT, messages=[("user", "test")], model=model)
        assert converse.call_count == 1
        monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "0.2")
        monkeypatch.setenv("HEARTS_LLM_MODELS", '{"mail_classify":"nova"}')
        retried = (await inbox.judge(None)).summary()
        assert converse.call_args.kwargs["modelId"] == "global.amazon.nova-2-lite-v1:0"
        assert converse.call_args.kwargs["inferenceConfig"]["maxTokens"] == 8192
        assert retried.total_requests == 1
        assert retried.roles[0].role == "mail_classify"
        assert rows(url)[0]["outcome"] == Outcome.NEEDED

    run(scenario)


def test_what_to_tell_is_asked_through_the_shared_model(converse):
    """목록이 든 형식도 Bedrock의 도구 규격으로 바뀌고, 답을 읽어 충돌을 알린다."""
    facts, meeting = visit(), event("팀 회의", "9 15:00", "9 16:00")

    async def scenario():
        with track_usage() as usage:
            findings = assess(facts, calendar(meeting), NOW)
            decision = await decide(facts, findings, create_bedrock_model(), no_wait)
        assert [overlap.title for overlap in decision.overlaps] == ["팀 회의"]
        assert usage.summary().roles[0].role == "notice_read"

    run(scenario)
    [sent] = converse.call_args_list
    assert "가상미용실 예약" in str(sent.kwargs["messages"])
    fields = sent.kwargs["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]
    assert set(fields["required"]) == {"steering", "mine", "minutes", "events"}
