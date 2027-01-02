"""인증한 개인 키의 일별 모델 사용량. 대화·실행 기록과 독립적으로 합산한다."""

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, Field

from .budget import KST, NANO, DailyBudget

RETENTION_DAYS = 30


def usage_id(verified_id: UUID) -> UUID:
    """인증 DB의 행 ID로 집계 전용 가명을 만든다. 진단 로그 가명과 공유하지 않는다."""
    return uuid5(verified_id, "hearts.usage.v1")


def today() -> date:
    return datetime.now(KST).date()


class UsageTotals(BaseModel):
    requests: int
    retries: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    estimated_cost_usd: float | None
    cache_savings_usd: float | None
    known_cost_usd: float
    missing_usage_requests: int
    unpriced_requests: int


class ModelTotals(UsageTotals):
    region: str
    model_id: str


class UsageReport(BaseModel):
    start_date: date
    end_date: date
    persistent: bool
    total: UsageTotals
    models: list[ModelTotals]
    daily_budget: DailyBudget | None = Field(default=None, exclude_if=lambda v: v is None)


@dataclass
class Counts:
    """합산은 전송 시점의 단가를 적용한 정수 나노달러로만 한다."""

    requests: int = 0
    retries: int = 0
    inputs: int = 0
    outputs: int = 0
    reads: int = 0
    writes: int = 0
    cost_nano: int = 0
    savings_nano: int = 0
    missing: int = 0
    unknown_cache: int = 0
    unpriced: int = 0

    def add(self, other: "Counts") -> None:
        for name in COLUMNS:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def totals(self) -> UsageTotals:
        cache_unknown = self.missing or self.unknown_cache
        return UsageTotals(
            requests=self.requests,
            retries=self.retries,
            input_tokens=self.inputs,
            output_tokens=self.outputs,
            total_tokens=self.inputs + self.outputs,
            cache_read_tokens=None if cache_unknown else self.reads,
            cache_write_tokens=None if cache_unknown else self.writes,
            estimated_cost_usd=None if self.unpriced else self.cost_nano / NANO,
            cache_savings_usd=None if self.unpriced or cache_unknown else self.savings_nano / NANO,
            known_cost_usd=self.cost_nano / NANO,
            missing_usage_requests=self.missing,
            unpriced_requests=self.unpriced,
        )


# SQL 식별자는 위의 고정 필드만 사용한다. 키·모델을 포함한 모든 값은 바인딩한다.
COLUMNS = tuple(f.name for f in fields(Counts))
_CREATE = (
    "CREATE TABLE IF NOT EXISTS daily_usage (day TEXT, subject TEXT, region TEXT, model TEXT, "
    + ", ".join(f"{c} INTEGER NOT NULL" for c in COLUMNS)
    + ", PRIMARY KEY (subject, day, region, model))"
)
_UPSERT = (
    "INSERT INTO daily_usage (day, subject, region, model, " + ", ".join(COLUMNS) + ") "
    "VALUES (:day, :subject, :region, :model, " + ", ".join(f":{c}" for c in COLUMNS) + ") "
    "ON CONFLICT (subject, day, region, model) DO UPDATE SET "
    + ", ".join(f"{c} = {c} + excluded.{c}" for c in COLUMNS)
)
_SUM = ", ".join(f"SUM({c})" for c in COLUMNS)


def _has_usage(db: sqlite3.Connection) -> bool:
    query = "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='daily_usage'"
    return db.execute(query).fetchone() is not None


def _prune(db: sqlite3.Connection, now: date) -> None:
    cutoff = (now - timedelta(days=RETENTION_DAYS - 1)).isoformat()
    if db.execute("SELECT 1 FROM daily_usage WHERE day < ? LIMIT 1", (cutoff,)).fetchone():
        db.execute("DELETE FROM daily_usage WHERE day < ?", (cutoff,))


@dataclass(frozen=True)
class KeyUsage:
    """전송 한 건의 증분. 호출자가 연 트랜잭션을 커밋하거나 닫지 않는다."""

    subject: UUID
    region: str
    model: str
    counts: Counts

    def write(self, db: sqlite3.Connection, day: date) -> None:
        if (today() - day).days >= RETENTION_DAYS:
            return
        db.execute(_CREATE)
        row = db.execute(
            _UPSERT,
            dict(
                day=day.isoformat(),
                subject=self.subject.hex,
                region=self.region,
                model=self.model,
                **vars(self.counts),
            ),
        )
        if row.rowcount != 1:
            raise sqlite3.IntegrityError("usage not recorded")


def correct_cost(
    db: sqlite3.Connection,
    day: date,
    subject: str,
    region: str,
    model: str,
    actual: int,
    unrecorded_retry: int | None,
) -> None:
    """보유 중인 원 집계에만 금액을 반영한다. 토큰 누락과 전송 횟수는 그대로 둔다."""
    if (today() - day).days >= RETENTION_DAYS:
        return
    if unrecorded_retry is not None:
        # 최초 쓰기가 롤백된 경우 다른 요청의 미확인 건수를 차감하지 않는다.
        counts = Counts(requests=1, retries=unrecorded_retry, missing=1, cost_nano=actual)
        KeyUsage(UUID(subject), region, model, counts).write(db, day)
        return
    updated = db.execute(
        "UPDATE daily_usage SET unpriced=unpriced-1, cost_nano=cost_nano+? "
        "WHERE day=? AND subject=? AND region=? AND model=? AND unpriced>0",
        (actual, day.isoformat(), subject, region, model),
    )
    if updated.rowcount != 1:
        raise sqlite3.IntegrityError("missing unpriced request")


class UsageLedger:
    """Compose의 영속 볼륨을 사용하고, 별도 경로 없는 개발 환경에서는 메모리에 둔다."""

    def __init__(self):
        budget = Path(os.getenv("HEARTS_LLM_BUDGET_PATH", ""))
        self._budget = budget if budget.is_absolute() else None
        self.path = budget.with_name(budget.name + ".usage") if budget.is_absolute() else None
        self._lock = Lock()
        self._db: sqlite3.Connection | None = None
        self._cleaned: date | None = None

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
                self._cleaned = None

    def _open(self) -> sqlite3.Connection:
        if self.path:
            self.path.touch(mode=0o600, exist_ok=True)
        return sqlite3.connect(self.path or ":memory:", timeout=2, check_same_thread=False)

    def check_writable(self) -> None:
        """운영 집계와 같은 SQL로 검사하되 보관 기한 정리와 커밋은 하지 않는다."""
        if self.path is None or self._budget is None:
            raise ValueError("persistent usage ledger required")
        for path in (self.path, self._budget):
            path.touch(mode=0o600, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=2)) as db:
                db.execute("BEGIN IMMEDIATE")
                KeyUsage(uuid4(), "probe", "probe", Counts(requests=1)).write(db, today())
                db.rollback()

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = self._open()
        return self._db

    def needs_cleanup(self) -> bool:
        return self._cleaned != today()

    def cleanup(self) -> None:
        """쓰기 성공과 독립적으로 두 파일의 만료 행을 하루 한 번 정리한다."""
        with self._lock:
            now = today()
            if self._cleaned == now:
                return
            if self._budget and self._budget.exists():
                with closing(sqlite3.connect(self._budget, timeout=2)) as budget, budget:
                    if _has_usage(budget):
                        _prune(budget, now)
            with self._connection() as db:
                db.execute(_CREATE)
                _prune(db, now)
            self._cleaned = now

    def record(self, subject: UUID, day: date, region: str, model: str, counts: Counts) -> None:
        with self._lock, self._connection() as db:
            KeyUsage(subject, region, model, counts).write(db, day)
        if self.needs_cleanup():
            self.cleanup()

    def report(
        self, days: int, subject: UUID | None = None
    ) -> tuple[UsageReport, dict[UUID, Counts]]:
        """개인 조회는 SQL에서부터 키 하나로 한정한다. 관리자만 키별 소계를 받는다."""
        if not 1 <= days <= RETENTION_DAYS:
            raise ValueError("사용량 보관 기간을 확인하세요.")
        end = today()
        start = end - timedelta(days=days - 1)
        query = f"SELECT subject, region, model, {_SUM} FROM daily_usage WHERE day BETWEEN ? AND ?"
        params = [start.isoformat(), end.isoformat()]
        if subject is not None:
            query += " AND subject = ?"
            params.append(subject.hex)
        if self.needs_cleanup():
            self.cleanup()
        with self._lock:
            db = self._connection()
            query += " GROUP BY subject, region, model"
            rows = db.execute(query, params).fetchall()
            # 이전 버전과 무예약 호출은 .usage에만, 예약 호출은 예산 파일에만 남는다.
            if self._budget and self._budget.exists():
                with closing(sqlite3.connect(self._budget, timeout=2)) as budget:
                    if _has_usage(budget):
                        rows.extend(budget.execute(query, params))
        total = Counts()
        by_model: dict[tuple[str, str], Counts] = {}
        by_subject: dict[UUID, Counts] = {}
        for key, region, model, *values in rows:
            counts = Counts(*values)
            total.add(counts)
            by_model.setdefault((region, model), Counts()).add(counts)
            if subject is None:
                by_subject.setdefault(UUID(key), Counts()).add(counts)
        report = UsageReport(
            start_date=start,
            end_date=end,
            persistent=self.path is not None,
            total=total.totals(),
            models=[
                ModelTotals(region=region, model_id=model, **counts.totals().model_dump())
                for (region, model), counts in sorted(by_model.items())
            ],
        )
        return report, by_subject
