"""혼합 읽기 계획의 최초 접수와 단일 유료 시도. 외부 호출 없이 공통 비용 원장만 갱신한다."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, ValidationError

from app.contracts.agent_event import BudgetAlert

from . import budget, gateway
from .budget import BudgetExceeded, DailyLimit, Reservation
from .plan_routing import Evidence, PlanCall, Ref, _Record
from .pricing import PRICES, Price
from .quota import QuotaManager, QuotaSettings, QuotaSubject

type Count = Annotated[int, Field(ge=0, le=2**63 - 1)]
type Step = Literal["admit", "inspect", "prepare", "start", "dispatch"]


class RunLimits(_Record):
    """원 실행 기준. other_*는 이 원장의 혼합 접수분을 제외한 누적 사용량이다."""

    expires_at: AwareDatetime
    calls: Count
    other_calls: Count
    deep: Annotated[int, Field(ge=0, le=1)]
    other_deep: Count
    tokens: Count
    other_tokens: Count
    cost_nano: Count
    # 도구·대기 등은 Runtime이 기존 누적치로 이번 판단의 진행 가능 여부를 판정한다.
    runtime_allowed: bool | None


class Snapshot(_Record):
    evidence: Evidence
    limits: RunLimits
    # 전송부가 선별본과 최종 출력 제한으로 산출한 상한이다.
    input_tokens: Count
    output_tokens: Count
    slot_owner: Ref | None = None
    review_owner: Ref | None = None
    deep_owner: Ref | None = None
    key_owner: UUID | None = None

    def deadlines(self) -> tuple[int, int]:
        # 같은 지역의 반복 시각은 datetime의 동등성만으로 구분할 수 없다.
        return budget._epoch_us(self.evidence.deadline), budget._epoch_us(self.limits.expires_at)


@dataclass(frozen=True, slots=True)
class Result:
    action: Literal["queued", "prepared", "started", "dispatch", "existing", "deny", "hold"]
    reason: str
    model_id: str | None = None
    attempt_id: UUID | None = field(default=None, repr=False)
    # 해당 전이의 승자에게만 전달한다. 재조회로 시작·송신권을 재발행하지 않는다.
    reservation: Reservation | None = field(default=None, repr=False)
    alert: BudgetAlert | None = None
    day: date | None = None


def _key(*parts: object) -> bytes:
    value = json.dumps(parts, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).digest()


def _hold_key(hold: Reservation) -> bytes:
    return _key(
        hold.attempt_id.hex,
        hold.day.isoformat(),
        hold.amount,
        hold.buckets,
        hold.started,
        hold.run_limit,
        {k: v.limit for k, v in hold.daily_limits.items()},
    )


def _setup(db: sqlite3.Connection, now: int) -> None:
    # 예약 이동·정산으로 open_reservations가 삭제돼도 판단의 최초 경로는 남는다.
    db.execute(
        "CREATE TABLE IF NOT EXISTS plan_calls (id BLOB PRIMARY KEY, slot BLOB UNIQUE NOT NULL, "
        "bucket TEXT NOT NULL REFERENCES plan_runs(bucket) ON DELETE CASCADE, "
        "binding BLOB NOT NULL, original BLOB NOT NULL, model TEXT NOT NULL, "
        "deep INTEGER NOT NULL, tokens INTEGER NOT NULL, "
        "state TEXT NOT NULL, attempt TEXT UNIQUE, hold_key BLOB, price BLOB)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS plan_by_run ON plan_calls(bucket)")
    db.execute(
        "DELETE FROM plan_runs WHERE expires<=? AND NOT EXISTS (SELECT 1 FROM plan_calls c "
        "JOIN open_reservations r ON c.attempt=r.attempt WHERE c.bucket=plan_runs.bucket)",
        (now - 72 * 3600 * 1_000_000,),
    )


def _error(exc: BudgetExceeded) -> Result:
    if str(exc) in {"run", "daily", "key_daily", "user_daily", "background"}:
        return Result("deny", "cost", alert=exc.alert, day=exc.day)
    if str(exc) in {"expired", "calls", "escalation", "tokens", "run_conflict"}:
        return Result("deny", str(exc))
    return Result("hold", str(exc))


def _check_run(
    db: sqlite3.Connection,
    bucket: str,
    owner: bytes,
    limits: RunLimits,
    settings: QuotaSettings,
    *,
    deep: int,
    tokens: int,
    new: bool,
) -> int:
    """총한도는 늘리지 않고 다른 경로의 누적 사용량은 줄이지 않는다."""
    expires = budget._epoch_us(limits.expires_at)
    cost = limits.cost_nano
    if settings.run is not None:
        cost = min(cost, settings.run)
    caps = (limits.calls, limits.deep, limits.tokens, cost)
    other = (limits.other_calls, limits.other_deep, limits.other_tokens)
    original = db.execute(
        "SELECT owner, expires, calls, deep, tokens, cost, other_calls, other_deep, other_tokens "
        "FROM plan_runs WHERE bucket=?",
        (bucket,),
    ).fetchone()
    if original:
        if original[:2] != (owner, expires):
            raise BudgetExceeded("run_conflict")
        caps = tuple(map(min, caps, original[2:6]))
        other = tuple(map(max, other, original[6:]))
    counts = db.execute(
        "SELECT COUNT(*), coalesce(SUM(deep),0), coalesce(SUM(tokens),0) "
        "FROM plan_calls WHERE bucket=?",
        (bucket,),
    ).fetchone()
    for used, prior, extra, limit, code in zip(
        counts, other, (1, deep, tokens), caps[:3], ("calls", "escalation", "tokens"), strict=True
    ):
        if extra and used + prior + (extra if new else 0) > limit:
            raise BudgetExceeded(code)
    db.execute(
        "INSERT INTO plan_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(bucket) DO UPDATE SET calls=excluded.calls, deep=excluded.deep, "
        "tokens=excluded.tokens, cost=excluded.cost, other_calls=excluded.other_calls, "
        "other_deep=excluded.other_deep, other_tokens=excluded.other_tokens",
        (bucket, owner, expires, *caps, *other),
    )
    return caps[3]


@dataclass(frozen=True)
class PlanLedger:
    """Gateway 내부의 동기 진입점. read는 대기나 원격 요청이 없는 서버의 현재 기록 조회다."""

    manager: QuotaManager
    subject: QuotaSubject | None = field(repr=False)
    background: bool = False

    @property
    def path(self) -> Path:
        path = self.manager.plan_path
        if path is None or not path.is_absolute():
            raise BudgetExceeded("policy_unavailable")
        return path

    def _person(self) -> UUID | None:
        if self.subject and self.subject.kind == "key":
            return self.manager._person(self.subject.id)
        return None

    def _owner(self, scope: str, person: UUID | None) -> bytes:
        return _key(
            scope,
            self.subject and (self.subject.kind, self.subject.id.hex),
            person and person.hex,
            self.background,
        )

    def advance(
        self,
        step: Step,
        request: dict[str, object],
        read: Callable[[], Snapshot | None],
        *,
        previous: Reservation | None = None,
    ) -> Result:
        if step not in ("admit", "inspect", "prepare", "start", "dispatch"):
            return Result("deny", "invalid_step")
        try:
            # 사용자 요금제 조회는 쓰기 잠금 밖, 세대와 설정 재확인은 잠금 안에서 한다.
            settings = self.manager.settings_for(self.subject)
            if settings is None or settings.path != self.path:
                return Result("hold", "policy_unavailable")
            generation = self.manager.plan_generation(self.subject)
            person = self._person()
            daily = self.manager._caps(settings, self.subject, self.background)
            if person and any(c.scope == "user" and c.pseudonym != person for c in daily):
                return Result("hold", "owner_changed")
            with budget._transaction(self.path) as db:
                snapshot = Snapshot.model_validate(read())
                if snapshot.key_owner != person:
                    return Result("hold", "owner_changed")
                registration = snapshot.evidence.registration
                price = registration and PRICES.get(("openai", registration.model_id))
                result = self._advance(
                    db, step, request, snapshot, settings, daily, previous, price
                )
                # 쓰기 도중 근거가 바뀌면 임시 예약·시작권·횟수를 모두 되돌린다.
                if result.action not in ("deny", "hold"):
                    latest = Snapshot.model_validate(read())
                    if (
                        latest != snapshot
                        or latest.deadlines() != snapshot.deadlines()
                        or self.manager.settings_for(self.subject) != settings
                        or self.manager.plan_generation(self.subject) != generation
                    ):
                        raise BudgetExceeded("evidence_changed")
                    if result.reservation and PRICES.get(("openai", result.model_id)) != price:
                        raise BudgetExceeded("price_changed")
                    now = budget._now()
                    if budget._epoch_us(now) >= min(latest.deadlines()):
                        raise BudgetExceeded("expired")
                    if result.reservation and result.reservation.day != now.date():
                        raise BudgetExceeded("period_changed")
                return result
        except ValidationError:
            return Result("hold", "invalid_snapshot")
        except BudgetExceeded as exc:
            return _error(exc)

    def _advance(
        self,
        db: sqlite3.Connection,
        step: Step,
        request: dict[str, object],
        data: Snapshot,
        settings: QuotaSettings,
        daily: list[DailyLimit],
        previous: Reservation | None,
        price: Price | None,
    ) -> Result:
        now = budget._now()
        e, limits = data.evidence, data.limits
        call = e.call
        pos = call.position
        bucket = f"run:{pos.run_id}"
        call_id = _key(pos.scope, call.model_call_id)
        slot = _key(pos.scope, bucket, pos.goal, pos.decision_slot)
        owner = self._owner(pos.scope, data.key_owner)
        binding = _key(
            owner.hex(),
            e.policy_version,
            e.purpose,
            call.model_dump(mode="json"),
            e.execution.model_dump(mode="json"),
            budget._epoch_us(e.deadline),
            budget._epoch_us(limits.expires_at),
            e.registration and e.registration.model_dump(mode="json"),
            e.review and e.review.model_dump(mode="json"),
            data.input_tokens,
            data.output_tokens,
        )
        stamp = budget._epoch_us(now)
        _setup(db, stamp)
        row = db.execute(
            "SELECT binding, state, model, attempt, hold_key, price FROM plan_calls WHERE id=?",
            (call_id,),
        ).fetchone()
        if any((data.slot_owner, data.review_owner, data.deep_owner)):
            if (
                not row
                or row[0] != binding
                or e.slot != "assigned"
                or data.slot_owner != call.model_call_id
            ):
                return Result("deny", "slot_taken")
            # 이미 이 판단에 배정한 자리만 다시 대조한다. 새 전환의 잔여량은 쓰지 않는다.
            e = e.model_copy(update={"slot": "free"})
            if data.review_owner is not None:
                if (
                    data.review_owner != call.model_call_id
                    or e.purpose != "dependent_plan"
                    or e.review_state != "consumed"
                ):
                    return Result("deny", "review_unusable")
                e = e.model_copy(update={"review_state": "ready"})
            if data.deep_owner is not None:
                if data.deep_owner != call.model_call_id or e.purpose == "initial_read":
                    return Result("deny", "escalation")
                # 원 실행의 현행 수치 한도는 _check_run에서 본인 몫까지 다시 검사한다.
                if e.escalation_available is False:
                    e = e.model_copy(update={"escalation_available": True})
        decision = gateway.select_plan(request, evidence=e, now=now)
        if decision.action != "select":
            return Result(decision.action, decision.reason)
        model = decision.model_id
        assert model is not None
        expires = budget._epoch_us(limits.expires_at)
        if expires <= stamp:
            return Result("deny", "expired")
        if row:
            if row[0] != binding or row[2] != model:
                return Result("deny", "call_conflict")
            if step in ("inspect", "admit"):
                return Result("existing", row[1], model, UUID(row[3]) if row[3] else None)
            expected = {"prepare": "queued", "start": "prepared", "dispatch": "started"}
            if row[1] != expected[step]:
                return Result("hold", "inspect_original")
            if step == "prepare":
                if previous is not None:
                    return Result("deny", "attempt_mismatch")
            elif previous is None or previous.path != self.path or _hold_key(previous) != row[4]:
                return Result("deny", "attempt_mismatch")
        elif step != "admit":
            return Result("hold", "inspect_original")
        elif previous is not None:
            return Result("deny", "attempt_mismatch")
        elif db.execute("SELECT 1 FROM plan_calls WHERE slot=?", (slot,)).fetchone():
            return Result("deny", "slot_taken")

        if limits.runtime_allowed is None:
            return Result("hold", "runtime_unknown")
        if not limits.runtime_allowed:
            return Result("deny", "runtime_limit")
        if price is None or not data.input_tokens or not data.output_tokens:
            return Result("hold", "unknown_price_or_limit")
        amount = price.reserve(data.input_tokens, data.output_tokens)
        if not 0 < amount <= 2**63 - 1:
            return Result("hold", "unknown_price_or_limit")
        deep = int(e.purpose != "initial_read")
        tokens = data.input_tokens + data.output_tokens
        price_key = _key(
            price.input, price.output, str(price.read), price.write, price.long_context
        )
        if step == "dispatch" and (price_key != row[5] or amount != previous.amount):
            return Result("hold", "price_changed")
        run_limit = _check_run(
            db, bucket, owner, limits, settings, deep=deep, tokens=tokens, new=not row
        )
        if not row:
            # 대기에는 비용을 잡지 않는다. 이미 부족한 잔액은 접수 전에 걸러 낸다.
            budget._check_limit(db, bucket, run_limit, amount, None, now.date())
            for cap in daily:
                budget._check_limit(db, cap.bucket(now.date()), cap.limit, amount, cap, now.date())
            db.execute(
                "INSERT INTO plan_calls(id,slot,bucket,binding,original,model,deep,tokens,state) "
                "VALUES (?,?,?,?,?,?,?,?,'queued')",
                (
                    call_id,
                    slot,
                    bucket,
                    binding,
                    _key(call.model_dump(mode="json")),
                    model,
                    deep,
                    tokens,
                ),
            )
            return Result("queued", "admitted", model)
        if step == "dispatch":
            # 혼합 한도는 _run_cap이 같은 거래에서 합산한다. 예약에는 서버 한도
            # 자체를 전달해야 설정이 도중에 사라진 경우도 감지할 수 있다.
            hold = previous.check_dispatch(settings.run, daily, _db=db)
            state = "dispatch"
        else:
            hold = Reservation.reserve(
                self.path,
                pos.run_id,
                amount,
                run_limit=settings.run,
                background=self.background,
                daily=daily,
                previous=previous,
                starting=step == "start",
                _db=db,
            )
            state = "prepared" if step == "prepare" else "started"
        db.execute(
            "UPDATE plan_calls SET state=?, attempt=?, hold_key=?, price=? WHERE id=?",
            (state, hold.attempt_id.hex, _hold_key(hold), price_key, call_id),
        )
        return Result(state, "accepted", model, hold.attempt_id, hold)

    def withdraw(
        self,
        call: PlanCall,
        *,
        attempt_id: UUID | None = None,
        expected: Literal["queued", "prepared", "started"] | None = None,
    ) -> bool:
        """원 판단의 미인계 건만 닫는다. 취소 권한은 서버가 별도로 확인하고 전달한다."""
        return self._withdraw(call, self._person(), attempt_id=attempt_id, expected=expected)

    def _withdraw(
        self,
        call: PlanCall,
        person: UUID | None,
        *,
        attempt_id: UUID | None,
        expected: Literal["queued", "prepared", "started"] | None,
    ) -> bool:
        call = PlanCall.model_validate(call)
        scope = call.position.scope
        owner = self._owner(scope, person)
        call_id = _key(scope, call.model_call_id)
        with budget._transaction(self.path) as db:
            _setup(db, budget._epoch_us(budget._now()))
            # 준비 응답을 잃은 뒤 기한이 지나도 원 판단으로 닫을 수 있다. 송신권은 복원하지 않는다.
            row = db.execute(
                "SELECT c.attempt, r.amount, c.state FROM plan_calls c JOIN plan_runs p USING(bucket) "
                "LEFT JOIN open_reservations r ON c.attempt=r.attempt "
                "LEFT JOIN reservation_starts s ON c.attempt=s.attempt "
                "WHERE c.id=? AND c.original=? AND p.owner=? "
                "AND ((c.state='queued' AND c.attempt IS NULL) OR "
                "(r.pending=0 AND ((c.state='prepared' AND s.attempt IS NULL) "
                "OR (c.state='started' AND s.attempt IS NOT NULL))))",
                (call_id, _key(call.model_dump(mode="json")), owner),
            ).fetchone()
            if (
                not row
                or (attempt_id is not None and attempt_id.hex != row[0])
                or (expected is not None and expected != row[2])
            ):
                return False
            db.execute("UPDATE plan_calls SET state='closed' WHERE id=?", (call_id,))
            if row[0] is not None:
                budget._replace_hold(db, row[0], row[1], 0)
            return True
