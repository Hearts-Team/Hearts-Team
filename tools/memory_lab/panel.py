"""로컬 Playground에 저장된 기억과 모델에 보낸 글을 보여 주고, 기억과 시각을 바꾸는 패널을 더한다.

기억과 보낸 글은 읽기만 한다. 보낸 글은 가장 최근 실행의 것만 서버 메모리에 둔다.
"""

import os
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import patch
from uuid import UUID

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
from tools.memory_lab.clock import virtual_clock

SCRIPT = Path(__file__).with_name("panel.js")


class Sent(BaseCallbackHandler):
    """한 실행에서 고른 기억과 모델 호출마다 보낸 글."""

    def __init__(self, run_id: UUID, memories: list[Memory] | None, at: datetime | None):
        self.run_id = run_id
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
    if sent is None or sent.run_id != run.id:
        # 기억을 고르다 실패한 실행을 "쓴 기억 없음"으로 보여 주지 않는다.
        memory = "not_sent" if run.result else "pending"
        return {"question": run.task.goal, "memory": memory, "at": None, "used": [], "calls": []}
    if run.mode == "mock":
        memory = "mock"
    else:
        memory = "off" if sent.memories is None else "on"
    return {
        "question": run.task.goal,
        "memory": memory,
        "at": sent.at,
        "used": [m.model_dump(mode="json") for m in sent.memories or []],
        "calls": sent.calls,
    }


def create_app() -> FastAPI:
    latest: Sent | None = None
    at: datetime | None = None
    clock = ExitStack()

    class RecordedRuntime(runs.AgentRuntime):
        async def run(self, task, *, trace=None, context=None, decision=None, **kwargs):
            nonlocal latest
            # 승인 뒤에 이어 가는 실행에는 처음 고른 기억이 다시 넘어오지 않는다.
            if decision is None:
                latest = Sent(trace.run_id, None if context is None else context.memories, at)
            token = recording.set(latest if latest and latest.run_id == trace.run_id else None)
            try:
                return await super().run(
                    task, trace=trace, context=context, decision=decision, **kwargs
                )
            finally:
                recording.reset(token)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with clock, patch.object(runs, "AgentRuntime", RecordedRuntime):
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
        view = describe(run, latest) if run else None
        used = latest.memories or [] if view and view["used"] else []
        return {
            "enabled": conversation.enabled(),
            "at": at,
            "memories": [
                m.model_dump(mode="json")
                | {
                    "expired": not is_active(m, now),
                    "used": m in used,
                    "new": run is not None and m.source == f"chat:{run.id}",
                }
                for m in stored.values()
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
