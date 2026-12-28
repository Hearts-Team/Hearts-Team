"""개인 API 키로 인증된 채팅 위젯 경로."""

import asyncio
import re
from collections.abc import AsyncIterator
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from pydantic import SecretStr

from app.contracts.widget import (
    WidgetAction,
    WidgetCollection,
    WidgetConflict,
    WidgetDetail,
    WidgetForbidden,
    WidgetId,
    WidgetNotFound,
    WidgetPreferences,
    WidgetSnapshot,
    WidgetTimeZone,
    WidgetUnavailable,
)

from .widget_provider import HeartsWidgets
from .widgets import Widgets, collection, detail, snapshot


class _WidgetRoute(APIRoute):
    """유효하지 않은 요청의 할 일·선호·토큰을 검증 응답에 싣지 않는다."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validate(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "위젯 요청을 확인하세요.") from None

        return validate


widget_router = APIRouter(
    prefix="/widgets",
    route_class=_WidgetRoute,
    tags=["채팅 위젯"],
    responses={
        404: {"description": "조회할 수 없는 대상"},
        503: {"description": "키 저장소 또는 원본 확인 실패"},
    },
)

PING_SECONDS = 15
STREAM_SECONDS = 180


async def _widgets(request: Request) -> AsyncIterator[Widgets]:
    provider = request.app.state.widget_provider
    if provider is None:
        raise HTTPException(503, "위젯 저장소를 확인할 수 없습니다.")
    try:
        yield Widgets(provider, request.state.scope)
    except WidgetNotFound:
        raise HTTPException(404, "대상을 찾을 수 없습니다.") from None
    except WidgetForbidden:
        raise HTTPException(403, "허용되지 않은 변경입니다.") from None
    except WidgetConflict:
        raise HTTPException(409, "최신 내용을 다시 확인하세요.") from None
    except WidgetUnavailable:
        raise HTTPException(503, "원본을 확인할 수 없습니다.") from None


Session = Annotated[Widgets, Depends(_widgets)]


@widget_router.get("", summary="현재 위젯 전체 조회")
async def widgets(session: Session) -> WidgetSnapshot:
    return snapshot(await session.read())


@widget_router.get(
    "/preferences", summary="본인의 위젯 우선순위와 시간대", response_model_exclude_none=True
)
async def read_preferences(session: Session) -> WidgetPreferences:
    if not isinstance(session.provider, HeartsWidgets):
        raise HTTPException(503, "선호 설정을 확인할 수 없습니다.")
    return await session.provider.preferences(session.scope)


@widget_router.put(
    "/preferences", summary="위젯 우선순위와 시간대 변경", response_model_exclude_none=True
)
async def update_preferences(session: Session, body: WidgetPreferences) -> WidgetPreferences:
    if not isinstance(session.provider, HeartsWidgets):
        raise HTTPException(503, "선호 설정을 확인할 수 없습니다.")
    return await session.provider.preferences(session.scope, body)


@widget_router.put("/calendar", summary="이 계정의 Google 기본 일정 읽기 연결")
async def connect_calendar(
    session: Session, request: Request, timezone: WidgetTimeZone | None = None
) -> WidgetSnapshot:
    if not isinstance(session.provider, HeartsWidgets):
        raise HTTPException(404, "일정 연결을 사용할 수 없습니다.")
    # 헤더 원문은 FastAPI 검증 오류나 Swagger의 URL과 예시에 남기지 않는다.
    tokens = request.headers.getlist("x-calendar-access-token")
    if (
        len(tokens) != 1
        or tokens[0] == request.headers.get("x-api-key")
        or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", tokens[0])
    ):
        raise HTTPException(422, "일정 읽기용 접근 토큰이 필요합니다.")
    zone = ZoneInfo(timezone) if timezone else None
    data = await session.provider.calendar(session.scope, SecretStr(tokens[0]), zone)
    return snapshot(data)


@widget_router.delete("/calendar", summary="이 계정의 일정 읽기 연결 해제")
async def disconnect_calendar(session: Session) -> WidgetSnapshot:
    if not isinstance(session.provider, HeartsWidgets):
        raise HTTPException(404, "일정 연결을 사용할 수 없습니다.")
    return snapshot(await session.provider.calendar(session.scope, None))


@widget_router.get(
    "/collections/{collection_id}", response_model_exclude_none=True, summary="숫자에 대응하는 목록"
)
async def widget_collection(session: Session, collection_id: WidgetId) -> WidgetCollection:
    return collection(await session.read(), collection_id)


@widget_router.get("/items/{item_id}", response_model_exclude_none=True, summary="위젯 항목 상세")
async def widget_item(session: Session, item_id: WidgetId) -> WidgetDetail:
    return detail(await session.read(), item_id)


@widget_router.post(
    "/{widget_id}/actions",
    summary="허용된 변경을 적용하고 현재 위젯 전체 반환",
    responses={
        403: {"description": "변경 권한 또는 프록시 확인 실패"},
        409: {"description": "원본 버전 불일치 또는 요청 ID 재사용"},
    },
)
async def widget_action(
    session: Session, widget_id: WidgetId, action: WidgetAction
) -> WidgetSnapshot:
    return await session.change(widget_id, action)


async def _changes(session: Widgets, version: int) -> AsyncIterator[str]:
    # 최초 조회와 구독 사이의 변경을 복구한다. 다음 연결에서 키를 다시 검사한다.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STREAM_SECONDS
    yield _event(version)
    while (remaining := deadline - loop.time()) > 0:
        try:
            async with asyncio.timeout(min(remaining, PING_SECONDS)):
                await session.provider.wait_for_change(session.scope, version)
                current = await session.read()
        except TimeoutError:
            yield ": ping\n\n"
            continue
        except (WidgetNotFound, WidgetUnavailable):
            return
        if current.version <= version:
            return
        version = current.version
        yield _event(version)


def _event(version: int) -> str:
    return f'event: widgets_changed\ndata: {{"version":{version}}}\n\n'


@widget_router.get(
    "/events",
    summary="현재 버전과 이후 변경 구독",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def widget_events(session: Session) -> StreamingResponse:
    current = await session.read()
    return StreamingResponse(
        _changes(session, current.version),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )
