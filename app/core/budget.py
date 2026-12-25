"""서버가 정한 비용 한도. 대화나 도구 인자는 저장하지 않는다."""

import asyncio
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID

from app.contracts.agent_event import BudgetAlert

from .key_usage import KST, NANO, DailyBudget, usage_id
from .pricing import Price


class BudgetExceeded(RuntimeError):
    """모델에 보내기 전 보류. 외부 오류 본문이나 입력을 포함하지 않는다."""

    def __init__(self, code: str, alert: BudgetAlert | None = None):
        super().__init__(code)
        self.alert = alert


def _amount(name: str, value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,8}(\.[0-9]{1,9})?", value):
        raise ValueError(f"{name}에는 0 이상 USD 금액을 소수점 9자리까지 지정하세요.")
    return int(Decimal(value) * NANO)


def _limit(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    return _amount(name, value) if value else None


def _key_overrides() -> dict[UUID, int]:
    name = "HEARTS_LLM_KEY_DAILY_OVERRIDES"
    raw = os.getenv(name, "").strip()
    if not raw:
        return {}

    def parse(pairs):
        result = {}
        for key, value in pairs:
            subject = usage_id(UUID(key))
            if subject in result:
                raise ValueError
            result[subject] = _amount(name, value)
        return result

    try:
        limits = json.loads(raw, object_pairs_hook=parse, parse_int=str, parse_float=str)
        if not isinstance(limits, dict):
            raise ValueError
        return limits
    except ValueError:
        raise ValueError(
            f"{name}에는 중복 없이 키 발급 UUID와 USD 금액을 JSON 객체로 지정하세요."
        ) from None


@dataclass(frozen=True)
class Limits:
    path: Path
    run: int | None
    daily: int | None
    background: int | None
    key_daily: int | None = None
    overrides: dict[UUID, int] = field(default_factory=dict, repr=False)

    def for_key(self, subject: UUID | None) -> int | None:
        return self.overrides.get(subject, self.key_daily) if subject is not None else None

    @classmethod
    def load(cls) -> "Limits | None":
        run = _limit("HEARTS_LLM_RUN_USD")
        daily = _limit("HEARTS_LLM_DAILY_USD")
        background = _limit("HEARTS_LLM_BACKGROUND_USD")
        key_daily = _limit("HEARTS_LLM_KEY_DAILY_USD")
        overrides = _key_overrides()
        if all(v is None for v in (run, daily, background, key_daily)) and not overrides:
            return None
        if daily is not None:
            # 대화용 잔액을 보장한다. 일 한도만 설정했다면 별도 배정 전까지 메일을 보류한다.
            background = background or 0
            if background and background >= daily:
                raise ValueError("백그라운드 한도는 일 한도보다 작아야 합니다.")
        path = Path(os.getenv("HEARTS_LLM_BUDGET_PATH", ""))
        if not path.is_absolute():
            raise ValueError("HEARTS_LLM_BUDGET_PATH에 영속 저장소의 절대 경로를 지정하세요.")
        return cls(path, run, daily, background, key_daily, overrides)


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
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS spend (bucket TEXT PRIMARY KEY, "
                "amount INTEGER NOT NULL CHECK(amount >= 0), touched INTEGER NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS spend_age ON spend(touched)")
            # 기존 spend는 예약 포함 합계다. 구버전 장부의 금액은 그대로 보존한다.
            db.execute(
                "CREATE TABLE IF NOT EXISTS daily_holds (bucket TEXT PRIMARY KEY "
                "REFERENCES spend(bucket) ON DELETE CASCADE, amount INTEGER NOT NULL CHECK(amount >= 0))"
            )
            yield db
    except (OSError, sqlite3.Error) as exc:
        raise BudgetExceeded("ledger_unavailable") from exc


def _balance(db: sqlite3.Connection, bucket: str) -> tuple[int, int]:
    return db.execute(
        "SELECT spend.amount, coalesce(daily_holds.amount, 0) FROM spend "
        "LEFT JOIN daily_holds USING(bucket) WHERE bucket=?",
        (bucket,),
    ).fetchone() or (0, 0)


def _daily_bucket(day: date, subject: UUID | None) -> str:
    return f"daily:{day}" if subject is None else f"key_daily:{day}:{subject.hex}"


def _status(spent: int, limit: int) -> Literal["ok", "warning", "exhausted"]:
    if spent >= limit:
        return "exhausted"
    return "warning" if spent * 5 >= limit * 4 else "ok"


def daily_budgets(subjects: Iterable[UUID | None]) -> dict[UUID | None, DailyBudget]:
    """인증한 키만 조회하며, 관리자 조회에서만 서버 전체(None)를 요청한다."""
    limits = Limits.load()
    if not limits:
        return {}
    caps = {s: limits.daily if s is None else limits.for_key(s) for s in subjects}
    if all(cap is None for cap in caps.values()):
        return {}
    result = {}
    with _transaction(limits.path) as db:
        day = _now().date()
        for subject, limit in caps.items():
            if limit is None:
                continue
            amount, held = _balance(db, _daily_bucket(day, subject))
            result[subject] = DailyBudget(
                limit_usd=limit / NANO,
                spent_usd=(amount - held) / NANO,
                reserved_usd=held / NANO,
                remaining_usd=max(0, limit - amount) / NANO,
                status=_status(amount - held, limit),
            )
    return result


@dataclass(frozen=True)
class Reservation:
    path: Path
    buckets: tuple[str, ...]
    amount: int
    day: date
    daily_limits: dict[str, int]

    @classmethod
    def reserve(
        cls,
        limits: Limits,
        run_id: UUID,
        background: bool,
        amount: int,
        subject: UUID | None = None,
    ) -> "Reservation":
        if amount <= 0:
            raise BudgetExceeded("invalid_estimate")
        with _transaction(limits.path) as db:
            now = _now()
            day = now.date()
            stamp = int(now.timestamp())
            db.execute("DELETE FROM spend WHERE touched < ?", (stamp - 72 * 3600,))
            server = _daily_bucket(day, None)
            checks = {f"run:{run_id}": limits.run, server: limits.daily}
            daily_limits = {server: limits.daily} if limits.daily is not None else {}
            if (key_limit := limits.for_key(subject)) is not None:
                key = _daily_bucket(day, subject)
                checks[key] = daily_limits[key] = key_limit
            if background:
                checks[f"background:{day}"] = limits.background
            for bucket, limit in checks.items():
                total, held = _balance(db, bucket)
                if limit is not None and total + amount > limit:
                    alert = None
                    if bucket in daily_limits:
                        alert = BudgetAlert(
                            scope="server" if bucket == server else "key",
                            status="exhausted" if total - held >= limit else "insufficient",
                        )
                    raise BudgetExceeded(bucket.split(":")[0], alert)
                db.execute(
                    "INSERT INTO spend VALUES (?, ?, ?) ON CONFLICT(bucket) DO UPDATE SET "
                    "amount=amount+excluded.amount, touched=excluded.touched",
                    (bucket, amount, stamp),
                )
            db.executemany(
                "INSERT INTO daily_holds VALUES (?, ?) ON CONFLICT(bucket) DO UPDATE SET "
                "amount=amount+excluded.amount",
                [(bucket, amount) for bucket in daily_limits],
            )
        return cls(limits.path, tuple(checks), amount, day, daily_limits)

    def settle(self, actual: int) -> list[BudgetAlert]:
        # 날짜가 넘어갔어도 예약한 날에 정산한다. 미확인 비용은 예약액을 유지한다.
        alerts = []
        with _transaction(self.path) as db:
            for bucket, limit in self.daily_limits.items():
                total, held = _balance(db, bucket)
                # 동시 요청의 미정산 예약은 경고 기준에서 제외한다. 같은 경계는 한 번만 알린다.
                before = total - held
                status = _status(before + actual, limit)
                if status != _status(before, limit):
                    alerts.append(
                        BudgetAlert(
                            scope="server" if bucket.startswith("daily:") else "key", status=status
                        )
                    )
                db.execute(
                    "UPDATE daily_holds SET amount=amount-? WHERE bucket=?", (self.amount, bucket)
                )
            db.executemany(
                "UPDATE spend SET amount=amount+? WHERE bucket=?",
                [(actual - self.amount, key) for key in self.buckets],
            )
        return alerts


async def reserve(
    limits: Limits, run_id: UUID, background: bool, amount: int, subject: UUID | None = None
) -> Reservation:
    # SQLite 쓰기가 진행되는 동안 취소되면 전송한 것이 없으므로 예약만 해제한다.
    task = asyncio.create_task(
        asyncio.to_thread(Reservation.reserve, limits, run_id, background, amount, subject)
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
