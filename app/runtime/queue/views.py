"""서버가 허용한 화면에 본문 없는 진행·종료 위치만 연결한다. 전송은 여기서 하지 않는다."""

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field

from app.contracts import ApprovalStatus, Scope
from app.runtime.events import EventHistory, RunEvent

from . import store
from .commands import Producer, Record, Rejected

LIMIT = 64
# 작업자·외부 자원 상태와 내부 검색 본문은 공개 경로에 올리지 않는다.
_INTERACTIVE = {"approval", "question", "answer", "approve", "edit"}
_PROGRESS = {"agent", "continued", "verification_pending", "external_ready"}
_TERMINAL = {
    "succeeded": "completed",
    "cancelled": "cancelled",
    "superseded": "cancelled",
    "rejected": "cancelled",
    "unconfirmed": "verification_pending",
    "unknown": "verification_pending",
    "executed_unknown": "verification_pending",
    "partial": "partial_failed",
    "interrupted": "failed",
    "partial_failed": "partial_failed",
    "expired": "failed",
    "blocked": "failed",
    "failed": "failed",
    "forbidden": "failed",
    "not_started": "failed",
    "conflict": "failed",
}


class Grant(Record):
    # 수신자와 정책 버전은 인증 서비스가 결정한다. 클라이언트 입력에서 만들지 않는다.
    recipient: UUID
    policy: UUID
    interactive: bool
    expires_at: AwareDatetime


class Cursor(Record):
    run_id: UUID
    view_id: UUID
    seq: int = Field(strict=True, ge=0, le=2**63 - 1)


class Position(Record):
    seq: int
    revision: int
    kind: Literal["agent", "result"]
    status: str


class Sync(Record):
    run_id: UUID
    view_id: UUID
    through: int
    revision: int
    mode: Literal["snapshot", "replay"]
    status: str
    wait_id: UUID | None = None
    expires_at: AwareDatetime | None = None
    events: tuple[Position, ...] = ()


@dataclass(frozen=True)
class Replay:
    # 7b가 실제 송신 규격으로 전체 묶음의 호환성과 크기를 확인한다. 미지원이면 None.
    encoded_size: Callable[[Sync], int | None]
    max_bytes: int
    deadline: float  # monotonic()


async def publish(cur, run_id, key, event):
    """원 사건을 새로 쓴 거래에서만 호출한다. 같은 Run의 잠금이 수신자 전체를 직렬화한다."""
    if event not in _INTERACTIVE | _PROGRESS | _TERMINAL.keys():
        return
    await cur.execute(
        """WITH advanced AS (
            UPDATE runtime.rt_view SET last_seq=last_seq+1
            WHERE run_id=%s AND expires_at>clock_timestamp() AND (interactive OR %s)
            RETURNING run_id,view_id,last_seq
        ) INSERT INTO runtime.rt_view_event(run_id,view_id,seq,event_key)
        SELECT run_id,view_id,last_seq,%s FROM advanced""",
        (run_id, event not in _INTERACTIVE, key),
    )
    if cur.rowcount:
        await cur.execute(
            """DELETE FROM runtime.rt_view_event e USING runtime.rt_view v
               WHERE v.run_id=%s AND (e.run_id,e.view_id)=(v.run_id,v.view_id)
                 AND e.seq<=v.last_seq-%s""",
            (run_id, LIMIT),
        )


async def record_history(cur, run, events: tuple[RunEvent, ...]):
    """처리기가 복원·대조한 전체 이력에서 이번 구간의 새 사건만 연결한다."""
    history = EventHistory(run["run_id"], run["task_id"])
    history.extend(list(events))
    await cur.execute(
        """SELECT internal_seq,event_key,sse_id,agent_sequence FROM runtime.rt_event
           WHERE run_id=%s AND internal_seq IS NOT NULL ORDER BY internal_seq""",
        (run["run_id"],),
    )
    prior = await cur.fetchall()
    if len(prior) > len(events):
        raise Rejected(409, "HISTORY_CONFLICT")
    for old, event in zip(prior, events):
        if (old["internal_seq"], old["event_key"], old["sse_id"], old["agent_sequence"]) != (
            event.seq,
            event.event_key,
            event.sse_id,
            event.data.get("sequence"),
        ):
            raise Rejected(409, "HISTORY_CONFLICT")
    for event in events[len(prior) :]:
        await cur.execute(
            """INSERT INTO runtime.rt_event
               (run_id,event_key,event,internal_seq,sse_id,agent_sequence,commit_revision)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                run["run_id"],
                event.event_key,
                event.kind,
                event.seq,
                event.sse_id,
                event.data.get("sequence"),
                run["revision"] + 1,
            ),
        )
        # 대기 자체의 공개는 유효 기한과 wait_id가 함께 저장된 큐 전이를 사용한다.
        if event.kind == "agent":
            await publish(cur, run["run_id"], event.event_key, event.kind)


async def prune(cur):
    await cur.execute("DELETE FROM runtime.rt_view WHERE expires_at<=clock_timestamp()")


def _visible_wait(spec, scope, run, wait):
    if not wait:
        return True
    try:
        producer = Producer(run["producer"])
        spec.require(scope, producer, "checkpoint", run["checkpoint_id"])
        for ref in wait["choices"]:
            spec.require(scope, producer, wait["reason"], ref)
        if wait["reason"] == "approval":
            if len(wait["choices"]) != 1:
                return False
            store.require_proposal(spec, scope, run["task_id"], wait["choices"][0], wait)
    except Rejected:
        return False
    return True


def _status(run, interactive):
    if run["outcome"]:
        return _TERMINAL.get(run["outcome"], "failed")
    if run["kind"] == "verify":
        return "verifying"
    if interactive and run["wait_id"]:
        return "waiting_approval" if run["reason"] == "approval" else "waiting_clarification"
    return "pending" if run["revision"] == 1 else "running"


def _position(item):
    event = item["event"]
    status = _TERMINAL.get(event) or {
        "verification_pending": "verification_pending",
        "external_ready": "verifying",
    }.get(event, "running")
    final = event in _TERMINAL and status != "verification_pending"
    return Position(
        seq=item["seq"],
        revision=item["revision"],
        kind="result" if final else "agent",
        status=status,
    )


@dataclass(frozen=True)
class Views:
    queue: "store.Commands"
    authorize: Callable[[Scope, UUID], Grant | None]

    async def recover(
        self,
        scope: Scope,
        run_id: UUID,
        cursor: Cursor | None = None,
        *,
        replay: Replay | None = None,
    ) -> Sync:
        if cursor and cursor.run_id != run_id:
            raise Rejected(409, "INVALID_CURSOR")
        async with self.queue._request() as cur:
            run = await store.one(
                cur,
                """SELECT r.*,t.owner,t.producer,t.handler,t.request FROM runtime.rt_run r
                   JOIN runtime.rt_task t USING(task_id) WHERE run_id=%s AND owner=%s
                   AND (ended_at IS NULL OR ended_at>clock_timestamp()-interval '2 hours')
                   FOR UPDATE OF r""",
                (run_id, store.owner(scope)),
            )
            if not run:
                return await self._legacy(cur, scope, run_id)
            grant = self.authorize(scope, run_id)
            if not isinstance(grant, Grant):
                raise Rejected(403, "FORBIDDEN")
            spec = self.queue.registry.lookup(run["handler"])
            spec.require(
                scope, Producer(run["producer"]), "input", UUID(run["request"]["input_id"])
            )
            wait = (
                await store.one(
                    cur,
                    """SELECT wait_id,reason,expires_at,choices,operation_id,action_digest,approved_targets
                   FROM runtime.rt_wait WHERE run_id=%s
                   AND consumed IS NULL AND expires_at>clock_timestamp()""",
                    (run_id,),
                )
                if grant.interactive
                else None
            )
            interactive = grant.interactive and _visible_wait(spec, scope, run, wait)
            if not interactive:
                wait = None
            run.update(wait or {"wait_id": None, "expires_at": None})
            status = _status(run, interactive)
            prior = await store.one(
                cur,
                """SELECT *,expires_at>clock_timestamp() AS live FROM runtime.rt_view
                   WHERE run_id=%s AND recipient=%s FOR UPDATE""",
                (run_id, grant.recipient),
            )
            same = (
                prior
                and prior["live"]
                and cursor
                and prior["view_id"] == cursor.view_id
                and prior["policy"] == grant.policy
                and prior["interactive"] == interactive
            )
            data = dict(
                run_id=run_id,
                revision=run["revision"],
                status=status,
                wait_id=run["wait_id"],
                expires_at=run["expires_at"],
            )
            response = None
            if same:
                if cursor.seq > prior["last_seq"]:
                    raise Rejected(409, "INVALID_CURSOR")
                response = await self._replay(cur, cursor, prior, replay, data)
            if response is None:
                # 첫 구독·권한 변경·누락 시 기존 화면의 위치와 대기 표시를 폐기한다.
                if prior:
                    await cur.execute(
                        "DELETE FROM runtime.rt_view WHERE run_id=%s AND view_id=%s",
                        (run_id, prior["view_id"]),
                    )
                view_id = uuid4()
                await cur.execute(
                    """INSERT INTO runtime.rt_view(run_id,view_id,recipient,policy,interactive,expires_at)
                       VALUES (%s,%s,%s,%s,%s,LEAST(%s,clock_timestamp()+interval '2 hours'))""",
                    (
                        run_id,
                        view_id,
                        grant.recipient,
                        grant.policy,
                        interactive,
                        grant.expires_at,
                    ),
                )
                response = Sync(**data, view_id=view_id, mode="snapshot", through=0)
            if (
                self.authorize(scope, run_id) != grant
                or not _visible_wait(spec, scope, run, wait)
                or not await store.one(
                    cur,
                    """SELECT 1 FROM runtime.rt_view WHERE run_id=%s AND view_id=%s
                   AND LEAST(expires_at,%s)>clock_timestamp()
                   AND (%s::timestamptz IS NULL OR %s::timestamptz>clock_timestamp())""",
                    (
                        run_id,
                        response.view_id,
                        grant.expires_at,
                        response.expires_at,
                        response.expires_at,
                    ),
                )
            ):
                raise Rejected(403, "FORBIDDEN")
            return response

    async def _legacy(self, cur, scope, run_id):
        from app.runtime.checkpoint import saved_progress

        grant = self.authorize(scope, run_id)
        if not isinstance(grant, Grant):
            raise Rejected(404, "NOT_FOUND")
        try:
            record = await saved_progress(cur, scope, run_id)
        except ValueError:
            raise Rejected(409, "HISTORY_CONFLICT") from None
        if (
            not record
            or self.authorize(scope, run_id) != grant
            or not await store.one(cur, "SELECT 1 WHERE %s>clock_timestamp()", (grant.expires_at,))
        ):
            raise Rejected(404, "NOT_FOUND")
        # 옛 실행에는 공개 이력이 없다. SSE 위치와 무관하게 매번 새 화면을 준다.
        status = "running"
        if grant.interactive and record.waiting:
            approval, question = record.approval, record.clarification
            if (
                approval
                and approval.status == ApprovalStatus.PENDING
                and await store.one(
                    cur, "SELECT 1 WHERE %s>clock_timestamp()", (approval.expires_at,)
                )
            ):
                status = "waiting_approval"
            elif (
                question
                and question.status == "pending"
                and await store.one(
                    cur, "SELECT 1 WHERE %s>clock_timestamp()", (question.expires_at,)
                )
            ):
                status = "waiting_clarification"
        return Sync(
            run_id=run_id,
            view_id=uuid4(),
            mode="snapshot",
            through=0,
            revision=record.view_version or 1,
            status=status,
        )

    async def _replay(self, cur, cursor, prior, replay, data):
        through = prior["last_seq"]
        if not replay or through - cursor.seq > LIMIT or monotonic() >= replay.deadline:
            return None
        await cur.execute(
            """SELECT v.seq,e.event,COALESCE(e.commit_revision,e.seq) AS revision
               FROM runtime.rt_view_event v JOIN runtime.rt_event e USING(run_id,event_key)
               WHERE v.run_id=%s AND v.view_id=%s AND v.seq>%s ORDER BY v.seq""",
            (cursor.run_id, cursor.view_id, cursor.seq),
        )
        items = await cur.fetchall()
        if [i["seq"] for i in items] != list(range(cursor.seq + 1, through + 1)):
            return None
        sync = Sync(
            **data,
            view_id=cursor.view_id,
            mode="replay",
            through=through,
            events=tuple(_position(item) for item in items),
        )
        size = replay.encoded_size(sync)
        if type(size) is int and 0 <= size <= replay.max_bytes and monotonic() < replay.deadline:
            return sync
        return None
