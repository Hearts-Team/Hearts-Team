"""공개 가입한 본인 계정만 API와 웹 양쪽에서 삭제한다."""

import asyncio
import re
from collections import Counter
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import Error as DatabaseError
from psycopg import sql
from psycopg_pool import PoolTimeout

from app.contracts import ApprovalStatus, Scope
from app.core.developer_keys import digest
from app.integration.login_email import forget_email
from app.integration.widget_store import owner_key
from app.interaction import ai_consent
from app.interaction.widget_provider import IrisWidgets
from app.runtime.checkpoint import RuntimeStore
from app.runtime.live_time import live_time_prefix
from app.runtime.queued_turn import erase_turns
from app.runtime.run_records import consent_prefix

router = APIRouter(tags=["계정"])
TABLES = (
    "public.oauth_connections",
    "public.proactivity_device_claims",
    "public.proactivity_device_acceptance",
    "public.proactivity_pushes",
    "public.proactivity_receipts",
    "public.proactivity_proposals",
    "public.proactivity_devices",
    "runtime.operation_store",
    "runtime.answer_reports",
    "runtime.run_records",
)


def busy():
    return HTTPException(409, "진행 중인 작업이나 통화를 마친 뒤 다시 시도해 주세요.")


class AccountAccess:
    """하나의 Runtime 서버에서 탈퇴 도중 같은 사람의 요청이 다시 쓰지 못하게 한다."""

    def __init__(self):
        self.requests = Counter()
        self.closing = set()

    @contextmanager
    def enter(self, owner: str, deleting: bool):
        if owner in self.closing or (deleting and self.requests[owner]):
            raise busy()
        if deleting:
            self.closing.add(owner)
        self.requests[owner] += 1
        try:
            yield
        finally:
            if deleting:
                self.closing.discard(owner)
            self.requests[owner] -= 1
            if not self.requests[owner]:
                del self.requests[owner]


async def erase_scope(conn, scope: Scope):
    # 계정 전체 탈퇴이므로 해당 사용자·비서에 연결된 모든 하위 account_id가 대상이다.
    if not await erase_turns(conn, scope):
        raise busy()
    u, a = scope.user_id, scope.assistant_id
    pair = f"{u}.{a}"
    # 원문을 쓰는 작업은 동의 행을 잠근다. 동의부터 지워야 뒤이어 지운 원문이 다시 생기지 않는다.
    await conn.execute("DELETE FROM runtime.store WHERE prefix=%s", (consent_prefix(scope),))
    await conn.execute("DELETE FROM runtime.store WHERE prefix=%s", (ai_consent.prefix(scope),))
    for qualified in TABLES:
        table = sql.Identifier(*qualified.split("."))
        await conn.execute(
            sql.SQL("DELETE FROM {} WHERE user_id=%s AND assistant_id=%s").format(table), (u, a)
        )

    # 첨부의 포인터를 먼저 지우면 외부 원본을 영영 수거하지 못한다.
    # 조회는 바로 막고 기존 파일 수거기가 원본부터 지우고 실패하면 재시도한다.
    await conn.execute(
        """UPDATE runtime.store SET value=jsonb_set(value,'{expires_at}',value->'uploaded_at')
           WHERE split_part(prefix,'.',1)='files_v1'
             AND split_part(prefix,'.',2)=%s AND split_part(prefix,'.',3)=%s""",
        (str(u), str(a)),
    )
    rows = await conn.execute(
        """
        DELETE FROM runtime.store
         WHERE prefix='runs' AND (
           (value#>>'{task,scope,user_id}'=%s AND value#>>'{task,scope,assistant_id}'=%s)
           OR (value#>>'{closed_check,scope,user_id}'=%s
               AND value#>>'{closed_check,scope,assistant_id}'=%s)
         ) RETURNING key
    """,
        (str(u), str(a), str(u), str(a)),
    )
    saver = AsyncPostgresSaver(conn)
    for row in await rows.fetchall():
        await saver.adelete_thread(row["key"])
        await conn.execute(
            "DELETE FROM runtime.store WHERE prefix='check_body_ttl' AND key=%s", (row["key"],)
        )
    await conn.execute(
        """
        DELETE FROM runtime.store
        WHERE
           (split_part(prefix,'.',1) IN
               ('memories','memory_consent','forgotten','received','activities','ws_commands_v1','match_v1','mock_phone_v1')
             AND split_part(prefix,'.',2)=%(u)s AND split_part(prefix,'.',3)=%(a)s)
           OR prefix=%(live_time)s
           OR prefix=%(calendar)s
           OR prefix=%(inbox)s
           OR (prefix IN ('memory_proposals_v1','widget_v1','venue_ledger_v1')
               AND starts_with(key,%(owner)s))
           OR (prefix IN ('check_proposals','check_problems','check_requests')
               AND starts_with(key,%(owner)s))
           OR (prefix='phone_calls' AND value#>>'{approval,action,scope,user_id}'=%(u)s
               AND value#>>'{approval,action,scope,assistant_id}'=%(a)s)
    """,
        dict(
            u=str(u),
            a=str(a),
            live_time=live_time_prefix(u),
            calendar=f"calendar_v1.{pair}",
            inbox=f"inbox_requests.{owner_key(scope)}",
            owner=f"{u}:{a}:",
        ),
    )


@router.delete("/account", status_code=204, summary="본인 소셜 계정과 앱·웹 기록 삭제")
async def delete_account(request: Request, x_confirm_deletion: Literal["delete"] = Header()):
    store = request.state.storage.store
    owner = request.state.account_owner
    if not re.fullmatch(r"(?:apple|google|kakao):[0-9a-f]{64}", owner):
        raise HTTPException(403, "팀 관리 계정입니다. 개인 가입 계정만 탈퇴할 수 있습니다.")
    if not isinstance(store, RuntimeStore):
        raise HTTPException(503, "계정 저장소를 확인할 수 없습니다.")
    scopes = (request.state.scope, request.state.web_scope)
    runs = [run for run in request.state.runs.values() if run.task.scope in scopes]
    phone = request.app.state.phone
    calls = (
        [call for call in phone.calls.values() if call.approval.action.scope in scopes]
        if phone
        else []
    )
    if any(
        call._lock.locked()
        or call._waiting
        or (not call.finished and call.approval.status != ApprovalStatus.PENDING)
        for call in calls
    ):
        raise busy()
    if any(run.active or run.check_unavailable for run in runs):
        raise busy()
    try:
        for run in runs:
            if run.result is None:
                await run.cancel()
        for scope in scopes:
            await request.state.memory_proposals.stop_for_deletion(scope)
            widgets = request.app.state.widget_provider
            if isinstance(widgets, IrisWidgets):
                await widgets.stop_for_deletion(scope)
        async with store.conn.connection() as conn, conn.transaction():
            # SQL 함수가 발급과 같은 잠금을 잡고 키의 소유자·유효성을 재검사한다.
            result = await conn.execute(
                "SELECT public.erase_iris_keys(%s,%s) AS erased",
                (owner, digest(request.headers["x-api-key"])),
            )
            if not (await result.fetchone())["erased"]:
                raise HTTPException(401, "로그인을 다시 확인하세요.")
            await forget_email(conn, owner)
            for scope in scopes:
                await erase_scope(conn, scope)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "계정 삭제를 완료하지 못했습니다.") from None
    for run in runs:
        request.state.runs.pop(run.id, None)
    for call in calls:
        phone._discard(call)
    mail = request.app.state.gmail_mail
    for scope in scopes:
        if mail:
            # 진행 중인 메일 판단도 멈춘다. 읽는 스레드의 잠금을 기다릴 수 있어 이벤트 루프 밖에서 부른다.
            await asyncio.to_thread(mail.forget, scope)
        request.state.storage.activities.recent.pop(scope, None)
        if request.state.storage.turns is not None:
            request.state.storage.turns.reads.forget(scope)
        for subject, ref in list(request.state.storage.unconfirmed):
            if subject == scope:
                request.state.storage.forget_unconfirmed(scope, ref)
        for key in list(request.state.storage.isolated):
            if key[0] == scope:
                request.state.storage.isolated.pop(key).timer.cancel()
