"""기존 조회 도구의 실행과 7c의 항목별 완료 판정을 함께 대조한다."""

import asyncio
import json
from contextvars import copy_context
from datetime import date, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.contracts import Task, TaskStatus, ToolOutcome
from app.contracts.agenda import AgendaEntry
from app.contracts.operations import ResourceReadError
from app.core import gateway
from app.core.bedrock_limiter import EvidenceChanged, WaitBudget, check_before_send, wait_scope
from app.core.config import ModelRole
from app.core.usage import active_usage
from app.integration.connectors import schedule
from app.interaction.computer_use.agent import Planner, browser_spec
from app.interaction.computer_use.driver import BrowserDriver
from app.interaction.computer_use.title import installation_goal, title_goal
from app.runtime.read_loop import ReadOption, run_read_loop, run_read_request
from app.runtime.read_review import ReadCause
from app.runtime.read_session import ReadGrant, ReadSession
from app.runtime.read_tools import CalendarDays, PublicDocument, ReadTools
from tests.runtime.run_helpers import model_with, new_scope
from tests.runtime.test_read_request import part, plan

from .test_read_loop import DOCUMENT, START, page


def request(goal):
    return Task(task_id=uuid4(), scope=new_scope(), source="user", goal=goal)


class Pages:
    def __init__(self, monkeypatch, frames, moves):
        self.commands, self.events = [], []
        self.choose = AsyncMock(side_effect=moves)
        self.factory = Mock(side_effect=AssertionError("실제 브라우저 모델 호출"))

        async def act(driver):
            self.driver = driver
            self.commands.append(driver.action["action"])
            driver.timings.steps += 1
            frame = frames[len(self.commands) - 1]
            driver.response = page(DOCUMENT) | frame

        monkeypatch.setattr(BrowserDriver, "act_one", act)
        monkeypatch.setattr(Planner, "choose", self.choose)

    def read(self, *, start=DOCUMENT, fields=(title_goal, installation_goal)):
        task = request(f"{start} 문서 조회")
        goals = [build(task, start=start, destination=DOCUMENT) for build in fields]
        self.model = model_with(plan(part(task.goal, *(g.label for g in goals))))
        return asyncio.run(
            run_read_request(
                task,
                self.model,
                tools=[browser_spec(self.factory, task, lambda *_: None)],
                options=[ReadOption(g.label, g, lambda *_: "required") for g in goals],
                coverage=lambda *_: "complete",
                on_event=self.events.append,
            )
        )


def test_repeated_section_stops_before_another_judgment(monkeypatch):
    pages = Pages(
        monkeypatch,
        [{"links": [], "revision": i} for i in (1, 2)],
        [{"action": "scroll"}, {"action": "scroll"}],
    )
    report = pages.read()
    assert pages.commands == ["open", "scroll"]
    assert pages.choose.await_count == pages.model.ainvoke.await_count == 1
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert report.review.blocker == report.items[1].cause == ReadCause.NO_PROGRESS
    assert "Installation" in report.result.message and "설치 명령" in report.result.message
    assert "반복" in report.result.message and "private-" not in report.result.message
    assert [e.tool_outcome for e in pages.events if e.event_type == "tool_completed"] == [
        ToolOutcome.PARTIAL
    ]


@pytest.mark.parametrize("next_link", ["none", "unused", "reordered"])
def test_return_to_earlier_page_checks_unread_links_before_replanning(monkeypatch, next_link):
    home = {"url": START, "links": ["News"], "at_end": True}
    returns = home | {"title": "New (2)", "revision": 3}
    if next_link != "none":
        returns["links"] = ["Docs", "News"]
    frames = [
        home | {"revision": 1},
        {"url": START + "news", "revision": 2},
        returns,
        {"revision": 4},
    ]
    moves = [
        {"action": "follow", "index": 0},
        {"action": "back"},
        {"action": "follow", "index": int(next_link == "reordered")},
    ]
    pages = Pages(monkeypatch, frames, moves)
    report = pages.read(start=START, fields=(title_goal,))
    assert pages.choose.await_count == (2 if next_link == "none" else 3)
    assert pages.model.ainvoke.await_count == 1
    if next_link == "unused":
        assert report.result.status == TaskStatus.COMPLETED
        assert pages.commands == ["open", "follow", "back", "follow"]
    else:
        assert report.review.blocker == ReadCause.NO_PROGRESS
        assert report.result.status == TaskStatus.FAILED
        assert pages.commands == ["open", "follow", "back"]


@pytest.mark.parametrize("unused", [False, True])
def test_failed_link_forces_return_then_checks_remaining_links(monkeypatch, unused):
    home = {"url": START, "links": ["Broken", "Docs"] if unused else ["Broken"], "at_end": True}
    pages = Pages(
        monkeypatch,
        [home | {"revision": 1}, {"error": "http_error"}, home | {"revision": 2}, {"revision": 3}],
        [{"action": "follow", "index": 0}, {"action": "follow", "index": 1}],
    )
    report = pages.read(start=START, fields=(title_goal,))
    assert pages.choose.await_count == (2 if unused else 1)
    assert pages.commands == ["open", "follow", "back"] + (["follow"] if unused else [])
    assert report.result.status == (TaskStatus.COMPLETED if unused else TaskStatus.FAILED)


@pytest.mark.parametrize("at_end", [False, True])
def test_same_tab_can_return_to_unread_sibling_after_repeated_scroll(monkeypatch, at_end):
    home = {"url": START, "links": ["News", "Docs"], "at_end": True}
    news = {"url": START + "news", "links": []}
    pages = Pages(
        monkeypatch,
        [home, news, news | {"at_end": at_end}, home, {}],
        [
            {"action": "follow", "index": 0},
            {"action": "scroll"},
            {"action": "back"},
            {"action": "follow", "index": 1},
        ],
    )
    report = pages.read(start=START, fields=(title_goal,))
    assert pages.commands == ["open", "follow", "scroll", "back", "follow"]
    assert report.result.status == TaskStatus.COMPLETED


def test_empty_last_page_preserves_only_previously_observed_fields(monkeypatch):
    pages = Pages(
        monkeypatch,
        [{}, {"url": START, "state": "empty", "text": "pip install private-package"}],
        [{"action": "follow", "index": 0}],
    )
    report = pages.read()
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert "Installation" in report.result.message and "private-" not in report.result.message
    assert [item.status for item in report.items] == ["met", "unknown"]
    assert "설치 명령" in report.result.message and "마지막 화면이 비어" in report.result.message


@pytest.mark.parametrize("withdraw", ["remove", "change"])
def test_fixed_read_rechecks_observation_after_last_event(monkeypatch, withdraw):
    pages = Pages(monkeypatch, [{}], [])
    task = request(f"{DOCUMENT} 문서 제목")
    goal = title_goal(task, start=DOCUMENT, destination=DOCUMENT)
    call = {"id": "doc", "name": "browser_use", "args": {"target": DOCUMENT}}

    def finish(event):
        if event.event_type == "task_completed":
            evidence = pages.driver.evidence
            if withdraw == "remove":
                evidence.before("fill", DOCUMENT)
            else:
                evidence.pages[0]["title"] = "Changed"

    result = asyncio.run(
        run_read_loop(
            task,
            model_with(AIMessage(content="", tool_calls=[call])),
            goals=[goal],
            tools=[browser_spec(pages.factory, task, lambda *_: None)],
            on_event=finish,
        )
    )
    assert pages.commands == ["open"]
    assert result.status == TaskStatus.FAILED and "Installation" not in result.message


@pytest.mark.parametrize("revision", [1, 2, None, True])
def test_late_or_unversioned_frame_cannot_supply_missing_command(monkeypatch, revision):
    pages = Pages(
        monkeypatch,
        [{"revision": 2}, {"revision": revision, "text": "pip install private-package"}],
        [{"action": "scroll"}],
    )
    report = pages.read()
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert "화면이 바뀌어" in report.result.message and "private-" not in report.result.message
    assert pages.commands == ["open", "scroll"] and pages.choose.await_count == 1


def test_changed_view_between_plan_and_dispatch_discards_move(monkeypatch):
    pages = Pages(monkeypatch, [{"revision": 1}], [])

    def change(*args, **kwargs):
        pages.driver.page["revision"] = 2
        return {"action": "scroll"}

    pages.choose.side_effect = change
    report = pages.read()
    assert pages.commands == ["open"] and pages.choose.await_count == 1
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert "화면이 바뀌어" in report.result.message


def registered(task):
    return ReadTools(
        owner=task.scope,
        document=PublicDocument(DOCUMENT, DOCUMENT, lambda: 1),
        calendar=CalendarDays(Mock(), date(2026, 3, 22), ("오늘", "내일"), lambda: 1),
    )


@pytest.mark.parametrize("change", ["none", "revision", "grant", "sdk", "sdk_changed", "outer_sdk"])
def test_gateway_planner_uses_one_run_and_stops_at_destination(monkeypatch, change):
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    task = request(f"{START} 문서 제목 알려줘")
    grant = ReadGrant(task.scope, uuid4(), 7)
    version = 1

    def current_revision():
        # ReadSession의 등록부는 원 서버의 단일 이벤트 루프에서만 읽을 수 있다.
        asyncio.get_running_loop()
        return version

    tools = ReadTools(owner=task.scope, document=PublicDocument(START, DOCUMENT, current_revision))
    outer, inner = model_with(), model_with()
    calls = []
    nested = Mock()
    saved = []

    async def choose_docs(*args, **kwargs):
        if change == "outer_sdk":
            await asyncio.to_thread(check_before_send)
        calls.append(("outer", active_usage.get().run_id))
        return plan(part(task.goal, "문서 제목"))

    async def follow(*args, **kwargs):
        nonlocal version
        if change == "sdk_changed":
            version += 1
        with wait_scope(WaitBudget(before_send=nested)):
            saved.append(copy_context())
            if change.startswith("sdk"):
                await asyncio.to_thread(check_before_send)
            else:
                check_before_send()
        calls.append(("browser", active_usage.get().run_id))
        return AIMessage(
            content="",
            response_metadata={"stopReason": "tool_use"},
            tool_calls=[
                {"name": "NextStep", "id": "choice", "args": {"action": "follow", "index": 0}}
            ],
        )

    outer.ainvoke.side_effect = choose_docs
    inner.ainvoke.side_effect = follow

    def build(role, *args, **kwargs):
        nonlocal version, grant
        assert role == ModelRole.BROWSER_PLAN
        if change == "revision":
            version += 1
        elif change == "grant":
            grant = ReadGrant(task.scope, uuid4(), 8)
        return inner

    monkeypatch.setattr(gateway, "build", build)
    worker = Mock()
    worker.readline = AsyncMock(
        side_effect=[
            json.dumps(page(START) | {"title": "Home", "revision": 1}).encode(),
            json.dumps(page(DOCUMENT) | {"revision": 2}).encode(),
        ]
    )
    worker.drain = AsyncMock()
    worker.wait_closed = AsyncMock()
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(worker, worker)))

    async def run():
        session = ReadSession(task, outer, catalog=tools, authorize=lambda _: grant)
        run_id = session.target.run_id
        if change == "grant":
            with pytest.raises(ValueError, match="권한"):
                await session.wait()
            return run_id, None
        report = await session.wait()
        if change in ("none", "sdk", "outer_sdk"):
            # 원 이벤트 루프가 열려 있어도 끝난 판단에서 복사한 송신 조건은 사용할 수 없다.
            with pytest.raises(EvidenceChanged, match="상위 실행 구간"):
                saved[0].run(check_before_send)
            nested.assert_called_once_with()
        return run_id, report

    run_id, report = asyncio.run(run())
    check_before_send()
    if change not in ("none", "sdk", "outer_sdk"):
        assert calls == [("outer", run_id)]
        nested.assert_not_called()
        assert worker.write.call_count == 1
        worker.wait_closed.assert_awaited_once()
        if report:
            assert report.result.status == TaskStatus.FAILED
        return
    assert calls == [("outer", run_id), ("browser", run_id)]
    assert report.result.status == TaskStatus.COMPLETED and "Installation" in report.result.message
    assert "private-frame" not in str(inner.ainvoke.await_args)
    assert [json.loads(call.args[0])["action"] for call in worker.write.call_args_list] == [
        "open",
        "follow",
    ]
    worker.close.assert_called_once()
    worker.wait_closed.assert_awaited_once()


@pytest.mark.parametrize(
    "mode", ["complete", "repeat", "calendar_failure", "withdrawn", "disabled"]
)
def test_registered_reads_keep_calendar_independent_and_private(monkeypatch, mode):
    monkeypatch.setenv("HEARTS_BROWSER", "0" if mode == "disabled" else "1")
    task = request(f"{DOCUMENT} 문서 제목과 설치 명령어 그리고 내일 내 일정 알려줘")
    grant = ReadGrant(task.scope, uuid4(), 1)
    frames = [{"revision": 1, "links": []}, {"revision": 2, "links": []}]
    if mode != "repeat":
        frames[1]["text"] = "pip install demo"
    pages = Pages(monkeypatch, frames, [{"action": "scroll"}])
    entry = AgendaEntry(
        event_id=uuid4(),
        revision=uuid4(),
        title="비공개 회의",
        deadline=datetime(2026, 3, 23, 14, tzinfo=schedule.SEOUL),
    )

    async def entries(period):
        assert period.start.date() == date(2026, 3, 23)
        if mode == "withdrawn":
            pages.driver.evidence.before("fill", DOCUMENT)
        if mode == "calendar_failure":
            raise ResourceReadError("unavailable")
        return [entry]

    connector = Mock()
    connector.return_value.entries = AsyncMock(side_effect=entries)
    monkeypatch.setattr(schedule, "Agenda", connector)
    fields = ["문서 제목", "설치 명령", "내일 내 일정"]
    if mode == "disabled":
        fields = fields[-1:]
    model = model_with(plan(part(task.goal, *fields)))
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)

    async def run():
        session = ReadSession(
            task,
            model,
            catalog=registered(task),
            authorize=lambda _: grant,
            on_event=pages.events.append,
        )
        return await session.wait()

    report = asyncio.run(run())
    text = report.result.message
    assert invoke.await_count == model.ainvoke.await_count == 1
    assert "비공개 회의" not in str(model.ainvoke.await_args) + str(pages.events)
    assert connector.call_args.args[1] == task.scope
    connector.return_value.entries.assert_awaited_once()
    assert ("비공개 회의" in text) == (mode != "calendar_failure")
    assert "private-" not in text and "private-" not in str(pages.events)
    assert [e.event_type for e in pages.events if e.event_type.startswith("task_")] == [
        "task_started",
        "task_completed",
    ]
    if mode == "disabled":
        assert report.result.status == TaskStatus.PARTIAL_FAILED and not pages.commands
        assert report.items[-1].cause == ReadCause.UNSUPPORTED
        return
    assert pages.commands == ["open", "scroll"] and pages.choose.await_count == 1
    assert "일정" not in pages.driver.planner.goal
    assert pages.events[-1].tool_calls == 2
    assert [e.tool_name for e in pages.events if e.event_type == "tool_started"] == [
        "browser_use",
        "get_schedule",
    ]
    assert ("Installation" in text) == (mode != "withdrawn")
    assert ("pip install demo" in text) == (mode not in ("withdrawn", "repeat"))
    if mode == "complete":
        assert report.result.status == TaskStatus.COMPLETED and report.review.action == "complete"
    else:
        assert report.result.status == TaskStatus.PARTIAL_FAILED
        if mode == "withdrawn":
            assert all(item.cause == ReadCause.STALE for item in report.items[:2])
        if mode == "calendar_failure":
            assert "일정을 확인하지 못했습니다" in text and "일정이나 마감이 없습니다" not in text
        if mode == "repeat":
            assert "반복" in text and report.review.blocker == ReadCause.NO_PROGRESS


@pytest.mark.parametrize(
    "goal",
    [
        "제목",
        f"{DOCUMENT}?id=private-title 제목",
        f"{DOCUMENT}?제목 알려줘",
        f"{DOCUMENT}제목 알려줘",
        f"{DOCUMENT} 제목 말고 주문해줘",
        "오늘 다른 사람 일정",
    ],
)
def test_unregistered_or_ambiguous_request_cannot_open_any_tool(monkeypatch, goal):
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    task = request(goal)
    with pytest.raises(ValueError):
        registered(task)(task)
