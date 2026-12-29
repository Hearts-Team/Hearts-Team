"""제안별 최초 실행과 요청별 접수를 함께 기록한다. 실행 본문은 별도로 만료된다."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from langgraph.store.base import PutOp
from langgraph.store.memory import InMemoryStore
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, ValidationError
from pydantic.dataclasses import dataclass

from app.contracts import Scope
from app.core.config import RUNTIME_RETENTION_MINUTES

from .check_state import ApprovedStep, ClosedCheck, ExecutionState, identify_target
from .checkpoint import RUNS, RuntimeStore, Storage
from .state import Mode

_PROPOSALS = ("check_proposals",)
_PROBLEMS = ("check_problems",)
_REQUESTS = ("check_requests",)
_EXPIRY = ("check_body_ttl",)
_TARGETS = ("check_targets",)
_TTL = timedelta(minutes=RUNTIME_RETENTION_MINUTES)


class CheckConflict(Exception):
    """기존 요청과 충돌하거나 이미 바뀐 실행이다."""


class CheckCorrupt(ValueError):
    """접수와 실행을 대조할 수 없다. 손상된 행을 빈 기록으로 간주하지 않는다."""


_TargetPhase = Literal["entered", "confirmed", "alternative", "unknown", "blocked", "unchanged"]


@dataclass(frozen=True)
class TargetChange:
    """발신 한 건의 대상 이력. 최초 진입 전에는 이전 미확인 작업이 없는지 확인해야 한다."""

    key: str
    operation_id: UUID
    until: AwareDatetime
    phase: _TargetPhase
    previous_operation_id: UUID | None = None
    history_complete: StrictBool = False


class _TargetGuard(BaseModel, extra="forbid"):
    run_id: UUID
    problem_key: str
    basis_digest: str
    operation_id: UUID
    status: _TargetPhase
    until: AwareDatetime


class _Entry(BaseModel):
    action: dict
    action_digest: str | None = None
    entered_at: AwareDatetime | None = None


class _Progress(BaseModel):
    """저장소가 직접 대조하는 실행 필드. 결과 근거는 호출부에서 검증한다."""

    cancelled: StrictBool = False
    finished: StrictBool = False
    suspended_version: int | None = Field(default=None, strict=True, gt=0)
    phone: _Entry | None = None
    calendar: _Entry | None = None


class _Identity(BaseModel):
    scope: Scope
    proposal_id: UUID
    problem_key: str = Field(pattern="^[0-9a-f]{64}$")
    request_id: UUID
    run_id: UUID

    def matches(self, other: "_Identity") -> bool:
        return (
            self.scope == other.scope
            and self.proposal_id == other.proposal_id
            and self.problem_key == other.problem_key
            and self.request_id == other.request_id
            and self.run_id == other.run_id
        )


class _Receipt(_Identity, extra="forbid"):
    until: AwareDatetime


class _Revision(_Identity):
    task_id: UUID | None = None
    model_mode: Mode = "mock"
    model_digest: str | None = None
    version: int = Field(strict=True, gt=0)
    transition_id: UUID


def _revision(run_id: UUID, record: dict) -> _Revision:
    try:
        if "closed_check" in record and len(record) != 1:
            raise ValueError
        revision = _Revision.model_validate(record.get("closed_check", record.get("check")))
        if revision.run_id != run_id or record.get("run_id", str(run_id)) != str(run_id):
            raise ValueError
        return revision
    except ValueError:
        raise CheckCorrupt("확인 실행의 식별자와 버전을 검증할 수 없습니다.") from None


def _deadline(value: dict) -> datetime:
    try:
        end = datetime.fromisoformat(value["until"])
        if end.tzinfo is not None:
            return end
    except (KeyError, ValueError, TypeError):
        pass
    raise CheckCorrupt("확인 기록의 보관 기한을 확인할 수 없습니다.")


def _owner(scope: Scope) -> str:
    return f"{scope.user_id}:{scope.assistant_id}:{scope.account_id}"


def _entry_key(identity: _Identity | ClosedCheck, step: ApprovedStep) -> str:
    if (
        step.grant.owner != identity.scope
        or step.grant.run_id != identity.run_id
        or step.candidate.proposal_id != identity.proposal_id
    ):
        raise CheckCorrupt("발신 이력의 소유 범위가 다릅니다.")
    refs = step.candidate.target_refs
    return identify_target(identity.scope, refs) if refs.target_ref else identity.problem_key


def _last_entry(revision: _Revision, record: dict) -> tuple[str, ApprovedStep] | None:
    """새 승인 후 아직 발신하지 않은 경우에는 실제로 진입한 직전 작업을 대조한다."""
    state = record.get("closed_check", record.get("check"))
    if state.get("execution") is None:
        return None
    execution = ExecutionState.model_validate(state["execution"])
    for step in (execution, *reversed(execution.history)):
        if not step.phone.entered_at:
            continue
        if step.grant.task_id != revision.task_id:
            raise CheckCorrupt("발신 이력의 업무가 다릅니다.")
        return _entry_key(revision, step), step
    return None


def _never_dialed(step: ApprovedStep) -> bool:
    """걸지 않았다고 확인된 최초 발신인가. 앞서 실제로 통화한 실행의 추가 발신은 해당하지 않는다."""
    report = step.phone.evidence
    earlier = getattr(step, "history", ())
    return bool(
        report
        and report.dispatch == "not_sent"
        and not any(previous.phone.entered_at for previous in earlier)
    )


def _verify_guard(revision: _Revision, step: ApprovedStep, raw: dict | None) -> None:
    if not raw:
        raise CheckCorrupt("보관 중인 발신 이력이 없습니다.")
    guard = _TargetGuard.model_validate(raw)
    phone = step.phone
    report = phone.evidence
    if (
        guard.run_id != revision.run_id
        and guard.operation_id != phone.action.operation_id
        and guard.until >= step.target_until
        and _never_dialed(step)
    ):
        # 걸지 않고 끝난 예약에는 나중에 승인한 실행이 전화할 수 있고, 이력도 그 실행의 것으로 바뀐다.
        return
    can_follow_up = bool(
        report
        and report.effect == "unchanged"
        and report.target_match == "same"
        and report.answer == "alternatives"
    )
    if (
        guard.run_id != revision.run_id
        or guard.problem_key != revision.problem_key
        or guard.basis_digest != step.grant.basis_digest
        or guard.operation_id != phone.action.operation_id
        or guard.until < step.target_until
        or (guard.status == "entered") != (phone.observed_at is None)
        or (guard.status == "alternative") != can_follow_up
    ):
        raise CheckCorrupt("실행과 동일 예약의 발신 이력이 다릅니다.")


def _grant(check: dict) -> dict:
    # 후속 질문으로 대기 중이라면 승인 원본은 실행 기록에 남는다.
    return check.get("grant") or check["execution"]["grant"]


def _check_execution(
    current: dict, record: dict, now: datetime, target: TargetChange | None, preserve_ttl: bool
) -> None:
    old, new = current["check"], record["check"]
    before = _Progress.model_validate(old.get("execution", {}))
    after = _Progress.model_validate(new.get("execution", {}))
    if (before.cancelled and not after.cancelled) or (before.finished and not after.finished):
        raise CheckConflict
    if preserve_ttl:
        # 표식은 방금 커밋한 버전만 증명한다. 생성·소진과 새 작업 진입은 묶을 수 없다.
        previous, marker = before.suspended_version, after.suspended_version
        expected = dict(
            old,
            version=new["version"],
            transition_id=new["transition_id"],
            execution=dict(old["execution"], suspended_version=marker),
        )
        if (
            target
            or after.cancelled
            or after.finished
            or (previous, marker) not in ((None, new["version"]), (old["version"], None))
            or record != dict(current, check=expected)
        ):
            raise CheckConflict
        return
    if before.suspended_version is not None or after.suspended_version is not None:
        raise CheckConflict

    phone_entry = bool(target and target.phase == "entered")
    if not target and before.phone and before.phone.entered_at:
        # 이미 진입한 P의 보고는 대상 이력과 함께만 갱신한다.
        if old["execution"]["phone"] != new["execution"]["phone"]:
            raise CheckConflict
    for kind in ("phone", "calendar"):
        prior, step = getattr(before, kind), getattr(after, kind)
        if prior and prior.entered_at:
            if kind == "phone" and phone_entry:
                if target.previous_operation_id is None or prior.action["operation_id"] != str(
                    target.previous_operation_id
                ):
                    raise CheckConflict
            else:
                # 취소 뒤 확인된 사실은 남길 수 있지만, 횟수나 작업 ID를 되돌릴 수 없다.
                if step != prior:
                    raise CheckConflict
                continue
        elif prior and step and prior.action != step.action:
            raise CheckConflict
        entering = step is not None and step.entered_at is not None
        if kind == "phone" and entering != phone_entry:
            raise CheckConflict
        if not entering:
            continue
        if (
            after.cancelled
            or after.finished
            or step.entered_at != now
            or _grant(old) != _grant(new)
            or (kind == "calendar" and target)
        ):
            raise CheckConflict
        grant = _grant(old)[kind]
        deadline = grant["requirements"]["dial_before"] if kind == "phone" else grant["send_before"]
        if now >= datetime.fromisoformat(deadline):
            raise CheckConflict


def _settled(phase: _TargetPhase, called_before: bool) -> _TargetPhase:
    """blocked는 그 예약에 전화가 한 통도 나가지 않았다는 뜻으로만 남긴다.

    대안을 들은 뒤의 추가 발신이 막혔으면 이미 통화한 예약이다. 다른 실행이 처음부터 다시 걸지 못한다.
    """
    return "unchanged" if phase == "blocked" and called_before else phase


def _update_guard(
    raw: dict, target: TargetChange, current: dict, record: dict, now: datetime
) -> _TargetGuard:
    old, new = current["check"], record["check"]
    until = _deadline(raw)
    if (
        until <= now
        or target.until <= now
        or old["basis_digest"] != new["basis_digest"]
        or (old["selection"].get("target_key") or old["problem_key"]) != target.key
        or old["selection"].get("target_key") != new["selection"].get("target_key")
        or _grant(old)["phone"]["operation_id"] != str(target.operation_id)
        or new["execution"]["phone"]["action"]["operation_id"] != str(target.operation_id)
        or not new["execution"]["phone"].get("entered_at")
    ):
        raise CheckConflict
    guard = _TargetGuard(
        run_id=old["run_id"],
        problem_key=old["problem_key"],
        basis_digest=old["basis_digest"],
        operation_id=target.operation_id,
        status=_settled(target.phase, target.previous_operation_id is not None),
        until=max(until, target.until) if target.phase == "entered" else until,
    )
    if set(raw) == {"status", "until"} and raw["status"] == "unknown":
        # 비어 있는 행만으로는 최초 예약인지, 과거 이력이 만료된 것인지 알 수 없다.
        if not target.history_complete or target.phase != "entered" or target.previous_operation_id:
            raise CheckConflict
        return guard
    previous = _TargetGuard.model_validate(raw)
    if (
        target.phase == "entered"
        and previous.status == "blocked"
        and previous.run_id != guard.run_id
        and previous.operation_id != guard.operation_id
        and target.history_complete
        and target.previous_operation_id is None
    ):
        # 앞선 실행이 전화를 걸지 않았다고 확인됐을 때만 새로 승인한 실행에 자리를 내준다.
        return guard
    if (
        previous.run_id != guard.run_id
        or previous.problem_key != guard.problem_key
        or previous.basis_digest != guard.basis_digest
    ):
        raise CheckConflict
    if target.phase == "entered":
        if (
            previous.status != "alternative"
            or previous.operation_id != target.previous_operation_id
            or previous.operation_id == guard.operation_id
        ):
            raise CheckConflict
    elif (
        previous.status not in ("entered", "unknown") or previous.operation_id != guard.operation_id
    ):
        raise CheckConflict
    return guard


class _Rows:
    """메모리에서는 검증을 마친 뒤 한 배치로, PostgreSQL에서는 한 트랜잭션으로 쓴다."""

    def __init__(self, db: InMemoryStore | AsyncConnection, now: datetime):
        self.db = db
        self.now = now
        self.batch: list[PutOp] = []
        self.run_until: datetime | None = None

    async def get(self, namespace: tuple[str], key: str) -> dict | None:
        if isinstance(self.db, InMemoryStore):
            item = self.db.get(namespace, key)
            if item is None:
                return None
            if not isinstance(item.value, dict):
                raise CheckCorrupt("확인 기록의 형식이 올바르지 않습니다.")
            if namespace == RUNS and (
                item.value.get("check") is not None or "closed_check" in item.value
            ):
                expiry = self.db.get(_EXPIRY, key)
                if expiry is None:
                    raise CheckCorrupt("확인 실행의 보관 기한이 없습니다.")
                self.run_until = _deadline(expiry.value)
                if self.run_until <= self.now:
                    self.batch.extend((PutOp(RUNS, key, None), PutOp(_EXPIRY, key, None)))
                    return None
            return deepcopy(item.value)
        # 행을 먼저 잠가 저장 응답을 잃은 전이가 끝날 때까지 기다린다.
        # 기한은 잠금 대기까지 지난 뒤의 DB 시각을 써야 한다.
        lock = " FOR UPDATE" if namespace in (RUNS, _TARGETS) else ""
        row = await self.db.execute(
            "WITH selected AS MATERIALIZED ("
            "SELECT value, expires_at FROM store WHERE prefix=%s AND key=%s" + lock + ") "
            "SELECT value, expires_at, clock_timestamp() AS checked_at FROM selected",
            (namespace[0], key),
        )
        found = await row.fetchone()
        if found is None:
            return None
        if found["expires_at"] is None or not isinstance(found["value"], dict):
            raise CheckCorrupt("확인 기록의 형식이나 보관 기한이 올바르지 않습니다.")
        if namespace == RUNS:
            self.run_until = found["expires_at"]
        if namespace in (RUNS, _TARGETS):
            self.now = found["checked_at"]
        return found["value"] if found["expires_at"] > found["checked_at"] else None

    async def put(
        self,
        namespace: tuple[str],
        key: str,
        value: dict,
        until: datetime,
        *,
        update=False,
        preserve_ttl=False,
    ) -> None:
        if isinstance(self.db, InMemoryStore):
            self.batch.append(PutOp(namespace, key, deepcopy(value), index=False))
            if namespace == RUNS and not preserve_ttl:
                self.batch.append(PutOp(_EXPIRY, key, {"until": until.isoformat()}, index=False))
            return

        # 신규 실행은 일반 실행을 덮어쓰지 않는다. 접수 키는 만료된 행만 재사용한다.
        if preserve_ttl:
            # 중단 표식의 생성·소진으로 실행의 보관 기한을 늘리지 않는다.
            cursor = await self.db.execute(
                "UPDATE store SET value=%s WHERE prefix=%s AND key=%s "
                "AND expires_at > clock_timestamp()",
                (Jsonb(value), namespace[0], key),
            )
        elif update:
            cursor = await self.db.execute(
                "UPDATE store SET value=%s, updated_at=clock_timestamp(), "
                "expires_at=COALESCE(%s::timestamptz,clock_timestamp()+%s) WHERE prefix=%s AND key=%s "
                "AND expires_at > clock_timestamp()",
                (Jsonb(value), None if namespace == RUNS else until, _TTL, namespace[0], key),
            )
        else:
            cursor = await self.db.execute(
                "INSERT INTO store (prefix,key,value,expires_at,ttl_minutes) "
                "VALUES (%s,%s,%s,COALESCE(%s::timestamptz,clock_timestamp()+%s),%s) "
                "ON CONFLICT (prefix,key) DO UPDATE SET value=EXCLUDED.value, "
                "expires_at=EXCLUDED.expires_at, ttl_minutes=EXCLUDED.ttl_minutes, "
                "created_at=EXCLUDED.created_at, updated_at=clock_timestamp() "
                "WHERE store.prefix <> %s AND store.expires_at <= clock_timestamp()",
                (
                    namespace[0],
                    key,
                    Jsonb(value),
                    None if namespace == RUNS else until,
                    _TTL,
                    RUNTIME_RETENTION_MINUTES if namespace == RUNS else None,
                    RUNS[0],
                ),
            )
        if cursor.rowcount != 1:
            raise CheckConflict


class CheckStore:
    def __init__(self, storage: Storage, now: Callable[[], datetime]):
        self.storage = storage
        self.now = now
        self.quarantined: set[UUID] = set()
        # 복원 중 발견한 이력 누락은 같은 예약의 다른 제안에도 적용한다.
        self._guard_gaps: dict[str, datetime] = {}

    def _hold(self, key: str, until: datetime) -> None:
        self._guard_gaps[key] = max(self._guard_gaps.get(key, until), until)

    def hold_unverified_target(self, run_id: UUID, record: dict) -> None:
        """본문 복원이 실패해도 독립적으로 검증할 수 있는 진입 참조만 차단에 사용한다."""
        state = record.get("closed_check", record.get("check"))
        if not isinstance(state, dict) or not isinstance(state.get("execution"), dict):
            return
        try:
            identity = _Identity.model_validate(state)
        except ValidationError:
            return
        if identity.run_id != run_id:
            return
        execution = state["execution"]
        history = execution.get("history")
        previous = reversed(history) if isinstance(history, list) else ()
        for raw in (execution, *previous):
            if not isinstance(raw, dict):
                continue
            try:
                step = ApprovedStep.model_validate(
                    {name: raw[name] for name in ApprovedStep.model_fields if name in raw}
                )
                if not step.phone.entered_at or str(step.grant.task_id) != state.get("task_id"):
                    continue
                key = _entry_key(identity, step)
            except ValueError:
                continue
            if step.target_until > self.now():
                self._hold(key, step.target_until)
            return

    @asynccontextmanager
    async def _transaction(self, lock: str | None = None) -> AsyncIterator[_Rows]:
        store = self.storage.store
        if isinstance(store, InMemoryStore):
            async with self.storage.check_lock:
                rows = _Rows(store, self.now())
                yield rows
                if rows.batch:
                    store.batch(rows.batch)
            return
        if not isinstance(store, RuntimeStore):
            raise RuntimeError("접수를 원자적으로 저장할 수 없습니다.")
        async with store.conn.connection() as conn, conn.transaction():
            if lock is not None:
                # 최초 접수도 제안·요청·문제 키를 읽기 전에 같은 소유 범위에서 직렬화한다.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock,))
            yield _Rows(conn, self.now())

    async def _receipt(
        self, rows: _Rows, namespace: tuple[str], scope: Scope, key: UUID | str
    ) -> _Receipt | None:
        raw = await rows.get(namespace, f"{_owner(scope)}:{key}")
        if raw is None:
            return None
        try:
            receipt = _Receipt.model_validate(raw)
        except ValidationError:
            raise CheckCorrupt("제안 접수를 검증할 수 없습니다.") from None
        stored = {
            _PROPOSALS: receipt.proposal_id,
            _REQUESTS: receipt.request_id,
            _PROBLEMS: receipt.problem_key,
        }[namespace]
        if receipt.scope != scope or stored != key:
            raise CheckCorrupt("제안 접수 키가 일치하지 않습니다.")
        return receipt if receipt.until > rows.now else None

    async def _existing(
        self,
        rows: _Rows,
        scope: Scope,
        proposal_id: UUID,
        request_id: UUID,
        *,
        link=True,
        expected: _Revision | None = None,
    ) -> UUID | None:
        proposal = await self._receipt(rows, _PROPOSALS, scope, proposal_id)
        request = await self._receipt(rows, _REQUESTS, scope, request_id)
        if request and request.proposal_id != proposal_id:
            raise CheckConflict
        if proposal is None:
            if request is not None:
                raise CheckCorrupt("요청에 연결된 제안 접수가 없습니다.")
            if expected:
                prior = await self._receipt(rows, _PROBLEMS, scope, expected.problem_key)
                if prior and prior.run_id == expected.run_id:
                    raise CheckCorrupt("문제에 연결된 제안 접수가 없습니다.")
            return None
        if expected and not expected.matches(proposal):
            raise CheckCorrupt("원래 접수와 실행의 식별자가 다릅니다.")
        problem = await self._receipt(rows, _PROBLEMS, scope, proposal.problem_key)
        if problem != proposal:
            raise CheckCorrupt("제안과 문제의 접수 기록이 일치하지 않습니다.")
        first = request
        if proposal.request_id != request_id:
            first = await self._receipt(rows, _REQUESTS, scope, proposal.request_id)
        alias = proposal.model_copy(update={"request_id": request_id})
        if first != proposal or (request is not None and request != alias):
            raise CheckCorrupt("제안과 요청의 접수 기록이 일치하지 않습니다.")
        if link and proposal.run_id in self.quarantined:
            if await rows.get(RUNS, str(proposal.run_id)) is not None:
                raise CheckCorrupt("격리한 실행에 요청을 연결할 수 없습니다.")
        if request is not None:
            return proposal.run_id
        if not link:
            return None

        record = await rows.get(RUNS, str(proposal.run_id))
        if record is None:
            raise CheckConflict
        revision = _revision(proposal.run_id, record)
        if not revision.matches(proposal):
            raise CheckCorrupt("제안과 실행의 접수 기록이 일치하지 않습니다.")
        await rows.put(
            _REQUESTS, f"{_owner(scope)}:{request_id}", alias.model_dump(mode="json"), alias.until
        )
        return proposal.run_id

    async def lookup(self, scope: Scope, proposal_id: UUID, request_id: UUID) -> UUID | None:
        async with self._transaction(_owner(scope)) as rows:
            return await self._existing(rows, scope, proposal_id, request_id)

    async def confirm(self, scope: Scope, proposal_id: UUID, request_id: UUID) -> UUID | None:
        """선행 접수 거래가 끝난 뒤 원래 요청만 대조한다. 다른 기기의 요청을 추가하지 않는다."""
        async with self._transaction(_owner(scope)) as rows:
            return await self._existing(rows, scope, proposal_id, request_id, link=False)

    async def verify_history(self, run_id: UUID, record: dict) -> bool:
        """복원 전에 접수·발신 이력을 대조한다. 본문 없는 최소 이력은 복원하지 않는다."""
        revision = _revision(run_id, record)
        try:
            entry = _last_entry(revision, record)
            async with self._transaction(_owner(revision.scope)) as rows:
                # 최초 발신과 늦은 보고 모두 대상 행을 실행 행보다 먼저 잠근다.
                raw = await rows.get(_TARGETS, entry[0]) if entry else None
                current = await rows.get(RUNS, str(run_id))
                if current is None:
                    return False
                if current != record:
                    raise CheckCorrupt("복원 중 실행 상태가 달라졌습니다.")
                closed = "closed_check" in record
                # 접수와 대상 이력이 함께 손상돼도 다른 제안의 중복 발신부터 차단한다.
                if entry and (not closed or entry[1].target_until > rows.now):
                    key, step = entry
                    try:
                        _verify_guard(revision, step, raw)
                    except (CheckCorrupt, ValidationError):
                        self._hold(key, step.target_until)
                        raise
                original = await self._existing(
                    rows,
                    revision.scope,
                    revision.proposal_id,
                    revision.request_id,
                    link=False,
                    expected=revision,
                )
                # 종료 본문은 남았지만 보조 이력이 먼저 만료된 경우 결과 조회는 유지한다.
                if not closed and original is None:
                    raise CheckCorrupt("진행 중인 실행의 원래 접수가 없습니다.")
                return True
        except (ValidationError, CheckConflict):
            raise CheckCorrupt("실행의 접수·발신 이력을 검증할 수 없습니다.") from None

    async def reserve(
        self,
        scope: Scope,
        proposal_id: UUID,
        request_id: UUID,
        run_id: UUID,
        record: dict,
        receipt_until: datetime,
    ) -> UUID:
        revision = _revision(run_id, record)
        async with self._transaction(_owner(scope)) as rows:
            if winner := await self._existing(rows, scope, proposal_id, request_id):
                return winner
            # 서로 다른 제안이 동시에 같은 문제의 clear 판정을 받아도 실행은 하나다.
            problem = await self._receipt(rows, _PROBLEMS, scope, revision.problem_key)
            if problem is not None:
                if problem.proposal_id == proposal_id:
                    raise CheckCorrupt("문제에 연결된 제안 접수가 없습니다.")
                raise CheckConflict
            if (
                revision.version != 1
                or "closed_check" in record
                or revision.scope != scope
                or revision.proposal_id != proposal_id
                or revision.request_id != request_id
                or receipt_until <= rows.now
                or await rows.get(RUNS, str(run_id)) is not None
            ):
                raise CheckConflict
            receipt = _Receipt(
                scope=scope,
                proposal_id=proposal_id,
                problem_key=revision.problem_key,
                request_id=request_id,
                run_id=run_id,
                until=max(receipt_until, rows.now + _TTL),
            )
            value = receipt.model_dump(mode="json")
            await rows.put(_PROPOSALS, f"{_owner(scope)}:{proposal_id}", value, receipt.until)
            await rows.put(_REQUESTS, f"{_owner(scope)}:{request_id}", value, receipt.until)
            await rows.put(
                _PROBLEMS, f"{_owner(scope)}:{revision.problem_key}", value, receipt.until
            )
            await rows.put(RUNS, str(run_id), record, rows.now + _TTL)
            return run_id

    async def taken_by_other(self, closed: ClosedCheck) -> bool:
        """같은 예약에 다른 실행이 전화했거나 그 이력을 확인할 수 없는가. 새로 승인해도 걸 수 없다."""
        if closed.execution is None:
            return False
        key = _entry_key(closed, closed.execution)
        if key in self._guard_gaps:
            return True
        async with self._transaction(f"target:{key}") as rows:
            raw = await rows.get(_TARGETS, key)
            # 발신한 적이 없으면 상태와 기한만 있다.
            if raw is None or _deadline(raw) <= rows.now or set(raw) == {"status", "until"}:
                return False
            guard = _TargetGuard.model_validate(raw)
            return guard.run_id != closed.run_id and guard.status != "blocked"

    async def body(self, run_id: UUID) -> dict | None:
        async with self._transaction() as rows:
            record = await rows.get(RUNS, str(run_id))
            if record is None or (record.get("check") is None and "closed_check" not in record):
                return None
            _revision(run_id, record)
            return record

    @staticmethod
    async def _advance(rows: _Rows, old: _Revision, record: dict, *, preserve_ttl=False) -> None:
        new = _revision(old.run_id, record)
        if (
            new.version != old.version + 1
            or old.transition_id == new.transition_id
            or old.task_id != new.task_id
            or old.model_mode != new.model_mode
            or ("closed_check" not in record and old.model_digest != new.model_digest)
            or not old.matches(new)
        ):
            raise CheckConflict
        if "closed_check" in record:
            preserve_ttl = True
            if record["closed_check"].get("format_version") == 2:
                closed = ClosedCheck.model_validate(record["closed_check"])
                if closed.expires_at != rows.run_until or closed.expires_at <= rows.now:
                    raise CheckConflict
        await rows.put(
            RUNS, str(old.run_id), record, rows.now + _TTL, update=True, preserve_ttl=preserve_ttl
        )

    async def expires_at(self, run_id: UUID) -> datetime:
        """종료 대기·전송·재조회만으로 마지막 활성 기록의 공개 기한을 연장하지 않는다."""
        async with self._transaction() as rows:
            if not await rows.get(RUNS, str(run_id)) or not rows.run_until:
                raise CheckConflict
            return rows.run_until

    async def update_closed(
        self,
        expected: ClosedCheck,
        update: Callable[[ClosedCheck, datetime], ClosedCheck],
        *,
        phone_phase: _TargetPhase | None = None,
    ) -> ClosedCheck:
        """닫힌 실행을 다시 열지 않는다. 늦은 전화 보고는 원래 대상 이력과 함께 교체한다."""
        key = None
        if phone_phase:
            step = expected.execution
            refs = step.candidate.target_refs
            key = identify_target(expected.scope, refs) if refs.target_ref else expected.problem_key
        async with self._transaction(f"target:{key}" if key else None) as rows:
            raw = await rows.get(_TARGETS, key) if key else None
            current = await rows.get(RUNS, str(expected.run_id))
            if not current or "closed_check" not in current:
                raise CheckConflict
            old = ClosedCheck.model_validate(current["closed_check"])
            if old.format_version != 2 or old != expected:
                raise CheckConflict
            changed = update(old, rows.now)
            if (
                changed.closure_id != old.closure_id
                or changed.model_mode != old.model_mode
                or changed.first_result_digest != old.first_result_digest
                or changed.expires_at != old.expires_at
                or changed.reason != old.reason
                or changed.decision != old.decision
                or changed.discards != old.discards
            ):
                raise CheckConflict
            different = (changed.result, changed.booking_result, changed.result_preview) != (
                old.result,
                old.booking_result,
                old.result_preview,
            )
            if (
                changed.view_version != old.view_version + different
                or changed.result_version != old.result_version + different
            ):
                raise CheckConflict
            if key:
                if not raw or phone_phase == "entered":
                    raise CheckConflict
                guard = _TargetGuard.model_validate(raw)
                if (
                    guard.run_id != old.run_id
                    or guard.problem_key != old.problem_key
                    or guard.operation_id != old.execution.phone.action.operation_id
                    or guard.operation_id != changed.execution.phone.action.operation_id
                    or guard.basis_digest != old.execution.grant.basis_digest
                    or guard.status not in ("entered", "unknown")
                    or guard.until <= rows.now
                ):
                    raise CheckConflict
                called = any(step.phone.entered_at for step in old.execution.history)
                status = _settled(phone_phase, called)
                await rows.put(_TARGETS, key, dict(raw, status=status), guard.until, update=True)
            elif old.execution and changed.execution.phone != old.execution.phone:
                raise CheckConflict
            new = changed.model_copy(update={"version": old.version + 1, "transition_id": uuid4()})
            await self._advance(
                rows,
                _revision(old.run_id, current),
                {"closed_check": new.model_dump(mode="json")},
                preserve_ttl=True,
            )
            return new

    async def save(self, run_id: UUID, record: dict, expected_version: int) -> None:
        async with self._transaction() as rows:
            current = await rows.get(RUNS, str(run_id))
            if current is None or "closed_check" in current:
                raise CheckConflict
            old = _revision(run_id, current)
            if type(expected_version) is not int or old.version != expected_version:
                raise CheckConflict
            await self._advance(
                rows,
                old,
                record,
                preserve_ttl=bool((record.get("check") or {}).get("hold_pending")),
            )

    async def commit_check_transition(
        self, run_id: UUID, expected: dict, build: Callable[[datetime], dict]
    ) -> dict:
        """재검사한 승인 대기가 그대로일 때만 결정 또는 폐기를 한 번 저장한다.

        build는 잠금 후 시각으로 기한과 취소를 검사하고 다음 실행 행을 만든다.
        외부 조회는 잠금 전에 마쳐야 한다.
        """
        async with self._transaction() as rows:
            current = await rows.get(RUNS, str(run_id))
            if current is None or current != expected or current.get("waiting") is not True:
                raise CheckConflict
            pending = current.get("approval")
            if (
                not isinstance(pending, dict)
                or not pending.get("approval_id")
                or pending.get("status") != "pending"
            ):
                raise CheckConflict
            old = _revision(run_id, current)
            record = build(rows.now)
            if "closed_check" not in record:
                check = record.get("check")
                approval = record.get("approval")
                if (
                    record.get("waiting") is not False
                    or not isinstance(check, dict)
                    or check.get("approval_notice") is not None
                ):
                    raise CheckConflict
                # 폐기 시 승인 포인터를 지운다. 결정을 남길 때는 상태만 바꿀 수 있다.
                if approval is not None and (
                    check.get("candidate") != current["check"].get("candidate")
                    or approval
                    not in (dict(pending, status="approved"), dict(pending, status="rejected"))
                ):
                    raise CheckConflict
            await self._advance(rows, old, record)
            return record

    async def save_execution(
        self,
        run_id: UUID,
        expected_version: int,
        build: Callable[[datetime], dict],
        *,
        target: TargetChange | None = None,
        preserve_ttl: bool = False,
    ) -> dict:
        """발신 이력과 R을 한 거래로 변경한다. 잠금 뒤 build에서는 외부 호출을 하지 않는다."""
        async with self._transaction(f"target:{target.key}" if target else None) as rows:
            if target:
                # 최초 행이 없는 경우도 같은 키로 직렬화한다. 항상 대상 행을 R보다 먼저 확보한다.
                raw = await rows.get(_TARGETS, target.key)
                if target.phase == "entered" and target.key in self._guard_gaps:
                    if rows.now < self._guard_gaps[target.key]:
                        raise CheckCorrupt("동일 예약의 이전 발신 이력을 확인할 수 없습니다.")
                    self._guard_gaps.pop(target.key)
                if raw is None or _deadline(raw) <= rows.now:
                    if (
                        not target.history_complete
                        or target.phase != "entered"
                        or target.previous_operation_id
                    ):
                        raise CheckConflict
                    raw = {"status": "unknown", "until": target.until.isoformat()}
                    await rows.put(_TARGETS, target.key, raw, target.until)
            current = await rows.get(RUNS, str(run_id))
            if current is None or "closed_check" in current:
                raise CheckConflict
            old = _revision(run_id, current)
            if type(expected_version) is not int or old.version != expected_version:
                raise CheckConflict
            if (
                target
                and target.phase == "entered"
                and not await self._existing(
                    rows, old.scope, old.proposal_id, old.request_id, link=False, expected=old
                )
            ):
                raise CheckCorrupt("최초 접수 이력을 확인할 수 없어 발신할 수 없습니다.")
            record = build(rows.now)
            try:
                _check_execution(current, record, rows.now, target, preserve_ttl)
                if target:
                    guard = _update_guard(raw, target, current, record, rows.now)
                    await rows.put(
                        _TARGETS,
                        target.key,
                        guard.model_dump(mode="json"),
                        guard.until,
                        update=True,
                    )
            except (KeyError, TypeError, AttributeError, ValueError):
                raise CheckCorrupt("실행 기록과 대상 이력을 대조할 수 없습니다.") from None
            await self._advance(rows, old, record, preserve_ttl=preserve_ttl)
            return record

    async def ensure_target(self, key: str, until: datetime) -> dict:
        """동일 예약의 최초 행만 만든다. 행 존재 자체로 발신을 허용하지 않는다."""
        if not key.strip():
            raise ValueError("확인된 예약 키가 필요합니다.")
        async with self._transaction(f"target:{key}") as rows:
            current = await rows.get(_TARGETS, key)
            if current is not None:
                if not current.get("status"):
                    raise CheckCorrupt("예약의 기존 상태를 확인할 수 없습니다.")
                if _deadline(current) > rows.now:
                    return current
            if until <= rows.now:
                raise CheckConflict
            value = {"status": "unknown", "until": until.isoformat()}
            await rows.put(_TARGETS, key, value, until)
            return value
