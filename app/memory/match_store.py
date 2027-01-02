"""One scoped match, including the prepared review. Do not hold DB locks across model calls."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from app.contracts import Memory
from app.core.worker import guard_commit

from .extraction import korean_day
from .match import SECONDS, TOPICS, Agent, Draft, Language
from .store import MemoryStore, _lock_key, memory_key


class Match(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    request_id: UUID
    agent: Agent
    language: Language
    mode: Literal["voice", "text"]
    status: Literal["talking", "decide", "declined", "review", "done"] = "talking"
    deadline: float
    duration: int = SECONDS
    draft: Draft = Field(default_factory=Draft)
    assistant: str = ""
    messages: list[UUID] = Field(default_factory=list)
    connection: UUID | None = None
    lease: float = 0
    connections: int = 0
    revision: int = 0
    saved: list[str] = Field(default_factory=list)
    completed: float | None = None

    def remaining(self, now: float) -> int:
        if self.status != "talking":
            return 0
        return min(SECONDS, max(0, ceil(self.deadline - now)))

    @classmethod
    def restore(cls, value: dict) -> "Match":
        # Pre-upgrade sessions only stored a ten-minute deadline. Keep the original start.
        match = cls.model_validate(value)
        if match.status == "talking":
            match.deadline -= max(0, value.get("duration", 600) - SECONDS)
            match.duration = SECONDS
        return match

    def require(self, match_id: UUID, *allowed: str):
        if self.id != match_id:
            raise HTTPException(404, "대화를 찾지 못했어요.")
        if self.status not in allowed:
            raise HTTPException(409, "대화 상태가 바뀌었어요.")

    def forget(self):
        self.draft = Draft()
        self.assistant = ""
        self.messages.clear()
        self.connection = None
        self.lease = 0

    def finish(self):
        self.connection = None
        self.lease = 0
        if any(f.topic != "name" for f in self.draft.facts):
            self.status = "decide"
        else:
            self.status = "declined"
            self.forget()

    def response(self, now: float) -> dict:
        return dict(
            id=self.id,
            status=self.status,
            agent=self.agent,
            mode=self.mode,
            name=self.draft.name,
            seconds_left=self.remaining(now),
            assistant=self.assistant,
        )


class MatchStore:
    def __init__(self, memories: MemoryStore):
        self.memories = memories
        self.prefix = ".".join(("match_v1", *memories.namespace[1:]))

    @asynccontextmanager
    async def locked(self) -> AsyncIterator:
        async with (
            self.memories.store.conn.connection() as conn,
            conn.transaction(),
            guard_commit(conn),
        ):
            await _lock_key(conn, self.prefix, "current")
            row = await (
                await conn.execute(
                    "SELECT value FROM store WHERE prefix=%s AND key='current' "
                    "AND (expires_at IS NULL OR expires_at > now()) FOR UPDATE",
                    (self.prefix,),
                )
            ).fetchone()
            yield conn, Match.restore(row["value"]) if row else None

    async def save(self, conn, match: Match):
        match.revision += 1
        expires = None if match.status == "done" else datetime.now(UTC) + timedelta(days=1)
        await conn.execute(
            "INSERT INTO store(prefix,key,value,expires_at) VALUES(%s,'current',%s,%s) "
            "ON CONFLICT(prefix,key) DO UPDATE SET value=EXCLUDED.value, "
            "expires_at=EXCLUDED.expires_at,updated_at=clock_timestamp()",
            (self.prefix, Jsonb(match.model_dump(mode="json")), expires),
        )

    async def reserve(self, conn, request_id: UUID):
        # Unlimited reconnects would create billable media sessions. Keep one day's attempts
        # independent of the draft, including after early departure and across midnight.
        rows = await (
            await conn.execute(
                "SELECT key FROM store WHERE prefix=%s AND key <> 'current' AND expires_at > now()",
                (self.prefix,),
            )
        ).fetchall()
        if any(row["key"] == str(request_id) for row in rows):
            raise HTTPException(409, "이미 처리한 대화예요.")
        if len(rows) >= 15:
            raise HTTPException(429, "오늘 대화할 수 있는 시간을 다 썼어요.")
        await conn.execute(
            "INSERT INTO store(prefix,key,value,expires_at) VALUES(%s,%s,'{}',now()+interval '24 hours')",
            (self.prefix, str(request_id)),
        )

    async def commit(self, conn, match: Match, edits: dict[str, str], now: datetime):
        # The same transaction writes the memories and erases the draft. A lost HTTP reply
        # must never let a later retry resurrect a deleted memory.
        namespace = self.memories.namespace
        for index, fact in enumerate(match.draft.facts, 1):
            key = f"f{index}"
            # Never commit unshown context or another fact inside a longer quote.
            words = edits.get(key, fact.text)
            if not words:
                continue
            topic = TOPICS[fact.topic][match.language == "en"]
            memory = Memory(
                text=f"{topic} · {words} ({korean_day(now.date())}에 한 말)",
                about_user=True,
                source=f"match:{match.id}#{key}",
            )
            uid = memory_key(match.id, memory.text)
            await _lock_key(conn, ".".join(namespace), uid)
            if await self.memories.store.put_memory(
                conn, namespace, uid, memory.model_dump(mode="json")
            ):
                match.saved.append(uid)
        match.status = "done"
        match.completed = now.timestamp()
        match.forget()
        await self.save(conn, match)

    async def morning(self, match: Match, now: datetime) -> dict:
        # Read through the memory store, so editing or deleting a fact also changes the greeting.
        english = match.language == "en"
        active = await self.memories.load_active(at=now, keys=match.saved) if match.saved else {}
        parts = [{"text": "Good morning! " if english else "좋은 아침이에요. "}]
        for key in match.saved:
            item = active.get(key)
            if not item or not item.about_user or not item.source.startswith(f"match:{match.id}#"):
                continue
            label, _, answer = item.text.partition(" · ")
            if label not in [TOPICS[t][english] for t in ("goal", "task", "interest", "routine")]:
                continue
            fact = answer.rsplit(" (", 1)[0]
            if not fact or len(fact) > 90:
                continue
            parts += [
                {"text": "You mentioned “" if english else "말씀하신 ‘"},
                {"text": fact, "fact": item.source.split("#")[-1]},
                {"text": "”. Shall we start there?" if english else "’, 거기서부터 시작해 볼까요?"},
            ]
            break
        else:
            parts.append(
                {"text": "Where shall we start?" if english else "오늘은 어떤 일부터 도와드릴까요?"}
            )
        return {"segments": parts}
