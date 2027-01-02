"""스마트택배로 배송 상태를 조회한다. 키와 운송장 번호는 요청 주소가 아니라 본문에 넣는다."""

import asyncio
import os
from datetime import UTC, datetime

import httpx
from pydantic import AwareDatetime, BaseModel, Field

from app.core.budget import KST
from app.core.http import direct_transport

# GET 방식은 키가 주소에 드러나고 종료가 예고돼 있다. https://info.sweettracker.co.kr/apidoc/
URL = "https://info.sweettracker.co.kr/api/v1/trackingInfo"
DELIVERED = 6
SCAN_LIMIT = 100
TEXT_LIMIT = 200
UNKNOWN = "104"  # 없는 운송장 번호이거나 택배사가 다르다.
# 번호를 바꿔 물어도 같은 답이 오는 오류
STOPPED = {"101": "key", "102": "key", "103": "quota"}


class Scan(BaseModel):
    at: AwareDatetime
    status: str
    place: str


class Parcel(BaseModel):
    level: int = Field(
        ge=1,
        le=DELIVERED,
        description="1 준비, 2 집화, 3 배송 중, 4 지점 도착, 5 배송 출발, 6 배송 완료",
    )
    item: str | None
    estimate: str | None = Field(description="택배사가 알려 준 도착 예정 시간. 예: 14~16시")
    scans: list[Scan]


class Unavailable(Exception):
    """조회하지 못했다. stopped가 있으면 다른 번호도 조회할 수 없다."""

    def __init__(self, stopped: str | None = None):
        super().__init__(stopped or "failed")
        self.stopped = stopped


class _Detail(BaseModel):
    # 기사 이름과 전화번호, 비고도 오지만 읽지 않는다.
    kind: str | None = None
    where: str | None = None
    timeString: str | None = None
    time: int | None = None

    def scan(self) -> Scan | None:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                at = datetime.strptime(self.timeString or "", pattern).replace(tzinfo=KST)
                break
            except ValueError:
                continue
        else:
            if not self.time or self.time < 0:
                return None
            try:
                at = datetime.fromtimestamp(self.time / 1000, UTC)
            except (OverflowError, OSError, ValueError):
                return None
        return Scan(
            at=at.astimezone(UTC), status=_text(self.kind) or "", place=_text(self.where) or ""
        )


class _Reply(BaseModel):
    code: str | int | None = None  # 오류일 때만 온다.
    level: int | None = Field(default=None, ge=0, le=DELIVERED)
    itemName: str | None = None
    estimate: str | None = None
    trackingDetails: list[_Detail] | None = None


def _text(value: str | None) -> str | None:
    return (value or "").strip()[:TEXT_LIMIT] or None


def api_key() -> str:
    return os.getenv("SWEETTRACKER_API_KEY", "").strip()


def enabled() -> bool:
    return bool(api_key())


async def track(carrier: str, number: str) -> Parcel | None:
    """택배사에 기록이 없으면 None이다. 오류 내용에는 번호가 있을 수 있어 밖으로 넘기지 않는다."""
    try:
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(transport=direct_transport(), trust_env=False, timeout=10) as client,
        ):
            response = await client.post(
                URL, json={"t_key": api_key(), "t_code": carrier, "t_invoice": number}
            )
            # 오류도 HTTP 상태와 관계없이 본문의 code로 구분한다.
            reply = _Reply.model_validate_json(response.content)
    except (TimeoutError, httpx.HTTPError, ValueError):
        raise Unavailable from None
    if reply.code is not None:
        code = str(reply.code)
        if code == UNKNOWN:
            return None
        raise Unavailable(STOPPED.get(code))
    if response.status_code != 200 or reply.level is None:
        raise Unavailable
    scans = [scan for d in (reply.trackingDetails or [])[-SCAN_LIMIT:] if (scan := d.scan())]
    item = _text(reply.itemName)
    if reply.level == 0 and not item and not scans:
        return None
    # 0은 아직 스캔이 없다는 뜻이다. 상품이 등록됐으면 준비 중으로 본다.
    return Parcel(level=max(reply.level, 1), item=item, estimate=_text(reply.estimate), scans=scans)
