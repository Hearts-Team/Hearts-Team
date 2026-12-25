"""재생기가 새 인터프리터로 띄우는 작업자. 지금까지 도착한 공개 사건과 질의만 한 줄씩 받는다.

DB에 남은 것 말고는 이전 작업자의 상태를 이어받지 않는다. 정답과 묶음의 위치도 모른다.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4, uuid5

import psycopg
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import TypeAdapter

from app.contracts import Event, Memory, Scope, Task, TaskSource
from app.integration.collect import Change, collect
from app.memory.conversation import FAILED_NOTE, use_memory
from app.memory.retrieval import build_context
from app.memory.store import MemoryStore
from app.runtime.checkpoint import open_storage
from tools.memory_lab.adapters import AccessViolation, Adapter, Refused, Run, open_adapter, origin
from tools.memory_lab.clock import virtual_clock
from tools.memory_lab.db import MARKER

PROBE = ("lab_probe",)
POSTGRES = ["AsyncPostgresSaver", "AsyncPostgresStore"]
TIME = TypeAdapter(datetime)


class Quote(BaseChatModel):
    """발화 전체를 인용하고 후보를 모두 고르는 대역. 재생을 확인할 뿐 의미를 판단하지 않는다."""

    tool: str = ""
    calls: list = []

    def bind_tools(self, tools, **kwargs):
        (schema,) = tools
        return self.model_copy(update={"tool": schema.__name__})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        request = json.loads(messages[-1].text)
        phase = {"Extraction": "extraction", "Selection": "selection"}[self.tool]
        self.calls.append((phase, [m["text"] for m in request["memories"]]))
        if phase == "extraction":
            said = {"spans": [request["message"]], "about_user": False}
            args = {"remember": [said], "forget": [], "asked": False}
        else:
            args = {"ids": [m["id"] for m in request["memories"]]}
        call = {"name": self.tool, "args": args, "id": "offline"}
        message = AIMessage(content="", tool_calls=[call])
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


class Recorded:
    """제품이 저장하려 한 키를 남기고 실제 저장소에 그대로 전달한다."""

    def __init__(self, store):
        self._store = store
        self.keys: list[str] = []
        self.new_keys: list[str] = []

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    async def aput(self, namespace, key, *args, **kwargs) -> None:
        self.keys.append(key)
        if await self._store.aget(namespace, key) is None:
            self.new_keys.append(key)
        await self._store.aput(namespace, key, *args, **kwargs)


class Product:
    """지금 제품이 쓰는 저장과 선별을 그대로 부른다."""

    def __init__(self, store):
        self.store = store

    async def ingest(self, event: Event, at: datetime) -> dict:
        if event.source != "conversation":
            # 제품에 외부 사건을 기억으로 쓰는 경로가 없다. 발화로 바꿔 저장하지 않는다.
            return {"status": "unsupported", "reason": "unsupported_source"}
        memories = MemoryStore(self.store, event.scope)
        active = await memories.load_active(at=at)
        store = Recorded(self.store)
        task = Task(
            task_id=uuid4(), scope=event.scope, source=TaskSource.USER, goal=event.payload["text"]
        )
        model = Quote(calls=[])
        turn = await use_memory(task, event.event_id, model, store)
        # use_memory는 저장에 실패해도 답변을 위해 정상으로 끝난다. DB에서 다시 확인한다.
        stored = await self._stored(memories, store.keys)
        reason = None
        if turn.note == FAILED_NOTE:
            reason = "extraction_failed"
        elif stored != store.keys:
            reason = "write_failed"
        return {
            "status": "failed" if reason else "ok",
            "reason": reason or (None if store.keys else "nothing_to_store"),
            "keys": stored,
            "new_keys": [key for key in stored if key in store.new_keys],
            "calls": self._calls(model, active),
        }

    async def query(self, task: Task, at: datetime) -> dict:
        """읽기만 한다. use_memory로 물으면 질문이 기억으로 남아 다음 질의를 바꾼다."""
        memories = MemoryStore(self.store, task.scope)
        before = await memories.load()
        active = await memories.load_active(at=at)
        model = Quote(calls=[])
        context = await build_context(task, list(active.values()), model)
        rows = [
            {
                "order": order,
                "key": key,
                "event_id": origin(memory.source),
                "value_hash": digest(memory.model_dump(mode="json")),
            }
            for order, (key, memory) in enumerate(before.items())
        ]
        return {
            "scope": ".".join(memories.namespace),
            "rows": rows,
            "calls": self._calls(model, active),
            "context": [origin(m.source) for m in context.memories],
            "memories": [m.model_dump(mode="json") for m in context.memories],
            "unchanged": before == await memories.load(),
        }

    @staticmethod
    async def _stored(memories: MemoryStore, keys: list[str]) -> list[str]:
        found = [await memories.store.aget(memories.namespace, key) for key in keys]
        return [key for key, item in zip(keys, found, strict=True) if item is not None]

    @staticmethod
    def _calls(model: Quote, active: dict[str, Memory]) -> list[dict]:
        """모델이 실제로 받은 글이 조회한 기억과 순서까지 같을 때만 원본을 연결한다."""
        texts = [m.text for m in active.values()]
        sources = [origin(m.source) for m in active.values()]
        return [
            {"phase": phase, "sent": sources if sent == texts else None, "count": len(sent)}
            for phase, sent in model.calls
        ]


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

    async def query(self, task: Task, at: datetime) -> dict:
        adapter = await self._adapter(task.scope)
        try:
            context = await adapter.context(task, at=at)
        except AccessViolation as violation:
            return {"context": violation.event_ids, "memories": [], "denied": True}
        known = adapter.capabilities.traces_sources
        return {
            "context": [origin(m.source) if known else None for m in context.memories],
            "memories": [m.model_dump(mode="json") for m in context.memories],
        }


@asynccontextmanager
async def open_target(variant: str | None, run_id: str, token: str) -> AsyncIterator[tuple]:
    """시험할 대상과 부모가 확인할 저장소 정보를 돌려준다."""
    if variant is not None:
        async with AsyncExitStack() as stack:
            yield Variant(variant, run_id, stack), {"backend": None, "sessions": []}
        return
    async with open_storage() as storage:
        info: dict[str, Any] = {
            "backend": [type(storage.saver).__name__, type(storage.store).__name__],
            "sessions": [],
        }
        if info["backend"] == POSTGRES:
            async with storage.saver.conn.connection() as connection:
                row = await connection.execute(SESSION)
                info["sessions"].append((await row.fetchone())["session"])
            await storage.store.aput(PROBE, token, {"token": token}, index=False, ttl=None)
        yield Product(storage.store), info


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
                    else:
                        task = Task.model_validate(message["task"])
                        reply({"status": "ok"} | await target.query(task, at))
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
