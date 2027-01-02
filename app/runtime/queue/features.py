"""등록한 내부 기능의 명령과 예약. 최초 송신과 원 결과 조회를 분리한다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, ValidationError

from app.contracts.task import Scope

from .commands import ModelPause, Producer, Record, Rejected, Ticket, Version
from .model_wait import Admission, FeatureKey
from .store import notify, one, owner, stop_run


class Lookup(Record):
    role: Literal["memory_read"] = "memory_read"
    branch_id: UUID
    input_version: Version
    input_guard_id: UUID
    deadline: AwareDatetime


class BrowserOpen(Record):
    """공개 브라우저 한 호출. 주소·화면·모델 입력은 명령에 넣지 않는다."""

    role: Literal["browser"]
    branch_id: UUID
    deadline: AwareDatetime


class BrowserClosed(Record):
    receipt_id: UUID
    cleaned: UUID
    steps: Version


class Command(Record):
    key: FeatureKey
    ticket: Ticket
    scope: Scope
    task_id: UUID
    input_id: UUID
    goal_version: Version
    handler: str
    producer: Producer
    request: Lookup | ModelPause | BrowserOpen

    @property
    def deadline(self):
        req = self.request
        return min(req.deadline, req.use_until) if isinstance(req, ModelPause) else req.deadline

    @property
    def branch(self):
        req = self.request
        return req.decision_id if isinstance(req, ModelPause) else req.branch_id

    @property
    def call(self):
        return self.request.model_call_id if isinstance(self.request, ModelPause) else None


class ReadResult(Record):
    result_id: UUID
    output_guard_id: UUID
    result_version: Version
    selection_required: bool


class Choice(Record):
    result_id: UUID
    output_guard_id: UUID
    result_version: Version
    attempt_id: UUID
    state_version: Version
    required: tuple[Version, ...]
    supporting: tuple[Version, ...]


type Result = ReadResult | Choice | BrowserClosed


class Status(Record):
    key: FeatureKey
    receipt_id: UUID | None
    started: bool
    cancelled: bool
    stop_pending: bool
    event_id: UUID | None
    delivered: bool
    consumed: bool
    conflicted: bool


def _registered(spec, request):
    if isinstance(request, BrowserOpen):
        return spec.browser
    return spec.feature_read if isinstance(request, Lookup) else spec.memory_select


def _authorize(spec, cmd, result=None):
    def require(role, ref):
        spec.require(cmd.scope, cmd.producer, role, ref)

    req = cmd.request
    require("input", cmd.input_id)
    if isinstance(req, BrowserOpen):
        # 별도 자료를 읽는 대신 등록된 서비스가 원 턴과 호출 순번을 대조한다.
        return
    require("proof", req.input_guard_id)
    if isinstance(req, ModelPause):
        require("checkpoint", req.checkpoint_id)
        require("plan", req.plan_id)
        for candidate in req.candidates:
            require("memory_candidate", candidate.item_id)
    if result is not None:
        require("proof", result.output_guard_id)
        require("model_result" if cmd.call else "result", result.result_id)


def _decode(row):
    if not row:
        raise Rejected(404, "NOT_FOUND")
    try:
        cmd = Command.model_validate(row["envelope"])
    except ValidationError:
        raise Rejected(409, "FEATURE_MISMATCH") from None
    if (
        row["command_id"] != cmd.key.command_id
        or row["reservation_id"] != cmd.key.reservation_id
        or row["claim_id"] != cmd.ticket.claim_id
        or row["run_id"] != cmd.ticket.run_id
        or row["branch_id"] != cmd.branch
        or row["model_call_id"] != cmd.call
        or row["interrupt_id"] != (cmd.request.interrupt_id if cmd.call else None)
        or row["deadline"] != cmd.deadline
    ):
        raise Rejected(409, "FEATURE_MISMATCH")
    return cmd


async def _active(queue, cur, ticket):
    from .jobs import current, locked

    run, row = await locked(cur, ticket)
    if not current(run, row) or not row["entry_id"]:
        raise Rejected(409, "STALE_TICKET")
    spec, work, producer = queue._load(run, ticket)
    if ticket.kind not in ("think", "read") or work.tool or work.operation_id:
        raise Rejected(403, "FORBIDDEN")
    return run, row, spec, work, producer


async def load_results(cur, run, ticket):
    # Run 잠금 뒤 새 문장에서 직접 수용·재개에 대응하는 원본만 읽는다.
    await cur.execute(
        """SELECT f.*,p.receipt_id,p.started_at,p.result,f.deadline>clock_timestamp() AS valid
        FROM runtime.rt_feature f LEFT JOIN runtime.rt_feature_reply p USING(command_id)
        WHERE f.run_id=%s AND f.consumed AND (f.claim_id=%s OR f.model_call_id=%s)""",
        (ticket.run_id, ticket.claim_id, run["resume_call_id"]),
    )
    run["feature_results"] = await cur.fetchall()


def recheck(spec, work, run):
    """직접 수용·인계 이후에도 최초 접수와 원 결과에 연결돼 있어야 한다."""
    saved = run.get("model_resume")
    admission = Admission.model_validate(saved["admission"]) if saved else None
    binding = admission.feature if admission else None
    for item in run.get("feature_results", ()):
        try:
            cmd = _decode(item)
        except Rejected:
            raise Rejected(403, "FORBIDDEN") from None
        service = _registered(spec, cmd.request)
        if (
            not isinstance(service, Service)
            or cmd.scope != work.scope
            or cmd.goal_version != run["goal_version"]
            or cmd.producer != run["producer"]
            or cmd.handler != spec.key
            or cmd.task_id != work.task_id
            or cmd.input_id != work.input_id
        ):
            raise Rejected(403, "FORBIDDEN")
        if cmd.ticket == work.ticket:
            # 기한 내 종료 증거까지 소비한 뒤에는 같은 턴의 후속 판단을 막지 않는다.
            if not item["valid"] and not isinstance(cmd.request, BrowserOpen):
                raise Rejected(403, "FORBIDDEN")
        elif (
            not binding
            or binding != cmd.key
            or item["receipt_id"] != admission.receipt_id
            or cmd.call != run["resume_call_id"]
            or cmd.ticket != admission.origin.ticket
            or cmd.request != admission.origin.pause
        ):
            raise Rejected(403, "FORBIDDEN")
        else:
            binding = None
        service.require(cmd)
        result = service.result(cmd, item)
        _authorize(spec, cmd, result)
    if binding:
        raise Rejected(403, "FORBIDDEN")


async def _time(cur, cmd, run=None, row=None):
    until = cmd.deadline
    if row:
        until = min(until, row["lease_until"], run["start_before"] or until)
    if not await one(cur, "SELECT 1 WHERE clock_timestamp()<%s", (until,)):
        raise Rejected(409, "EXPIRED")


async def prepare(queue, ticket, command_id, request: Lookup | ModelPause | BrowserOpen):
    """먼저 발신함을 커밋한다. 같은 ID의 재접수는 전송권을 얻지 않는다."""
    async with queue._request("FEATURE_UNCONFIRMED") as cur:
        run, row, spec, work, producer = await _active(queue, cur, ticket)
        service = _registered(spec, request)
        if not isinstance(service, Service) or (
            isinstance(request, ModelPause) and ticket.kind != "think"
        ):
            raise Rejected(403, "FORBIDDEN")
        cmd = Command(
            key=FeatureKey(
                command_id=command_id,
                reservation_id=uuid4(),
                service_id=service.service_id,
                route_generation=service.generation,
            ),
            ticket=ticket,
            scope=work.scope,
            task_id=work.task_id,
            input_id=work.input_id,
            goal_version=run["goal_version"],
            handler=spec.key,
            producer=producer,
            request=request,
        )
        service.require(cmd)
        _authorize(spec, cmd)
        if cmd.call and await one(
            cur,
            """SELECT 1 FROM runtime.rt_model_wait WHERE run_id=%s
               AND (model_call_id=%s OR decision_id=%s OR interrupt_id=%s)""",
            (ticket.run_id, cmd.call, cmd.branch, request.interrupt_id),
        ):
            raise Rejected(409, "FEATURE_CONFLICT")
        await _time(cur, cmd, run, row)
        await cur.execute(
            """INSERT INTO runtime.rt_feature
            (command_id, run_id, claim_id, branch_id, model_call_id, interrupt_id, reservation_id, envelope, deadline)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                command_id,
                ticket.run_id,
                ticket.claim_id,
                cmd.branch,
                cmd.call,
                request.interrupt_id if cmd.call else None,
                cmd.key.reservation_id,
                Jsonb(cmd.model_dump(mode="json")),
                cmd.deadline,
            ),
        )
        fresh = bool(cur.rowcount)
        if not fresh:
            old = await one(
                cur,
                "SELECT * FROM runtime.rt_feature WHERE command_id=%s AND run_id=%s",
                (command_id, ticket.run_id),
            )
            if not old or old["cancelled"] or old["conflicted"]:
                raise Rejected(409, "FEATURE_CONFLICT")
            original = _decode(old)
            key = cmd.key.model_copy(update={"reservation_id": original.key.reservation_id})
            if original != cmd.model_copy(update={"key": key}):
                raise Rejected(409, "FEATURE_CONFLICT")
            cmd = original
    return service, cmd, fresh


async def submit(queue, ticket, command_id, request):
    if isinstance(request, BrowserOpen):
        # 세션은 단계마다 원 영수증을 확인하고 실제 종료 뒤에만 결과를 보낸다.
        raise Rejected(403, "FORBIDDEN")
    service, cmd, fresh = await prepare(queue, ticket, command_id, request)
    if service.execute is None:
        raise Rejected(403, "FORBIDDEN")
    if fresh:
        receipt = await service.accept(queue, cmd.scope, cmd)
        if await service.start(queue, cmd.scope, cmd, receipt):
            await service.confirm_start(queue, cmd, receipt)
            # 외부 대기 중 큐의 잠금이나 연결을 보유하지 않는다.
            try:
                result = await service.execute(cmd, receipt)
            except (TimeoutError, ConnectionError):
                # 원 접수만 조회한다. 원 담당이 나중에 결과를 통지할 수 있다.
                return cmd
            if result is not None:
                try:
                    event = await service.finish(queue, cmd.scope, cmd, receipt, result)
                    if event:
                        await service.deliver(queue, cmd.scope, cmd, receipt, event)
                except Rejected as exc:
                    if exc.code != "FEATURE_UNCONFIRMED":
                        raise
                    # 결과나 수신 확인을 잃어도 같은 명령의 직접 조회·인계만 허용한다.
    return cmd


_SELECT = """SELECT f.*,p.receipt_id,p.started_at,p.result,p.event_id,i.received_at
    FROM runtime.rt_feature f LEFT JOIN runtime.rt_feature_reply p USING(command_id)
    LEFT JOIN runtime.rt_feature_inbox i USING(command_id)
    WHERE f.command_id=%s AND f.run_id=%s FOR UPDATE OF f"""


@dataclass(frozen=True, eq=False)
class Service:
    """서버가 등록한 객체가 호출 주체다. 명령 본문으로 서비스 자격을 만들지 않는다."""

    service_id: UUID
    generation: int
    allowed: Callable[[Command], bool]
    may_stop: Callable[[Command], bool]
    execute: Callable[[Command, UUID], Awaitable[Result | None]] | None

    def require(self, cmd):
        if (cmd.key.service_id, cmd.key.route_generation) != (self.service_id, self.generation):
            raise Rejected(403, "FORBIDDEN")
        if not self.allowed(cmd):
            raise Rejected(403, "FORBIDDEN")

    def validate(self, cmd, receipt, result):
        if isinstance(cmd.request, BrowserOpen):
            if not isinstance(result, BrowserClosed) or result.receipt_id != receipt:
                raise Rejected(403, "FORBIDDEN")
            return
        if not isinstance(result, ReadResult) or cmd.call:
            raise Rejected(403, "FORBIDDEN")

    async def _load(self, queue, cur, scope, key, *, expected=None, active=False, stop=False):
        if active:
            run, lease, spec, work, _ = await _active(queue, cur, expected.ticket)
            if work.scope != scope:
                raise Rejected(403, "FORBIDDEN")
        else:
            run = await one(
                cur,
                """SELECT r.*,t.handler,t.producer,t.request,t.source_key
                FROM runtime.rt_run r JOIN runtime.rt_task t USING(task_id)
                JOIN runtime.rt_feature f ON f.run_id=r.run_id
                WHERE f.command_id=%s AND t.owner=%s FOR UPDATE OF r""",
                (key, owner(scope)),
            )
            if not run:
                raise Rejected(404, "NOT_FOUND")
            spec = queue.registry.lookup(run["handler"])
            lease = None
        row = await one(cur, _SELECT, (key, run["run_id"]))
        cmd = _decode(row)
        if (
            cmd.scope != scope
            or cmd.handler != spec.key
            or cmd.task_id != run["task_id"]
            or cmd.producer != run["producer"]
            or str(cmd.input_id) != run["request"]["input_id"]
            or cmd.goal_version != run["goal_version"]
            or _registered(spec, cmd.request) is not self
            or cmd.key.service_id != self.service_id
            or cmd.key.route_generation != self.generation
            or (expected is not None and expected != cmd)
        ):
            raise Rejected(403, "FORBIDDEN")
        if stop:
            if not self.may_stop(cmd):
                raise Rejected(403, "FORBIDDEN")
        else:
            self.require(cmd)
            _authorize(spec, cmd)
            if cmd.producer == Producer.SCHEDULE:
                spec.require(scope, cmd.producer, "schedule", UUID(run["source_key"].split("/")[0]))
            await _time(cur, cmd, run, lease)
        return cmd, row, run, spec

    async def status(self, queue, scope, command_id):
        async with queue._request() as cur:
            cmd, row, _, _ = await self._load(queue, cur, scope, command_id)
            return Status(
                key=cmd.key,
                receipt_id=row["receipt_id"],
                started=bool(row["started_at"]),
                cancelled=row["cancelled"],
                stop_pending=bool(
                    row["cancelled"]
                    and row["started_at"]
                    and not row["result"]
                    and not row["stopped_by"]
                ),
                event_id=row["event_id"],
                delivered=bool(row["received_at"]),
                consumed=row["consumed"],
                conflicted=row["conflicted"],
            )

    async def accept(self, queue, scope, cmd):
        """기능 담당의 최초 접수와 해당 예약 사용만 확정한다. 실제 진입은 별도다."""
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, _, _ = await self._load(queue, cur, scope, key, expected=cmd, active=True)
            if row["cancelled"] or row["conflicted"]:
                raise Rejected(409, "FEATURE_CLOSED")
            if row["used_at"]:
                if not row["receipt_id"]:
                    raise Rejected(409, "FEATURE_UNCONFIRMED")
                return row["receipt_id"]
            receipt = uuid4()
            await cur.execute(
                "INSERT INTO runtime.rt_feature_reply(command_id,receipt_id) VALUES (%s,%s)",
                (key, receipt),
            )
            await cur.execute(
                """UPDATE runtime.rt_feature SET used_at=clock_timestamp()
                WHERE command_id=%s AND used_at IS NULL AND deadline>clock_timestamp()""",
                (key,),
            )
            if not cur.rowcount:
                raise Rejected(409, "EXPIRED")
        return receipt

    async def start(self, queue, scope, cmd, receipt):
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, _, _ = await self._load(queue, cur, scope, key, expected=cmd, active=True)
            if not row["used_at"] or row["receipt_id"] != receipt:
                raise Rejected(409, "FEATURE_MISMATCH")
            if row["cancelled"] or row["conflicted"] or row["started_at"]:
                return False
            await cur.execute(
                """UPDATE runtime.rt_feature_reply SET started_at=clock_timestamp()
                WHERE command_id=%s AND started_at IS NULL""",
                (key,),
            )
            return bool(cur.rowcount)

    async def confirm_start(self, queue, cmd, receipt):
        # 최초 시작 커밋의 응답 대기 중 취소·기한 경과·회수가 일어날 수 있다.
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, _, _ = await self._load(
                queue, cur, cmd.scope, cmd.key.command_id, expected=cmd, active=True
            )
            if (
                row["receipt_id"] != receipt
                or not row["started_at"]
                or row["result"]
                or row["cancelled"]
                or row["conflicted"]
            ):
                raise Rejected(409, "FEATURE_CLOSED")

    async def cancel(self, queue, scope, cmd):
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, run, _ = await self._load(queue, cur, scope, key, expected=cmd, stop=True)
            if row["cancelled"] or row["consumed"]:
                return False
            await cur.execute(
                "UPDATE runtime.rt_feature SET cancelled=true WHERE command_id=%s", (key,)
            )
            if (
                run["state"] == "waiting"
                and cmd.call
                and await one(
                    cur,
                    """SELECT 1 FROM runtime.rt_model_wait WHERE run_id=%s AND model_call_id=%s
                   AND claim_id=%s AND consumed IS NULL""",
                    (cmd.ticket.run_id, cmd.call, cmd.ticket.claim_id),
                )
            ):
                await stop_run(cur, cmd.ticket.run_id, "cancelled")
            return True

    async def stop_pending(self, queue, scope, cmd):
        """신규 사용 권한이 사라져도 원 명령의 중지 의무만 확인한다."""
        async with queue._request() as cur:
            _, row, _, _ = await self._load(
                queue, cur, scope, cmd.key.command_id, expected=cmd, stop=True
            )
            if (
                row["cancelled"]
                and row["started_at"]
                and not row["result"]
                and not row["stopped_by"]
            ):
                return row["receipt_id"]
            return None

    async def stopped(self, queue, scope, cmd, receipt, proof: UUID):
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, _, _ = await self._load(queue, cur, scope, key, expected=cmd, stop=True)
            if not isinstance(proof, UUID) or row["receipt_id"] != receipt or not row["started_at"]:
                raise Rejected(409, "FEATURE_MISMATCH")
            await cur.execute(
                """UPDATE runtime.rt_feature SET stopped_by=%s
               WHERE command_id=%s AND cancelled AND stopped_by IS NULL""",
                (proof, key),
            )
            return bool(cur.rowcount)

    async def finish(self, queue, scope, cmd, receipt, result: Result):
        """원 기능의 결과와 사건을 함께 저장한다. 아직 대기가 없어도 된다."""
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, run, spec = await self._load(queue, cur, scope, key, expected=cmd)
            if not row["started_at"] or row["receipt_id"] != receipt:
                raise Rejected(409, "FEATURE_MISMATCH")
            if row["cancelled"] or row["conflicted"]:
                raise Rejected(409, "FEATURE_CLOSED")
            if row["result"] is not None:
                if row["result"] == result.model_dump(mode="json"):
                    return row["event_id"]
                # 1차 결과는 덮어쓰지 않는다. 충돌은 예외로 롤백하지 않고 확정한다.
                await cur.execute(
                    "UPDATE runtime.rt_feature SET conflicted=true WHERE command_id=%s", (key,)
                )
                if run["state"] != "ended" and (
                    run["job_id"] == cmd.ticket.job_id
                    or (
                        cmd.call
                        and (
                            run["resume_call_id"] == cmd.call
                            or await one(
                                cur,
                                """SELECT 1 FROM runtime.rt_model_wait WHERE run_id=%s AND model_call_id=%s
                           AND consumed IS NULL""",
                                (cmd.ticket.run_id, cmd.call),
                            )
                        )
                    )
                ):
                    await stop_run(cur, cmd.ticket.run_id, "unconfirmed")
                return None
            if run["state"] == "ended":
                raise Rejected(409, "FEATURE_CLOSED")
            self.validate(cmd, receipt, result)
            _authorize(spec, cmd, result)
            event = uuid4()
            await cur.execute(
                """UPDATE runtime.rt_feature_reply SET result=%s,event_id=%s
                WHERE command_id=%s AND result IS NULL""",
                (Jsonb(result.model_dump(mode="json")), event, key),
            )
            return event

    async def deliver(self, queue, scope, cmd, receipt, event_id):
        """수신함에 원 사건을 연결하고 모델 대조를 앞당긴다. 전송·재개 권한은 없다."""
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, _, spec = await self._load(queue, cur, scope, key, expected=cmd)
            if not row["result"] or row["receipt_id"] != receipt or row["event_id"] != event_id:
                raise Rejected(409, "FEATURE_MISMATCH")
            if row["cancelled"] or row["conflicted"]:
                raise Rejected(409, "FEATURE_CLOSED")
            result = self.result(cmd, row)
            _authorize(spec, cmd, result)
            if row["received_at"]:
                return False
            await cur.execute(
                """INSERT INTO runtime.rt_feature_inbox(command_id,event_id)
                VALUES (%s,%s)""",
                (key, event_id),
            )
            if cmd.call and not row["consumed"]:
                await cur.execute(
                    """UPDATE runtime.rt_model_wait SET wake_at=clock_timestamp()
                    WHERE run_id=%s AND claim_id=%s AND model_call_id=%s AND receipt_id=%s
                    AND remaining>0 AND consumed IS NULL""",
                    (cmd.ticket.run_id, cmd.ticket.claim_id, cmd.call, receipt),
                )
                await notify(cur)
            return True

    def result(self, cmd, row):
        if row["cancelled"] or row["conflicted"] or not row["used_at"] or not row["started_at"]:
            raise Rejected(403, "FORBIDDEN")
        try:
            kind = (
                BrowserClosed
                if isinstance(cmd.request, BrowserOpen)
                else Choice
                if cmd.call
                else ReadResult
            )
            result = kind.model_validate(row["result"])
        except ValidationError:
            raise Rejected(403, "FORBIDDEN") from None
        self.validate(cmd, row["receipt_id"], result)
        return result

    async def direct(self, queue, scope, cmd):
        """인계 전 현재 Worker만 직접 수용한다. 인계가 먼저면 원 티켓은 무효다."""
        key = cmd.key.command_id
        async with queue._request("FEATURE_UNCONFIRMED") as cur:
            _, row, _, spec = await self._load(queue, cur, scope, key, expected=cmd, active=True)
            if row["consumed"] or row["result"] is None:
                return None
            result = self.result(cmd, row)
            _authorize(spec, cmd, result)
            await consume(cur, cmd)
            return result


async def consume(cur, cmd):
    await cur.execute(
        """UPDATE runtime.rt_feature SET consumed=true WHERE command_id=%s
        AND NOT consumed AND NOT cancelled AND NOT conflicted AND deadline>clock_timestamp()""",
        (cmd.key.command_id,),
    )
    if not cur.rowcount:
        raise Rejected(403, "FORBIDDEN")
