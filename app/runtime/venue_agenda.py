"""장부에서 확인한 예약만 별도 승인으로 본인의 Hearts 일정에 추가한다."""

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Annotated
from uuid import UUID, uuid5

from langchain_core.tools import InjectedToolArg, tool
from pydantic import Field

from app.contracts import (
    Action,
    ApprovalField,
    ApprovalPreview,
    Task,
    TimeWindow,
    ToolOutcome,
    ToolResult,
)
from app.contracts._base import Contract
from app.contracts.agenda import AgendaWrite
from app.contracts.interfaces import ActionConflict, Arguments, ToolSpec
from app.contracts.operations import ResourceReadError
from app.core.approval import check_change
from app.core.run_access import require_access
from app.integration.agenda import Agenda, AgendaConflict
from app.integration.notice_times import SEOUL
from app.integration.venues import Book, Changed, Reservation, Source

if TYPE_CHECKING:
    from .venue_tools import VenueTools


class _Selection(Contract):
    event_ref: str
    reservation_ids: list[UUID] = Field(min_length=1, max_length=32)


class _Evidence(Contract, frozen=True):
    source: Source
    rows: tuple[Reservation, ...]


class _Save(_Selection):
    evidence: Annotated[_Evidence, InjectedToolArg]
    action: Annotated[Action, InjectedToolArg]


def _entry(row: Reservation) -> AgendaWrite:
    return AgendaWrite(
        title=f"{row.merchant} · {row.party_size}명 · {row.location}",
        window=TimeWindow(start=row.starts_at, end=row.ends_at),
    )


async def _present(agenda: Agenda, key: UUID, expected: AgendaWrite) -> bool:
    try:
        event = await agenda.get(key)
    except ResourceReadError as exc:
        if exc.code == "not_found":
            return False
        raise
    if (
        event.event_id != key
        or event.title != expected.title
        or event.window != expected.window
        or event.inquiry is not None
    ):
        raise AgendaConflict
    return True


def agenda_spec(
    venues: "VenueTools",
    book: Book,
    task: Task,
    now: Callable[[], datetime],
    stopped: Callable[[], bool],
) -> ToolSpec:
    def select(request: _Selection) -> _Evidence:
        ref = request.event_ref
        source = venues.events.get(ref)
        rows = tuple(
            r for r in venues.confirmed.get(ref, ()) if r.reservation_id in request.reservation_ids
        )
        if (
            not source
            or source.round_id != venues.round_id
            or len(rows) != len(request.reservation_ids)
        ):
            raise ValueError("venue_reservations에서 확인한 서로 다른 예약 번호를 지정하세요.")
        return _Evidence(source=source, rows=rows)

    def prepare(arguments: Arguments) -> Arguments:
        request = _Selection.model_validate(arguments)
        evidence = select(request)
        if any(r.starts_at <= now() for r in evidence.rows):
            raise ValueError("시작 전인 예약만 추가할 수 있습니다.")
        return {**request.model_dump(mode="json"), "evidence": evidence.model_dump(mode="json")}

    def match(action: Action) -> _Save:
        if (
            action.scope != task.scope
            or book.scope != task.scope
            or action.task_id != task.task_id
            or action.tool_name != "save_venue_schedule"
        ):
            raise ActionConflict("다른 실행의 일정입니다.")
        try:
            saved = _Save.model_validate({**action.arguments, "action": action})
            expected = select(saved)
        except ValueError:
            raise ActionConflict("승인한 일정을 확인할 수 없습니다.") from None
        if saved.evidence != expected:
            raise ActionConflict("승인한 예약과 다릅니다.")
        return saved

    def preview(action: Action) -> ApprovalPreview:
        rows = match(action).evidence.rows
        return ApprovalPreview(
            title=f"Hearts 일정 {len(rows)}건 추가",
            fields=tuple(
                ApprovalField(
                    label=f"일정 {i} (한국 시간)",
                    value=f"{_entry(r).title} · {r.starts_at.astimezone(SEOUL):%Y-%m-%d %H:%M}"
                    f"~{r.ends_at.astimezone(SEOUL):%H:%M}",
                )
                for i, r in enumerate(rows, 1)
            ),
            notice="원래 약속을 유지하고 Hearts에만 저장합니다. 휴대폰 캘린더와 알림은 등록하지 않습니다.",
            approve_label="Hearts 일정에 저장",
        )

    async def apply(action: Action, evidence: _Evidence, *, write: bool) -> ToolResult:
        ids = [r.reservation_id for r in evidence.rows]
        entries = []
        try:
            async with (
                book.storage.venue_lock,
                Agenda.edit(book.storage.store, book.scope) as agenda,
            ):
                ledger, _ = await book.current(evidence.source, agenda)
                plan = ledger.plan(evidence.source, ids, None, now())
                if plan.reservations != evidence.rows:
                    raise Changed
                for row in evidence.rows:
                    # 같은 예약의 새 승인과 응답 유실에도 원래 일정 ID를 재사용한다.
                    key = uuid5(row.reservation_id, "hearts-calendar")
                    body = _entry(row)
                    if key == evidence.source.event_id:
                        raise Changed
                    if not await _present(agenda, key, body):
                        if not write:
                            continue
                        await require_access()
                        check_change(action)
                        if stopped() or now() >= row.starts_at:
                            raise Changed
                        await agenda.put(key, body)
                        if not await _present(agenda, key, body):
                            raise AgendaConflict
                    entries.append(
                        {
                            "reservation_id": str(row.reservation_id),
                            "title": body.title,
                            "start": row.starts_at.isoformat(),
                            "end": row.ends_at.isoformat(),
                        }
                    )
                # 트랜잭션이 끝나기 전에 중단되면 이번에 추가한 항목은 모두 되돌린다.
                if write and stopped():
                    raise Changed
        except (Changed, AgendaConflict):
            return ToolResult(
                operation_id=action.operation_id,
                outcome=ToolOutcome.FAILED if write else ToolOutcome.UNKNOWN,
                error="예약 또는 일정 원본이 달라졌거나 저장이 중단되었습니다.",
            )
        except ResourceReadError:
            return ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.UNKNOWN)

        if write:
            book.storage.evidence_changed(book.scope)
        if not entries:
            return ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.UNKNOWN)
        return ToolResult(
            operation_id=action.operation_id,
            outcome=ToolOutcome.SUCCEEDED if len(entries) == len(ids) else ToolOutcome.PARTIAL,
            data={
                "destination": "Hearts",
                "entries": entries,
                "device_calendar": False,
                "reminder": False,
            },
        )

    async def recover(action: Action) -> ToolResult:
        return await apply(action, match(action).evidence, write=False)

    @tool(args_schema=_Save)
    async def save_venue_schedule(
        event_ref: str, reservation_ids: list[UUID], *, evidence: _Evidence, action: Action
    ) -> ToolResult:
        """venue_reservations로 확인한 예약을 별도 승인 후 Hearts 일정에 추가한다. 휴대폰 캘린더 저장과 알림은 지원하지 않는다."""
        saved = match(action)
        if (
            event_ref != saved.event_ref
            or reservation_ids != saved.reservation_ids
            or evidence != saved.evidence
        ):
            raise ActionConflict("승인한 일정과 요청이 다릅니다.")
        return await apply(action, evidence, write=True)

    return ToolSpec(
        tool=save_venue_schedule,
        display_name="Hearts 일정 저장",
        needs_approval=True,
        prepare=prepare,
        preview=preview,
        recover=recover,
        retry_on_unknown=False,
    )
