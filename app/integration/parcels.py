"""택배 배송 조회. 스마트택배의 조회 한도를 여러 사용자와 기기가 나눠 쓴다."""

import asyncio
import hashlib
import hmac
import logging
import re
import time
from collections import deque
from datetime import date, datetime, timedelta
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import APIRouter, HTTPException, Request
from langgraph.store.base import BaseStore
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from app.core.budget import KST
from app.integration.connectors import sweettracker
from app.integration.connectors.sweettracker import DELIVERED, Parcel, Unavailable

logger = logging.getLogger("uvicorn.error.hearts.parcels")
router = APIRouter(tags=["택배"])
NAMESPACE = ("parcels_v1",)
# 앱이 보내는 이름. 스마트택배의 택배사 코드를 그대로 보내도 된다.
CARRIERS = {"epost": "01", "cj": "04", "hanjin": "05", "logen": "06", "lotte": "08"}
# 무료 등급은 같은 번호를 하루 10번까지 조회한다. 2시간 30분마다 물으면 하루 종일 고르게 쓴다.
DAILY_CALLS = 10
FRESH = timedelta(minutes=150)
RETRY = timedelta(minutes=15)
# 키가 만료됐거나 이번 달 한도를 다 썼으면 모든 번호의 조회를 잠시 멈춘다.
PAUSE = timedelta(hours=1)
# 배송이 끝난 결과는 이 기간 동안 다시 조회하지 않는다.
DELIVERED_DAYS = 30
RECENT_DAYS = 2


class ParcelLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    carrier: str = Field(
        pattern=rf"^(?:[0-9]{{2,3}}|{'|'.join(CARRIERS)})$",
        description="스마트택배 택배사 코드 또는 " + ", ".join(CARRIERS),
        examples=["04"],
    )
    number: str = Field(
        pattern=r"^[0-9A-Z]{8,30}$",
        repr=False,
        description="운송장 번호",
        examples=["000000000000"],
    )

    @field_validator("number", mode="before")
    @classmethod
    def plain(cls, value):
        return re.sub(r"[\s-]", "", value[:100]).upper() if isinstance(value, str) else value


class Entry(BaseModel):
    """한 번호의 마지막 결과와 오늘 조회한 횟수. 번호와 물어본 사람은 적지 않는다."""

    day: date
    calls: int
    retry_at: AwareDatetime
    parcel: Parcel | None = None
    unknown: bool = False

    @property
    def delivered(self) -> bool:
        return self.parcel is not None and self.parcel.level == DELIVERED

    def due(self, now: datetime) -> bool:
        if self.delivered or now < self.retry_at:
            return False
        return self.day != now.date() or self.calls < DAILY_CALLS


class Limit:
    """한 사람이 정해진 시간에 쓸 수 있는 횟수. 서버를 다시 시작하면 새로 센다."""

    def __init__(self, count: int, seconds: float):
        self.count = count
        self.seconds = seconds
        self.used: dict[UUID, deque[float]] = {}

    def take(self, user: UUID) -> bool:
        now = time.monotonic()
        times = self.used.setdefault(user, deque())
        while times and times[0] <= now - self.seconds:
            times.popleft()
        if len(times) >= self.count:
            return False
        times.append(now)
        return True


class Parcels:
    def __init__(self):
        self.requests = Limit(60, 10 * 60)
        # 한 사람이 모두의 한 달 한도(송장 100개)를 다 쓰지 못하게 한다.
        self.new_numbers = Limit(10, 24 * 60 * 60)
        self.paused_until: datetime | None = None
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def find(self, store: BaseStore, user: UUID, carrier: str, number: str) -> Entry | None:
        """한도 안에서만 새로 조회하고, 그 밖에는 마지막 결과를 돌려준다."""
        # 소유 범위를 비교하지 않는다. 번호를 아는 사람은 누구나 택배사에서 같은 결과를 본다.
        # 번호는 자릿수가 짧아 해시만으로는 되찾을 수 있으므로 서버의 키를 섞는다.
        key = hmac.new(
            sweettracker.api_key().encode(), f"{carrier}:{number}".encode(), hashlib.sha256
        ).hexdigest()
        lock = self._locks.setdefault(key, asyncio.Lock())
        # 같은 번호를 동시에 물으면 한 번만 조회하고 나머지는 그 결과를 읽는다.
        async with lock:
            item = await store.aget(NAMESPACE, key, refresh_ttl=False)
            entry = Entry.model_validate(item.value) if item else None
            now = datetime.now(KST)
            if entry and not entry.due(now):
                return entry
            if self.paused_until and now < self.paused_until:
                return entry
            if entry is None and not self.new_numbers.take(user):
                raise HTTPException(429, "오늘 새로 조회할 수 있는 운송장을 다 썼어요.")
            return await self._ask(store, key, entry, now, carrier, number)

    async def _ask(
        self,
        store: BaseStore,
        key: str,
        last: Entry | None,
        now: datetime,
        carrier: str,
        number: str,
    ) -> Entry:
        calls = last.calls if last and last.day == now.date() else 0
        # 보내기 전에 센다. 응답을 받지 못했거나 서버가 꺼져도 한도를 넘겨 다시 묻지 않는다.
        entry = Entry(
            day=now.date(),
            calls=calls + 1,
            retry_at=now + RETRY,
            parcel=last and last.parcel,
            unknown=bool(last and last.unknown),
        )
        await self._save(store, key, entry)
        try:
            parcel = await sweettracker.track(carrier, number)
        except Unavailable as error:
            if error.stopped:
                self.paused_until = now + PAUSE
                logger.warning("PARCEL_LOOKUP_PAUSED %s", error.stopped)
            return entry
        # 택배사가 지난 기록을 지웠어도 전에 받은 결과는 남긴다.
        entry.parcel = parcel or entry.parcel
        entry.unknown = entry.parcel is None
        entry.retry_at = now + FRESH
        await self._save(store, key, entry)
        return entry

    async def _save(self, store: BaseStore, key: str, entry: Entry) -> None:
        days = DELIVERED_DAYS if entry.delivered else RECENT_DAYS
        await store.aput(
            NAMESPACE,
            key,
            entry.model_dump(mode="json"),
            index=False,
            ttl=days * 24 * 60 if store.supports_ttl else None,
        )


@router.post(
    "/parcels/lookup",
    summary="운송장 번호로 배송 상태 조회",
    responses={
        404: {"description": "택배사에 아직 기록이 없음"},
        429: {"description": "사용자별 조회 한도 초과"},
        503: {"description": "조회 기능이 꺼져 있거나 지금 확인할 수 없음"},
    },
)
async def lookup(request: Request, body: ParcelLookup) -> Parcel:
    if not sweettracker.enabled():
        raise HTTPException(503, "택배 조회를 사용할 수 없어요.")
    parcels: Parcels = request.app.state.parcels
    user = request.state.scope.user_id
    if not parcels.requests.take(user):
        raise HTTPException(429, "잠시 후 다시 조회해 주세요.")
    try:
        entry = await parcels.find(
            request.state.storage.store,
            user,
            CARRIERS.get(body.carrier, body.carrier),
            body.number,
        )
    except (DatabaseError, PoolTimeout):
        # 횟수를 확인하지 못하면 한도를 지킬 수 없으므로 조회하지 않는다.
        raise HTTPException(503, "지금은 배송 상태를 확인하지 못했어요.") from None
    if entry and entry.parcel:
        return entry.parcel
    if entry and entry.unknown:
        raise HTTPException(404, "택배사에 아직 기록이 없어요.")
    raise HTTPException(503, "지금은 배송 상태를 확인하지 못했어요.")
