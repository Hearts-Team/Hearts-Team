"""One live call per account. A lost close receipt must not refill the clock."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app.core.budget import KST
from app.core.worker import guard_commit
from app.memory.store import _lock_key

if TYPE_CHECKING:
    from .checkpoint import RuntimeStore

DAILY_SECONDS = 30 * 60
MINIMUM_SECONDS = 15  # WebRTC initialization is prepaid, then credited against usage.


def _remaining(now: datetime, used: int, pending: int) -> int:
    if pending:
        raise HTTPException(409, "이전 음성 대화가 종료됐는지 확인할 수 없어요.")
    tomorrow = now.astimezone(KST).date() + timedelta(days=1)
    midnight = datetime.combine(tomorrow, time.min, KST)
    remaining = min(DAILY_SECONDS - used, int((midnight - now).total_seconds()))
    if remaining < MINIMUM_SECONDS:
        raise HTTPException(429, "오늘의 실시간 음성 대화 시간을 다 썼어요.")
    return remaining


def live_time_prefix(owner: UUID) -> str:
    # The authenticated user shares this allowance across assistants, accounts and devices.
    return f"live_time_v1.{owner}"


@dataclass
class SharedLiveTime:
    """Reserve in runtime.store before opening WebRTC. Only a known charge settles a call."""

    store: "RuntimeStore"
    owner: UUID
    request_id: UUID
    _expires: datetime | None = field(default=None, init=False)

    async def reserve(self, now: datetime) -> int:
        prefix = live_time_prefix(self.owner)
        day = now.astimezone(KST).date().isoformat()
        async with (
            self.store.conn.connection() as conn,
            conn.transaction(),
            guard_commit(conn),
        ):
            # Serialize even the first two offers, when there is no row to lock yet.
            await _lock_key(conn, prefix, "quota")
            usage = await (
                await conn.execute(
                    "SELECT coalesce(sum((value->>'seconds')::int), 0) AS used, "
                    "count(*) FILTER (WHERE value->>'seconds' IS NULL) AS pending "
                    "FROM store WHERE prefix=%s AND value->>'day'=%s AND expires_at > now()",
                    (prefix, day),
                )
            ).fetchone()
            remaining = _remaining(now, usage["used"], usage["pending"])
            receipt = await (
                await conn.execute(
                    "INSERT INTO store(prefix,key,value,expires_at) "
                    "VALUES (%s,%s,%s,now()+interval '24 hours') "
                    "ON CONFLICT (prefix,key) DO NOTHING RETURNING expires_at",
                    (prefix, str(self.request_id), Jsonb({"day": day, "seconds": None})),
                )
            ).fetchone()
            if not receipt:
                raise HTTPException(409, "이미 사용한 음성 대화 요청이에요.")
        self._expires = receipt["expires_at"]
        return remaining

    async def finish(self, seconds: int) -> None:
        if type(seconds) is not int or seconds < 0:
            raise ValueError("음성 대화 사용 시간을 확인하세요.")
        # Neither a second receipt nor a late close after deletion may restore time.
        async with self.store.conn.connection() as conn, conn.transaction(), guard_commit(conn):
            await conn.execute(
                "UPDATE store SET value=jsonb_set(value,'{seconds}',%s), "
                "updated_at=clock_timestamp() WHERE prefix=%s AND key=%s "
                "AND expires_at=%s AND expires_at>now() AND value->>'seconds' IS NULL",
                (Jsonb(seconds), live_time_prefix(self.owner), str(self.request_id), self._expires),
            )


@dataclass(frozen=True)
class LiveTime:
    path: Path
    owner: UUID
    request_id: UUID

    def reserve(self, now: datetime) -> int:
        day = now.astimezone(KST).date()
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS calls (owner TEXT, request TEXT, day TEXT, "
                "seconds INTEGER, PRIMARY KEY(owner, request))"
            )
            # The local trial keeps no audio, SDP, provider IDs or transcripts in the ledger.
            db.execute("DELETE FROM calls WHERE day < ?", (day.isoformat(),))
            used, pending = db.execute(
                "SELECT coalesce(sum(seconds), 0), count(*) - count(seconds) "
                "FROM calls WHERE owner=? AND day=?",
                (self.owner.hex, day.isoformat()),
            ).fetchone()
            remaining = _remaining(now, used, pending)
            try:
                db.execute(
                    "INSERT INTO calls(owner, request, day) VALUES (?, ?, ?)",
                    (self.owner.hex, self.request_id.hex, day.isoformat()),
                )
            except sqlite3.IntegrityError:
                raise HTTPException(409, "이미 사용한 음성 대화 요청이에요.") from None
            return remaining

    def finish(self, seconds: int) -> None:
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute(
                "UPDATE calls SET seconds=? WHERE owner=? AND request=? AND seconds IS NULL",
                (seconds, self.owner.hex, self.request_id.hex),
            )
