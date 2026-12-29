"""휴대폰 시험에서 직접 선택한 가상 일정만 등록하고 실제 예약 알림 경로로 보낸다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import IncomingNotification, TimeWindow
from app.contracts.agenda import AgendaWrite, Inquiry
from app.contracts.inbox import Button, Card, Command
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda, AgendaConflict
from app.integration.notice_times import SEOUL

LESSON = "도예 수업"
LESSON_TIME = "%Y년 %m월 %d일 %H시 %M분"

_TRIALS = {
    "lab_dental": ("치과 예약", "치과 예약과 팀 회의가 겹치도록 시험 일정을 추가해요."),
    "lab_checkup": ("건강검진", "건강검진 신청 마감을 시험 일정에 추가해요."),
    "lab_notice": (
        LESSON,
        "발표 준비와 겹치는 수업 알림을 받아요. 번호와 희망 시간은 직접 입력해요.",
    ),
}


def _target(agenda: Agenda, action: str) -> UUID:
    return uuid5(agenda.account, f"phone_lab:{action}")


async def _start(request: Request, agenda: Agenda, target: UUID) -> datetime | None:
    # 접수 도중에 끊긴 경우에만 같은 시각으로 이어 간다. 기록이 만료돼도 기존 일정은 건드리지 않는다.
    saved = await request.state.storage.store.aget(
        ("lab_appointments", str(agenda.account)), str(target), refresh_ttl=False
    )
    if saved:
        return None if saved.value.get("done") else datetime.fromisoformat(saved.value["at"])
    try:
        await agenda.get(target)
    except ResourceReadError as exc:
        if exc.code != "not_found":
            raise
        return datetime.now(UTC).replace(microsecond=0)
    return None


async def cards(request: Request) -> list[Card]:
    agenda = Agenda(request.state.storage.store, request.state.scope)
    result = []
    for action, (title, message) in _TRIALS.items():
        if action == "lab_notice" and request.app.state.journey_lab.live_model:
            continue
        target = _target(agenda, action)
        if await _start(request, agenda, target) is not None:
            result.append(
                Card(
                    id=target,
                    kind="lab",
                    title=f"{title} 실험",
                    message=f"{message} 전화나 예약은 하지 않아요.",
                    actions=[
                        Button(
                            action=action,
                            label="번호 없는 수업 알림 받기"
                            if action == "lab_notice"
                            else f"{title} 일정 추가하고 알림 받기",
                        )
                    ],
                )
            )
    return result


def _window(at: datetime, hours: int) -> TimeWindow:
    start = at + timedelta(hours=hours)
    return TimeWindow(start=start, end=start + timedelta(minutes=30))


async def act(request: Request, command: Command, device_id: UUID) -> None:
    scope, storage, booking = request.state.scope, request.state.storage, request.state.booking
    agenda = Agenda(storage.store, scope)
    action, target = command.action, command.target_id
    if action not in _TRIALS or target != _target(agenda, action):
        raise HTTPException(409, "이 실험을 다시 선택해 주세요.")
    at = await _start(request, agenda, target)
    if at is None:
        raise HTTPException(409, "이미 추가한 실험이에요. 제안을 다시 확인해 주세요.")

    dental = action == "lab_dental"
    if action == "lab_notice":
        # 발표 준비만 먼저 저장한다. 수업은 사용자가 문의처를 등록할 때 처음 생긴다.
        # 같은 세션에서 먼저 시작한 진료의 마지막 희망 시간(7시간 30분 뒤)을 침범하지 않는다.
        start = (at + timedelta(hours=10)).replace(second=0)
        plan = AgendaWrite(
            title="발표 준비",
            window=TimeWindow(
                start=start - timedelta(minutes=10), end=start + timedelta(minutes=30)
            ),
        )
        excerpt = f"{start.astimezone(SEOUL).strftime(LESSON_TIME)} {LESSON} 예약입니다."
    else:
        plan = AgendaWrite(
            title=_TRIALS[action][0],
            window=_window(at, 3) if dental else None,
            deadline=None if dental else at + timedelta(hours=9),
            inquiry=Inquiry(
                destination="가상 치과" if dental else "가상 검진센터",
                phone_number="02-000-0000",
                windows=(_window(at, 5 if dental else 7),),
            ),
        )
        excerpt = plan.title
    namespace = ("lab_appointments", str(agenda.account))
    try:
        if not await asyncio.to_thread(booking.store.registered, scope, device_id):
            raise HTTPException(409, "등록한 시험 기기를 확인해 주세요.")
        await storage.store.aput(
            namespace, str(target), {"at": at.isoformat()}, index=False, ttl=120
        )
        # expected_revision 없이 생성만 한다. 같은 내용은 원래 버전을 돌려받고 수정·삭제는 거절한다.
        saved = await agenda.put(target, plan)
        storage.evidence_changed(scope)
        if dental:
            await agenda.put(
                uuid5(target, "meeting"), AgendaWrite(title="팀 회의", window=plan.window)
            )
            storage.evidence_changed(scope)
        await booking.receive(
            scope,
            IncomingNotification(
                device_id=device_id,
                request_id=target,
                source="notification",
                occurred_at=at,
                excerpt=excerpt,
                calendar_event_id=saved.event_id if plan.inquiry else None,
                calendar_revision=saved.revision if plan.inquiry else None,
            ),
        )
    except AgendaConflict:
        raise HTTPException(409, "시험 일정이 바뀌어서 추가할 수 없어요.") from None
    except SQLAlchemyError:
        raise HTTPException(503, "시험 알림을 확인하지 못했어요. 다시 시도해 주세요.") from None
    await storage.store.aput(namespace, str(target), {"done": True}, index=False, ttl=120)
