"""같은 거래에서 접수할 수 있는 memory_select만 인계한다. 실제 Gateway는 미등록이다."""

from abc import ABC, abstractmethod
from datetime import timedelta
from typing import Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ValidationError

from app.contracts.task import Scope

from .commands import Candidate as Candidate
from .commands import ModelPause as ModelPause
from .commands import Producer, Record, Rejected, Ticket, Version
from .store import advance, emit, one, owner, stop_run


class Origin(Record):
    ticket: Ticket
    scope: Scope
    task_id: UUID
    input_id: UUID
    goal_version: Version
    handler: str
    producer: Producer
    pause: ModelPause


class FeatureKey(Record):
    command_id: UUID
    reservation_id: UUID
    service_id: UUID
    route_generation: Version
    contract: Literal[1] = 1


class Admission(Record):
    origin: Origin
    receipt_id: UUID
    feature: FeatureKey | None = None


class Completion(Record):
    admission: Admission
    status: Literal["finished"]
    availability: Literal["ready", "unavailable"]
    state_version: Version
    attempt_id: UUID
    result_version: Version


class Selection(Record):
    completion: Completion
    output_guard_id: UUID
    result_id: UUID
    required: tuple[Version, ...] = ()
    supporting: tuple[Version, ...] = ()


class _SavedWait(BaseModel):
    """대기 행과 원 티켓에서 대조에 필요한 열만 읽는다."""

    run_id: UUID
    claim_id: UUID
    model_call_id: UUID
    decision_id: UUID
    interrupt_id: UUID
    receipt_id: UUID
    deadline: AwareDatetime
    admission: Admission
    source_ticket: dict
    confirmed: Selection | None
    next_job: UUID | None
    consumed: str | None


def _verified_wait(run, row):
    try:
        saved = _SavedWait.model_validate(row)
    except ValidationError:
        raise Rejected(403, "FORBIDDEN") from None
    origin = saved.admission.origin
    pause = origin.pause
    ticket = origin.ticket.model_dump(mode="json")
    source = saved.source_ticket
    if (
        saved.run_id != run["run_id"]
        or origin.ticket.run_id != saved.run_id
        or origin.ticket.claim_id != saved.claim_id
        or origin.ticket.kind != "think"
        or any(source.get(k) != value for k, value in ticket.items())
        or not source.get("entry_id")
        or not source.get("settled")
        or saved.model_call_id != pause.model_call_id
        or saved.decision_id != pause.decision_id
        or saved.interrupt_id != pause.interrupt_id
        or saved.receipt_id != saved.admission.receipt_id
        or saved.deadline != min(pause.deadline, pause.use_until)
    ):
        raise Rejected(403, "FORBIDDEN")
    if saved.next_job and (
        saved.consumed != "ready"
        or not saved.confirmed
        or saved.confirmed.completion.admission != saved.admission
        or saved.confirmed.completion.availability != "ready"
    ):
        raise Rejected(403, "FORBIDDEN")
    return saved


class Adapter(ABC):
    """등록된 로컬 담당의 SQL만 실행한다. 전송·과금·별도 커밋은 허용하지 않는다."""

    accepts_feature = False

    def validate_binding(self, admission: Admission, selection: Selection | None = None):
        """기능 서버에서 접수한 결과를 로컬 선택 결과로 바꿔 읽지 않는다."""
        if admission.feature is not None:
            raise Rejected(403, "FORBIDDEN")

    async def consume(self, cur, admission: Admission):
        """별도 명령이 있는 경우 그 결과와 후속 Job을 같은 거래로 확정한다."""

    @abstractmethod
    async def admit(self, cur, origin: Origin) -> Admission:
        """원 위치와 후보 버전, 자격, 예산을 대조하고 같은 커서로 최초 접수를 저장한다."""

    @abstractmethod
    async def inspect(self, cur, admission: Admission) -> Completion | None:
        """Core 원장에 확정된 원 시도만 조회한다. 미확인은 None이다."""

    @abstractmethod
    async def receive(self, cur, admission: Admission) -> Selection | None:
        """Memory가 원 후보 번호 전체와 버전, 출처, 용도별 L4를 확인한 결과만 조회한다."""


def _origin(run, ticket, pause):
    return Origin(
        ticket=ticket,
        scope=run["owner"],
        task_id=run["task_id"],
        input_id=run["request"]["input_id"],
        goal_version=run["goal_version"],
        handler=run["handler"],
        producer=run["producer"],
        pause=pause,
    )


def _authorize(spec, origin, run, selection=None):
    if not isinstance(spec.memory_select, Adapter):
        raise Rejected(503, "MODEL_HANDOFF_DISABLED")
    pause = origin.pause
    if (
        spec.key != origin.handler
        or origin.ticket.kind != "think"
        or origin.ticket.run_id != run["run_id"]
        or origin != _origin(run, origin.ticket, pause)
    ):
        raise Rejected(403, "FORBIDDEN")

    def require(role, ref):
        spec.require(origin.scope, origin.producer, role, ref)

    require("input", origin.input_id)
    if origin.producer == Producer.SCHEDULE:
        require("schedule", UUID(run["source_key"].split("/")[0]))
    require("checkpoint", pause.checkpoint_id)
    require("plan", pause.plan_id)
    require("proof", pause.input_guard_id)
    for item in pause.candidates:
        require("memory_candidate", item.item_id)
    if selection:
        require("proof", selection.output_guard_id)
        require("model_result", selection.result_id)


async def bind(cur, run, ticket: Ticket, outcome: ModelPause, spec):
    """settle의 Run·티켓 잠금 안에서 호출한다. 실패 시 최초 접수까지 함께 롤백한다."""
    try:
        async with cur.connection.transaction():
            row = await _adopt(cur, run, ticket, outcome, spec)
    except (Rejected, ValidationError) as exc:
        # 지원하지 않는 인계, 충돌 또는 권한 거부로 다른 Worker까지 중단하지 않는다.
        denied = isinstance(exc, Rejected) and exc.status == 403
        await stop_run(cur, ticket.run_id, "forbidden" if denied else "failed")
        return
    await _inspect(cur, spec, run, row)


async def _adopt(cur, run, ticket, outcome, spec):
    pause = ModelPause.model_validate(outcome.model_dump())
    origin = _origin(run, ticket, pause)
    _authorize(spec, origin, run)
    deadline = min(pause.deadline, pause.use_until)
    if not await one(
        cur,
        """SELECT 1 WHERE clock_timestamp()<%s AND NOT EXISTS (
            SELECT FROM runtime.rt_model_wait WHERE run_id=%s AND
              (model_call_id=%s OR decision_id=%s OR interrupt_id=%s OR consumed IS NULL))""",
        (deadline, ticket.run_id, pause.model_call_id, pause.decision_id, pause.interrupt_id),
    ):
        raise Rejected(409, "MODEL_WAIT_CONFLICT")
    # 등록 버전이 같아도 원격 접수를 로컬 원장에 다시 만들 수 없다.
    if not spec.memory_select.accepts_feature and await one(
        cur,
        """SELECT 1 FROM runtime.rt_feature WHERE run_id=%s AND model_call_id IS NOT NULL
           AND (claim_id=%s OR model_call_id=%s OR branch_id=%s OR interrupt_id=%s)""",
        (
            ticket.run_id,
            ticket.claim_id,
            pause.model_call_id,
            pause.decision_id,
            pause.interrupt_id,
        ),
    ):
        raise Rejected(409, "MODEL_WAIT_CONFLICT")
    admission = await spec.memory_select.admit(cur, origin)
    if not isinstance(admission, Admission) or admission.origin != origin:
        raise Rejected(409, "MODEL_ADMISSION_MISMATCH")
    spec.memory_select.validate_binding(admission)
    row = await one(
        cur,
        """INSERT INTO runtime.rt_model_wait
        (run_id,claim_id,model_call_id,decision_id,interrupt_id,receipt_id,admission,
         deadline,wake_at,remaining)
        SELECT %s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp(),%s
        WHERE clock_timestamp()<%s ON CONFLICT DO NOTHING RETURNING *""",
        (
            ticket.run_id,
            ticket.claim_id,
            pause.model_call_id,
            pause.decision_id,
            pause.interrupt_id,
            admission.receipt_id,
            Jsonb(admission.model_dump(mode="json")),
            deadline,
            pause.rechecks + 1,
            deadline,
        ),
    )
    if not row:
        raise Rejected(409, "MODEL_WAIT_CONFLICT")
    await cur.execute(
        """UPDATE runtime.rt_run SET state='waiting',job_id=NULL,kind=NULL,lane=NULL,resume_call_id=NULL,
        ready_at=NULL,start_before=NULL,tool=NULL,checkpoint_id=%s WHERE run_id=%s""",
        (pause.checkpoint_id, ticket.run_id),
    )
    await emit(cur, ticket.run_id, "model_wait")
    return row


async def _inspect(cur, spec, run, row):
    """대기 소유자가 두 원본을 각각 읽는다. 조회 실패를 새 제출로 바꾸지 않는다."""
    run_id = run["run_id"]
    admission = Admission.model_validate(row["admission"])
    origin = admission.origin
    pause = origin.pause
    if not row["remaining"]:
        return None
    await cur.execute(
        """UPDATE runtime.rt_model_wait SET remaining=remaining-1,
             wake_at=CASE WHEN remaining=1 THEN deadline
                     ELSE least(clock_timestamp()+(deadline-clock_timestamp())/2,
                                clock_timestamp()+%s) END
           WHERE run_id=%s AND consumed IS NULL""",
        (timedelta(seconds=pause.interval_seconds), run_id),
    )
    try:
        _authorize(spec, origin, run)
        spec.memory_select.validate_binding(admission)
        completion = await spec.memory_select.inspect(cur, admission)
        if not isinstance(completion, Completion) or completion.admission != admission:
            return None
        if completion.status != "finished":
            return None
        if completion.availability == "unavailable":
            await stop_run(cur, run_id, "failed")
            return None
        if completion.availability != "ready":
            return None
        selection = await spec.memory_select.receive(cur, admission)
        if not isinstance(selection, Selection) or selection.completion != completion:
            return None
        _authorize(spec, origin, run, selection)
        spec.memory_select.validate_binding(admission, selection)
    except Rejected as exc:
        if exc.status == 403:
            await stop_run(cur, run_id, "forbidden")
        # 조회가 미확인이면 원 기한 안에서 같은 접수만 대조한다.
        return None
    now = (await one(cur, "SELECT clock_timestamp() AS stamp"))["stamp"]
    if now >= row["deadline"]:
        await stop_run(cur, run_id, "expired")
        return None
    try:
        await spec.memory_select.consume(cur, admission)
    except Rejected:
        await stop_run(cur, run_id, "unconfirmed")
        return None
    job = await advance(
        cur,
        run_id,
        "think",
        "user" if origin.producer == Producer.DIRECT else "background",
        checkpoint_id=pause.checkpoint_id,
        start_before=pause.use_until,
        resume_call_id=pause.model_call_id,
    )
    await cur.execute(
        """UPDATE runtime.rt_model_wait SET consumed='ready',received_at=%s,confirmed=%s,next_job=%s
           WHERE run_id=%s AND consumed IS NULL""",
        (now, Jsonb(selection.model_dump(mode="json")), job, run_id),
    )
    if not cur.rowcount:
        raise Rejected(409, "MODEL_WAIT_CONFLICT")
    await emit(cur, run_id, "model_ready")
    return job


async def _reconcile(cur, registry, run, call_id):
    row = await one(
        cur,
        """SELECT m.*,to_jsonb(h) AS source_ticket FROM runtime.rt_model_wait m
           LEFT JOIN runtime.rt_ticket h ON h.claim_id=m.claim_id
           WHERE m.run_id=%s AND m.model_call_id=%s FOR UPDATE OF m""",
        (run["run_id"], call_id),
    )
    if not row or (row["consumed"] and not row["next_job"]):
        return None
    if not row["consumed"]:
        if run["state"] != "waiting":
            return None
        if row["deadline"] <= (await one(cur, "SELECT clock_timestamp() AS stamp"))["stamp"]:
            await stop_run(cur, run["run_id"], "expired")
            return None
    try:
        saved = _verified_wait(run, row)
    except Rejected:
        # 손상된 활성 대기만 닫는다. 과거 통지로 이미 진행한 Run을 종료하지 않는다.
        if not row["consumed"]:
            await stop_run(cur, run["run_id"], "unconfirmed")
        return None
    if saved.next_job:
        if run["resume_call_id"] != saved.model_call_id or run["job_id"] != saved.next_job:
            return None
        return saved.next_job
    origin = saved.admission.origin
    if (
        origin.ticket.generation != run["generation"]
        or origin.pause.checkpoint_id != run["checkpoint_id"]
    ):
        await stop_run(cur, run["run_id"], "unconfirmed")
        return None
    if run["handler"] not in registry.keys():
        return None
    spec = registry.lookup(run["handler"])
    if not isinstance(spec.memory_select, Adapter):
        return None
    # 같은 구간에 중복 도착한 통지는 다음 정기 조회를 앞당겨 소진하지 않는다.
    # 마지막 기회도 마감 전으로 잡고 통지·sweep 중 먼저 잠근 한 곳만 조회한다.
    if row["wake_at"] > (await one(cur, "SELECT clock_timestamp() AS now"))["now"]:
        return None
    return await _inspect(cur, spec, run, row)


async def reconcile(queue, scope: Scope, run_id: UUID, model_call_id: UUID):
    """통지는 단서로만 사용한다. 확정 뒤 응답을 잃어도 같은 후속 Job만 찾는다."""
    async with queue._request("MODEL_UNCONFIRMED") as cur:
        run = await one(
            cur,
            """SELECT r.*,t.owner,t.handler,t.producer,t.request,t.source_key
               FROM runtime.rt_run r JOIN runtime.rt_task t USING(task_id)
               WHERE r.run_id=%s AND t.owner=%s FOR UPDATE OF r""",
            (run_id, owner(scope)),
        )
        if not run:
            raise Rejected(404, "NOT_FOUND")
        return await _reconcile(cur, queue.registry, run, model_call_id)


async def sweep(cur, registry):
    supported = [
        key for key in registry.keys() if isinstance(registry.lookup(key).memory_select, Adapter)
    ]
    await cur.execute(
        """SELECT r.*,t.owner,t.handler,t.producer,t.request,t.source_key,m.model_call_id
           FROM runtime.rt_run r JOIN runtime.rt_task t USING(task_id)
           JOIN runtime.rt_model_wait m USING(run_id)
           WHERE m.consumed IS NULL AND m.wake_at<=statement_timestamp()
           AND (t.handler=ANY(%s::text[]) OR m.deadline<=statement_timestamp())
           ORDER BY m.wake_at,r.run_id LIMIT 100 FOR UPDATE OF r SKIP LOCKED""",
        (supported,),
    )
    rows = await cur.fetchall()
    for run in rows:
        await _reconcile(cur, registry, run, run["model_call_id"])
    return len(rows)


def restore(run, ticket, spec):
    """진입과 효과 경계마다 저장한 원 위치와 현재 권한을 대조한다."""
    if run.get("model_resume") is None:
        if run["resume_call_id"] is not None:
            raise Rejected(403, "FORBIDDEN")
        return None
    saved = _verified_wait(run, run["model_resume"])
    selection = saved.confirmed
    if (
        not selection
        or saved.next_job != ticket.job_id
        or run["resume_call_id"] != saved.model_call_id
        or not saved.source_ticket["released"]
    ):
        raise Rejected(403, "FORBIDDEN")
    origin = saved.admission.origin
    _authorize(spec, origin, run, selection)
    spec.memory_select.validate_binding(saved.admission, selection)
    if (
        ticket.kind != "think"
        or not run["model_use_valid"]
        or run["start_before"] != origin.pause.use_until
        or origin.ticket.generation >= ticket.generation
        or run["checkpoint_id"] != origin.pause.checkpoint_id
    ):
        raise Rejected(403, "FORBIDDEN")
    return selection.result_id


async def resume(queue, ticket: Ticket) -> Selection:
    """후속 Worker에게만 중단 위치와 검증된 참조를 제공한다."""
    from .jobs import current, locked

    async with queue.transaction() as cur:
        run, row = await locked(cur, ticket)
        if not current(run, row) or not row["entry_id"] or not run["model_resume"]:
            raise Rejected(409, "STALE_TICKET")
        queue._load(run, ticket)
        return Selection.model_validate(run["model_resume"]["confirmed"])
