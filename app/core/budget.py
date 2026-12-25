"""서버가 정한 비용 한도. 대화나 도구 인자는 저장하지 않는다."""

import asyncio
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from .pricing import Price

KST = timezone(timedelta(hours=9))
NANO = 1_000_000_000


class BudgetExceeded(RuntimeError):
    """모델에 보내기 전 보류. 외부 오류 본문이나 입력을 포함하지 않는다."""


def _limit(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{1,8}(\.[0-9]{1,9})?", value):
        raise ValueError(f"{name}에는 0 이상 USD 금액을 소수점 9자리까지 지정하세요.")
    return int(Decimal(value) * NANO)


@dataclass(frozen=True)
class Limits:
    path: Path
    run: int | None
    daily: int | None
    background: int | None

    @classmethod
    def load(cls) -> "Limits | None":
        run = _limit("HEARTS_LLM_RUN_USD")
        daily = _limit("HEARTS_LLM_DAILY_USD")
        background = _limit("HEARTS_LLM_BACKGROUND_USD")
        if run is None and daily is None and background is None:
            return None
        if daily is not None:
            # 대화용 잔액을 보장한다. 일 한도만 설정했다면 별도 배정 전까지 메일을 보류한다.
            background = background or 0
            if background and background >= daily:
                raise ValueError("백그라운드 한도는 일 한도보다 작아야 합니다.")
        path = Path(os.getenv("HEARTS_LLM_BUDGET_PATH", ""))
        if not path.is_absolute():
            raise ValueError("HEARTS_LLM_BUDGET_PATH에 영속 저장소의 절대 경로를 지정하세요.")
        return cls(path, run, daily, background)


def estimate(messages, options: dict, max_tokens: int, rates: Price) -> int:
    """텍스트·이력·도구 정의의 UTF-8 바이트 수에 프레임 여유와 최대 출력을 합산한다."""
    data = [m.model_dump(mode="json") for m in messages]
    payload = json.dumps([data, options], ensure_ascii=False, default=str)
    inputs = len(payload.encode()) + 256 + 32 * len(messages)
    return rates.reserve(inputs, max_tokens)


def _now() -> datetime:
    return datetime.now(KST)


@contextmanager
def _transaction(path: Path):
    # 같은 호스트의 API와 배치 프로세스가 잔액 조회부터 변경까지 한 잠금을 공유한다.
    try:
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS spend (bucket TEXT PRIMARY KEY, "
                "amount INTEGER NOT NULL CHECK(amount >= 0), touched INTEGER NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS spend_age ON spend(touched)")
            yield db
    except (OSError, sqlite3.Error) as exc:
        raise BudgetExceeded("ledger_unavailable") from exc


@dataclass(frozen=True)
class Reservation:
    path: Path
    buckets: tuple[str, ...]
    amount: int

    @classmethod
    def reserve(cls, limits: Limits, run_id: UUID, background: bool, amount: int) -> "Reservation":
        if amount <= 0:
            raise BudgetExceeded("invalid_estimate")
        with _transaction(limits.path) as db:
            now = _now()
            day = now.date().isoformat()
            stamp = int(now.timestamp())
            db.execute("DELETE FROM spend WHERE touched < ?", (stamp - 72 * 3600,))
            checks = [(f"run:{run_id}", limits.run), (f"daily:{day}", limits.daily)]
            if background:
                checks.append((f"background:{day}", limits.background))
            for bucket, limit in checks:
                row = db.execute("SELECT amount FROM spend WHERE bucket=?", (bucket,)).fetchone()
                if limit is not None and (row[0] if row else 0) + amount > limit:
                    raise BudgetExceeded(bucket.split(":")[0])
                db.execute(
                    "INSERT INTO spend VALUES (?, ?, ?) ON CONFLICT(bucket) DO UPDATE SET "
                    "amount=amount+excluded.amount, touched=excluded.touched",
                    (bucket, amount, stamp),
                )
        return cls(limits.path, tuple(key for key, _ in checks), amount)

    def settle(self, actual: int) -> None:
        # 날짜가 넘어갔어도 예약한 날에 정산한다. 미확인 비용은 예약액을 유지한다.
        with _transaction(self.path) as db:
            db.executemany(
                "UPDATE spend SET amount=amount+? WHERE bucket=?",
                [(actual - self.amount, key) for key in self.buckets],
            )


async def reserve(limits: Limits, run_id: UUID, background: bool, amount: int) -> Reservation:
    # SQLite 쓰기가 진행되는 동안 취소되면 전송한 것이 없으므로 예약만 해제한다.
    task = asyncio.create_task(
        asyncio.to_thread(Reservation.reserve, limits, run_id, background, amount)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            reservation = await task
            await asyncio.to_thread(reservation.settle, 0)
        except BudgetExceeded:
            pass
        raise
