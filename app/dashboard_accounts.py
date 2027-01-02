"""관리자 전용 계정 목록. 키 재발급과 앱·웹 전환으로 행이 늘어나지 않는다."""

import asyncio
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid5

import sqlalchemy as sa
from fastapi import FastAPI, HTTPException, Request
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from app.contracts import Scope
from app.core.developer_keys import active, keys
from app.core.key_usage import Counts, usage_id
from app.integration.login_email import load_emails
from app.runtime.account_activity import account_activity


def _roster(engine: sa.Engine):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(
                keys.c.owner,
                sa.func.min(keys.c.created_at).label("created"),
                sa.func.max(keys.c.last_used_at).label("used"),
                sa.func.count().filter(active()).label("valid"),
            ).group_by(keys.c.owner)
        ).all()


def _usage(engine: sa.Engine, storage, owner: str):
    # 발급 주체와 사용량은 서로 다른 DB의 가명으로 기록된다. 원본 키 ID는 보내지 않는다.
    with engine.connect() as conn:
        ids = conn.scalars(sa.select(keys.c.id).where(keys.c.owner == owner)).all()
    try:
        report, amounts = storage.usage.report(7)
    except (sqlite3.Error, OSError):
        return None
    counts = Counts()
    for key_id in ids:
        if amount := amounts.get(usage_id(key_id)):
            counts.add(amount)
    totals = counts.totals()
    return {
        "start_date": report.start_date,
        "end_date": report.end_date,
        "persistent": report.persistent,
        "requests": totals.requests,
        "tokens": totals.total_tokens,
        "known_cost_usd": totals.known_cost_usd,
        "unpriced_requests": totals.unpriced_requests,
        "missing_usage_requests": totals.missing_usage_requests,
    }


def _utc(value: datetime | None):
    # SQLite 테스트 DB는 UTC 시각의 시간대 정보를 생략한다.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def install_accounts(app: FastAPI, engine: sa.Engine, scope_for: Callable[[str, str], Scope]):
    @app.get("/runs/dashboard/accounts", include_in_schema=False)
    async def accounts(request: Request, account: str | None = None):
        if getattr(request.state, "can_view_dashboard", False) is not True:
            raise HTTPException(403, "대시보드 조회 권한이 필요합니다.")
        rows = await asyncio.to_thread(_roster, engine)
        scopes = {r.owner: (scope_for("api", r.owner), scope_for("session", r.owner)) for r in rows}
        # 대시보드에서만 쓰는 가명. 사용자·키 ID나 로그인 소유자 이름은 노출하지 않는다.
        ids = {
            name: uuid5(pair[0].user_id, "iris.dashboard.v1").hex for name, pair in scopes.items()
        }
        if account is not None:
            # 상세를 열 때만 동의한 이력과 사용량을 읽는다. 자동 갱신은 목록만 요청한다.
            owner = next((name for name, token in ids.items() if token == account), None)
            if owner is None:
                raise HTTPException(404, "계정을 찾을 수 없습니다.")
            info = await account_activity(request, {owner: scopes[owner]}, history_owner=owner)
            return {
                "id": account,
                "recent": info[owner]["recent"],
                "history_available": info[owner]["history_available"],
                "usage": await asyncio.to_thread(_usage, engine, request.state.storage, owner),
            }

        try:
            emails = await load_emails(request.state.storage, [r.owner for r in rows if r.valid])
        except (DatabaseError, PoolTimeout, TimeoutError):
            # 주소 저장소 장애가 진행 중인 작업까지 가리지 않도록 한다.
            emails = None
        activity = await account_activity(request, scopes)
        accounts = []
        for row in rows:
            owner = row.owner
            social = re.fullmatch(r"(google|apple|kakao):[0-9a-f]{64}", owner)
            accounts.append(
                {
                    "id": ids[owner],
                    "provider": social[1] if social else "team",
                    "email": emails.get(owner) if emails and row.valid else None,
                    "created_at": _utc(row.created),
                    "last_used_at": _utc(row.used),
                    "has_access": bool(row.valid),
                    "current": activity[owner]["current"],
                }
            )
        return {"as_of": datetime.now(UTC), "accounts": accounts, "email_error": emails is None}
