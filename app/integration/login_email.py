"""계정 모니터링용 이메일. 로그인 제공자가 확인한 마지막 주소만 키 수명 동안 보관한다."""

import asyncio
import hashlib
import re
from collections.abc import Iterable
from datetime import UTC

import sqlalchemy as sa
from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from app.core.developer_keys import LIFETIME, IssuedKey, session_owner
from app.runtime.checkpoint import RuntimeStore, Storage

PREFIX = "login_email_v1"


def _key(owner: str) -> str:
    return hashlib.sha256(owner.encode()).hexdigest()


def verified_email(claims: dict) -> str | None:
    verified = claims.get("email_verified")
    email = claims.get("email")
    if verified is not True and verified != "true":
        return None
    if (
        not isinstance(email, str)
        or len(email) > 254
        or not email.isprintable()
        or not re.fullmatch(r"[^@\s]+@[^@\s]+", email)
    ):
        return None
    return email


async def remember_email(
    storage: Storage | None, engine: sa.Engine, issued: IssuedKey, email: str | None
) -> None:
    if not email or not storage or not isinstance(storage.store, RuntimeStore):
        return
    owner = issued.developer
    # SQLite 기반 시험은 시각의 UTC 정보를 생략한다.
    expires_at = issued.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    try:
        async with (
            asyncio.timeout(2),
            storage.store.conn.connection() as conn,
            conn.transaction(),
        ):
            # 탈퇴와 같은 잠금 안에서 발급 키를 재확인한다. 늦게 끝난 로그인은
            # 이미 지운 계정의 주소를 되살리거나 더 최근에 확인된 주소를 덮을 수 없다.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (owner,))
            if await asyncio.to_thread(session_owner, engine, issued.id) != owner:
                return
            await conn.execute(
                """INSERT INTO runtime.store AS prior (prefix,key,value,ttl_minutes,expires_at)
                   VALUES (%s,%s,%s,%s,%s)
                   ON CONFLICT (prefix,key) DO UPDATE
                     SET value=excluded.value, updated_at=now(),
                         ttl_minutes=excluded.ttl_minutes, expires_at=excluded.expires_at
                   WHERE prior.expires_at < excluded.expires_at""",
                (
                    PREFIX,
                    _key(owner),
                    Jsonb({"email": email}),
                    int(LIFETIME.total_seconds() // 60),
                    expires_at,
                ),
            )
    except (DatabaseError, PoolTimeout, TimeoutError, sa.exc.SQLAlchemyError):
        # 관리 화면의 부가 정보 장애로 로그인을 실패시키거나 상세 오류에 주소를 남기지 않는다.
        return


async def load_emails(storage: Storage | None, owners: Iterable[str]) -> dict[str, str]:
    """활성 계정의 주소를 한 번에 읽는다. 대시보드 조회로 만료 기한을 연장하지 않는다."""
    if not storage or not isinstance(storage.store, RuntimeStore):
        return {}
    names = {_key(owner): owner for owner in owners}
    if not names:
        return {}
    async with storage.store.conn.connection() as conn:
        rows = await conn.execute(
            """SELECT key,value->>'email' AS email FROM runtime.store
               WHERE prefix=%s AND key=ANY(%s) AND expires_at>now()""",
            (PREFIX, list(names)),
        )
        return {names[row["key"]]: row["email"] async for row in rows if row["email"]}


async def forget_email(conn: AsyncConnection, owner: str) -> None:
    await conn.execute(
        "DELETE FROM runtime.store WHERE prefix=%s AND key=%s", (PREFIX, _key(owner))
    )
