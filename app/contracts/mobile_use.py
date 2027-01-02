"""모바일 탐색 v1의 HTTP 본문. 앱과 공용 API가 공유하는 요청과 응답 형식이다."""

import base64
import binascii
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, field_validator, model_validator

from ._base import Contract, NonBlank

Capability = Literal["elements", "tap", "scroll", "type"]
Revision = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]
AppKey = Annotated[
    str,
    Field(
        max_length=257,
        pattern=r"^(?:web:[a-z0-9-]+(?:\.[a-z0-9-]+)+|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)$",
    ),
]


class MobileSupport(Contract):
    """GET /api/config의 mobile_use. 앱과 서버 양쪽이 지원하는 기능만 허용한다."""

    version: Literal[1]
    capabilities: list[Capability]

    @field_validator("version", mode="before")
    @classmethod
    def check_version(cls, value):
        if type(value) is not int:
            raise ValueError("버전에는 정수를 입력하세요.")
        return value

    @model_validator(mode="after")
    def check_capabilities(self) -> Self:
        if "elements" not in self.capabilities or len(self.capabilities) != len(
            set(self.capabilities)
        ):
            raise ValueError("elements가 필요하며 기능은 한 번씩만 지정합니다.")
        return self


class MobileOffer(MobileSupport):
    """POST /api/runs의 mobile. 토큰은 본문 밖의 X-Mobile-Token 헤더로만 받는다."""

    session_id: UUID
    platform: Literal["ios", "android"]
    allowed_apps: list[AppKey] = Field(min_length=1, max_length=1)
    cart_quantity: StrictInt | None = Field(default=None, ge=1, le=99)
    vision: StrictBool = False

    @model_validator(mode="after")
    def check_vision(self) -> Self:
        if self.vision and (self.platform != "ios" or self.allowed_apps[0].startswith("web:")):
            raise ValueError("화면 이미지는 iPhone 앱 작업에서만 사용합니다.")
        return self


class MobileGrant(MobileSupport):
    """최초 접수와 현재 실행 조회에 포함되는 지시 버전과 권한."""

    session_id: UUID
    intent_rev: Revision


class Element(Contract):
    id: NonBlank = Field(max_length=100)
    role: Literal["text", "heading", "button", "link", "search"]
    label: NonBlank = Field(max_length=100, repr=False)
    context: str | None = Field(default=None, max_length=140, repr=False)
    actions: list[Literal["tap", "type"]] = Field(max_length=1)

    @model_validator(mode="after")
    def check_action(self) -> Self:
        allowed = {"button": "tap", "link": "tap", "search": "type"}
        if self.actions and self.actions[0] != allowed.get(self.role):
            raise ValueError("해당 항목에서 사용할 수 없는 동작입니다.")
        return self


class Screen(Contract):
    app_key: AppKey
    screen_rev: Revision
    elements: list[Element] = Field(max_length=50, repr=False)
    image_jpeg: str | None = Field(default=None, repr=False, exclude=True, max_length=43692)

    @field_validator("image_jpeg")
    @classmethod
    def check_image(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("화면 이미지 형식을 확인하세요.") from None
        if not (
            64 <= len(raw) <= 32768
            and raw.startswith(b"\xff\xd8\xff")
            and raw.endswith(b"\xff\xd9")
        ):
            raise ValueError("32 KiB 이하의 JPEG 화면만 사용할 수 있습니다.")
        return value

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        if len({element.id for element in self.elements}) != len(self.elements):
            raise ValueError("한 화면의 항목 ID는 서로 달라야 합니다.")
        return self


class Receipt(Contract):
    command_id: UUID
    status: Literal["applied", "discarded", "unknown"]


class _Session(Contract):
    session_id: UUID
    intent_rev: Revision


class Observe(_Session):
    kind: Literal["observe"]
    turn_id: Revision
    screen: Screen
    previous: Receipt | None = None


class Poll(_Session):
    kind: Literal["poll"]
    turn_id: Revision


MobileTurn = Annotated[Observe | Poll, Field(discriminator="kind")]


class _Command(_Session):
    kind: Literal["command"]
    command_id: UUID
    app_key: AppKey
    screen_rev: Revision
    expires_at: AwareDatetime


class Tap(_Command):
    op: Literal["tap"]
    target: NonBlank


class Search(_Command):
    op: Literal["type"]
    target: NonBlank
    text: NonBlank = Field(max_length=120, repr=False)

    @field_validator("text")
    @classmethod
    def check_query(cls, value: str) -> str:
        if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
            raise ValueError("검색어에 제어 문자를 넣을 수 없습니다.")
        return value


class Scroll(_Command):
    op: Literal["scroll"]
    direction: Literal["up", "down"]


type MobileCommand = Annotated[Tap | Search | Scroll, Field(discriminator="op")]


class Progress(_Session):
    kind: Literal["wait", "paused"]


class Done(_Session):
    kind: Literal["done"]
    message: NonBlank | None = Field(default=None, repr=False)


class Handoff(_Session):
    kind: Literal["handoff"]
    message: NonBlank


MobileReply = Annotated[MobileCommand | Progress | Done | Handoff, Field(discriminator="kind")]


class PauseOrResume(_Session):
    event_id: UUID
    kind: Literal["pause", "resume"]


class Update(_Session):
    event_id: UUID
    kind: Literal["update"]
    text: NonBlank = Field(max_length=4000, repr=False)
    cart_quantity: StrictInt | None = Field(default=None, ge=1, le=99)


MobileSteer = Annotated[PauseOrResume | Update, Field(discriminator="kind")]


class SteerReply(_Session):
    phase: Literal["paused", "awaiting_screen"]


class MobileConfig(MobileSupport):
    """서버가 채팅 전 기기 작업 분류를 제공하는지 알린다."""

    routing: bool
    vision: bool = False


class PreviousRequest(Contract):
    app: NonBlank = Field(max_length=120)
    message: NonBlank = Field(max_length=4000, repr=False)


class RouteRequest(Contract):
    message: NonBlank = Field(max_length=4000, repr=False)
    previous: PreviousRequest | None = None


# 종류만 말한 요청에서도 널리 쓰이는 앱의 한국어와 영어 이름을 담을 수 있다.
MAX_APP_NAMES = 10


class MobileRoute(Contract):
    """분류 결과만으로는 화면 접근이나 명령 실행 권한을 부여하지 않는다."""

    kind: Literal["chat", "clarify", "device"]
    app: str = Field(max_length=120)
    # 기기가 app으로 앱을 찾지 못했을 때만 설치된 앱과 대조한다.
    app_names: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=MAX_APP_NAMES
    )
    goal: str = Field(max_length=4000, repr=False)
    cart_quantity: StrictInt | None = Field(ge=1, le=99)
    message: str = Field(max_length=500, repr=False)

    @model_validator(mode="after")
    def check_route(self) -> Self:
        if self.kind == "device":
            if (
                not self.app.strip()
                or self.app != self.app.strip()
                or not self.app.isprintable()
                or not self.goal.strip()
                or self.message
            ):
                raise ValueError("앱과 목표를 확인하세요.")
        elif (
            self.app
            or self.app_names
            or self.goal
            or self.cart_quantity is not None
            or (self.kind == "clarify" and not self.message.strip())
            or (self.kind == "chat" and self.message)
        ):
            raise ValueError("채팅 또는 질문에 동작을 포함할 수 없습니다.")
        return self
