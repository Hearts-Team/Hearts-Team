"""인증된 사용자가 고른 답변 한 건을 운영자 전용 받은함에 보낸다."""

from typing import Literal
from uuid import UUID, uuid5

from fastapi import APIRouter, HTTPException, Request, Response
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.runtime.checkpoint import RuntimeStore

router = APIRouter(tags=["답변 신고"])
admin = APIRouter(prefix="/developer/answer-reports", include_in_schema=False)


class AnswerReport(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message_id: UUID
    reason: Literal["unsafe", "inaccurate", "privacy", "offensive", "other"]
    answer: str = Field(min_length=1, max_length=8000, repr=False)
    details: str = Field(default="", max_length=500, repr=False)

    @field_validator("answer", "details")
    @classmethod
    def valid_text(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("제어 문자를 제외해 주세요.")
        return value


class Receipt(BaseModel):
    report_id: UUID


def pool(request: Request):
    store = request.state.storage.store
    if not isinstance(store, RuntimeStore):
        raise HTTPException(503, "영구 저장소를 확인할 수 없습니다.")
    return store.conn


def unavailable() -> HTTPException:
    return HTTPException(503, "신고 저장소를 확인할 수 없습니다.")


@router.post("/answer-reports", summary="선택한 답변 한 건 신고")
async def report(request: Request, body: AnswerReport) -> Receipt:
    scope = request.state.scope
    # 요청 ID가 같아도 사람끼리 충돌하지 않는다. 재시도는 원본과 기한을 바꾸지 않는다.
    receipt = uuid5(scope.user_id, f"answer-report:{scope.assistant_id}:{body.message_id}")
    try:
        async with pool(request).connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (str(scope.user_id),)
            )
            params = (scope.user_id, scope.assistant_id)
            prior = await conn.execute(
                "SELECT report_id,reason,answer,details FROM runtime.answer_reports "
                "WHERE user_id=%s AND assistant_id=%s AND report_id=%s",
                (*params, receipt),
            )
            if row := await prior.fetchone():
                if (row["reason"], row["answer"], row["details"]) != (
                    body.reason,
                    body.answer,
                    body.details,
                ):
                    raise HTTPException(409, "이미 신고한 답변입니다.")
                return Receipt(report_id=receipt)
            count = await conn.execute(
                "SELECT count(*) AS n FROM runtime.answer_reports WHERE user_id=%s "
                "AND assistant_id=%s AND created_at > now() - interval '1 day'",
                params,
            )
            if (await count.fetchone())["n"] >= 50:
                raise HTTPException(429, "하루 신고 한도를 넘었습니다.")
            await conn.execute(
                "INSERT INTO runtime.answer_reports "
                "(report_id,user_id,assistant_id,reason,answer,details) VALUES (%s,%s,%s,%s,%s,%s)",
                (receipt, *params, body.reason, body.answer, body.details),
            )
    except (DatabaseError, PoolTimeout):
        raise unavailable() from None
    return Receipt(report_id=receipt)


def require_admin(request: Request) -> None:
    if not request.state.can_manage_keys:
        raise HTTPException(403, "관리자 권한이 필요합니다.")


@admin.get("")
async def inbox(request: Request, response: Response):
    if getattr(request.state, "can_view_dashboard", False) is not True:
        require_admin(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        async with pool(request).connection() as conn:
            rows = await conn.execute(
                "SELECT report_id,created_at,reason,answer,details FROM runtime.answer_reports "
                "WHERE created_at > now() - interval '30 days' ORDER BY created_at, report_id LIMIT 50"
            )
            return await rows.fetchall()
    except (DatabaseError, PoolTimeout):
        raise unavailable() from None


@admin.delete("/{report_id}", status_code=204)
async def resolve(request: Request, report_id: UUID):
    require_admin(request)
    try:
        async with pool(request).connection() as conn:
            row = await conn.execute(
                "DELETE FROM runtime.answer_reports WHERE report_id=%s", (report_id,)
            )
            if not row.rowcount:
                raise HTTPException(404, "신고가 없습니다.")
    except (DatabaseError, PoolTimeout):
        raise unavailable() from None
