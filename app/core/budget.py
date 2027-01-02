"""비용 원장. 한 호출에 적용되는 모든 한도를 한 트랜잭션에서 예약한다."""

import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel

from app.contracts.agent_event import BudgetAlert
from app.contracts.files import MAX_PDF_PAGES

from .pricing import Price

if TYPE_CHECKING:
    from .key_usage import KeyUsage

KST = timezone(timedelta(hours=9))
NANO = 1_000_000_000
# 사진과 PDF에 미리 잡는 입력 토큰. 2026-12-30에 OpenAI의 images-vision과 file-inputs 문서를 확인했다.
# 사진은 32픽셀 조각마다 1.2토큰이고 high는 2,500조각, low는 256조각까지 쓴다. 여유를 더해 잡는다.
# 우리가 쓰는 모델의 배수는 문서에 없어 같은 계열의 값을 썼다.
IMAGE_TOKENS = {"high": 4_000, "low": 400}
# detail을 정하지 않으면 원본 크기로 계산한다. 한 장에 30,000조각까지 받는다.
IMAGE_TOKENS_UNSET = 36_000
# PDF는 쪽마다 뽑은 글과 화면(high)을 함께 보낸다. 쪽당 화면 3,000토큰에 글 1,500토큰을 더했다.
PDF_PAGE_TOKENS = 4_500


class DailyBudget(BaseModel):
    limit_usd: float
    spent_usd: float
    reserved_usd: float
    remaining_usd: float
    status: Literal["ok", "warning", "exhausted"]


class BudgetExceeded(RuntimeError):
    """모델에 보내기 전 보류. 외부 오류 본문이나 입력을 포함하지 않는다."""

    def __init__(self, code: str, alert: BudgetAlert | None = None, *, day: date | None = None):
        super().__init__(code)
        self.alert = alert
        self.day = day


def _media_tokens(block) -> int | None:
    """사진이나 파일이면 미리 잡을 토큰. 글이면 None이다."""
    if not isinstance(block, dict):
        return None
    if (kind := block.get("type")) in ("image", "image_url", "input_image"):
        nested = block.get("image_url")
        detail = nested.get("detail") if isinstance(nested, dict) else block.get("detail")
        return IMAGE_TOKENS.get(detail, IMAGE_TOKENS_UNSET)
    if kind in ("file", "input_file"):
        # 쪽수는 제공자에게 보내지 않는 extras에 있다. 모르면 받을 수 있는 최대로 잡는다.
        pages = (block.get("extras") or {}).get("pages")
        return PDF_PAGE_TOKENS * (pages if type(pages) is int and pages > 0 else MAX_PDF_PAGES)
    return None


def _split_media(content):
    """Base64를 글자 수로 세면 사진 한 장도 한도를 넘는다. 바이트를 빼고 정해 둔 토큰을 잡는다."""
    if not isinstance(content, list):
        return content, 0
    sizes = [_media_tokens(block) for block in content]
    if all(size is None for size in sizes):
        return content, 0
    texts = [
        block if size is None else {"type": block["type"]}
        for block, size in zip(content, sizes, strict=True)
    ]
    return texts, sum(size or 0 for size in sizes)


def content_tokens(content: list) -> int:
    """estimate가 메시지 내용에 잡는 입력 토큰. 한 요청에 붙일 양도 같은 기준으로 고른다."""
    texts, media = _split_media(content)
    return len(json.dumps(texts, ensure_ascii=False).encode()) + media


def estimate(messages, options: dict, max_tokens: int, rates: Price) -> int:
    """텍스트·이력·도구 정의의 UTF-8 바이트 수에 프레임 여유와 최대 출력을 합산한다."""
    data = []
    media = 0
    for message in messages:
        content, size = _split_media(message.content)
        if size:
            message = message.model_copy(update={"content": content})
            media += size
        data.append(message.model_dump(mode="json"))
    payload = json.dumps([data, options], ensure_ascii=False, default=str)
    inputs = len(payload.encode()) + 256 + 32 * len(messages) + media
    return rates.reserve(inputs, max_tokens)


def _now() -> datetime:
    return datetime.now(KST)


def _epoch_us(value: datetime) -> int:
    # 같은 초에 다른 예약이 생겨도 유효한 영수증을 조기 삭제하지 않는다.
    return (value - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


@contextmanager
def _transaction(path: Path, *, final_read: bool = False):
    # 같은 호스트의 API와 배치 프로세스가 잔액 조회부터 변경까지 한 잠금을 공유한다.
    try:
        if final_read:
            # 마지막 권한 확인 뒤에는 원장 초기화·쓰기 잠금 대기 없이 한 시점만 읽는다.
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                db.execute("BEGIN")
                yield db
            return
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS spend (bucket TEXT PRIMARY KEY, "
                "amount INTEGER NOT NULL CHECK(amount >= 0), touched INTEGER NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS spend_age ON spend(touched)")
            # 긴 실행 중에는 마지막 정산이 72시간을 넘겨도 같은 실행의 비용을 이어 쓴다.
            db.execute(
                "CREATE TABLE IF NOT EXISTS plan_runs (bucket TEXT PRIMARY KEY, "
                "owner BLOB NOT NULL, expires INTEGER NOT NULL, calls INTEGER NOT NULL, "
                "deep INTEGER NOT NULL, tokens INTEGER NOT NULL, cost INTEGER NOT NULL, "
                "other_calls INTEGER NOT NULL, other_deep INTEGER NOT NULL, other_tokens INTEGER NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS plan_expiry ON plan_runs(expires)")
            # 기존 spend는 예약 포함 합계다. 구버전 장부의 금액은 그대로 보존한다.
            db.execute(
                "CREATE TABLE IF NOT EXISTS daily_holds (bucket TEXT PRIMARY KEY "
                "REFERENCES spend(bucket) ON DELETE CASCADE, amount INTEGER NOT NULL CHECK(amount >= 0))"
            )
            # 미결은 합계와 별개로 원 시도에 귀속한다. 이전 버전의 합계에서 대응 관계를 추측하지 않는다.
            db.execute(
                "CREATE TABLE IF NOT EXISTS open_reservations (attempt TEXT PRIMARY KEY, "
                "day TEXT NOT NULL, amount INTEGER NOT NULL, pending INTEGER NOT NULL DEFAULT 0, "
                "subject TEXT, region TEXT, model TEXT, unrecorded_retry INTEGER)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS reservation_buckets (attempt TEXT NOT NULL "
                "REFERENCES open_reservations(attempt) ON DELETE CASCADE, "
                "bucket TEXT NOT NULL REFERENCES spend(bucket), held INTEGER NOT NULL, "
                "PRIMARY KEY (attempt, bucket))"
            )
            # 기존 미결 행의 스키마는 그대로 둔다. 시작권은 원 예약 종료와 함께 지운다.
            db.execute(
                "CREATE TABLE IF NOT EXISTS reservation_starts (attempt TEXT PRIMARY KEY "
                "REFERENCES open_reservations(attempt) ON DELETE CASCADE)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS reserved_bucket ON reservation_buckets(bucket)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS settled_receipts (receipt TEXT PRIMARY KEY, "
                "attempt TEXT NOT NULL UNIQUE, amount INTEGER NOT NULL, retain_until_us INTEGER NOT NULL)"
            )
            yield db
    except (OSError, sqlite3.Error, OverflowError) as exc:
        raise BudgetExceeded("ledger_unavailable") from exc


def _balance(db: sqlite3.Connection, bucket: str) -> tuple[int, int]:
    return db.execute(
        "SELECT spend.amount, coalesce(daily_holds.amount, 0) FROM spend "
        "LEFT JOIN daily_holds USING(bucket) WHERE bucket=?",
        (bucket,),
    ).fetchone() or (0, 0)


_ADD_SPEND = (
    "INSERT INTO spend VALUES (?, ?, ?) ON CONFLICT(bucket) DO UPDATE SET "
    "amount=amount+excluded.amount, touched=excluded.touched"
)
_ADD_HOLD = (
    "INSERT INTO daily_holds VALUES (?, ?) ON CONFLICT(bucket) DO UPDATE SET "
    "amount=amount+excluded.amount"
)


def check_budget_ledger(path: Path) -> None:
    """한도나 실제 잔액과 무관하게 예약·정산 테이블의 쓰기 가능 여부를 확인한다."""
    bucket = f"probe:{uuid4().hex}"
    with _transaction(path) as db:
        db.execute(_ADD_SPEND, (bucket, 1, int(_now().timestamp())))
        db.execute(_ADD_HOLD, (bucket, 1))
        if _balance(db, bucket) != (1, 1):
            raise BudgetExceeded("ledger_unavailable")
        db.rollback()


@dataclass(frozen=True)
class DailyLimit:
    """원장에는 가명만 전달한다. 기존 서버·키 버킷 이름은 변경하지 않는다."""

    scope: Literal["server", "background", "key", "user"]
    limit: int
    pseudonym: UUID | None = field(default=None, repr=False)

    def bucket(self, day: date) -> str:
        if self.scope == "server":
            return f"daily:{day}"
        if self.scope == "background":
            return f"background:{day}"
        if self.pseudonym is None:
            raise BudgetExceeded("policy_unavailable")
        return f"{self.scope}_daily:{day}:{self.pseudonym.hex}"


def _status(spent: int, limit: int) -> Literal["ok", "warning", "exhausted"]:
    if spent >= limit:
        return "exhausted"
    return "warning" if spent * 5 >= limit * 4 else "ok"


def read_daily_budgets(path: Path, caps: Iterable[DailyLimit]) -> dict[DailyLimit, DailyBudget]:
    result = {}
    with _transaction(path) as db:
        day = _now().date()
        for cap in caps:
            # 재발급한 키가 같은 잔액과 한도를 쓰면 이 트랜잭션에서 한 번만 읽는다.
            if cap in result:
                continue
            limit = cap.limit
            amount, held = _balance(db, cap.bucket(day))
            result[cap] = DailyBudget(
                limit_usd=limit / NANO,
                spent_usd=(amount - held) / NANO,
                reserved_usd=held / NANO,
                remaining_usd=max(0, limit - amount) / NANO,
                status=_status(amount - held, limit),
            )
    return result


def _check_limit(
    db: sqlite3.Connection, bucket: str, limit: int, delta: int, cap: DailyLimit | None, day: date
) -> None:
    total, held = _balance(db, bucket)
    if total + delta <= limit:
        return
    alert = None
    if cap is not None and cap.scope != "background":
        alert = BudgetAlert(
            scope=cap.scope, status="exhausted" if total - held >= limit else "insufficient"
        )
    raise BudgetExceeded(bucket.split(":")[0], alert, day=day)


def _run_cap(db: sqlite3.Connection, bucket: str, limit: int | None) -> int | None:
    # 일반 호출도 같은 실행에서 이미 확정한 혼합 한도의 잔액만 사용할 수 있다.
    row = db.execute("SELECT cost FROM plan_runs WHERE bucket=?", (bucket,)).fetchone()
    if row is None:
        return limit
    return row[0] if limit is None else min(limit, row[0])


@dataclass(frozen=True)
class Reservation:
    path: Path
    buckets: tuple[str, ...]
    amount: int
    day: date
    daily_limits: dict[str, DailyLimit]
    attempt_id: UUID = field(repr=False)

    run_limit: int | None = None
    started: bool = False

    def _owns(self, db: sqlite3.Connection) -> bool:
        row = db.execute(
            "SELECT day, amount, reservation_starts.attempt IS NOT NULL "
            "FROM open_reservations LEFT JOIN reservation_starts USING(attempt) "
            "WHERE attempt=? AND pending=0",
            (self.attempt_id.hex,),
        ).fetchone()
        return row == (self.day.isoformat(), self.amount, self.started)

    @classmethod
    def reserve(
        cls,
        path: Path,
        run_id: UUID,
        amount: int,
        *,
        run_limit: int | None,
        background: bool,
        daily: list[DailyLimit],
        previous: "Reservation | None" = None,
        starting: bool = False,
        _db: sqlite3.Connection | None = None,
    ) -> "Reservation":
        if type(amount) is not int or amount <= 0:
            raise BudgetExceeded("invalid_estimate")
        # 혼합 계획의 시도 연결은 원 예약과 함께 커밋하거나 함께 되돌린다.
        with _transaction(path) if _db is None else nullcontext(_db) as db:
            now = _now()
            day = now.date()
            stamp = int(now.timestamp())
            if previous is None:
                db.execute(
                    "DELETE FROM settled_receipts WHERE retain_until_us <= ?", (_epoch_us(now),)
                )
                db.execute(
                    "DELETE FROM spend WHERE touched < ? AND NOT EXISTS "
                    "(SELECT 1 FROM reservation_buckets WHERE bucket=spend.bucket) "
                    "AND NOT EXISTS (SELECT 1 FROM plan_runs WHERE bucket=spend.bucket AND expires>?) "
                    # 구버전이 이미 보류한 일별 합계를 임의로 풀거나 새 시도에 넘기지 않는다.
                    "AND NOT EXISTS (SELECT 1 FROM daily_holds WHERE bucket=spend.bucket AND amount>0)",
                    (stamp - 72 * 3600, _epoch_us(now)),
                )
            # 기존 원장처럼 한도 설정 전에도 활성 실행의 서버 총액을 남긴다.
            run_bucket = f"run:{run_id}"
            if previous is not None:
                if (
                    not starting
                    or previous.started
                    or previous.path != path
                    or not previous._owns(db)
                ):
                    raise BudgetExceeded("reservation_mismatch")
                if run_bucket not in previous.buckets or background != (
                    f"background:{previous.day}" in previous.buckets
                ):
                    raise BudgetExceeded("reservation_mismatch")
                # 이전 위임은 한도 증액으로 확대하지 않는다.
                if previous.run_limit is not None:
                    if run_limit is None:
                        raise BudgetExceeded("policy_unavailable")
                    run_limit = min(previous.run_limit, run_limit)
                old = previous.daily_limits
                if not old.keys() <= {cap.bucket(previous.day) for cap in daily}:
                    raise BudgetExceeded("policy_unavailable")
                daily = [
                    replace(cap, limit=min(cap.limit, old[cap.bucket(previous.day)].limit))
                    if cap.bucket(previous.day) in old
                    else cap
                    for cap in daily
                ]
            checks = {run_bucket: _run_cap(db, run_bucket, run_limit), f"daily:{day}": None}
            daily_limits = {cap.bucket(day): cap for cap in daily}
            checks.update({bucket: cap.limit for bucket, cap in daily_limits.items()})
            if background:
                # 실행 한도만 켠 경우에도 기존 백그라운드 누적액을 유지한다.
                checks.setdefault(f"background:{day}", None)
            attempt_id = previous.attempt_id if previous else uuid4()
            result = cls(
                path, tuple(checks), amount, day, daily_limits, attempt_id, run_limit, starting
            )
            # 같은 예약의 몫만 빼고 다른 시도의 미결과 확정액을 모두 비교한다.
            for bucket, limit in checks.items():
                if limit is not None:
                    own = previous.amount if previous and bucket in previous.buckets else 0
                    _check_limit(db, bucket, limit, amount - own, daily_limits.get(bucket), day)
            if previous is None or (previous.day, previous.amount, previous.buckets) != (
                day,
                amount,
                result.buckets,
            ):
                if previous:
                    # 동일 트랜잭션이므로 이동 중 실패하면 옛 예약이 통째로 남는다.
                    _replace_hold(db, attempt_id.hex, previous.amount, 0)
                db.executemany(_ADD_SPEND, [(key, amount, stamp) for key in checks])
                db.executemany(_ADD_HOLD, [(key, amount) for key in checks if key != run_bucket])
                db.execute(
                    "INSERT INTO open_reservations(attempt, day, amount) VALUES (?, ?, ?)",
                    (attempt_id.hex, day.isoformat(), amount),
                )
                db.executemany(
                    "INSERT INTO reservation_buckets VALUES (?, ?, ?)",
                    [(attempt_id.hex, key, key != run_bucket) for key in checks],
                )
            if starting:
                db.execute("INSERT INTO reservation_starts VALUES (?)", (attempt_id.hex,))
        return result

    def check_dispatch(
        self,
        run_limit: int | None,
        daily: list[DailyLimit],
        *,
        final_read: bool = False,
        _db: sqlite3.Connection | None = None,
    ) -> "Reservation":
        """SDK 준비 중 하향된 한도와 다른 시도의 정산도 포함한다. 여기서는 이동하지 않는다."""
        with (
            _transaction(self.path, final_read=final_read)
            if _db is None
            else nullcontext(_db) as db
        ):
            if _now().date() != self.day:
                raise BudgetExceeded("period_changed")
            if not self.started or not self._owns(db):
                raise BudgetExceeded("reservation_mismatch")
            if self.run_limit is not None:
                if run_limit is None:
                    raise BudgetExceeded("policy_unavailable")
                run_limit = min(self.run_limit, run_limit)
            cap = _run_cap(db, self.buckets[0], run_limit)
            if cap is not None:
                _check_limit(db, self.buckets[0], cap, 0, None, self.day)
            latest = {cap.bucket(self.day): cap for cap in daily}
            if not self.daily_limits.keys() <= latest.keys():
                raise BudgetExceeded("policy_unavailable")
            for key, cap in latest.items():
                if key not in self.buckets:
                    raise BudgetExceeded("policy_unavailable")
                limit = min(cap.limit, self.daily_limits.get(key, cap).limit)
                _check_limit(db, key, limit, 0, cap, self.day)
                latest[key] = replace(cap, limit=limit)
        # 늦은 응답에서도 인계 당시의 경고 기준을 유지한다.
        return replace(self, daily_limits=latest, run_limit=run_limit)

    def confirm_balance(self) -> None:
        """권한 재확인 사이 다른 시도의 초과 정산이 있었으면 인계를 막는다."""
        self.check_dispatch(self.run_limit, list(self.daily_limits.values()), final_read=True)

    def settle(self, actual: int | None, usage: "KeyUsage | None" = None) -> list[BudgetAlert]:
        # 날짜가 넘어갔어도 예약한 날에 정산한다. 미확인 비용은 예약액을 유지한다.
        with _transaction(self.path) as db:
            # 키별 집계도 원 시도당 한 번만 허용한다. 미결 전환 뒤에는 별도 증빙이 필요하다.
            attempt = self.attempt_id.hex
            if not self._owns(db):
                return []
            if actual is None:
                if usage is None:
                    db.execute("UPDATE open_reservations SET pending=1 WHERE attempt=?", (attempt,))
                    return []
                if _record_pending(db, attempt, self.day, usage):
                    return []
            else:
                return self._settle_known(db, attempt, actual, usage)
        # 집계만 실패했다. 미결 전환을 커밋한 다음 기존 경고 경로에 알린다.
        raise BudgetExceeded("ledger_unavailable")

    def _settle_known(
        self, db: sqlite3.Connection, attempt: str, actual: int, usage: "KeyUsage | None"
    ) -> list[BudgetAlert]:
        alerts = []
        if usage is not None:
            usage.write(db, self.day)
        if type(actual) is not int or actual < 0:
            raise BudgetExceeded("invalid_estimate")
        for bucket, cap in self.daily_limits.items():
            # 백그라운드 예산은 관리자 화면에서만 보여 주고 업무 응답에 넣지 않는다.
            if not actual or cap.scope == "background":
                continue
            limit = cap.limit
            total, held = _balance(db, bucket)
            # 동시 요청의 미정산 예약은 경고 기준에서 제외한다. 같은 경계는 한 번만 알린다.
            before = total - held
            status = _status(before + actual, limit)
            if status != _status(before, limit):
                alerts.append(BudgetAlert(scope=cap.scope, status=status))
        _replace_hold(db, attempt, self.amount, actual)
        return alerts


def _record_pending(db: sqlite3.Connection, attempt: str, day: date, usage: "KeyUsage") -> bool:
    # 토큰과 금액 모두 미확인인 시도는 통계 쓰기만 실패해도 사후 대조할 수 있게 한다.
    unrecorded = None
    db.execute("SAVEPOINT meter")
    try:
        usage.write(db, day)
    except sqlite3.Error:
        if not usage.counts.missing or not db.in_transaction:
            raise
        db.execute("ROLLBACK TO meter")
        unrecorded = usage.counts.retries
    db.execute("RELEASE meter")
    db.execute(
        "UPDATE open_reservations SET pending=1, subject=?, region=?, model=?, unrecorded_retry=? "
        "WHERE attempt=?",
        (usage.subject.hex, usage.region, usage.model, unrecorded, attempt),
    )
    return unrecorded is None


def _replace_hold(db: sqlite3.Connection, attempt: str, amount: int, actual: int) -> None:
    # 귀속은 원장에서만 읽는다. 정산 요청이 대상·날짜·한도를 바꿀 수 없다.
    buckets = dict(
        db.execute("SELECT bucket, held FROM reservation_buckets WHERE attempt=?", (attempt,))
    )
    held_buckets = [key for key, held in buckets.items() if held]
    if not buckets:
        raise BudgetExceeded("ledger_unavailable")
    holds = db.executemany(
        "UPDATE daily_holds SET amount=amount-? WHERE bucket=?",
        [(amount, key) for key in held_buckets],
    )
    spend = db.executemany(
        "UPDATE spend SET amount=amount+? WHERE bucket=?",
        [(actual - amount, key) for key in buckets],
    )
    if holds.rowcount != len(held_buckets) or spend.rowcount != len(buckets):
        raise BudgetExceeded("ledger_unavailable")
    db.execute("DELETE FROM open_reservations WHERE attempt=?", (attempt,))


@dataclass(frozen=True, repr=False)
class VerifiedCharge:
    """원 업체·계정·모델·단건 청구를 검증한 서버 전용 결과. 무과금도 같은 증빙이 필요하다."""

    attempt_id: UUID
    receipt_id: UUID
    amount_nano: int
    retain_until: datetime
    settle_until: datetime

    def valid_for(self, attempt_id: UUID, now: datetime) -> bool:
        return (
            self.attempt_id == attempt_id
            and isinstance(self.receipt_id, UUID)
            and type(self.amount_nano) is int
            and 0 <= self.amount_nano <= 2**63 - 1
            and all(
                isinstance(end, datetime) and end.utcoffset() is not None and now < end
                for end in (self.retain_until, self.settle_until)
            )
        )


def reconcile_charge(
    path: Path, attempt_id: UUID, lookup: Callable[[UUID], VerifiedCharge | None]
) -> bool:
    """신뢰된 로컬 증빙만 잠금 안에서 대조한다. 외부 조회나 모델 호출은 하지 않는다."""
    from .key_usage import correct_cost

    with _transaction(path) as db:
        attempt = attempt_id.hex
        row = db.execute(
            "SELECT day, amount, subject, region, model, unrecorded_retry FROM open_reservations "
            "WHERE attempt=? AND pending=1",
            (attempt,),
        ).fetchone()
        if row is None:
            return False
        charge = lookup(attempt_id)
        if not isinstance(charge, VerifiedCharge) or not charge.valid_for(attempt_id, _now()):
            return False
        day, amount, subject, region, model, unrecorded = row
        actual = charge.amount_nano
        added = db.execute(
            "INSERT INTO settled_receipts VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (charge.receipt_id.hex, attempt, actual, _epoch_us(charge.retain_until)),
        )
        if not added.rowcount:
            return False
        if subject is not None:
            correct_cost(db, date.fromisoformat(day), subject, region, model, actual, unrecorded)
        _replace_hold(db, attempt, amount, actual)
        return True
