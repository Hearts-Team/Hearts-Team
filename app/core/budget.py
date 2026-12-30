"""비용 원장. 한 호출에 적용되는 모든 한도를 한 트랜잭션에서 예약한다."""

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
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

    def __init__(self, code: str, alert: BudgetAlert | None = None):
        super().__init__(code)
        self.alert = alert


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


@dataclass(frozen=True)
class Reservation:
    path: Path
    buckets: tuple[str, ...]
    amount: int
    day: date
    daily_limits: dict[str, DailyLimit]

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
    ) -> "Reservation":
        if type(amount) is not int or amount <= 0:
            raise BudgetExceeded("invalid_estimate")
        with _transaction(path) as db:
            now = _now()
            day = now.date()
            stamp = int(now.timestamp())
            db.execute("DELETE FROM spend WHERE touched < ?", (stamp - 72 * 3600,))
            # 기존 원장처럼 한도 설정 전에도 활성 실행의 서버 총액을 남긴다.
            checks = {f"run:{run_id}": run_limit, f"daily:{day}": None}
            daily_limits = {cap.bucket(day): cap for cap in daily}
            checks.update({bucket: cap.limit for bucket, cap in daily_limits.items()})
            if background:
                # 실행 한도만 켠 경우에도 기존 백그라운드 누적액을 유지한다.
                checks.setdefault(f"background:{day}", None)
            for bucket, limit in checks.items():
                total, held = _balance(db, bucket)
                if limit is not None and total + amount > limit:
                    alert = None
                    cap = daily_limits.get(bucket)
                    if cap is not None and cap.scope != "background":
                        alert = BudgetAlert(
                            scope=cap.scope,
                            status="exhausted" if total - held >= limit else "insufficient",
                        )
                    raise BudgetExceeded(bucket.split(":")[0], alert)
                db.execute(_ADD_SPEND, (bucket, amount, stamp))
            db.executemany(_ADD_HOLD, [(bucket, amount) for bucket in daily_limits])
        return cls(path, tuple(checks), amount, day, daily_limits)

    def settle(self, actual: int | None, usage: "KeyUsage | None" = None) -> list[BudgetAlert]:
        # 날짜가 넘어갔어도 예약한 날에 정산한다. 미확인 비용은 예약액을 유지한다.
        alerts = []
        with _transaction(self.path) as db:
            if usage is not None:
                usage.write(db, self.day)
            if actual is None:
                return []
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
            holds = db.executemany(
                "UPDATE daily_holds SET amount=amount-? WHERE bucket=?",
                [(self.amount, key) for key in self.daily_limits],
            )
            spend = db.executemany(
                "UPDATE spend SET amount=amount+? WHERE bucket=?",
                [(actual - self.amount, key) for key in self.buckets],
            )
            if holds.rowcount != len(self.daily_limits) or spend.rowcount != len(self.buckets):
                raise BudgetExceeded("ledger_unavailable")
        return alerts
