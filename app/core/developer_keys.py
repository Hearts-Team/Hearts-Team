"""공용 개발 서버의 개인 API 키. 발급 응답 외에는 원문을 보관하지 않는다."""

import hashlib
import re
import secrets
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4, uuid5

import sqlalchemy as sa
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .budget import BudgetExceeded, DailyBudget
from .key_usage import RETENTION_DAYS, Counts, UsageReport, UsageTotals, usage_id
from .quota import BudgetTarget, QuotaSubject

LIFETIME = timedelta(days=30)
MAX_ACTIVE_KEYS = 5
PEOPLE = UUID("5b0c2f5e-7c55-4c0e-8a86-0f3a4d0b9e71")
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
    api_key: str = Field(repr=False)


class UsagePeriod(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(
        default=RETENTION_DAYS,
        ge=1,
        le=RETENTION_DAYS,
        description="한국 시간으로 오늘을 포함한 최근 일수",
    )


class DashboardKeyUsage(BaseModel):
    usage: UsageTotals
    daily_budget: DailyBudget | None = Field(default=None, exclude_if=lambda v: v is None)


class KeySummary(DashboardKeyUsage):
    id: UUID | Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")]
    developer: str


class _UsageWithBudgets(UsageReport):
    background_daily_budget: DailyBudget | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class TeamUsage(_UsageWithBudgets):
    keys: list[KeySummary]


class DashboardUsage(_UsageWithBudgets):
    keys: list[DashboardKeyUsage]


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


class KeyPeople:
    """키의 집계 가명으로 주인의 예산용 가명을 찾는다. 폐기·만료된 키도 같은 주인으로 본다."""

    def __init__(self, engine: sa.Engine):
        self._engine = engine
        self._people: dict[UUID, UUID] = {}

    def __call__(self, usage_key_id: UUID) -> UUID | None:
        # 키의 주인은 바뀌지 않으므로 처음 보는 키일 때만 DB를 읽는다.
        if usage_key_id not in self._people:
            with self._engine.connect() as conn:
                rows = conn.execute(sa.select(keys.c.id, keys.c.owner)).all()
            self._people = {usage_id(key): uuid5(PEOPLE, owner) for key, owner in rows}
        return self._people.get(usage_key_id)


def _report(
    request: Request, days: int, subject: UUID | None
) -> tuple[UsageReport, dict[UUID, Counts]]:
    try:
        return request.state.storage.usage.report(days, subject)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "사용량 저장소에 연결할 수 없습니다.") from None


def _budgets(request: Request, subjects: list[BudgetTarget]) -> dict[BudgetTarget, DailyBudget]:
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


def _usage_by_key(
    request: Request, days: int, key_ids: Iterable[UUID], *, include_budgets: bool
) -> tuple[_UsageWithBudgets, dict[UUID, DashboardKeyUsage]]:
    report, amounts = _report(request, days, None)
    subjects = {key_id: QuotaSubject.key(usage_id(key_id)) for key_id in key_ids}
    budgets = {}
    if include_budgets:
        budgets = _budgets(request, [None, "background", *subjects.values()])
    summary = _UsageWithBudgets(
        **report.model_dump(exclude={"daily_budget"}),
        daily_budget=budgets.get(None),
        background_daily_budget=budgets.get("background"),
    )
    rows = {
        key_id: DashboardKeyUsage(
            usage=amounts.get(subject.id, Counts()).totals(),
            daily_budget=budgets.get(subject),
        )
        for key_id, subject in subjects.items()
    }
    return summary, rows


def _team_usage(request: Request, engine: sa.Engine, days: int) -> TeamUsage:
    # 폐기·만료된 키도 기간 내 사용량에 포함한다.
    with engine.connect() as conn:
        owners = dict(
            conn.execute(
                sa.select(keys.c.id, keys.c.owner).order_by(keys.c.created_at.desc())
            ).all()
        )
    # 팀 사용량 읽기 권한은 서버·타인 예산에 대한 조회 권한을 포함하지 않는다.
    admin = request.state.can_manage_keys
    report, rows = _usage_by_key(request, days, owners, include_budgets=admin)
    summaries = [
        KeySummary(
            id=key_id if admin else key_id.hex[:8],
            developer=owners[key_id],
            usage=row.usage,
            daily_budget=row.daily_budget,
        )
        for key_id, row in rows.items()
    ]
    return TeamUsage(
        **report.model_dump(),
        keys=sorted(summaries, key=lambda row: row.usage.known_cost_usd, reverse=True),
    )


def install_team_usage(app: FastAPI, engine: sa.Engine) -> None:
    # 웹 전용이다. /api와 공유하는 실행 라우터에 등록하지 않는다.
    @app.get("/runs/dashboard/usage", include_in_schema=False)
    def dashboard_usage(
        request: Request, response: Response, period: Annotated[UsagePeriod, Query()]
    ) -> DashboardUsage:
        if getattr(request.state, "can_view_dashboard", False) is not True:
            raise HTTPException(403, "대시보드 조회 권한이 필요합니다.")
        response.headers["Cache-Control"] = "no-store"
        # 집계에 필요한 키 ID는 서버 안에서만 쓰고, 이름은 조회하지 않는다.
        # 대시보드는 응답 배열에서 비용순으로 번호만 붙인다.
        with engine.connect() as conn:
            ids = conn.scalars(sa.select(keys.c.id).order_by(keys.c.created_at.desc())).all()
        report, rows = _usage_by_key(request, period.days, ids, include_budgets=True)
        return DashboardUsage(
            **report.model_dump(),
            keys=sorted(rows.values(), key=lambda row: row.usage.known_cost_usd, reverse=True),
        )

    @app.get("/runs/usage/team", include_in_schema=False)
    def team_usage(request: Request, period: Annotated[UsagePeriod, Query()]) -> TeamUsage:
        if not request.state.can_view_team_usage:
            raise HTTPException(403, "팀 사용량 조회 권한이 필요합니다.")
        return _team_usage(request, engine, period.days)


class KeyLimit(Exception):
    """활성 키 한도에 닿았다."""


def issue(engine: sa.Engine, owner: str, *, replace_oldest: bool = False) -> IssuedKey:
    """소유자에게 새 키를 발급한다. replace_oldest면 한도에서 가장 오래된 활성 키를 폐기한다."""
    token = generate_key()
    with engine.begin() as conn:
        # 한 계정에서 동시에 발급해도 활성 키 한도를 넘지 않는다.
        if engine.dialect.name == "postgresql":
            conn.execute(sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(owner))))
        count = conn.scalar(
            sa.select(sa.func.count()).select_from(keys).where(keys.c.owner == owner, active())
        )
        if count >= MAX_ACTIVE_KEYS:
            if not replace_oldest:
                raise KeyLimit
            oldest = conn.scalar(
                sa.select(keys.c.id)
                .where(keys.c.owner == owner, active())
                .order_by(keys.c.created_at)
                .limit(1)
            )
            conn.execute(keys.update().where(keys.c.id == oldest).values(revoked_at=sa.func.now()))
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
        if usage_days is not None:
            return _team_usage(request, engine, usage_days)
        with engine.connect() as conn:
            rows = conn.execute(sa.select(*public_fields).order_by(keys.c.created_at.desc()))
            return [KeyInfo.model_validate(row) for row in rows.mappings()]

    @router.post("", status_code=201)
    def issue_key(body: KeyRequest) -> IssuedKey:
        try:
            return issue(engine, body.developer)
        except KeyLimit:
            raise HTTPException(
                409, f"활성 키가 {MAX_ACTIVE_KEYS}개입니다. 사용하지 않는 키를 폐기하세요."
            ) from None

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
