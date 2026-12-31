"""사용자가 원 Runtime에 명시적으로 제출한 목표 교체와 이전 실행의 정리 경계."""

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.contracts import ClarificationAnswer, TaskStatus, ToolOutcome
from app.contracts.interfaces import StepSpec
from app.core.key_usage import UsageLedger
from app.core.quota import QuotaManager, QuotaSubject
from app.core.usage import active_usage
from app.runtime.read_limits import ReadLimits
from app.runtime.read_review import ReadCause
from app.runtime.read_session import ReadCatalog, ReadGrant, ReadSession
from examples.read_trip import trip_catalog

from .run_helpers import model_with
from .test_read_alternative import proposal
from .test_read_choice import choose
from .test_read_request import catalog, part, plan
from .test_read_review import task_for


class Shop:
    def __init__(self, goal="가격 알려줘"):
        self.task = task_for(goal)
        self.grant = ReadGrant(self.task.scope, uuid4(), 1)
        self.events, self.reads = [], []
        self.questions = set()
        self.revision = 1

    def catalog(self, task):
        params = catalog(task, self.reads)
        if task.goal in self.questions:
            price = params["options"][0]
            params["options"] = [
                replace(price, match=lambda *_: "ask", revision=lambda: self.revision)
            ]
        if task.goal == "주문해줘":
            params["tools"] = [replace(params["tools"][0], needs_approval=True)]
        return ReadCatalog(**params)

    def start(self, *replies, **kwargs):
        self.model = model_with(*replies)
        return ReadSession(
            self.task,
            self.model,
            catalog=self.catalog,
            authorize=lambda _: self.grant,
            on_event=self.events.append,
            **kwargs,
        )


def test_change_while_waiting_invalidates_old_question_and_replays_only_receipt():
    async def scenario():
        shop = Shop("상품 알려줘")
        shop.questions.add(shop.task.goal)
        session = shop.start(plan(part(shop.task.goal, "가격")), plan(part("재고 알려줘", "재고")))
        assert (await session.wait()).review.action == "wait"
        before, command_id = session.target, uuid4()
        assert before.question_id == session.question.question_id
        old = session.question
        after = session.replace(before, command_id=command_id, goal="재고 알려줘")
        assert after.goal_version == 2 and before.run_id != after.run_id
        assert after.replaces == before.run_id
        assert after.task_id != before.task_id and session.question is None
        with pytest.raises(ValueError):
            await session.answer(
                before,
                ClarificationAnswer(
                    question_id=old.question_id, option_id=old.preview.options[0].id
                ),
            )
        assert session.replace(before, command_id=command_id, goal="재고 알려줘") == after
        with pytest.raises(ValueError):
            session.replace(before, command_id=command_id, goal="무게 알려줘")
        with pytest.raises(ValueError):
            session.replace(before, command_id=uuid4(), goal="가격 알려줘")
        result = await session.wait()
        assert result.result.status == TaskStatus.COMPLETED and result.result.message == "4개"
        assert result.result.task_id == after.task_id
        assert shop.reads == ["private-stock"] and shop.model.ainvoke.await_count == 2
        assert session.replace(before, command_id=command_id, goal="재고 알려줘") == after
        assert [e.event_type for e in shop.events if e.event_type.startswith("task_")] == [
            "task_started",
            "task_cancelled",
            "task_started",
            "task_completed",
        ]

    asyncio.run(scenario())


def test_model_ignoring_cancellation_cannot_publish_or_overlap_its_successor():
    async def scenario():
        shop = Shop()
        started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        session = shop.start()
        prompts = []

        async def model(messages, **kwargs):
            prompts.append(str(messages))
            if len(prompts) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    draining.set()
                    await release.wait()
                return plan(part(shop.task.goal, "가격"))
            return plan(part("재고 알려줘", "재고"))

        shop.model.ainvoke.side_effect = model
        old = session.target
        await started.wait()
        first_waiter = asyncio.create_task(session.wait())
        command = uuid4()

        async def submit(key):
            return session.replace(old, command_id=key, goal="재고 알려줘")

        first, replay, conflict = await asyncio.gather(
            submit(command), submit(command), submit(uuid4()), return_exceptions=True
        )
        assert first == replay == session.target and isinstance(conflict, ValueError)
        await draining.wait()
        assert not shop.reads and len(prompts) == 1
        release.set()
        report = await first_waiter
        assert report.result.message == "4개" and report.result.task_id == first.task_id
        assert report.plan_version == 1 and report.replans == 0
        assert len(prompts) == 2 and shop.task.goal not in prompts[1]
        assert shop.reads == ["private-stock"]
        assert [
            (e.run_id, e.model_calls)
            for e in shop.events
            if e.event_type in ("task_cancelled", "task_completed")
        ] == [(old.run_id, 1), (first.run_id, 1)]
        with pytest.raises(ValueError):
            session.replace(first, command_id=uuid4(), goal="무게 알려줘")

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_replacement_discards_the_old_destination_and_weather_and_never_starts_transport():
    async def scenario():
        task = task_for("교통편, 날씨, 일정, 목적지")
        grant = ReadGrant(task.scope, uuid4(), 2)
        model = model_with(
            plan(part(task.goal, "교통편", "날씨", "일정", "목적지")),
            plan(part("일정만 알려줘", "일정")),
        )
        weather, release = asyncio.Event(), asyncio.Event()
        reads = []

        async def fetch(key, place):
            reads.append((key, place))
            if key == "c":
                weather.set()
                await release.wait()
                return "옛 예보", ToolOutcome.SUCCEEDED
            date = "월요일" if reads.count(("b", None)) == 1 else "화요일"
            return {"a": "city=seoul", "b": date, "d": "기차"}[key], ToolOutcome.SUCCEEDED

        session = ReadSession(
            task, model, catalog=lambda t: trip_catalog(t, fetch), authorize=lambda _: grant
        )
        await weather.wait()
        new = session.replace(session.target, command_id=uuid4(), goal="일정만 알려줘")
        release.set()
        report = await session.wait()
        assert report.result.message == "화요일" and report.result.task_id == new.task_id
        assert report.review.basis.run_id == str(new.run_id)
        assert [item.label for item in report.items] == ["일정"]
        assert sorted(k for k, _ in reads) == ["a", "b", "b", "c"]
        assert report.alternative is report.revision is None and model.ainvoke.await_count == 2

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("changed", ["credential", "scope", "restriction", "denied"])
def test_failed_permission_or_invalid_registration_cannot_consume_a_question(changed):
    async def scenario():
        shop = Shop("상품 알려줘")
        shop.questions.add(shop.task.goal)
        session = shop.start(plan(part(shop.task.goal, "가격")))
        await session.wait()
        original, grant = session.target, shop.grant
        with pytest.raises(ValueError):
            session.replace(original, command_id=uuid4(), goal=" 상품 알려줘 ")
        with pytest.raises(ValueError):
            session.replace(replace(original, question_id=None), command_id=uuid4(), goal="가격")
        with pytest.raises(ValueError):
            session.replace(original, command_id=uuid4(), goal="주문해줘")
        shop.grant = {
            "credential": replace(grant, credential_id=uuid4()),
            "scope": replace(grant, scope=replace_scope(grant.scope)),
            "restriction": replace(grant, revision=2),
            "denied": None,
        }[changed]
        with pytest.raises(ValueError):
            session.replace(original, command_id=uuid4(), goal="가격")
        shop.grant = grant
        assert session.target == original and session.question.question_id == original.question_id
        session.cancel(original)
        assert not shop.reads and shop.model.ainvoke.await_count == 1

    def replace_scope(scope):
        return scope.model_copy(update={"account_id": uuid4()})

    asyncio.run(scenario())


@pytest.mark.parametrize("cap", [1, 2])
def test_replaced_request_uses_remaining_calls_and_original_gateway_quota(cap):
    async def scenario():
        shop = Shop("상품 알려줘")
        shop.questions.add(shop.task.goal)
        quotas = Mock(spec=QuotaManager)
        ledger = Mock(spec=UsageLedger)
        subject = QuotaSubject.key(uuid4())
        session = shop.start(
            max_model_calls=cap, quotas=quotas, quota_subject=subject, usage_ledger=ledger
        )
        root = session.target
        ids = []
        replies = iter([plan(part(shop.task.goal, "가격")), plan(part("재고 알려줘", "재고"))])

        async def reply(*args, **kwargs):
            usage = active_usage.get()
            ids.append((usage.run_id, usage.quota_subject, usage.meter))
            hold = await usage.quotas.reserve(usage.quota_subject, run_id=usage.run_id, amount=1)
            await usage.quotas.start(
                hold, usage.quota_subject, run_id=usage.run_id, amount=lambda: 1, background=False
            )
            return next(replies)

        shop.model.ainvoke.side_effect = reply
        await session.wait()
        new = session.replace(session.target, command_id=uuid4(), goal="재고 알려줘")
        report = await session.wait()
        assert report.result.task_id == new.task_id
        assert ids == [(run.run_id, subject, (ledger, subject.id)) for run in (root, new)[:cap]]
        for call in (quotas.reserve, quotas.start):
            assert [c.kwargs["run_id"] for c in call.await_args_list] == [root.run_id] * cap
        if cap == 1:
            assert report.review.blocker == ReadCause.LIMIT and not shop.reads
        else:
            assert shop.reads == ["private-stock"] and report.result.message == "4개"

    asyncio.run(scenario())


def test_chain_returns_original_receipt_and_ignores_old_cancel_and_old_answer():
    async def scenario():
        shop = Shop("첫 상품")
        shop.questions.update((shop.task.goal, "다음 상품"))
        session = shop.start(
            plan(part(shop.task.goal, "가격")),
            plan(part("다음 상품", "가격")),
            plan(part("재고 알려줘", "재고")),
        )
        await session.wait()
        root, command = session.target, uuid4()
        second = session.replace(root, command_id=command, goal="다음 상품")
        await session.wait()
        waiting = session.target
        assert waiting.run_id == second.run_id and waiting.question_id != root.question_id
        third = session.replace(waiting, command_id=uuid4(), goal="재고 알려줘")
        assert third.replaces == second.run_id and second.replaces == root.run_id
        assert session.replace(root, command_id=command, goal="다음 상품") == second
        for old in (root, second, waiting):
            with pytest.raises(ValueError):
                session.cancel(old)
        assert third.goal_version == 3 and (await session.wait()).result.message == "4개"
        assert shop.reads == ["private-stock"] and shop.model.ainvoke.await_count == 3

    asyncio.run(scenario())


def test_answer_consumes_one_input_and_invalidates_both_previous_targets():
    async def scenario():
        shop = Shop("상품 알려줘")
        shop.questions.add(shop.task.goal)
        session = shop.start(plan(part(shop.task.goal, "가격")), max_model_calls=1)
        initial = session.target
        await session.wait()
        waiting = session.target
        answer = choose(session, "가격")
        resumed = asyncio.create_task(session.answer(waiting, answer))
        await asyncio.sleep(0)
        assert session.target.run_id == initial.run_id and session.target.question_id is None
        assert session.target.input_version > waiting.input_version > initial.input_version
        for stale in (waiting, initial):
            with pytest.raises(ValueError):
                session.replace(stale, command_id=uuid4(), goal="재고 알려줘")
        with pytest.raises(ValueError):
            await session.answer(waiting, answer)
        report = await resumed
        assert report.result.message == "3원" and report.plan_version == 1
        assert shop.reads == ["private-product"] and shop.model.ainvoke.await_count == 1

    asyncio.run(scenario())


def test_expiry_or_changed_source_cannot_be_bypassed_by_replacing_or_answering(monkeypatch):
    async def scenario():
        shop = Shop("상품 알려줘")
        shop.questions.add(shop.task.goal)
        limits = ReadLimits(deadline=datetime.now(UTC) + timedelta(minutes=2))
        session = shop.start(plan(part(shop.task.goal, "가격")), limits=limits)
        await session.wait()
        target, answer = session.target, choose(session, "가격")
        assert session.question.expires_at == limits.deadline
        for changed in ("expired", "revision"):
            with monkeypatch.context() as context:
                if changed == "expired":
                    context.setattr("app.runtime.read_session.monotonic", lambda: float("inf"))
                else:
                    shop.revision += 1
                with pytest.raises(ValueError):
                    session.replace(target, command_id=uuid4(), goal="재고 알려줘")
                with pytest.raises(ValueError):
                    await session.answer(target, answer)
        session.cancel(target)
        assert not shop.reads and shop.model.ainvoke.await_count == 1

    asyncio.run(scenario())


def test_registered_alternative_only_changes_the_plan_within_one_goal():
    async def scenario():
        task = task_for("날씨, 목적지")
        grant = ReadGrant(task.scope, uuid4(), 1)
        model = model_with(
            plan(part(task.goal, "날씨", "목적지")), proposal(("날씨", "다른 예보 조회"))
        )
        reads = []

        async def fetch(key, place):
            reads.append((key, place))
            if key == "c":
                return "실패", ToolOutcome.FAILED
            return {"a": "city=busan", "weather_backup": "맑음"}[key], ToolOutcome.SUCCEEDED

        session = ReadSession(
            task,
            model,
            authorize=lambda _: grant,
            catalog=lambda current: trip_catalog(
                current, fetch, weather_backup=lambda t: t == task
            ),
        )
        target = session.target
        report = await session.wait()
        assert session.target == target and target.goal_version == 1 and target.replaces is None
        assert report.plan_version == 2 and report.replans == 1
        assert report.review.basis == report.revision.basis
        assert report.review.basis.run_version == report.review.basis.step_no + 1
        assert report.result.message == "맑음\n부산" and model.ainvoke.await_count == 2
        assert reads == [("a", None), ("c", "busan"), ("weather_backup", "busan")]

    asyncio.run(scenario())


def test_unknown_result_blocks_edit_even_in_completion_callback():
    async def scenario():
        shop = Shop()
        attempts = []

        def observe(event):
            if event.event_type == "tool_completed":
                attempts.append(event.tool_outcome)
                try:
                    session.replace(session.target, command_id=uuid4(), goal="재고 알려줘")
                except ValueError:
                    attempts.append("rejected")

        model = model_with(plan(part(shop.task.goal, "가격")))
        session = ReadSession(
            shop.task,
            model,
            on_event=observe,
            authorize=lambda _: shop.grant,
            catalog=lambda task: ReadCatalog(
                **catalog(task, shop.reads, outcome=ToolOutcome.UNKNOWN)
            ),
        )
        report = await session.wait()
        assert attempts == [ToolOutcome.UNKNOWN, "rejected"]
        assert (
            report.result.task_id == shop.task.task_id
            and report.result.status != TaskStatus.COMPLETED
        )
        assert shop.reads == ["private-product"] and model.ainvoke.await_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("closed", [False, True])
def test_step_driver_must_close_before_a_successor_starts(closed):
    async def scenario():
        shop = Shop()
        started = asyncio.Event()

        async def plan_one():
            started.set()
            await asyncio.Event().wait()

        driver = Mock(model_calls=0, plan_one=plan_one, close=AsyncMock())
        if not closed:
            driver.close.side_effect = RuntimeError("미확인")

        def registered(task):
            data = shop.catalog(task)
            if task != shop.task:
                return data
            price = data.options[0]
            goal = replace(price.goal, answer=None, observe=lambda _: None)
            policy = StepSpec(create=lambda *_: driver, max_steps=2, timeout=5)
            return replace(
                data,
                options=[replace(price, goal=goal)],
                tools=[replace(data.tools[0], stepper=policy)],
            )

        model = model_with(plan(part(shop.task.goal, "가격")), plan(part("재고 알려줘", "재고")))
        session = ReadSession(shop.task, model, catalog=registered, authorize=lambda _: shop.grant)
        await started.wait()
        session.replace(session.target, command_id=uuid4(), goal="재고 알려줘")
        report = await session.wait()
        driver.close.assert_awaited_once()
        if closed:
            assert report.result.message == "4개" and shop.reads == ["private-stock"]
        else:
            assert report.review.blocker == ReadCause.RESULT_UNKNOWN
            assert model.ainvoke.await_count == 1 and not shop.reads

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_replace_drains_both_parallel_reads_before_starting_the_next_goal():
    async def scenario():
        task = task_for("일정, 목적지")
        grant = ReadGrant(task.scope, uuid4(), 1)
        model = model_with(
            plan(part(task.goal, "일정", "목적지")), plan(part("일정만 알려줘", "일정"))
        )
        started = {key: asyncio.Event() for key in ("a", "b")}
        release = {key: asyncio.Event() for key in started}
        order = []

        async def fetch(key, place):
            if started[key].is_set():
                order.append("새 일정")
                return "화요일", ToolOutcome.SUCCEEDED
            started[key].set()
            await release[key].wait()
            order.append(key)
            return ("city=seoul" if key == "a" else "월요일"), ToolOutcome.SUCCEEDED

        session = ReadSession(
            task, model, catalog=lambda t: trip_catalog(t, fetch), authorize=lambda _: grant
        )
        await asyncio.gather(*(event.wait() for event in started.values()))
        session.replace(session.target, command_id=uuid4(), goal="일정만 알려줘")
        release["a"].set()
        asyncio.get_running_loop().call_later(0.1, release["b"].set)
        report = await session.wait()
        assert order == ["a", "b", "새 일정"]
        assert report.result.message == "화요일" and model.ainvoke.await_count == 2

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("unrelated_change", [False, True])
def test_unselected_weather_change_does_not_block_edit_or_overlap_thread(unrelated_change):
    async def scenario():
        task = task_for("일정")
        grant = ReadGrant(task.scope, uuid4(), 1)
        model = model_with(plan(part(task.goal, "일정")), plan(part("목적지", "목적지")))
        weather_version = 1
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        order = []

        def calendar():
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            order.append("일정 종료")
            return "월요일", ToolOutcome.SUCCEEDED

        async def fetch(key, place):
            if key == "b":
                return await asyncio.to_thread(calendar)
            order.append("목적지")
            return "city=seoul", ToolOutcome.SUCCEEDED

        def observe(event):
            if event.event_type == "model_started" and event.task_id != task.task_id:
                order.append("새 목표")

        session = ReadSession(
            task,
            model,
            on_event=observe,
            authorize=lambda _: grant,
            catalog=lambda t: trip_catalog(t, fetch, weather_revision=lambda: weather_version),
        )
        await started.wait()
        if unrelated_change:
            weather_version += 1
        try:
            session.replace(session.target, command_id=uuid4(), goal="목적지")
            loop.call_later(0.1, release.set)
            report = await session.wait()
            assert order == ["일정 종료", "새 목표", "목적지"]
            assert report.result.message == "서울"
        finally:
            release.set()

    asyncio.run(asyncio.wait_for(scenario(), 5))
