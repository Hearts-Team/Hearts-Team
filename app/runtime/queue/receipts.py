"""앱 입력은 발급된 기회로만 접수한다. 조회나 재전송은 기한을 갱신하지 않는다."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from app.contracts.task import Scope

from . import store
from .commands import Decision, Producer, Record, Rejected, Request

type Kind = Literal["request", "command"]
type Authorize = Callable[[Scope, Kind, UUID, UUID | None, Request | Decision | None], bool]


class Status(Record):
    state: Literal["accepted", "rejected", "unknown_outcome"]
    run_id: UUID | None = None


@dataclass(frozen=True)
class Intake:
    """서버 전용. authorize는 현재 자격·원 제출 근거와 payload가 있으면 동일성도 확인한다.

    원본 담당자는 입력 기회별로 고정된 evidence_id와 기한을 제공한다. 조회 시에는
    payload 없이 권한과 근거의 유효성을 확인한다. 과거 기회를 새로 발급하지 않는다.
    """

    queue: "store.Commands"
    authorize: Authorize
    new_key: Callable[[], UUID] = uuid4

    def require(self, scope, kind, evidence, target, payload=None):
        if self.authorize(scope, kind, evidence, target, payload) is not True:
            if payload is not None:
                raise Rejected(409, "KEY_CONFLICT")
            raise Rejected(403, "FORBIDDEN")

    async def issue(
        self, scope: Scope, evidence_id: UUID, *, expires_at: datetime, run_id: UUID | None = None
    ) -> UUID:
        if expires_at.utcoffset() is None or not isinstance(evidence_id, UUID):
            raise Rejected(422, "INVALID_OPPORTUNITY")
        kind = "command" if run_id is not None else "request"
        self.require(scope, kind, evidence_id, run_id)
        async with self.queue._request("ISSUE_UNCONFIRMED") as cur:
            if run_id is not None and not await store.one(
                cur,
                """SELECT 1 FROM runtime.rt_run JOIN runtime.rt_task USING(task_id)
                   WHERE run_id=%s AND owner=%s""",
                (run_id, store.owner(scope)),
            ):
                raise Rejected(404, "NOT_FOUND")
            identity = (store.owner(scope), kind, evidence_id)
            await cur.execute(
                """INSERT INTO runtime.rt_receipt
                   (owner,kind,evidence_id,run_id,key_id,state,issued_at,expires_at)
                   SELECT %s,%s,%s,%s,%s,'issued',now,LEAST(%s,now+interval '2 hours')
                   FROM (SELECT clock_timestamp() AS now) t WHERE now<%s
                   ON CONFLICT(owner,kind,evidence_id) DO NOTHING""",
                (*identity, run_id, self.new_key(), expires_at, expires_at),
            )
            row = await store.one(
                cur,
                """SELECT key_id,run_id FROM runtime.rt_receipt
                   WHERE owner=%s AND kind=%s AND evidence_id=%s
                   AND issued_at<=clock_timestamp() AND expires_at>clock_timestamp()
                   AND clock_timestamp()<%s""",
                (*identity, expires_at),
            )
            if not row:
                raise Rejected(409, "UNKNOWN_OUTCOME")
            if run_id is not None and row["run_id"] != run_id:
                raise Rejected(409, "KEY_CONFLICT")
            return row["key_id"]

    async def submit(self, scope: Scope, request_id: UUID, request: Request):
        if not isinstance(request_id, UUID):
            raise Rejected(422, "INVALID_KEY")
        receipt = await self.queue._submit(
            scope, Producer.DIRECT, str(request_id), request, None, intake=self
        )
        return Status(state="accepted", run_id=receipt.run_id)

    async def decide(self, scope: Scope, run_id: UUID, command: Decision):
        receipt = await self.queue.decide(scope, run_id, command, intake=self)
        return Status(state="accepted", run_id=receipt.run_id)

    async def request_status(self, scope: Scope, request_id: UUID):
        return await self._status(scope, "request", request_id)

    async def command_status(self, scope: Scope, command_id: UUID):
        return await self._status(scope, "command", command_id)

    async def _status(self, scope, kind, key):
        try:
            return await lookup(self.queue, scope, kind, key, self)
        except Rejected as error:
            if error.status == 503 or error.code == "UNKNOWN_OUTCOME":
                return Status(state="unknown_outcome")
            raise


# 저장과 재조회가 모두 허용된 거절 사유만 남긴다. 권한 실패와 저장 장애는 제외한다.
_FINAL = {
    "STALE_WAIT": 409,
    "STALE_TARGET": 409,
    "ENDED": 409,
    "INVALID_CHOICE": 422,
    "INVALID_DEPENDENCY": 422,
    "INVALID_ANSWER": 422,
}


@dataclass(frozen=True)
class Admission:
    scope: Scope
    kind: Kind
    key: UUID
    intake: Intake | None

    @property
    def identity(self):
        return store.owner(self.scope), self.kind, self.key

    async def check(self, cur, original, payload, target=None):
        """호출부가 제출 또는 명령 ID를 직렬화한 후 원 건과 발급 이력을 함께 대조한다."""
        row = await store.one(
            cur,
            """SELECT *,issued_at<=clock_timestamp() AND expires_at>clock_timestamp() AS valid
               FROM runtime.rt_receipt WHERE owner=%s AND kind=%s AND key_id=%s FOR UPDATE""",
            self.identity,
        )
        if not row and not original and self.intake is None:
            return  # 내부 생산자의 최초 접수
        if not row or not row["valid"] or bool(row["evidence_id"]) != bool(self.intake):
            raise Rejected(409, "UNKNOWN_OUTCOME")
        if self.intake:
            self.intake.require(self.scope, self.kind, row["evidence_id"], row["run_id"])
        if target is not None and row["run_id"] != target:
            raise Rejected(409, "KEY_CONFLICT")
        if (row["state"] == "accepted") != bool(original) or (
            original and original["run_id"] != row["run_id"]
        ):
            raise Rejected(409, "UNKNOWN_OUTCOME")
        if self.intake:
            self.intake.require(self.scope, self.kind, row["evidence_id"], row["run_id"], payload)
        if row["state"] == "rejected":
            if row["reason"] not in _FINAL:
                raise Rejected(409, "UNKNOWN_OUTCOME")
            raise Rejected(_FINAL[row["reason"]], row["reason"])

    async def apply(self, cur, operation):
        """업무 거절은 부분 변경을 되돌린 뒤 기록한다. 예외 전달은 바깥 거래 확정 후다."""
        if self.intake is None:
            receipt = await operation()
            await cur.execute(
                """INSERT INTO runtime.rt_receipt(owner,kind,key_id,run_id,state,issued_at,expires_at)
                   SELECT %s,%s,%s,%s,'accepted',now,now+interval '2 hours'
                   FROM (SELECT clock_timestamp() AS now) t""",
                (*self.identity, receipt.run_id),
            )
            return receipt
        try:
            async with cur.connection.transaction():
                result = await operation()
            state, reason, run_id = "accepted", None, result.run_id
        except Rejected as error:
            if error.code not in _FINAL:
                raise
            result = error
            state, reason, run_id = "rejected", error.code, None
        await cur.execute(
            """UPDATE runtime.rt_receipt SET state=%s,reason=%s,run_id=COALESCE(run_id,%s)
               WHERE owner=%s AND kind=%s AND key_id=%s AND state='issued'
               AND issued_at<=clock_timestamp() AND expires_at>clock_timestamp()""",
            (state, reason, run_id, *self.identity),
        )
        if not cur.rowcount:
            raise Rejected(409, "UNKNOWN_OUTCOME")
        return result


def require_current(queue, scope, row):
    """중복과 조회도 최초 입력과 이미 소비한 답변에 대한 현재 권한을 요구한다."""
    request = Request.model_validate(row["request"])
    producer = Producer(row["producer"])
    spec = queue.registry.current(request.name, producer)
    spec.require(scope, producer, "input", request.input_id)
    if row.get("decision"):
        command = Decision.model_validate(row["decision"])
        if command.wait_id and row["choices"] is None:
            raise Rejected(409, "UNKNOWN_OUTCOME")
        if command.action in ("approve", "edit", "reject"):
            if not spec.change or len(row["choices"]) != 1:
                raise Rejected(403, "FORBIDDEN")
            previous = row["choices"][0]
            spec.require(scope, producer, "approval", previous)
            if command.action == "approve" and previous != command.value_id:
                raise Rejected(409, "UNKNOWN_OUTCOME")
            if command.action == "edit":
                if not spec.authorize_edit or not spec.authorize_edit(
                    scope, command.wait_id, previous, command.value_id
                ):
                    raise Rejected(403, "EDIT_DENIED")
                spec.require(scope, producer, "approval", command.value_id)
        elif command.action == "answer":
            if row["choices"]:
                if command.value_id not in row["choices"]:
                    raise Rejected(409, "UNKNOWN_OUTCOME")
                spec.require(scope, producer, "question", command.value_id)
            elif row["checkpoint_id"]:
                spec.require_answer(scope, command.wait_id, row["checkpoint_id"], command.value_id)
            else:
                raise Rejected(409, "UNKNOWN_OUTCOME")


async def lookup(queue, scope, kind, key, intake=None):
    unknown = Status(state="unknown_outcome") if intake else None
    async with queue._request() as cur:
        row = await store.one(
            cur,
            """SELECT h.state,h.run_id,h.evidence_id,t.task_id,t.handler,t.request,t.producer,
                      c.seq,c.decision,c.checkpoint_id,w.choices
               FROM runtime.rt_receipt h
               LEFT JOIN runtime.rt_run r ON r.run_id=h.run_id
               LEFT JOIN runtime.rt_task t ON t.task_id=r.task_id AND t.owner=h.owner
                   AND (h.kind='command' OR (t.producer='direct' AND t.source_key=h.key_id::text))
               LEFT JOIN runtime.rt_client_command c ON h.kind='command' AND c.owner=h.owner
                   AND c.command_id=h.key_id AND c.run_id=h.run_id
               LEFT JOIN runtime.rt_wait w ON w.run_id=h.run_id
                   AND w.wait_id=(c.decision->>'wait_id')::uuid
               WHERE h.owner=%s AND h.kind=%s AND h.key_id=%s
                   AND h.issued_at<=clock_timestamp() AND h.expires_at>clock_timestamp()""",
            (store.owner(scope), kind, key),
        )
        if not row or row["state"] == "issued" or bool(row["evidence_id"]) != bool(intake):
            return unknown
        if intake:
            intake.require(scope, kind, row["evidence_id"], row["run_id"])
            if row["state"] == "rejected":
                if kind == "command":
                    if row["decision"] or not row["task_id"]:
                        return unknown
                    require_current(queue, scope, row)
                elif await store.one(
                    cur,
                    """SELECT 1 FROM runtime.rt_task
                       WHERE owner=%s AND producer='direct' AND source_key=%s""",
                    (store.owner(scope), str(key)),
                ):
                    return unknown
                return Status(state="rejected")
        if not row["task_id"] or (kind == "command" and not row["decision"]):
            return unknown
        require_current(queue, scope, row)
        if intake:
            return Status(state="accepted", run_id=row["run_id"])
        return store.Receipt(
            run_id=row["run_id"],
            task_id=row["task_id"],
            handler=row["handler"],
            seq=row["seq"] or 1,
        )
