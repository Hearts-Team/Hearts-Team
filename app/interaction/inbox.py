"""예약 원본을 앱의 제안 목록에 연결한다. 실험용 제공자는 로컬 실행기가 직접 주입한다."""

import asyncio
import hashlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from fastapi import APIRouter, HTTPException, Request
from psycopg import Error as DatabaseError

from app.contracts import Scope
from app.contracts.inbox import Command, InboxConfig, Page, Photo
from app.contracts.interfaces import ActionConflict
from app.contracts.operations import ResourceReadError
from app.integration.widget_store import owner_key
from app.runtime.check_store import CheckConflict, CheckCorrupt

from . import booking_inbox, clinic

router = APIRouter(prefix="/runs/inbox", tags=["제안과 진행 상황"])
_locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()


def config(request: Request) -> InboxConfig:
    lab = getattr(request.app.state, "journey_lab", None)
    return InboxConfig(lab=lab is not None, live_model=bool(lab and lab.live_model))


def owner_lock(scope: Scope) -> asyncio.Lock:
    """화면 동작과 같은 소유자의 배송 이벤트를 순서대로 처리한다."""
    return _locks.setdefault(scope, asyncio.Lock())


@asynccontextmanager
async def _owned(request: Request) -> AsyncGenerator[None]:
    if request.state.booking is None:
        raise HTTPException(503, "제안 저장소를 사용할 수 없어요.")
    async with owner_lock(request.state.scope):
        try:
            yield
        except (ActionConflict, CheckConflict):
            raise HTTPException(
                409, "처리한 요청이거나 조건이 바뀌었어요. 다시 확인해 주세요."
            ) from None
        except (DatabaseError, CheckCorrupt, ResourceReadError, TimeoutError, ConnectionError):
            raise HTTPException(
                503, "제안의 원본을 확인하지 못했어요. 다시 조회해 주세요."
            ) from None


async def _page(request: Request) -> Page:
    request.state.inbox_poll = False
    cards = await booking_inbox.cards(request)
    lab = getattr(request.app.state, "journey_lab", None)
    if lab or getattr(request.state, "booking_partner", None):
        cards = [*await clinic.cards(request), *cards]
    if lab:
        cards.extend(await lab.cards(request))
    return Page(cards=cards, refresh_after=2 if request.state.inbox_poll else 60)


@router.get("", summary="내 제안, 승인 대기와 처리 결과 조회")
async def read(request: Request) -> Page:
    async with _owned(request):
        return await _page(request)


async def _dispatch(request: Request, body: Command | Photo) -> Page:
    lab = getattr(request.app.state, "journey_lab", None)
    if isinstance(body, Photo) and not body.consent:
        raise HTTPException(403, "분석에 동의한 합성 사진만 보낼 수 있어요.")
    async with _owned(request):
        # 같은 요청을 재전송하면 이미 바뀐 승인안을 다시 쓰지 않고 최신 목록만 돌려준다.
        # 다른 요청 ID로 겹친 제출과 저장 직전의 연결 단절은 각 원본의 실행권이 막는다.
        store = request.state.storage.store
        namespace = ("inbox_requests", owner_key(request.state.scope))
        key = str(body.request_id)
        digest = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        previous = await store.aget(namespace, key, refresh_ttl=False)
        if previous:
            if previous.value["digest"] != digest:
                raise HTTPException(409, "이 요청 번호를 다른 내용으로 보냈어요.")
            if previous.value.get("pending"):
                raise HTTPException(409, "사진 분석 결과를 확인하지 못해 다시 전송하지 않았어요.")
            return await _page(request)
        if isinstance(body, Photo):
            if lab is None:
                raise HTTPException(403, "실험실에서만 합성 사진을 보낼 수 있어요.")

            async def reserve() -> None:
                # 분석 직전까지 모든 검증을 끝낸 요청만 남긴다.
                await store.aput(
                    namespace, key, {"digest": digest, "pending": True}, index=False, ttl=120
                )

            await lab.photo(request, body, reserve)
        elif body.action.startswith("booking_"):
            await booking_inbox.act(request, body)
        elif (lab or getattr(request.state, "booking_partner", None)) and body.action.startswith(
            "clinic_"
        ):
            await clinic.act(request, body)
        elif lab:
            await lab.act(request, body)
        else:
            raise HTTPException(404, "이 제안에서 할 수 없는 동작이에요.")
        await store.aput(namespace, key, {"digest": digest}, index=False, ttl=120)
        return await _page(request)


@router.post("/actions", summary="확인한 제안 한 건에 응답")
async def respond(request: Request, body: Command) -> Page:
    return await _dispatch(request, body)


@router.post("/photo", summary="로컬 실험실에서 승인한 합성 JPEG 한 장 분석")
async def photo(request: Request, body: Photo) -> Page:
    return await _dispatch(request, body)
