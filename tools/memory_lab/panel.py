"""로컬 Playground에 저장된 기억과 모델에 보낸 글을 보여 주고, 기억과 시각을 바꾸는 패널을 더한다.

기억과 보낸 글은 읽기만 한다. 보낸 글은 서버가 실행 기록을 갖고 있는 동안만 메모리에 둔다.
"""

import os
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import patch
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.tracers.context import register_configure_hook
from pydantic import NaiveDatetime

from app.contracts import Memory
from app.memory import conversation
from app.memory.extraction import SEOUL
from app.memory.store import MemoryStore, is_active
from app.playground import WEB, install_playground
from app.runtime import runs
from app.runtime.trace import RunTrace
from tools.memory_lab.clock import keep_expired_memories, virtual_clock

SCRIPT = Path(__file__).with_name("panel.js")


class Sent(BaseCallbackHandler):
    """한 실행에서 고른 기억과 모델 호출마다 보낸 글."""

    def __init__(self, memories: list[Memory] | None, at: datetime | None):
        # 가상 시각에 물었으면 그 시각이다.
        self.at = at
        # None은 기억을 쓰지 않은 실행이고, 빈 목록은 고른 기억이 없는 실행이다.
        self.memories = memories
        self.calls: list[list[dict[str, Any]]] = []

    def on_chat_model_start(
        self, serialized: dict[str, Any], messages: list[list[BaseMessage]], **kwargs: Any
    ) -> None:
        self.calls += [
            [
                {"role": m.type, "text": m.text, "tool_calls": getattr(m, "tool_calls", [])}
                for m in batch
            ]
            for batch in messages
        ]


recording: ContextVar[Sent | None] = ContextVar("memory_lab_sent", default=None)
register_configure_hook(recording, inheritable=True)


def describe(run: runs.Run, sent: Sent | None) -> dict[str, Any]:
    known = sent is not None and not run.restored
    if run.mode == "mock":
        memory = "mock"
    elif run.restored:
        # 기억은 다시 고르지만 모델에는 재시작 전에 저장한 글이 갈 수 있다.
        memory = "restored"
    elif sent is None:
        # 기억을 고르다 실패한 실행을 "쓴 기억 없음"으로 보여 주지 않는다.
        memory = "not_sent" if run.result else "pending"
    else:
        memory = "off" if sent.memories is None else "on"
    return {
        "question": run.task.goal,
        "memory": memory,
        "at": sent.at if known else None,
        "used": [m.model_dump(mode="json") for m in sent.memories or []] if known else [],
        "calls": sent.calls if sent else [],
    }


def create_app() -> FastAPI:
    # 겹친 실행의 기록이 섞이지 않게 실행마다 둔다. 서버가 실행을 버리면 함께 사라진다.
    records: WeakKeyDictionary[RunTrace, Sent] = WeakKeyDictionary()
    at: datetime | None = None
    clock = ExitStack()

    class RecordedRuntime(runs.AgentRuntime):
        async def run(self, task, *, trace=None, context=None, decision=None, **kwargs):
            # 승인 뒤에 이어 가는 실행에는 처음 고른 기억이 다시 넘어오지 않는다.
            if decision is None or trace not in records:
                records[trace] = Sent(None if context is None else context.memories, at)
            token = recording.set(records[trace])
            try:
                return await super().run(
                    task, trace=trace, context=context, decision=decision, **kwargs
                )
            finally:
                recording.reset(token)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with (
            keep_expired_memories(),
            clock,
            patch.object(runs, "AgentRuntime", RecordedRuntime),
        ):
            yield

    routes = APIRouter(lifespan=lifespan, include_in_schema=False)

    @routes.get("/")
    async def page() -> HTMLResponse:
        html = (WEB / "index.html").read_text()
        script = '<script type="module" src="/memory-lab/panel.js"></script>'
        return HTMLResponse(html.replace("</body>", f"{script}\n</body>"))

    @routes.get("/memory-lab/panel.js")
    async def script() -> FileResponse:
        return FileResponse(SCRIPT, media_type="text/javascript")

    @routes.get("/memory-lab/state")
    async def state(request: Request) -> dict[str, Any]:
        now = at or datetime.now(UTC)
        stored = await MemoryStore(request.state.storage.store, request.state.scope).load()
        run = next(reversed(request.state.runs.values()), None)
        view = describe(run, records.get(run.trace) if run.trace else None) if run else None
        used = view["used"] if view else []
        return {
            "enabled": conversation.enabled(),
            "at": at,
            "memories": [
                row
                | {
                    "expired": not is_active(m, now),
                    "used": row in used,
                    "new": run is not None and m.source == f"chat:{run.id}",
                }
                for m in stored.values()
                for row in [m.model_dump(mode="json")]
            ],
            "run": view,
        }

    @routes.put("/memory-lab/enabled", status_code=204)
    async def switch(enabled: Annotated[bool, Body(embed=True, strict=True)]) -> None:
        os.environ["HEARTS_MEMORY"] = "1" if enabled else "0"

    @routes.put("/memory-lab/clock", status_code=204)
    async def move(request: Request, to: Annotated[NaiveDatetime | None, Body(embed=True)]) -> None:
        """to는 서울 시각이다. None이면 실제 시각으로 돌아간다."""
        nonlocal at
        if to is not None and not 2000 <= to.year < 2100:
            raise HTTPException(422, "2000년부터 2099년 사이의 시각을 입력하세요.")
        # 한 실행의 저장, 선별, 답변이 서로 다른 시각을 쓰지 않게 한다.
        if any(run.result is None and not run.waiting for run in request.state.runs.values()):
            raise HTTPException(409, "답변이 끝난 뒤에 시각을 바꾸세요.")
        clock.close()
        at = to and to.replace(tzinfo=SEOUL)
        if at:
            clock.enter_context(virtual_clock(at))

    app = FastAPI(title="Hearts Memory Playground")
    # 화면 파일을 "/"에 연결하기 전에 등록해야 이 경로가 먼저 쓰인다.
    app.include_router(routes)
    install_playground(app, shared=False)
    return app
