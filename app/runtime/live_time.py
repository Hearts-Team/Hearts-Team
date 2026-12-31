"""One live call per account. A lost close receipt must not refill the clock."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException

from app.core.budget import KST

DAILY_SECONDS = 30 * 60
MINIMUM_SECONDS = 15  # WebRTC initialization is prepaid, then credited against usage.


@dataclass(frozen=True)
class LiveTime:
    path: Path
    owner: UUID
    request_id: UUID

    def reserve(self, now: datetime) -> int:
        day = now.astimezone(KST).date()
        midnight = datetime.combine(day + timedelta(days=1), time.min, KST)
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
            if pending:
                raise HTTPException(409, "이전 음성 대화가 종료됐는지 확인할 수 없어요.")
            remaining = min(DAILY_SECONDS - used, int((midnight - now).total_seconds()))
            if remaining < MINIMUM_SECONDS:
                raise HTTPException(429, "오늘의 실시간 음성 대화 시간을 다 썼어요.")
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
