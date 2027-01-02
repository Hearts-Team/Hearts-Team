"""Standalone, single-process preview API. No team account, database or cookie access."""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict, Field

from app.contracts import Scope, Task, TaskStatus
from app.core.server_logging import protect_server_logs

from .agent import run
from .transport import SOCKET_DIR, tunnel

logger = logging.getLogger(__name__)
ASSISTANT = uuid5(NAMESPACE_URL, "hearts/preview/browser")
TERMINAL = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}


class Submit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: UUID
    message: str = Field(min_length=1, max_length=1000)


@dataclass
class Job:
    owner: UUID
    id: UUID
    fingerprint: str
    status: TaskStatus = TaskStatus.RUNNING
    progress: str = "요청을 확인하고 있어요"
    reply: str | None = None
    frame: int = 0
    jpeg: str | None = None
    url: str | None = None
    runner: asyncio.Task | None = None
    updated: float = field(default_factory=time.monotonic)

    def report(self, progress, jpeg, url):
        if self.status in TERMINAL:
            return
        self.progress = progress
        if jpeg:
            self.jpeg, self.url = jpeg, url
            self.frame += 1

    def cancel(self):
        if self.status not in TERMINAL:
            self.status = TaskStatus.CANCELLED
            self.reply = "작업을 중단했어요."
            self.jpeg = self.url = None
            if self.runner:
                self.runner.cancel()

    def view(self, after: int = 0):
        return {
            "id": self.id,
            "status": self.status,
            "progress": self.progress,
            "reply": self.reply,
            "url": self.url,
            "frame": self.frame,
            "jpeg": self.jpeg if self.frame > after else None,
        }


async def execute(job: Job, message: str, model: BaseChatModel, directory: Path, seconds: float):
    task = Task(
        task_id=job.id,
        scope=Scope(user_id=job.owner, assistant_id=ASSISTANT),
        source="user",
        goal=message,
    )
    try:
        async with asyncio.timeout(seconds):
            result = await run(model, task, job.report, directory)
        if job.status != TaskStatus.CANCELLED:
            job.reply, job.status = result.message, result.status
    except TimeoutError:
        job.status = TaskStatus.FAILED
        job.reply = "조회 시간이 초과됐어요. 범위를 좁혀 다시 시도해 주세요."
    except Exception as exc:
        logger.warning("Preview task failed (%s)", type(exc).__name__)
        job.status = TaskStatus.FAILED
        job.reply = "작업을 완료하지 못했어요. 다시 시도해 주세요."
    finally:
        job.updated = time.monotonic()


def create_api(
    model: BaseChatModel,
    digests: set[str],
    expires: float,
    directory: Path = SOCKET_DIR,
    timeout: float = 120,
) -> FastAPI:
    protect_server_logs()
    if not digests or not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in digests):
        raise ValueError("Configure SHA-256 preview key digests")
    jobs: dict[tuple[UUID, UUID], Job] = {}
    starts: deque[float] = deque()
    slots = asyncio.Semaphore(48)

    async def egress(reader, writer):
        if slots.locked() or time.time() >= expires:
            writer.close()
            return
        async with slots:
            await tunnel(reader, writer)

    async def prune():
        while True:
            await asyncio.sleep(30)
            for key, job in list(jobs.items()):
                if time.time() >= expires:
                    job.cancel()
                if job.status in TERMINAL and time.monotonic() - job.updated > 300:
                    del jobs[key]

    @asynccontextmanager
    async def lifespan(_):
        async with await asyncio.start_unix_server(egress, directory / "egress.sock", limit=8192):
            cleanup = asyncio.create_task(prune())
            try:
                yield
            finally:
                cleanup.cancel()
                for job in jobs.values():
                    job.cancel()
                await asyncio.gather(
                    cleanup, *(j.runner for j in jobs.values() if j.runner), return_exceptions=True
                )

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        header = request.headers.get("authorization", "")
        digest = hashlib.sha256(header.removeprefix("Bearer ").encode()).hexdigest()
        if (
            not header.startswith("Bearer ")
            or time.time() >= expires
            or not any(hmac.compare_digest(digest, allowed) for allowed in digests)
        ):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        if request.method == "POST":
            size = request.headers.get("content-length", "")
            if not re.fullmatch("[0-9]{1,5}", size) or int(size) > 8192:
                return JSONResponse({"detail": "Invalid size"}, status_code=413)
        request.state.owner = uuid5(ASSISTANT, digest)
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async def member(request: Request) -> UUID:
        return request.state.owner

    def owned(owner, task_id):
        job = jobs.get((owner, task_id))
        if not job:
            raise HTTPException(404)
        return job

    @app.get("/preview/me")
    async def me(owner: UUID = Depends(member)):
        return {"id": owner, "expires_at": int(expires)}

    @app.post("/preview/tasks", status_code=202)
    async def submit(body: Submit, owner: UUID = Depends(member)):
        key = (owner, body.id)
        fingerprint = hashlib.sha256(body.message.encode()).hexdigest()
        if key in jobs:
            if jobs[key].fingerprint != fingerprint:
                raise HTTPException(409)
            return jobs[key].view()
        now = time.monotonic()
        while starts and starts[0] < now - 3600:
            starts.popleft()
        if len(starts) >= 40 or any(job.runner and not job.runner.done() for job in jobs.values()):
            raise HTTPException(429)
        starts.append(now)
        job = jobs[key] = Job(owner, body.id, fingerprint)
        job.runner = asyncio.create_task(
            execute(job, body.message, model, directory, min(timeout, expires - time.time()))
        )
        return job.view()

    @app.get("/preview/tasks/{task_id}")
    async def status(task_id: UUID, after: int = 0, owner: UUID = Depends(member)):
        return owned(owner, task_id).view(after)

    @app.delete("/preview/tasks/{task_id}")
    async def cancel(task_id: UUID, owner: UUID = Depends(member)):
        job = owned(owner, task_id)
        job.cancel()
        return job.view()

    return app


def from_env() -> FastAPI:
    from app.core.llm import create_bedrock_model

    os.umask(0o077)
    return create_api(
        create_bedrock_model(),
        {os.environ["PREVIEW_DIGEST"]},
        datetime.fromisoformat(os.environ["PREVIEW_EXPIRES"]).timestamp(),
    )
