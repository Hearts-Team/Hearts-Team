"""공용 개발 서버의 개인 API 키. 발급 응답 외에는 원문을 보관하지 않는다."""

import hashlib
import re
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .budget import BudgetExceeded, DailyBudget
from .key_usage import RETENTION_DAYS, Counts, UsageReport, UsageTotals, usage_id
from .quota import QuotaSubject

LIFETIME = timedelta(days=30)
MAX_ACTIVE_KEYS = 5
keys = sa.Table(
    "developer_keys",
    sa.MetaData(),
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("owner", sa.String(128), nullable=False, index=True),
    sa.Column("digest", sa.String(64), unique=True, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("last_used_at", sa.DateTime(timezone=True)),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
)
public_fields = (
    keys.c.id,
    keys.c.owner.label("developer"),
    keys.c.created_at,
    keys.c.expires_at,
    keys.c.last_used_at,
    keys.c.revoked_at,
)


class KeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    developer: str = Field(min_length=1, max_length=40, pattern=r"^[가-힣A-Za-z0-9_-]+$")


class KeyInfo(BaseModel):
    id: UUID
    developer: str
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class IssuedKey(KeyInfo):
    api_key: str


class UsagePeriod(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(
        default=RETENTION_DAYS,
        ge=1,
        le=RETENTION_DAYS,
        description="한국 시간으로 오늘을 포함한 최근 일수",
    )


class KeySummary(BaseModel):
    id: UUID
    developer: str
    usage: UsageTotals
    daily_budget: DailyBudget | None = Field(default=None, exclude_if=lambda v: v is None)


class TeamUsage(UsageReport):
    keys: list[KeySummary]


def generate_key() -> str:
    return "hearts_dev_" + secrets.token_urlsafe(32)


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def active():
    return sa.and_(keys.c.revoked_at.is_(None), keys.c.expires_at > sa.func.now())


def authenticate(engine: sa.Engine, headers: list[str]) -> sa.Row[tuple[UUID, str]] | None:
    if len(headers) != 1 or not re.fullmatch(r"hearts_dev_[A-Za-z0-9_-]{43}", headers[0]):
        return None
    # 검증과 사용 시각 갱신을 같은 문장에서 수행한다. 폐기된 키는 캐시하지 않는다.
    with engine.begin() as conn:
        return conn.execute(
            keys.update()
            .where(keys.c.digest == digest(headers[0]), active())
            .values(last_used_at=sa.func.now())
            .returning(keys.c.id, keys.c.owner)
        ).one_or_none()


def session_owner(engine: sa.Engine, key_id: UUID) -> str | None:
    # 같은 소유자의 다른 활성 키가 있어도 로그인에 사용한 키만 검사한다.
    with engine.connect() as conn:
        return conn.scalar(sa.select(keys.c.owner).where(keys.c.id == key_id, active()))


def _report(
    request: Request, days: int, subject: UUID | None
) -> tuple[UsageReport, dict[UUID, Counts]]:
    try:
        return request.state.storage.usage.report(days, subject)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "사용량 저장소에 연결할 수 없습니다.") from None


def _budgets(
    request: Request, subjects: list[QuotaSubject | None]
) -> dict[QuotaSubject | None, DailyBudget]:
    try:
        return request.state.storage.quotas.daily_budgets(subjects)
    except BudgetExceeded:
        raise HTTPException(503, "예산 저장소에 연결할 수 없습니다.") from None


def personal_usage(request: Request, period: Annotated[UsagePeriod, Query()]) -> UsageReport:
    """같은 키로 시작한 웹·API 실행의 모델별 합계. 토큰 수는 확인된 수량이며
    missing_usage_requests는 사용량이 누락된 횟수입니다. 단가나 사용량이 불확실하면
    estimated_cost_usd는 null이고 known_cost_usd는 계산 가능한 금액만 합산합니다.
    """
    subject = getattr(request.state, "usage_key_id", None)
    if subject is None:
        raise HTTPException(403, "개인 API 키로 로그인해 주세요.")
    report, _ = _report(request, period.days, subject)
    key = QuotaSubject.key(subject)
    report.daily_budget = _budgets(request, [key]).get(key)
    return report


def install_key_management(app: FastAPI, engine: sa.Engine) -> None:
    def require_admin(request: Request) -> None:
        if not request.state.can_manage_keys:
            raise HTTPException(403, "API 키 관리 권한이 필요합니다.")

    router = APIRouter(
        prefix="/developer/keys", tags=["Developer keys"], dependencies=[Depends(require_admin)]
    )

    @router.get("")
    def list_keys(
        request: Request,
        usage_days: Annotated[int | None, Query(ge=1, le=RETENTION_DAYS)] = None,
    ) -> list[KeyInfo] | TeamUsage:
        with engine.connect() as conn:
            rows = conn.execute(sa.select(*public_fields).order_by(keys.c.created_at.desc()))
            items = [KeyInfo.model_validate(row) for row in rows.mappings()]
        if usage_days is None:
            return items
        report, amounts = _report(request, usage_days, None)
        subjects = {item.id: QuotaSubject.key(usage_id(item.id)) for item in items}
        budgets = _budgets(request, [None, *subjects.values()])
        report.daily_budget = budgets.get(None)
        # 이름이 같거나 재발급된 키도 서로 다른 행이다. 소유자 정보는 조회할 때만 합친다.
        summaries = [
            KeySummary(
                id=item.id,
                developer=item.developer,
                usage=amounts.get(subjects[item.id].id, Counts()).totals(),
                daily_budget=budgets.get(subjects[item.id]),
            )
            for item in items
        ]
        return TeamUsage(
            **report.model_dump(),
            keys=sorted(summaries, key=lambda row: row.usage.known_cost_usd, reverse=True),
        )

    @router.post("", status_code=201)
    def issue_key(body: KeyRequest) -> IssuedKey:
        owner = body.developer
        token = generate_key()
        with engine.begin() as conn:
            # 한 계정에서 동시에 발급해도 활성 키 한도를 넘지 않는다.
            if engine.dialect.name == "postgresql":
                conn.execute(sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(owner))))
            count = conn.scalar(
                sa.select(sa.func.count()).select_from(keys).where(keys.c.owner == owner, active())
            )
            if count >= MAX_ACTIVE_KEYS:
                raise HTTPException(
                    409, f"활성 키가 {MAX_ACTIVE_KEYS}개입니다. 사용하지 않는 키를 폐기하세요."
                )
            now = datetime.now(UTC)
            row = (
                conn.execute(
                    keys.insert()
                    .values(
                        id=uuid4(),
                        owner=owner,
                        digest=digest(token),
                        created_at=now,
                        expires_at=now + LIFETIME,
                    )
                    .returning(*public_fields)
                )
                .mappings()
                .one()
            )
            return IssuedKey(api_key=token, **row)

    @router.delete("/{key_id}", status_code=204)
    def revoke_key(key_id: UUID):
        with engine.begin() as conn:
            result = conn.execute(
                keys.update()
                .where(
                    keys.c.id == key_id,
                    keys.c.revoked_at.is_(None),
                )
                .values(revoked_at=sa.func.now())
            )
            if not result.rowcount:
                raise HTTPException(404, "폐기할 수 있는 키가 없습니다.")

    app.include_router(router)
