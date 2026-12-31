"""협상한 웹 연결의 명령을 기존 실행 처리기에 한 번 전달하고 접수 결과만 돌려준다."""

import asyncio
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary, WeakValueDictionary

from fastapi import HTTPException
from langgraph.store.base import BaseStore
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from app.contracts import ClarificationAnswer, Scope
from app.core.config import RUNTIME_RETENTION_MINUTES
from app.runtime.checkpoint import RuntimeStore
from app.runtime.router import DecideRun, answer_run, cancel_run, decide_run
from app.runtime.runs import Run

from .commands import Answer, Approve, ApproveWithEdits, Cancel, Decision, Reject
from .messages import Ack, CommandStatus, Error

FEATURE = "playground.commands"
# 이 웹 경로에서는 실행 중 목표 교체를 지원하지 않는다. 알림 순번과 독립적이다.
REVISION = 1
_UNKNOWN = "unknown_outcome"
_LIMIT = 128
type Action = Answer | Decision | Cancel
type Check = Callable[[], Awaitable[bool]]


async def _apply(run: Run, command: Action) -> str:
    """접수·기한·승인 대상·수정 허용 범위와 저장 확인은 HTTP와 같은 처리기가 결정한다."""
    if command.expected_revision != REVISION:
        return "conflict"
    try:
        if isinstance(command, Cancel):
            if run.result is not None:
                return "already_ended"
            await cancel_run(run, v2=False)
        elif isinstance(command, Answer):
            body = ClarificationAnswer.model_validate(command.data.model_dump())
            await answer_run(body, run, v2=False)
        else:
            data = command.data
            if isinstance(data, ApproveWithEdits):
                edits = data.edits
            elif isinstance(data, Reject) or isinstance(data, Approve) and data.option_id is None:
                edits = None
            else:
                # 수정 제안 자체나 예약 전용 선택을 일반 승인으로 바꾸지 않는다.
                return "invalid_input"
            decision = DecideRun(
                approval_id=UUID(data.approval_id),
                approve=not isinstance(data, Reject),
                edits=edits,
            )
            await decide_run(decision, run, v2=False)
    except ValidationError:
        return "invalid_input"
    except HTTPException as exc:
        return {409: "conflict", 422: "invalid_input", 429: "busy"}.get(exc.status_code, _UNKNOWN)
    return "accepted"


class CommandBook:
    """같은 소유자의 같은 명령만 직렬화한다. 대기 중에도 다른 취소 명령은 받을 수 있다."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._locks: WeakValueDictionary[tuple[Scope, UUID], asyncio.Lock] = WeakValueDictionary()
        # 원문은 복사하지 않는다. 실행이 사라지면 이 프로세스의 대조 근거도 사라진다.
        self._local: WeakKeyDictionary[Run, dict[UUID, tuple[bytes, str]]] = WeakKeyDictionary()

    def _signature(self, command: Action) -> bytes:
        body = command.model_dump(exclude={"sub_id", "command_id", "run_id"})
        return hmac.digest(self._key, json.dumps(body, sort_keys=True).encode(), "sha256")

    async def reply(
        self, store: BaseStore, run: Run, command: Action | CommandStatus, authorized: Check
    ) -> Ack | Error | None:
        ids = dict(command_id=command.command_id, run_id=command.run_id, sub_id=command.sub_id)
        key = UUID(command.command_id)
        # 이전 응답이 유실돼도 중복 제출은 저장을 다시 시작하지 않는다.
        lock = self._locks.setdefault((run.task.scope, key), asyncio.Lock())
        try:
            async with asyncio.timeout(10), lock:
                code = await self._handle(store, run, command, key, authorized)
        except Exception:
            # 소켓이나 DB 장애에서 원문·외부 오류를 내보내지 않는다. 재실행 근거도 아니다.
            code = _UNKNOWN
        if code is None:
            return None
        if code in ("accepted", "already_ended"):
            return Ack(type="ack", status=code, **ids)
        return Error(type="error", code=code, retryable=False, **ids)

    async def _handle(
        self,
        store: BaseStore,
        run: Run,
        command: Action | CommandStatus,
        key: UUID,
        authorized: Check,
    ) -> str | None:
        scope = run.task.scope
        lookup = isinstance(command, CommandStatus)
        durable = isinstance(store, RuntimeStore)
        entries = self._local.setdefault(run, {})
        if key in entries:
            signature, code = entries[key]
            if not lookup and self._signature(command) != signature:
                return "conflict"
            if not durable:
                return code
        elif any(
            other.task.scope == scope and key in table for other, table in self._local.items()
        ):
            return _UNKNOWN if lookup else "conflict"

        namespace = (
            "ws_commands_v1",
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id),
        )
        if durable:
            saved = await store.aget(namespace, str(key), refresh_ttl=False)
            if saved:
                if saved.value["run_id"] != str(run.id):
                    return _UNKNOWN if lookup else "conflict"
                # 기록 갱신 응답이 끊긴 경우에도 저장된 결과를 우선한다.
                # 재기동 후에는 원 입력을 대조할 수 없다. 본문 없는 조회만 허용한다.
                if not lookup and key not in entries:
                    return _UNKNOWN
                code = saved.value["code"]
                return (
                    code
                    if code in ("accepted", "already_ended", "invalid_input", "busy", "conflict")
                    else _UNKNOWN
                )
        if lookup or key in entries:
            return _UNKNOWN
        # 잘못된 입력을 무한히 쌓지 않고 취소 한 자리도 남긴다.
        if len(entries) >= _LIMIT + int(isinstance(command, Cancel)):
            return "busy"
        signature = self._signature(command)
        entries[key] = signature, _UNKNOWN
        if durable:
            # 명령을 실행하기 전에 소유 범위에서 ID부터 선점한다. 저장 응답을 잃거나
            # 실행 도중 서버가 내려가면 미확정 기록만 남아 같은 작업을 다시 보내지 않는다.
            prefix = ".".join(namespace)
            claim = {"run_id": str(run.id), "code": _UNKNOWN, "claim": str(uuid4())}
            async with store.conn.connection() as conn:
                insert = await conn.execute(
                    """INSERT INTO runtime.store (prefix, key, value, ttl_minutes, expires_at)
                       VALUES (%s,%s,%s,%s,now()+make_interval(mins => %s))
                       ON CONFLICT (prefix,key) DO NOTHING""",
                    (
                        prefix,
                        str(key),
                        Jsonb(claim),
                        RUNTIME_RETENTION_MINUTES,
                        RUNTIME_RETENTION_MINUTES,
                    ),
                )
                if not insert.rowcount:
                    return _UNKNOWN

        if not await authorized():
            return None
        code = await _apply(run, command)
        if durable and code != _UNKNOWN:
            async with store.conn.connection() as conn:
                update = await conn.execute(
                    """UPDATE runtime.store SET value=%s, updated_at=now()
                       WHERE prefix=%s AND key=%s AND value=%s AND expires_at>now()""",
                    (Jsonb({"run_id": str(run.id), "code": code}), prefix, str(key), Jsonb(claim)),
                )
                if not update.rowcount:
                    return _UNKNOWN
        entries[key] = signature, code
        return code
