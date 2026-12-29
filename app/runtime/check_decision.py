"""한 승인 중단에 대한 결정·폐기. 실행 권한을 저장해도 외부 작업은 시작하지 않는다."""

import asyncio
from datetime import datetime
from uuid import uuid4

from app.contracts import ApprovalStatus, BookingDecision, TaskStatus
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem

from .check_end import build_closed_check, confirmed_close
from .check_interrupt import read_interrupt
from .check_state import (
    ApprovedStep,
    CheckRef,
    ClosedCheck,
    DecisionRecord,
    DiscardRecord,
    ExecutionState,
    ExecutionStep,
    requires_v2,
)
from .check_store import CheckConflict, CheckCorrupt
from .checks import limit_reads
from .grants import select_option
from .runs import Run, RunRecord, RunView, run_capacity


class DecisionBusy(Exception):
    """승인과 거절 모두 공용 실행 한도를 검사한다."""


class InvalidChoice(Exception):
    """현재 승인안에서 지원하지 않는 선택이다."""


class DecisionSubmission:
    """같은 프로세스의 경합은 실행마다 막고 저장소에서 원래 대기 전체를 다시 대조한다."""

    def __init__(self, run: Run, decision: BookingDecision):
        self.run = run
        self.decision = decision
        self.transition = uuid4()
        self.slot = None
        self.uncertain = False
        self._verify: asyncio.Task | None = None
        self.discard = None
        self.expired_before_dispatch = False
        self.expected: dict
        self.before: RunRecord
        self.after: RunRecord | ClosedCheck | None = None
        self.written: dict | None = None

    def cancel_read(self) -> None:
        # 승인 만료는 읽기까지만 중단한다. 저장을 시작했으면 거래 결과를 먼저 대조한다.
        if self._verify:
            self._verify.cancel()

    def stop_check(self) -> None:
        self.cancel_read()
        if self.slot is not None:
            run_capacity().release(self.slot)
            self.slot = None

    def _current(self) -> bool:
        run = self.run
        return bool(
            run.check
            and run.waiting
            and run.approval
            and run.approval.approval_id == self.decision.approval_id
            and not (
                run.expired
                or run.suspending
                or run._ending
                or run._cancellation
                or run.checks._closing
            )
        )

    async def submit(self, *, booking_v2: bool) -> RunView:
        run = self.run
        if other := run._submission:
            if other.uncertain:
                raise ResourceReadError("unavailable")
            raise CheckConflict
        if not self._current():
            raise CheckConflict
        if run.now() >= run.approval.expires_at:
            await run.close_wait("expired")
            raise CheckConflict
        candidate = run.check.candidate.view
        if self.decision.approve and not booking_v2 and requires_v2(candidate):
            # 표시하지 못하는 조건에는 동의할 수 없지만 같은 승인 ID의 거절은 허용한다.
            raise CheckConflict
        if not candidate.accepts(self.decision):
            raise InvalidChoice
        if self.decision.approve:
            run.checks.providers.require_ready(run.check.scope, run.check.proposal_id)
        if run_capacity().full:
            raise DecisionBusy
        if self.decision.approve:
            self.slot = run_capacity().reserve()
        run._submission = self
        run.checks.invalidate_wait_reads(run)
        try:
            try:
                async with limit_reads(run.now, run.approval.expires_at):
                    self._verify = asyncio.create_task(self._read_wait())
                    await self._verify
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise CheckConflict from None
            except (ResourceReadError, ConnectionError):
                if self._current() and run.now() >= run.approval.expires_at:
                    raise CheckConflict from None
                raise
            except StaleProblem as exc:
                self.discard = run.invalid_wait_reason(exc)
                if self.discard == "stale" and not run.check.execution:
                    self.discard = "changed"
            finally:
                self._verify = None
            async with run._save_lock:
                await self._commit()
                view = await self._publish(booking_v2=booking_v2)
            if self.expired_before_dispatch:
                await run.expire_unsent()
                if not run.result:
                    raise ResourceReadError("unavailable")
                return run.view(booking_v2=booking_v2)
            if self.discard:
                raise CheckConflict
            return view
        finally:
            self.stop_check()
            if not self.uncertain and run._submission is self:
                self._release_wait()
                if self._current() and run.now() >= run.approval.expires_at:
                    await run.close_wait("expired")

    def _release_wait(self) -> None:
        # 제출 검증 중에는 알림 대상에서 빠진다. 미저장이 확실해진 같은 대기만 다시 검사한다.
        run = self.run
        run._submission = None
        if self._current() and run.now() < run.approval.expires_at and run.checks.delivery:
            run.checks.delivery.wake()

    async def _read_wait(self) -> None:
        run = self.run
        self.expected = await run.checks.ledger.body(run.id)
        if not self._current() or not self.expected or "closed_check" in self.expected:
            raise CheckConflict
        self.expires_at = await run.checks.ledger.expires_at(run.id)
        self.before = RunRecord.model_validate(self.expected)
        self.before.validate_check()
        if (
            not self.before.waiting
            or self.before.check != run.check
            or self.before.approval != run.approval
            or self.before.view_version != run.view_version
        ):
            raise CheckCorrupt("결정할 승인 대기와 저장한 실행이 다릅니다.")
        if not self.decision.approve:
            return
        reader = self.run.checks.reader
        snapshot = await reader.graph.aget_state(reader._thread(self.run.id))
        state = self.before.check
        try:
            stop = read_interrupt(snapshot, self.run.id)
            if (
                stop.interrupt_id != state.interrupt_id
                or stop.call_id != state.call_id
                or stop.approval != self.before.approval
                or stop.selection != state.selection
                or stop.candidate != state.candidate
            ):
                raise ValueError
        except ValueError:
            self.run.checks.quarantine(self.run.id, self.expected)
            raise CheckCorrupt("원래 승인 중단을 확인할 수 없습니다.") from None
        await self.run.checks.verify_candidate(self.run, state)

    def _build(self, now: datetime) -> dict:
        """행 잠금 후의 시각으로 원본을 한 번만 변환한다. 외부 조회를 하지 않는다."""
        before = self.before
        state = before.check
        if not self._current() or state != self.run.check:
            raise CheckConflict
        version = before.view_version + 1
        changes = dict(version=state.version + 1, transition_id=self.transition)
        candidate = state.candidate
        if now >= before.approval.expires_at:
            self.discard = "expired"
        elif self.discard:
            old = DiscardRecord(
                approval_id=before.approval.approval_id,
                candidate_version=candidate.candidate_version,
                interrupt_id=state.interrupt_id,
                call_id=state.call_id,
                reason=self.discard,
                transition_id=self.transition,
            )
            changes["discards"] = (*state.discards, old)
        else:
            # 원본 재검사나 행 잠금을 기다리던 중 실행부가 중단되면 선택을 소비하지 않는다.
            if self.decision.approve:
                self.run.checks.providers.require_ready(state.scope, state.proposal_id)
            changes["decision"] = DecisionRecord(
                run_id=before.run_id,
                candidate_version=candidate.candidate_version,
                decision=self.decision,
                decided_at=now,
                transition_id=self.transition,
                status=ApprovalStatus.APPROVED
                if self.decision.approve
                else ApprovalStatus.REJECTED,
            )
        # 조건 변경으로 새 후보가 필요한 경우에만 같은 실행에서 다시 판단한다.
        if self.discard not in (None, "changed") or not self.decision.approve:
            ref = state.model_dump(include=set(CheckRef.model_fields))
            self.after = build_closed_check(
                CheckRef.model_validate(ref | changes),
                expires_at=self.expires_at,
                status=TaskStatus.CANCELLED,
                reason=self.discard or "rejected",
                view_version=version,
            )
            self.written = {"closed_check": self.after.model_dump(mode="json")}
        else:
            changes["approval_notice"] = None
            if self.discard:
                approval = None
                changes.update(
                    candidate=None,
                    interrupt_id=None,
                    call_id=None,
                    selection=state.selection.model_copy(
                        update={"candidate_id": None, "target_key": None}
                    ),
                )
            else:
                approval = before.approval.model_copy(update={"status": ApprovalStatus.APPROVED})
                changes["grant"] = select_option(candidate, self.decision, now)
                if self.run.checks.providers.execution is not None:
                    prior = state.execution
                    history = ()
                    if prior:
                        prior.check_followup(candidate)
                        history = (
                            *prior.history,
                            ApprovedStep.model_validate(
                                prior.model_dump(include=set(ApprovedStep.model_fields))
                            ),
                        )
                    changes["execution"] = ExecutionState(
                        history=history,
                        repair_entered=prior.repair_entered if prior else False,
                        candidate=candidate,
                        approval=approval,
                        interrupt_id=state.interrupt_id,
                        grant=changes["grant"],
                        decision=changes["decision"],
                        phone=ExecutionStep(action=approval.action, call_id=state.call_id),
                    )
            self.after = before.model_copy(
                update={
                    "waiting": False,
                    "approval": approval,
                    "view_version": version,
                    "check": state.model_copy(update=changes),
                }
            )
            self.after.validate_check()
            self.written = self.after.model_dump(mode="json")
        return self.written

    def _stored(self, present: dict | None) -> bool:
        if isinstance(self.after, ClosedCheck):
            latest = confirmed_close(self.after, present)
            if latest:
                self.after = latest
                return True
        return self.written is not None and self.written == present

    async def _commit(self) -> None:
        if not self._current():
            raise CheckConflict
        run = self.run
        await run.authorize()
        if not self._current():
            raise CheckConflict
        try:
            await run.checks.ledger.commit_check_transition(run.id, self.expected, self._build)
        except CheckConflict:
            raise
        except Exception:
            try:
                present = await run.checks.ledger.body(run.id)
            except Exception:
                present = None
            if self._stored(present):
                return
            if present is not None and present != self.expected:
                raise CheckConflict from None
            if present is None or self.discard:
                self.uncertain = True
                run.checks.resume_uncertain_write(self)
            raise ResourceReadError("unavailable") from None

    async def _publish(self, *, booking_v2: bool) -> RunView:
        """저장이 확인된 전이만 공개한다. 응답은 다음 worker가 시작되기 전에 고정한다."""
        run, after = self.run, self.after
        self.uncertain = False
        run._submission = None
        run._checking_wait = False
        run.waiting = False
        if run.expiry:
            run.expiry.cancel()
        run.view_version = run._stored_view_version = after.view_version
        if isinstance(after, ClosedCheck):
            run.closed_check = after
            run._ending = after.result
            await run._publish_end(run._ending)
            return run.view(booking_v2=booking_v2)
        run.check = after.check
        run._reconfirm_phone = False
        run._recovery_only = False
        run.approval = after.approval
        run.changed.set()
        view = run.view(booking_v2=booking_v2)
        if not (
            run._cancellation or run._ending or run.suspending or run.expired or run.checks._closing
        ):
            # 저장은 성공했어도 응답이 늦으면 발신 기한을 넘길 수 있다.
            # 여기서는 저장 잠금을 쥐고 있으므로 잠금을 놓은 뒤 종료만 저장한다.
            if run.dial_expired:
                self.expired_before_dispatch = True
            else:
                run._launch(slot=self.slot)
                self.slot = None
        return view

    async def _resolve(self, *, cancelling: bool) -> None:
        run = self.run
        present = await run.checks.ledger.body(run.id)
        if self._stored(present):
            await self._publish(booking_v2=False)
            return
        if present != self.expected:
            if present is not None:
                run.checks.quarantine(run.id, self.expected)
            run.expired = True
            run.waiting = False
            run._submission = None
            self.uncertain = False
            run.changed.set()
            raise CheckConflict
        if self.discard and not cancelling:
            # 폐기는 영속화할 때까지 이전 승인안을 다시 열지 않는다.
            await run.checks.ledger.commit_check_transition(run.id, self.expected, self._build)
            await self._publish(booking_v2=False)
            return
        # 쓰지 않았다는 증거가 있다. 사용자 결정을 자동으로 재제출하지 않는다.
        self.uncertain = False
        self._release_wait()

    async def resolve_before_cancel(self) -> None:
        await self._resolve(cancelling=True)

    async def reconcile(self) -> bool:
        run = self.run
        async with run._save_lock:
            if run._submission is not self:
                return True
            if run._cancellation or run._ending:
                return True  # 종료 저장이 같은 대조를 먼저 수행한다.
            try:
                await self._resolve(cancelling=False)
            except CheckConflict:
                # 재시도 중 다른 저장이 먼저 끝났으면 다음 조회에서 최신 행을 대조한다.
                return run._submission is not self
            except Exception:
                return False
        if self.expired_before_dispatch:
            await run.expire_unsent()
        elif run.waiting and run.approval and run.now() >= run.approval.expires_at:
            await run.close_wait("expired")
        return True
