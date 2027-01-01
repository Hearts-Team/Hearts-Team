"""외부 AI 전송 동의. 개선용 기록, 민감한 기억, 개별 작업 승인은 별개다."""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.contracts import Scope
from app.runtime.checkpoint import RuntimeStore

# 수신자·전송 범위가 바뀌면 공지와 함께 올린다. 이전 버전은 동의로 인정하지 않는다.
VERSION = 3
router = APIRouter(prefix="/runs", tags=["계정"])


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1)
    revision: int = Field(ge=0)
    agreed: StrictBool


class Consent(BaseModel):
    version: int = VERSION
    revision: int = 0
    agreed: StrictBool = False
    decided_at: AwareDatetime | None = None


def prefix(scope: Scope) -> str:
    return f"ai_consent.{scope.user_id}.{scope.assistant_id}"


def unavailable() -> HTTPException:
    return HTTPException(503, "외부 AI 전송 동의를 확인하지 못했어요. 다시 시도해 주세요.")


async def state(store, scope: Scope, choice: Choice | None = None) -> Consent:
    if not isinstance(store, RuntimeStore):
        raise unavailable()
    name = prefix(scope)
    try:
        async with store.conn.connection() as conn, conn.transaction():
            if choice is not None:
                # 최초 선택도 직렬화한다. 늦게 도착한 동의가 다른 기기의 철회를 덮지 않는다.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (name,))
            result = await conn.execute(
                "SELECT value FROM runtime.store WHERE prefix=%s AND key='choice'", (name,)
            )
            row = await result.fetchone()
            current = Consent.model_validate(row["value"]) if row else Consent()
            if current.version != VERSION:
                current = Consent(version=VERSION, revision=current.revision)
            if choice is None:
                return current
            if choice.version != VERSION:
                raise HTTPException(409, "전송 안내가 바뀌었어요. 앱을 업데이트해 주세요.")
            if current.decided_at and current.agreed == choice.agreed:
                return current
            if choice.agreed and choice.revision != current.revision:
                raise HTTPException(409, "다른 기기에서 선택이 바뀌었어요. 다시 확인해 주세요.")
            updated = Consent(
                version=VERSION,
                agreed=choice.agreed,
                revision=current.revision + 1,
                decided_at=datetime.now(UTC),
            )
            await conn.execute(
                "INSERT INTO runtime.store (prefix,key,value,ttl_minutes,expires_at) "
                "VALUES (%s,'choice',%s,NULL,NULL) ON CONFLICT (prefix,key) DO UPDATE "
                "SET value=excluded.value, updated_at=now(), ttl_minutes=NULL, expires_at=NULL",
                (name, Jsonb(updated.model_dump(mode="json"))),
            )
            return updated
    except (DatabaseError, PoolTimeout, ValidationError) as exc:
        raise unavailable() from exc


@router.get("/ai-consent", summary="이 계정의 외부 AI 전송 동의 조회")
async def read(request: Request) -> Consent:
    return await state(request.state.storage.store, request.state.scope)


@router.put("/ai-consent", summary="이 계정의 외부 AI 전송 동의 또는 철회")
async def decide(request: Request, choice: Choice) -> Consent:
    return await state(request.state.storage.store, request.state.scope, choice)


def requires_check(request: Request) -> bool:
    if request.method not in {"POST", "PUT", "PATCH"}:
        return False
    path = request.url.path.removeprefix("/api").rstrip("/")
    # 탈퇴, 신고, 기록 선택, 작업 중단은 철회 후에도 가능하다.
    return path not in {
        "/runs/ai-consent",
        "/answer-reports",
        "/runs/record-consent",
        "/runs/memory/sensitive-consent",
    } and not path.endswith(("/cancel", "/end"))
