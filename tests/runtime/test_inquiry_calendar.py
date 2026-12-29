"""확정한 시간으로 본인 일정의 시작과 종료만 옮긴다. 실제 PostgreSQL의 버전 비교를 거친다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts import Action, Scope, TimeWindow, Verdict
from app.contracts.agenda import AgendaWrite, Inquiry
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda
from app.interaction.inquiry import InquiryResources
from app.proactivity.booking_store import Periods, Receipt
from app.runtime.check_calendar import _matches_interval

pytestmark = pytest.mark.runtime_db
NOW = datetime.now(UTC).replace(microsecond=0)


def window(hours, minutes=30):
    start = NOW + timedelta(hours=hours)
    return TimeWindow(start=start, end=start + timedelta(minutes=minutes))


class Case:
    """희망 구간 두 시간 가운데 30분으로 확정된 예약 한 건."""

    def __init__(self, storage, *, minutes=30, allowed=True):
        self.owner = Scope(user_id=uuid4(), assistant_id=uuid4())
        self.agenda = Agenda(storage.store, self.owner)
        self.original = window(3, minutes)
        self.allowed = allowed
        self.confirmed = window(5.5)
        self.changes = 0
        self.stop = False

    async def open(self):
        body = AgendaWrite(
            title="가상 수업",
            window=self.original,
            inquiry=Inquiry(
                destination="시험 공방", phone_number="020000000", windows=(window(5, 120),)
            ),
        )
        self.saved = await self.agenda.put(uuid4(), body)
        receipt = Receipt(
            event_id=uuid4(),
            notification_id=uuid4(),
            digest="d",
            occurred_at=NOW,
            calendar_id=self.saved.event_id,
            revision=self.saved.revision,
            periods=Periods(original=self.original, windows=body.inquiry.windows),
            review_at=None,
            expires_at=NOW + timedelta(days=1),
        )

        def changed():
            self.changes += 1

        self.resources = InquiryResources(
            self.agenda,
            self.owner,
            receipt,
            NOW + timedelta(hours=2),
            None,
            None,
            lambda: datetime.now(UTC),
            changed,
        )
        if self.allowed:
            self.resources.allow_confirm()
            self.resources.allow_calendar()
        self.action = Action(
            operation_id=uuid4(),
            task_id=uuid4(),
            scope=self.resources.selected,
            tool_name="update_booking_calendar",
            expected_revision=str(self.saved.revision),
            arguments={
                "event_id": str(self.saved.event_id),
                "changes": self.confirmed.model_dump(mode="json"),
            },
        )
        return self

    async def move(self, action=None, *, until=None, target=None):
        gate = DispatchGate(
            send_before=until or NOW + timedelta(hours=1), stopped=lambda: self.stop
        )
        reply = await self.resources.update_guarded(
            action or self.action,
            expected_target_ref=target or str(self.saved.event_id),
            gate=gate,
        )
        return reply.dispatch, reply.reason, reply.result.outcome

    async def edit(self, **changes):
        current = await self.agenda.get(self.saved.event_id)
        body = current.model_dump(exclude={"event_id", "revision"}) | changes
        return await self.agenda.put(
            self.saved.event_id,
            AgendaWrite.model_validate(body | {"expected_revision": current.revision}),
        )

    async def verdict(self):
        return (await self.resources.verify(self.action)).verdict


def _run(reopen, scenario, **options):
    async def run():
        async with reopen() as storage:
            await scenario(await Case(storage, **options).open())

    asyncio.run(asyncio.wait_for(run(), 15))


def test_only_the_two_times_change_once(reopen):
    async def scenario(case):
        assert await case.verdict() == Verdict.NOT_APPLIED
        assert await case.move() == ("sent", None, "succeeded")
        moved = await case.agenda.get(case.saved.event_id)
        assert moved == case.saved.model_copy(
            update={"window": case.confirmed, "revision": case.action.operation_id}
        )
        assert case.changes == 1
        check = await case.resources.verify(case.action)
        assert check.verdict == Verdict.APPLIED and _matches_interval(case.action, check)
        # 같은 작업이 다시 와도 승인 당시 버전이 아니므로 쓰지 않는다.
        assert await case.move() == ("not_sent", "target_changed", "failed")
        assert await case.agenda.get(case.saved.event_id) == moved and case.changes == 1

    _run(reopen, scenario)


@pytest.mark.parametrize("change", ["edited", "raced", "deleted", "taken", "stopped", "expired"])
def test_change_by_the_user_or_a_closed_gate_blocks_the_write(reopen, monkeypatch, change):
    async def scenario(case):
        until = None
        if change in ("edited", "raced"):
            seen = await case.resources._current()
            await case.edit(title="직접 고친 수업")
            if change == "raced":
                # 마지막으로 읽은 직후에 본인이 고친 경우. 쓰기 자체의 버전 조건이 막아야 한다.
                async def stale():
                    return seen

                monkeypatch.setattr(case.resources, "_current", stale)
        elif change == "deleted":
            await case.agenda.delete(case.saved.event_id, case.saved.revision)
        elif change == "taken":
            await case.agenda.put(uuid4(), AgendaWrite(title="새 약속", window=window(5.75)))
        elif change == "stopped":
            case.stop = True
        else:
            until = NOW - timedelta(seconds=1)
        reason = change if change in ("stopped", "expired") else "target_changed"
        assert await case.move(until=until) == ("not_sent", reason, "failed")
        assert case.changes == 0
        if change != "deleted":
            assert (await case.agenda.get(case.saved.event_id)).window == case.original

    _run(reopen, scenario)


@pytest.mark.parametrize("applied", [True, False])
def test_lost_reply_is_settled_only_by_reading_the_original(reopen, monkeypatch, applied):
    async def scenario(case):
        rows = case.agenda._rows

        async def lost(query, **args):
            if query.startswith("UPDATE"):
                if applied:
                    await rows(query, **args)
                raise ResourceReadError("unavailable")
            return await rows(query, **args)

        with monkeypatch.context() as patch:
            patch.setattr(case.agenda, "_rows", lost)
            assert await case.move() == ("unknown", None, "unknown")
        # 반영됐을 수도 있으므로 이 일정으로 만든 다른 글은 다시 확인하게 한다.
        assert case.changes == 1
        assert await case.verdict() == (Verdict.APPLIED if applied else Verdict.NOT_APPLIED)

    _run(reopen, scenario)


def test_same_time_written_by_someone_else_is_not_claimed(reopen):
    async def scenario(case):
        await case.edit(window=case.confirmed)
        assert await case.verdict() == Verdict.UNKNOWN
        assert (await case.move())[0] == "not_sent"

    _run(reopen, scenario)


def test_write_is_limited_to_the_approved_entry(reopen):
    async def scenario(case):
        other = str(uuid4())
        arguments = case.action.arguments
        for changes in (
            {"arguments": arguments | {"event_id": other}},
            {"arguments": arguments | {"title": "바꾼 제목"}},
            {"expected_revision": other},
            {"scope": case.owner},
            {"tool_name": "propose_booking"},
        ):
            with pytest.raises(ActionConflict):
                await case.move(case.action.model_copy(update=changes))
        with pytest.raises(ActionConflict):
            await case.move(target=other)
        assert await case.agenda.get(case.saved.event_id) == case.saved
        # 승인한 구간 안쪽만 읽는다.
        inside = await case.resources.list_events(case.resources.selected, case.confirmed)
        assert inside.events == ()
        with pytest.raises(ResourceReadError, match="not_found"):
            await case.resources.list_events(case.resources.selected, window(6.75))

    _run(reopen, scenario)


@pytest.mark.parametrize(
    "options", [{"allowed": False}, {"minutes": 30.5}], ids=["inquiry", "odd-length"]
)
def test_calendar_stays_read_only_without_an_approved_length(reopen, options):
    async def scenario(case):
        with pytest.raises(ActionConflict):
            await case.move()
        assert case.resources.limits.calendar_before is None
        (account,) = await case.resources.list_accounts(case.owner)
        assert account.writable_fields == ()

    _run(reopen, scenario, **options)
