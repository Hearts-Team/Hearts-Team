"""카카오 로컬 API로 장소를 찾는다. 기준 좌표는 약 100m 단위로 줄여서 보낸다."""

import asyncio
import os

import httpx
from pydantic import BaseModel, Field

from app.core.http import direct_transport

URL = "https://dapi.kakao.com/v2/local/search/"
RESULT_LIMIT = 15  # API가 한 번에 주는 최댓값
# 업종 전체를 찾는 말은 상호에 그 글자가 든 다른 업종이 섞이지 않게 분류로 조회한다.
CATEGORIES = {
    "카페": "CE7",
    "커피숍": "CE7",
    "음식점": "FD6",
    "식당": "FD6",
    "맛집": "FD6",
    "편의점": "CS2",
    "대형마트": "MT1",
    "약국": "PM9",
    "병원": "HP8",
    "은행": "BK9",
    "주차장": "PK6",
    "주유소": "OL7",
    "지하철역": "SW8",
    "숙소": "AD5",
    "관광지": "AT4",
}


class Place(BaseModel):
    place_name: str
    place_url: str
    category_name: str = ""
    address_name: str = ""
    road_address_name: str = ""
    phone: str = ""
    longitude: float = Field(alias="x")
    latitude: float = Field(alias="y")


class _Response(BaseModel):
    documents: list[Place] = Field(max_length=RESULT_LIMIT)


def enabled() -> bool:
    return bool(os.getenv("KAKAO_REST_API_KEY", "").strip())


async def search(
    query: str, point: tuple[float, float] | None = None, radius: int = 1000
) -> list[Place] | None:
    """point(위도, 경도)가 있으면 가까운 순서로 찾는다. 빈 결과는 정상이고 None은 조회 실패다."""
    params: dict[str, str | int] = {"size": RESULT_LIMIT}
    code = None
    if point:
        code = CATEGORIES.get(query)
        params |= {
            "y": f"{point[0]:.3f}",
            "x": f"{point[1]:.3f}",
            "radius": radius,
            "sort": "distance",
        }
    params |= {"category_group_code": code} if code else {"query": query}
    try:
        async with (
            asyncio.timeout(6),
            httpx.AsyncClient(transport=direct_transport(), trust_env=False) as client,
        ):
            response = await client.get(
                f"{URL}{'category' if code else 'keyword'}.json",
                params=params,
                headers={"Authorization": "KakaoAK " + os.environ["KAKAO_REST_API_KEY"].strip()},
            )
            response.raise_for_status()
            return _Response.model_validate_json(response.content).documents
    except (TimeoutError, httpx.HTTPError, ValueError):
        # 오류에는 좌표가 든 요청 주소가 있을 수 있어 모델이나 로그로 보내지 않는다.
        return None
