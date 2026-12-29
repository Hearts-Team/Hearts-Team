"""승인과 복원 시나리오에 사용하는 가상 도구, 모델과 실행 저장소."""

import asyncio
import json
import os
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import InjectedToolArg, tool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore

from app.contracts import Action, Approval, Scope, ToolResult
from app.contracts.interfaces import ToolSpec
from app.core import approval
from app.core.run_access import AccessRevoked, RunAccess, bind_access
from app.runtime import checkpoint, runs

DATABASE = os.getenv("HEARTS_TEST_DATABASE_URL", "")


@pytest.fixture
def reopen(request, monkeypatch):
    """한 시나리오는 한 저장소에서만 실행한다. runtime_db는 연결까지 새로 연다."""
    if request.node.get_closest_marker("runtime_db"):
        if not DATABASE:
            pytest.skip("DB 주소 없음")
        monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)

        @asynccontextmanager
        async def postgres():
            async with checkpoint.open_storage() as storage:
                # 메모리 저장소로 대체되면 DB 복원 시험을 통과시키지 않는다.
                assert isinstance(storage.saver, AsyncPostgresSaver)
                assert isinstance(storage.store, AsyncPostgresStore)
                yield storage

        return postgres

    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    return same


class Bank:
    """외부 서비스 대역. 실제로 몇 번 보냈는지 센다."""

    def __init__(self):
        self.sent = []
        self.block = False
        self.error = None

    def spec(self, *, recover=True, wrong_operation=False):
        @tool
        async def pay(
            amount: int, memo: str = "", *, action: Annotated[Action, InjectedToolArg]
        ) -> ToolResult:
            """돈을 보낸다."""
            self.sent.append(action)
            if self.error:
                raise self.error
            if self.block:
                await asyncio.Future()
            return ToolResult(
                operation_id=uuid4() if wrong_operation else action.operation_id,
                outcome="succeeded",
                data={"amount": amount},
            )

        async def check(action):
            return ToolResult(
                operation_id=action.operation_id, outcome="succeeded", data={"checked": True}
            )

        return ToolSpec(tool=pay, needs_approval=True, recover=check if recover else None)


@tool
def look() -> str:
    """잔액을 조회한다."""
    return "잔액 100원"


@tool
async def read_pages(limit: int) -> str:
    """가상 문서를 한 장씩 조회한다."""
    pytest.fail("단계형 도구는 일반 ToolNode에서 실행하지 않는다.")


def call(name="pay", id="p1", **args):
    return {"name": name, "args": args, "id": id}


def question(id="q1", options=None):
    return call("ask_user", id, question="어느 항목인가요?", options=options or [])


def model_with(*replies):
    model = Mock(spec=BaseChatModel)
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=replies)
    return model


def script(*replies):
    """문자열은 최종 답변으로, 호출 목록은 도구를 요청하는 메시지로 재생한다."""
    messages = [
        AIMessage(content=r) if isinstance(r, str) else AIMessage(content="", tool_calls=r)
        for r in replies
    ]
    return model_with(*messages)


def new_scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


@contextmanager
def blocked_after_wait(monkeypatch, action, cause):
    """원본 조회를 기다리는 사이 한 조건만 바꾼다. 실제 시간과 외부 키를 쓰지 않는다."""
    stopped = asyncio.Event()
    access = RunAccess(key_id=uuid4(), scope=action.scope)
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    accepted = Approval(approval_id=uuid4(), action=action, expires_at=deadline, status="approved")
    verify = AsyncMock(return_value=True)

    def interrupt():
        if cause == "expired":
            monkeypatch.setattr(approval, "datetime", Mock(now=lambda tz: deadline))
        elif cause == "revoked":
            verify.return_value = False
        else:
            assert cause == "stopped"
            stopped.set()

    error = AccessRevoked if cause == "revoked" else approval.ChangeBlocked
    with (
        bind_access(access, verify),
        approval.approved_change(accepted, stopped),
        pytest.raises(error),
    ):
        yield interrupt


def select_tools(monkeypatch, *specs):
    """가상 승인 도구를 등록한 시험은 해당 기능을 직접 선택한 상태로 시작한다."""
    actions = frozenset(spec.tool.name for spec in specs if spec.needs_approval)
    monkeypatch.setattr(runs.Run, "selected_actions", lambda self: actions)
    monkeypatch.setattr(runs.Run, "_tools", lambda self: (list(specs), []))


def use(monkeypatch, model, *specs):
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    select_tools(monkeypatch, *specs, ToolSpec(tool=look, needs_approval=False))


def start(storage):
    return runs.Run("보내 줘", "mock", new_scope(), storage=storage)


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def tool_result(model, call_id="p1"):
    messages = model.ainvoke.await_args_list[-1].args[0]
    (message,) = [m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == call_id]
    return json.loads(message.text)
