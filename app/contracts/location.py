"""서버가 필요할 때만 앱에 요청하는 현재 위치와 앱이 지도에 그릴 장소.

현재 위치 좌표는 저장하거나 모델에 보내지 않는다.
"""

from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from ._base import Contract, NonBlank


class LocationRequest(Contract, frozen=True):
    request_id: UUID
    expires_at: AwareDatetime


class LocationReply(Contract, frozen=True):
    """위도와 경도를 함께 보낸다. 거부했거나 읽지 못했으면 둘 다 생략한다."""

    request_id: UUID
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("위도와 경도를 함께 보내세요.")
        return self

    @property
    def point(self) -> tuple[float, float] | None:
        return None if self.latitude is None else (self.latitude, self.longitude)


class MapPoint(Contract, frozen=True):
    name: NonBlank
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class MapPlace(MapPoint, frozen=True):
    address: str = ""
    # 이름으로 찾은 장소에는 거리를 잴 기준이 없다.
    distance_m: int | None = Field(default=None, ge=0)
    url: str = Field(pattern=r"^https://place\.map\.kakao\.com/\d+$")


class NearbyMap(Contract, frozen=True):
    """답변에 나온 장소. 현재 위치를 기준으로 찾았으면 center가 없고 앱이 자기 위치를 그린다.

    장소가 없으면 앱이 이번 실행에서 보낸 자기 위치만 그린다. 서버는 그 좌표를 돌려주지 않는다.
    """

    center: MapPoint | None = None
    places: tuple[MapPlace, ...] = Field(max_length=5)

    @model_validator(mode="after")
    def check_empty(self) -> Self:
        if self.center and not self.places:
            raise ValueError("장소가 없으면 기준 장소도 보내지 않습니다.")
        return self
