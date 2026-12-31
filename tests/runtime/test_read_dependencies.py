"""일반 조회에서 먼저 확인한 근거만 다음 조회에 전달하고 답변은 요청 순서로 돌려준다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import Task, TaskStatus, ToolOutcome
from examples.read_trip import read_trip

from .run_helpers import call, new_scope, script


class Trip:
    def __init__(self):
        self.task = Task(
            task_id=uuid4(), scope=new_scope(), source="user", goal="교통편, 날씨, 일정, 목적지"
        )
        part = {
            "text": self.task.goal,
            "choices": ["교통편", "날씨", "일정", "목적지"],
            "remainder": "none",
        }
        self.model = script([call("ReadPlan", parts=[part])])
        self.events = []
        self.reads = []
        self.outcomes = {}

    async def run(self, visit=None, *, city="seoul", calendar="b"):
        results = {"a": f"city={city}", "b": "월요일", "c": "맑음", "d": "기차"}

        async def fetch(key, place):
            self.reads.append((key, place))
            if visit:
                await visit(key)
            return results[key], self.outcomes.get(key, ToolOutcome.SUCCEEDED)

        async with asyncio.timeout(5):
            return await read_trip(
                self.task, self.model, fetch, calendar=calendar, on_event=self.events.append
            )

    def check_counts(self, expected):
        assert self.events[-1].model_calls == self.model.ainvoke.await_count == 1
        assert self.events[-1].tool_calls == len(self.reads) == expected


@pytest.mark.parametrize(
    "goal",
    [
        "이번 여행 목적지랑 그곳 날씨만 알려줘.",
        "이번 여행 어디로 가는지랑 거기 날씨만 알려줘.",
        "여행지와 그 지역 일기예보를 보여줘",
        "거기 날씨와 이번 여행 가는 곳 알려줘",
    ],
    ids=["direct", "paraphrase", "synonyms", "reordered"],
)
def test_same_goals_across_expressions(goal):
    trip = Trip()
    trip.task.goal = goal
    part = {"text": goal, "choices": ["날씨", "목적지"], "remainder": "none"}
    trip.model = script([call("ReadPlan", parts=[part])])
    report = asyncio.run(trip.run(city="busan"))
    assert report.result.status == TaskStatus.COMPLETED
    assert trip.reads == [("a", None), ("c", "busan")]
    trip.check_counts(2)


@pytest.mark.parametrize(
    "goal",
    [
        "이번 여행 목적지 말고 날씨",
        "‘여행지’라는 말의 뜻은?",
        "목적지와 날씨 확인하고 예약",
        "비가 오면 목적지랑 날씨 알려줘",
        "여행지와 일기예보 그리고 결제 정보",
    ],
)
def test_unrecognized_scope_cannot_be_broadened_by_the_model(goal):
    trip = Trip()
    trip.task.goal = goal
    part = {"text": goal, "choices": ["목적지", "날씨"], "remainder": "none"}
    trip.model = script([call("ReadPlan", parts=[part])])
    report = asyncio.run(trip.run())
    assert report.result.status == TaskStatus.FAILED and not report.pending
    trip.check_counts(0)


def test_ready_read_starts_before_unrelated_read_finishes_and_join_runs_once():
    trip = Trip()
    b_started, c_started = asyncio.Event(), asyncio.Event()
    finished = []

    async def visit(key):
        if key == "a":
            await b_started.wait()
        elif key == "b":
            b_started.set()
            await c_started.wait()
        elif key == "c":
            c_started.set()
        finished.append(key)

    report = asyncio.run(trip.run(visit))
    assert sorted(trip.reads[:2]) == [("a", None), ("b", None)]
    assert trip.reads[2:] == [("c", "seoul"), ("d", None)]
    assert finished == ["a", "c", "b", "d"]
    assert report.result.status == TaskStatus.COMPLETED
    assert report.result.message == "기차\n맑음\n월요일\n서울"
    assert [item.label for item in report.items] == ["교통편", "날씨", "일정", "목적지"]
    trip.check_counts(4)


@pytest.mark.parametrize(
    "outcome,city",
    [
        (ToolOutcome.FAILED, "seoul"),
        (ToolOutcome.UNKNOWN, "seoul"),
        (ToolOutcome.SUCCEEDED, "jeju"),
    ],
)
def test_unusable_input_blocks_dependents_but_preserves_independent_result(outcome, city):
    trip = Trip()
    trip.outcomes["a"] = outcome
    report = asyncio.run(trip.run(city=city))
    assert sorted(trip.reads) == [("a", None), ("b", None)]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [item.status for item in report.items[:3]] == ["missing", "missing", "met"]
    assert report.items[2].message == "월요일"
    trip.check_counts(2)


@pytest.mark.parametrize("unconfirmed", ["b", "c"])
def test_join_requires_success_from_each_parent(unconfirmed):
    trip = Trip()
    trip.outcomes[unconfirmed] = ToolOutcome.UNKNOWN
    report = asyncio.run(trip.run())
    assert sorted(trip.reads) == [("a", None), ("b", None), ("c", "seoul")]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert report.items[0].status == "missing"
    trip.check_counts(3)


@pytest.mark.parametrize("resource", ["a", None])
def test_shared_or_unspecified_resource_does_not_overlap_another_read(resource):
    trip = Trip()
    active = set()
    overlaps = []

    async def visit(key):
        active.add(key)
        if {"a", "b"} <= active:
            overlaps.append(active.copy())
        await asyncio.sleep(0)
        active.remove(key)

    report = asyncio.run(trip.run(visit, calendar=resource))
    assert report.result.status == TaskStatus.COMPLETED
    assert not overlaps
    trip.check_counts(4)


def test_cancellation_reaches_both_running_reads_and_never_starts_dependents():
    trip = Trip()
    entered = asyncio.Event()
    cancelled = []

    async def visit(key):
        if len(trip.reads) == 2:
            entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(key)
            raise

    async def scenario():
        pending = asyncio.create_task(trip.run(visit))
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        # asyncio.run의 종료 정리가 취소 누락을 가리지 않도록 여기서 대조한다.
        assert sorted(cancelled) == ["a", "b"]
        assert trip.events[-1].event_type == "task_cancelled"
        trip.check_counts(2)

    asyncio.run(scenario())
