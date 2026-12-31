"""한 실행의 조회·재계획·한도와 실제 호출 수를 가상 자료로 대조한다."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from langchain_core.tools import tool

from app.contracts import TaskStatus, ToolOutcome
from app.contracts.agent_event import BudgetAlert
from app.contracts.interfaces import ToolSpec
from app.core.bedrock_limiter import check_before_send
from app.core.config import MAX_THROTTLE_WAIT
from app.core.usage import today, track_request
from app.runtime.read_limits import ReadBudget, ReadLimits
from app.runtime.read_loop import run_read_request
from app.runtime.read_plan import ReadRoute
from app.runtime.read_review import ReadCause
from app.runtime.trace import RunTrace

from .run_helpers import model_with
from .test_read_alternative import price_data, proposal
from .test_read_choice import choose
from .test_read_request import catalog, part, plan
from .test_read_review import task_for
from .test_read_revision import Product


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_replans": -1},
        {"max_replans": True},
        {"max_stalled": 0},
        {"deadline": datetime(2030, 1, 1)},
    ],
)
def test_server_limits_must_be_bounded(kwargs):
    with pytest.raises(ValueError):
        ReadLimits(**kwargs)


class Search:
    def __init__(self):
        self.task = task_for("가격과 무게 알려줘")
        self.reads, self.events = [], []
        self.rows = {"private-product": {"무게": "2g"}, "b": {"가격": "3원"}}
        self.outcomes = {}

        @tool(response_format="content_and_artifact")
        async def lookup(key: str):
            """등록된 가상 가격표를 확인한다."""
            self.reads.append(key)
            return json.dumps(self.rows.get(key, {})), self.outcomes.get(key, ToolOutcome.SUCCEEDED)

        self.data = catalog(self.task, self.reads)
        self.data["tools"] = [ToolSpec(tool=lookup, needs_approval=False)]
        price, weight, _ = self.data["options"]
        routes = tuple(
            ReadRoute(label, "lookup", {"key": key}, lambda _: True)
            for label, key in [
                ("원 목록 별칭", "private-product"),
                ("매장", "a"),
                ("매장 별칭", "a"),
                ("제조사", "b"),
                ("공식몰", "c"),
            ]
        )
        self.data["options"] = [
            replace(
                price,
                replan_on=(ReadCause.INSUFFICIENT_EVIDENCE, ReadCause.READ_FAILED),
                alternative_methods=routes,
            ),
            weight,
        ]
        self.replies = [
            plan(part(self.task.goal, "가격", "무게")),
            proposal(("가격", "매장")),
            proposal(("가격", "제조사"), identifier="second"),
            proposal(("가격", "공식몰"), identifier="third"),
        ]

    def run(self, **kwargs):
        self.model = model_with(*self.replies)
        return asyncio.run(
            run_read_request(
                self.task, self.model, **self.data, on_event=self.events.append, **kwargs
            )
        )


@pytest.mark.parametrize("cap", [0, 1, 2])
def test_only_unseen_routes_can_use_remaining_replans(cap):
    case = Search()
    report = case.run(limits=ReadLimits(max_replans=cap), max_model_calls=3, max_tool_calls=3)
    assert case.reads == ["private-product", "a", "b"][: cap + 1]
    assert case.model.ainvoke.await_count == case.events[-1].model_calls == cap + 1
    assert case.events[-1].tool_calls == cap + 1
    assert report.replans == cap and len({e.run_id for e in case.events}) == 1
    if cap < 2:
        assert report.review.blocker == ReadCause.LIMIT
        assert report.result.status == TaskStatus.PARTIAL_FAILED and "2g" in report.result.message
    else:
        assert report.review.action == "complete" and report.result.message == "3원\n2g"
        assert report.revision.reused == ("item-2",)
        assert report.revision.basis == report.review.basis
        sent = case.model.ainvoke.await_args.args[0][-1].text
        assert json.loads(sent)["targets"] == [
            {"goal": "가격", "cause": "insufficient_evidence", "methods": ["제조사", "공식몰"]}
        ]
        assert "private-" not in sent and "2g" not in sent
    assert sum(e.event_type == "task_completed" for e in case.events) == 1


@pytest.mark.parametrize("mode", ["stall", "failure", "unknown", "repeat", "id", "null"])
def test_no_progress_does_not_mean_failure_or_unknown(mode):
    case = Search()
    case.rows["b"] = {}
    case.rows["c"] = {"가격": "4원"}
    if mode == "failure":
        case.outcomes["a"] = ToolOutcome.FAILED
    if mode == "unknown":
        case.outcomes["a"] = ToolOutcome.UNKNOWN
    if mode == "repeat":
        case.replies[2] = proposal(("가격", "매장 별칭"), identifier="changed")
    if mode == "id":
        case.replies[2] = proposal(("가격", "제조사"))
    if mode == "null":
        case.replies[1] = proposal(("가격", None))
    report = case.run(limits=ReadLimits(max_replans=5))
    assert "2g" in report.result.message
    if mode == "failure":
        assert report.result.message == "4원\n2g" and report.replans == 3
        assert case.reads == ["private-product", "a", "b", "c"]
    elif mode == "stall":
        assert report.review.blocker == ReadCause.NO_PROGRESS and report.replans == 2
        assert case.reads == ["private-product", "a", "b"]
    elif mode == "unknown":
        assert report.review.action == "verify" and report.replans == 1
        assert case.reads == ["private-product", "a"]
    elif mode == "null":
        assert report.review.blocker == ReadCause.NO_ALTERNATIVE and report.replans == 1
        assert case.reads == ["private-product"]
    else:
        assert report.review.action == "stop" and report.replans == 2
        assert case.reads == ["private-product", "a"]
    assert case.model.ainvoke.await_count == report.replans + 1


@pytest.mark.parametrize(
    "at", ["started", "received", "cost", "wait", "unknown", "warning", "late_cost"]
)
def test_limit_during_alternative_never_reissues_the_original_read(monkeypatch, at):
    case = Product()
    left = 30
    monkeypatch.setattr(ReadBudget, "remaining", lambda _: left)

    def observe(event):
        nonlocal left
        if event.call_index != 2:
            return
        if event.event_type == "model_started" and at == "started":
            left = 0
        if event.event_type == "model_completed":
            if at == "received":
                left = 0
            if at == "wait":
                trace.throttle_wait = MAX_THROTTLE_WAIT
            if at in ("cost", "warning"):
                status = "warning" if at == "warning" else "exhausted"
                trace.usage.add_alert(BudgetAlert(scope="user", status=status), today())
        if (event.event_type, at) in (
            ("model_completed", "unknown"),
            ("model_started", "late_cost"),
        ):
            trace.usage.restore_totals(
                {"models": [{"model_id": "test", "region": "test", "requests": 1, "missing": 1}]}
            )

    trace = RunTrace(case.task, observe)
    report = asyncio.run(run_read_request(case.task, case.model, **case.data, trace=trace))
    assert trace.model_calls == 2 and case.model.ainvoke.await_count == (
        1 if at in ("started", "late_cost") else 2
    )
    assert "2g" in report.result.message
    if at == "warning":
        assert report.result.status == TaskStatus.COMPLETED and len(case.reads) == 2
    else:
        assert case.reads == [("private-product", 1)]
        assert report.review.blocker == {
            "started": ReadCause.DEADLINE,
            "received": ReadCause.DEADLINE,
            "unknown": ReadCause.COST_UNKNOWN,
            "late_cost": ReadCause.COST_UNKNOWN,
        }.get(at, ReadCause.LIMIT)


def test_deadline_before_first_call_and_while_waiting_for_a_choice():
    task = task_for("상품 알려줘")
    reads = []
    data = price_data(task, reads)
    data["options"] = [replace(data["options"][0], match=lambda *_: "ask")]
    model = model_with(plan(part(task.goal, "가격")))

    async def scenario():
        now = datetime.now(UTC)
        first = await run_read_request(task, model, **data, limits=ReadLimits(deadline=now))
        assert first.review.blocker == ReadCause.DEADLINE and first.pending is None
        model.ainvoke.assert_not_awaited()
        deadline = now + timedelta(minutes=1)
        trace = RunTrace(task, None)
        question = await run_read_request(
            task, model, **data, limits=ReadLimits(deadline=deadline), trace=trace
        )
        pending = question.pending
        assert pending.question.expires_at == deadline
        trace.usage.add_alert(BudgetAlert(scope="user", status="insufficient"), today())
        report = await pending.answer(task, trace.run_id, choose(pending, "가격"))
        assert report.review.blocker == ReadCause.LIMIT
        assert trace.model_calls == model.ainvoke.await_count == 1 and not reads

    asyncio.run(scenario())


def test_a_shared_read_cannot_reset_another_fields_stall_or_consume_two_calls():
    case = Search()
    case.rows = {"a": {"무게": "2g"}, "b": {"가격": "3원"}}
    price, weight = case.data["options"]
    case.data["options"][1] = replace(
        weight, replan_on=price.replan_on, alternative_methods=price.alternative_methods
    )
    case.replies[1] = proposal(("가격", "매장"), ("무게", "매장"))
    report = case.run(limits=ReadLimits(max_replans=4, max_stalled=1))
    assert report.review.blocker == ReadCause.NO_PROGRESS
    assert report.replans == 1 and case.model.ainvoke.await_count == 2
    assert case.reads == ["private-product", "a"] and case.events[-1].tool_calls == 2
    assert report.result.status == TaskStatus.PARTIAL_FAILED and "2g" in report.result.message


def test_repair_and_search_share_the_model_budget():
    case = Search()
    case.replies.insert(0, plan(part(case.task.goal, 0)))
    report = case.run(limits=ReadLimits(max_replans=3), max_model_calls=3)
    assert report.replans == 1 and report.review.blocker == ReadCause.LIMIT
    assert case.reads == ["private-product", "a"]
    assert case.model.ainvoke.await_count == case.events[-1].model_calls == 3


@pytest.fixture
def expire_now(monkeypatch):
    timeout = asyncio.timeout
    windows = []

    def capture(delay):
        timer = timeout(delay)
        windows.append(timer)
        return timer

    monkeypatch.setattr(asyncio, "timeout", capture)
    return lambda: windows[0].reschedule(asyncio.get_running_loop().time())


def test_last_verified_answer_precedes_timeout_at_graph_exit(expire_now):
    case = Search()
    price = case.data["options"][0]

    def answered(_):
        expire_now()
        return "3원"

    case.data["options"][0] = replace(price, goal=replace(price.goal, answer=answered))
    report = case.run()
    assert report.result.status == TaskStatus.COMPLETED and report.review.action == "complete"
    assert report.result.message == "3원\n2g" and report.replans == 0
    assert case.events[-1].event_type == "task_completed"


def test_in_flight_timeout_keeps_the_other_field_and_requires_verification(expire_now):
    # 이미 발행한 대체 조회가 응답하기 전에 원 실행의 타이머만 만료시킨다.
    case = Search()

    @tool(response_format="content_and_artifact")
    async def lookup(key: str):
        """첫 조회만 즉시 답하는 가상 가격표."""
        case.reads.append(key)
        if key != "private-product":
            expire_now()
            await asyncio.Event().wait()
        return json.dumps(case.rows[key]), ToolOutcome.SUCCEEDED

    case.data["tools"] = [ToolSpec(tool=lookup, needs_approval=False)]
    report = case.run(limits=ReadLimits(max_replans=3))
    assert report.review.action == "verify" and report.review.targets == ("item-1",)
    assert case.reads == ["private-product", "a"] and case.model.ainvoke.await_count == 2
    assert report.result.status == TaskStatus.PARTIAL_FAILED and "2g" in report.result.message
    assert case.events[-1].event_type == "task_completed"
    assert sum(e.event_type == "tool_cancelled" for e in case.events) == 1


def test_one_stalled_goal_stays_closed_while_an_independent_goal_recovers():
    case = Search()
    case.rows = {"c": {"무게": "2g"}}
    case.outcomes["b"] = ToolOutcome.FAILED
    price, weight = case.data["options"]
    case.data["options"][1] = replace(
        weight, replan_on=price.replan_on, alternative_methods=price.alternative_methods
    )
    case.replies[1] = proposal(("가격", "매장"), ("무게", "제조사"))
    case.replies[2] = proposal(("무게", "공식몰"), identifier="second")
    report = case.run(limits=ReadLimits(max_replans=4, max_stalled=1))
    assert case.reads == ["private-product", "a", "b", "c"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED and "2g" in report.result.message
    assert report.review.blocker == ReadCause.NO_PROGRESS
    assert report.replans == 2 and case.model.ainvoke.await_count == 3


def test_sdk_recheck_distinguishes_its_own_pending_cost_from_a_previous_call():
    case = Product()
    replies = iter([plan(part(case.task.goal, "가격", "무게")), proposal(("가격", "공식 가격표"))])
    checked = []

    async def guarded_reply(*_, **kwargs):
        # 실제 Gateway가 호출하는 전송 직전 검사를 모의 SDK 안에서 다시 거친다.
        with track_request("test", "offline") as request:
            request.unsent = True
            check_before_send()
            checked.append(True)
            return next(replies)

    case.model.ainvoke.side_effect = guarded_reply
    report = case.run()
    assert report.review.action == "complete" and checked == [True, True]
    assert len(case.reads) == 2


def test_parallel_read_preserves_only_the_confirmed_field_at_timeout(expire_now):
    case = Search()
    waiting = asyncio.Event()

    @tool(response_format="content_and_artifact")
    async def lookup(key: str):
        """매장의 무게는 먼저 확인되고 가격표는 계속 대기한다."""
        case.reads.append(key)
        if key == "price":
            waiting.set()
            await asyncio.Event().wait()
        await waiting.wait()
        return "2g", ToolOutcome.SUCCEEDED

    def verified(text):
        expire_now()
        return text

    price, weight = case.data["options"]
    case.data["options"] = [
        replace(price, resource="price", goal=replace(price.goal, arguments={"key": "price"})),
        replace(weight, resource="weight", goal=replace(weight.goal, answer=verified)),
    ]
    case.data["tools"] = [ToolSpec(tool=lookup, needs_approval=False)]
    report = case.run(limits=ReadLimits(deadline=datetime.now(UTC) + timedelta(seconds=5)))
    assert sorted(case.reads) == ["price", "private-product"] and report.replans == 0
    assert report.review.action == "verify" and report.review.targets == ("item-1",)
    assert report.result.status == TaskStatus.PARTIAL_FAILED and "2g" in report.result.message
    assert case.events[-1].tool_calls == 2 and case.events[-1].model_calls == 1
