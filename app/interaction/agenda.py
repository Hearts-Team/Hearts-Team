"""API 키 소유자의 개인 일정. 조회와 수정을 승인 후 외부 서비스 변경과 분리한다."""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime

from app.contracts import TimeWindow
from app.contracts.agenda import AgendaEntry, AgendaWrite, valid_date
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda, AgendaConflict

router = APIRouter(
    prefix="/calendar/events",
    tags=["Hearts 일정"],
    responses={
        404: {"description": "존재하지 않거나 다른 소유자의 일정"},
        409: {"description": "다른 버전이 저장됨"},
        503: {"description": "일정 저장소 확인 실패"},
    },
)


async def owned(request: Request) -> AsyncIterator[Agenda]:
    try:
        yield Agenda(request.state.storage.store, request.state.scope)
    except AgendaConflict:
        raise HTTPException(409, "일정이 바뀌었습니다. 최신 버전을 확인하세요.") from None
    except ResourceReadError as exc:
        if exc.code == "not_found":
            raise HTTPException(404, "일정이 없습니다.") from None
        raise HTTPException(503, "일정 저장소를 확인하지 못했습니다.") from None


PersonalAgenda = Annotated[Agenda, Depends(owned)]


@router.get("", summary="기간과 겹치는 본인 일정과 기한 조회")
async def events(
    agenda: PersonalAgenda, start: AwareDatetime, end: AwareDatetime
) -> list[AgendaEntry]:
    if not valid_date(start) or not valid_date(end) or end <= start:
        raise HTTPException(422, "조회 종료 시각을 확인하세요.")
    return await agenda.entries(TimeWindow(start=start, end=end))


@router.get("/{event_id}", summary="일정 상세와 현재 버전 확인")
async def event(agenda: PersonalAgenda, event_id: UUID) -> AgendaEntry:
    return await agenda.get(event_id)


@router.put("/{event_id}", summary="본인의 일정 또는 마감 등록과 수정")
async def save(
    request: Request, agenda: PersonalAgenda, event_id: UUID, body: AgendaWrite
) -> AgendaEntry:
    try:
        saved = await agenda.put(event_id, body)
        request.state.storage.evidence_changed(request.state.scope)
        return saved
    except ValueError:
        raise HTTPException(422, "문의할 수신 번호를 확인하세요.") from None


@router.delete("/{event_id}", status_code=204, summary="확인한 버전의 일정만 삭제")
async def remove(request: Request, agenda: PersonalAgenda, event_id: UUID, revision: UUID):
    await agenda.delete(event_id, revision)
    request.state.storage.evidence_changed(request.state.scope)
