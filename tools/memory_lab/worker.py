"""재생기가 새 프로세스로 띄우는 작업자. 지금까지 도착한 공개 사건과 질의만 한 줄씩 받는다.

DB에 남은 것 말고는 이전 작업자의 상태를 이어받지 않는다. 정답과 묶음의 위치도 모른다.
"""

import argparse
import asyncio
import json
import multiprocessing
import os
import socket
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from hashlib import sha256
from multiprocessing.connection import wait
from typing import Any

import psycopg
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from pydantic import TypeAdapter

from app.contracts import Context, Event, Memory, Scope, Task, TaskStatus
from app.integration.collect import Change, collect
from app.memory.conversation import model_task, own_words, use_memory
from app.memory.retrieval import own_memories
from app.memory.store import MemoryStore, is_active
from app.runtime.checkpoint import Storage, open_storage
from tools.memory_lab.adapters import (
    AccessViolation,
    Adapter,
    IngestFailed,
    Iris,
    Refused,
    Run,
    open_adapter,
)
from tools.memory_lab.answer import respond
from tools.memory_lab.clock import keep_expired_memories, virtual_clock
from tools.memory_lab.db import MARKER
from tools.memory_lab.request import read_memory_request
from tools.memory_lab.schema import origin

PROBE = ("lab_probe",)
POSTGRES = [AsyncPostgresSaver.__name__, AsyncPostgresStore.__name__]
TIME = TypeAdapter(datetime)


class Quote(BaseChatModel):
    """발화 전체를 인용하고 후보를 모두 고르는 대역. 재생을 확인할 뿐 의미를 판단하지 않는다."""

    tool: str = ""
    calls: list = []

    def bind_tools(self, tools, **kwargs):
        (schema,) = tools
        return self.model_copy(update={"tool": schema.__name__})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        request = read_memory_request(messages[-1].text)
        phase = {"Extraction": "extraction", "Selection": "selection"}[self.tool]
        utterance = request["message" if phase == "extraction" else "goal"]
        call = {"phase": phase, "utterance": utterance, "sent": request["memories"]}
        call |= {"selected": None, "answered": False}
        self.calls.append(call)
        if phase == "extraction":
            said = {"spans": [utterance], "about_user": utterance.startswith("나는 ")}
            said["sensitive"] = False
            args = {"remember": [said], "forget": [], "asked": False}
        else:
            args = {"ids": [m["id"] for m in request["memories"]]}
            call["selected"] = args["ids"]
        call["answered"] = True
        reply = {"name": self.tool, "args": args, "id": "offline"}
        message = AIMessage(content="", tool_calls=[reply])
        return ChatResult(generations=[ChatGeneration(message=message)])

    @property
    def _llm_type(self):
        return "offline-quote"


def digest(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(text.encode()).hexdigest()


def identify(connection: psycopg.Connection) -> str:
    """접속한 DB의 식별자. 실행 표식을 그대로 보이지 않는다."""
    row = connection.execute(f"{MARKER}current_database()").fetchone()
    return digest(row)[:16]


def read_rows(connection: psycopg.Connection) -> list[dict]:
    """제품 코드를 거치지 않고 저장된 기억을 저장 순서대로 읽는다."""
    if connection.execute("SELECT to_regclass('runtime.store')").fetchone() == (None,):
        return []
    found = connection.execute(
        "SELECT prefix, key, value FROM runtime.store WHERE prefix LIKE 'memories.%' "
        "ORDER BY prefix, created_at, key"
    )
    return [
        {"scope": prefix, "key": key, "event_id": origin(value["source"]), "value": value}
        for prefix, key, value in found
    ]


def collect_event(event: Event, seq: int, cursor: str) -> tuple[list[str], str]:
    """제품의 수집 함수로 외부 사건을 받는다. 받은 ID와 다음 cursor를 돌려준다."""

    class Arrived:
        name = event.source

        def changes_since(self, cursor: str | None) -> tuple[Sequence[Change], str]:
            change = Change(
                event.event_type,
                event.resource_id,
                event.revision,
                event.occurred_at,
                event.payload,
            )
            return ([change] if int(cursor or 0) < seq else []), str(seq)

    events, following = collect(Arrived(), event.scope, cursor)
    return [str(found.event_id) for found in events], following


class Product:
    """Iris 구현을 부르고 저장소와 모델이 실제로 받은 것을 함께 남긴다."""

    def __init__(self, storage: Storage):
        self.storage, self.store = storage, storage.store

    async def ingest(self, event: Event, at: datetime) -> dict:
        model = Quote(calls=[])
        iris = Iris(self.store, event.scope, model)
        before = await iris.memories.load()
        active = {key: memory for key, memory in before.items() if is_active(memory, at)}
        reason = None
        try:
            await iris.ingest(event, at=at)
        except Refused as refused:
            return {"status": "unsupported", "reason": refused.reason}
        except IngestFailed as failed:
            reason = failed.reason
        except Exception as error:
            reason = type(error).__name__
        written, after = iris.written, await iris.memories.load()
        keys = [key for key in written.keys if key in after]
        return {
            "status": "failed" if reason else "ok",
            "reason": reason or (None if keys else "nothing_to_store"),
            "keys": keys,
            "new_keys": [key for key in keys if key in written.new_keys],
            "stored": [
                {"key": key, "event_id": origin(after[key].source)}
                | after[key].model_dump(mode="json")
                for key in keys
            ],
            "deleted": [key for key in before if key not in after],
            "calls": trace_calls(model, active),
        }

    async def query(self, task: Task, at: datetime, answer: bool = False) -> dict:
        model = Quote(calls=[])
        task = model_task(task)
        iris = Iris(self.store, task.scope, model)
        before = await iris.memories.load()
        active = {key: memory for key, memory in before.items() if is_active(memory, at)}
        rows = [
            {
                "order": order,
                "key": key,
                "event_id": origin(memory.source),
                "value_hash": digest(memory.model_dump(mode="json")),
            }
            for order, (key, memory) in enumerate(before.items())
        ]
        result: dict[str, Any] = {
            "scope": ".".join(iris.memories.namespace),
            "rows": rows,
            "always": [origin(m.source) for m in own_memories(list(active.values()))],
        }
        try:
            context = await iris.context(task, at=at)
        except Exception as error:
            return result | {"calls": trace_calls(model, active)} | failure(error)
        result |= await _context(task, context, answer)
        return result | {
            "calls": trace_calls(model, active),
            "unchanged": before == await iris.memories.load(),
        }

    async def turn(self, task: Task, at: datetime) -> dict:
        """제품의 대화 한 번처럼 요청을 학습하면서 고른 기억으로 답한다."""
        model = Quote(calls=[])
        memories = MemoryStore(self.store, task.scope)
        active = await memories.load_active(at=at)
        task = model_task(task)
        turn = await use_memory(
            task, task.task_id, model, self.store, own=own_words(task.goal), clock=lambda: at
        )
        return await _context(task, turn.context, True) | {
            "calls": trace_calls(model, active),
            "stored": [origin(m.source) for m in (await memories.load()).values()],
        }

    async def mock(self, task: Task, at: datetime) -> dict:
        """서버의 mock 모드로 실행한다. 이 모드는 기억을 켜도 Memory를 건너뛴다."""
        # runs가 불러오는 transport는 모듈을 읽을 때 PREVIEW_SOCKET_DIR을 정한다.
        from app.runtime import runs

        os.environ["HEARTS_MEMORY"] = "1"
        run = runs.Run(task.goal, "mock", task.scope, storage=self.storage)
        await run.worker
        stored = await MemoryStore(self.store, task.scope).load()
        completed = run.result is not None and run.result.status == TaskStatus.COMPLETED
        return {"completed": completed, "stored": len(stored)}


def trace_calls(model: Quote, active: dict[str, Memory]) -> list[dict]:
    """모델이 실제로 받은 글이 조회한 기억과 순서까지 같을 때만 원본을 연결한다."""
    texts = [m.text for m in active.values()]
    calls = []
    # 선택과 추출은 동시에 실행돼 끝나는 순서가 매번 다르다.
    for call in sorted(model.calls, key=lambda call: call["phase"]):
        sent = call["sent"]
        known = [(key, origin(m.source)) for key, m in active.items()]
        if [m["text"] for m in sent] != texts:
            known = [(None, None)] * len(sent)
        memories = [
            {"number": m["id"], "key": key, "event_id": event, "text": m["text"]}
            for m, (key, event) in zip(sent, known, strict=True)
        ]
        selected = None
        if call["selected"] is not None:
            selected = [m["event_id"] for m in memories if m["number"] in call["selected"]]
            # 원본을 모르는 선택은 빈 선택이 아니라 모르는 값이다.
            selected = None if None in selected else selected
        calls.append(
            {k: call[k] for k in ("phase", "utterance", "answered")}
            | {"memories": memories, "selected": selected}
        )
    return calls


async def _context(task: Task, context: Context, answer: bool, known: bool = True) -> dict:
    ids = [origin(m.source) if known else None for m in context.memories]
    found: dict[str, Any] = {
        "context": ids,
        "memories": [m.model_dump(mode="json") for m in context.memories],
    }
    if answer:
        found["answer"] = await respond(task, context, ids)
    return found


class Variant:
    """등록한 구현을 Scope마다 하나씩 연다. 사건이나 질의가 처음 올 때 빈 상태로 시작한다."""

    def __init__(self, name: str, run_id: str, stack: AsyncExitStack):
        self.name, self.run_id, self.stack = name, run_id, stack
        self.adapters: dict[Scope, Adapter] = {}

    async def _adapter(self, scope: Scope) -> Adapter:
        if scope not in self.adapters:
            opened = open_adapter(self.name, scope, Run(run_id=self.run_id))
            self.adapters[scope] = await self.stack.enter_async_context(opened)
        return self.adapters[scope]

    async def ingest(self, event: Event, at: datetime) -> dict:
        try:
            await (await self._adapter(event.scope)).ingest(event, at=at)
        except Refused as refused:
            status = "refused" if refused.reason == "access_denied" else "unsupported"
            return {"status": status, "reason": refused.reason}
        return {"status": "ok", "reason": None}

    async def query(self, task: Task, at: datetime, answer: bool = False) -> dict:
        adapter = await self._adapter(task.scope)
        try:
            context = await adapter.context(task, at=at)
        except AccessViolation as violation:
            return {"context": violation.event_ids, "memories": [], "denied": True}
        return await _context(task, context, answer, adapter.capabilities.traces_sources)


@asynccontextmanager
async def open_target(variant: str | None, run_id: str, token: str) -> AsyncIterator[tuple]:
    """시험할 대상과 부모가 확인할 저장소 정보를 돌려준다."""
    if variant is not None:
        async with AsyncExitStack() as stack:
            yield Variant(variant, run_id, stack), {"backend": None, "sessions": []}
        return
    with keep_expired_memories():
        async with open_storage() as storage:
            # RuntimeStore처럼 PostgreSQL 저장소를 확장해도 같은 백엔드로 검증한다.
            postgres = isinstance(storage.saver, AsyncPostgresSaver) and isinstance(
                storage.store, AsyncPostgresStore
            )
            info: dict[str, Any] = {"backend": POSTGRES if postgres else None, "sessions": []}
            if postgres:
                async with storage.saver.conn.connection() as connection:
                    row = await connection.execute(SESSION)
                    info["sessions"].append((await row.fetchone())["session"])
                await storage.store.aput(PROBE, token, {"token": token}, index=False, ttl=None)
            yield Product(storage), info


SESSION = (
    "SELECT pid || '@' || extract(epoch FROM backend_start) AS session "
    "FROM pg_stat_activity WHERE pid = pg_backend_pid()"
)


async def serve(variant: str | None, run_id: str, token: str, reply) -> None:
    # 첫 동작은 쓰기 없는 읽기다. open_storage는 테이블을 준비하느라 DB에 쓴다.
    url = os.environ["RUNTIME_DATABASE_URL"]
    with psycopg.connect(url, options="-c default_transaction_read_only=on") as connection:
        (session,) = connection.execute(SESSION).fetchone()
        reply(
            {
                "pid": os.getpid(),
                "session": session,
                "db_identity": identify(connection),
                "rows": read_rows(connection),
            }
        )

    async with open_target(variant, run_id, token) as (target, info):
        reply(info)
        while line := await asyncio.to_thread(sys.stdin.readline):
            message = json.loads(line)
            if message["op"] == "forget_probe":
                await target.store.adelete(PROBE, token)
                reply({"status": "ok"})
                continue
            at = TIME.validate_python(message["at"])
            with virtual_clock(at):
                try:
                    if message["op"] == "event":
                        reply(await _event(target, message, at))
                        continue
                    task = Task.model_validate(message["task"])
                    if message["op"] == "query":
                        found = await target.query(task, at, message["answer"])
                    else:
                        found = await getattr(target, message["op"])(task, at)
                    reply({"status": "ok"} | found)
                except Exception as error:
                    reply(failure(error))


def failure(error: Exception) -> dict:
    """오류 본문에는 발화가 들어갈 수 있으므로 종류만 알린다."""
    return {"status": "failed", "reason": type(error).__name__}


async def _event(target: Product | Variant, message: dict, at: datetime) -> dict:
    event = Event.model_validate(message["event"])
    result: dict[str, Any] = {}
    if event.source != "conversation":
        ids, cursor = collect_event(event, message["seq"], message["cursor"])
        result = {"collected": ids, "cursor": cursor}
    if message["refused"]:
        return result | message["refused"]
    try:
        return result | await target.ingest(event, at)
    except Exception as error:
        return result | failure(error)


def _child(channel: int, log: int, unused: tuple[socket.socket, ...]) -> None:
    for sock in unused:
        sock.close()
    os.dup2(log, 1)
    os.dup2(log, 2)
    os.close(log)
    sys.stdout = sys.stderr
    with socket.socket(fileno=channel) as stream:
        sys.stdin = stream.makefile("r", encoding="utf-8")
        env, args, patch = json.loads(sys.stdin.readline())
        os.environ.clear()
        os.environ.update(env)
        sys.argv = [__file__, *args]
        if patch:
            # 시험이 지정한 고장은 이번 작업자에만 적용한다.
            exec(patch, {})
        sys.stdout = stream.makefile("w", encoding="utf-8")
        main()


def _forkserver(fd: int) -> None:
    """모듈만 읽어 둔다. 부모가 연결을 닫으면 남은 작업자까지 회수하고 끝난다."""
    ctx = multiprocessing.get_context("fork")
    control = socket.socket(fileno=fd)
    workers = {}

    def stop(watch: socket.socket) -> None:
        with watch:
            child = workers.pop(watch)
            child.kill()
            child.join()
            child.close()

    try:
        while True:
            for ready in wait([control, *workers]):
                if ready is not control:
                    stop(ready)
                    continue
                message, files, _, _ = socket.recv_fds(control, 1, 3)
                if not message:
                    return
                channel, log, end = files
                watch = socket.socket(fileno=end)
                unused = (control, *workers, watch)
                child = ctx.Process(target=_child, args=(channel, log, unused))
                child.start()
                workers[watch] = child
                os.close(channel)
                os.close(log)
    finally:
        for watch in list(workers):
            stop(watch)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args()
    # 라이브러리가 화면에 쓰는 글이 응답에 섞이지 않게 한다.
    output, sys.stdout = sys.stdout, sys.stderr

    def reply(message: dict) -> None:
        output.write(json.dumps(message, ensure_ascii=False) + "\n")
        output.flush()

    asyncio.run(serve(args.variant, args.run_id, args.token, reply))


if __name__ == "__main__":
    main()
