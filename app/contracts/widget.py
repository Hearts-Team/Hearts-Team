"""채팅 상단 위젯의 사용자별 후보와 앱 v1 응답·변경 요청."""

from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, AwareDatetime, Field, StrictBool, model_validator

from ._base import Contract, NonBlank
from .task import Scope

WidgetId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
WidgetVersion = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
Source = Literal["schedule", "task", "work"]
Title = Annotated[NonBlank, Field(max_length=500)]
Revision = Annotated[NonBlank, Field(max_length=200)]
MAX_DRAFT_BODY = 4000
GoogleStatus = Literal["disconnected", "connected", "unavailable", "expired"]


def _zone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("시간대를 확인하세요.") from None
    return name


WidgetTimeZone = Annotated[
    str, Field(max_length=80, pattern=r"^[A-Za-z0-9_+/-]+$"), AfterValidator(_zone)
]


class WidgetPreferences(Contract, frozen=True):
    """소유자가 지정한 우선순위와 오늘의 기준 시간대."""

    revision: WidgetVersion
    topics: tuple[Annotated[NonBlank, Field(max_length=50)], ...] = Field(max_length=20)
    timezone: WidgetTimeZone | None = None

    @model_validator(mode="after")
    def check_topics(self) -> Self:
        clean = {word.strip().casefold() for word in self.topics if word.isprintable()}
        if len(clean) != len(self.topics):
            raise ValueError("중복되거나 표시할 수 없는 선호어입니다.")
        return self


class WidgetRow(Contract, frozen=True):
    id: WidgetId
    kind: Source
    revision: Revision
    title: Title
    subtitle: Title | None = None
    completed: StrictBool | None = None
    actions: tuple[Literal["edit", "set_completed", "delete"], ...] = ()

    @model_validator(mode="after")
    def check_actions(self) -> Self:
        if self.kind == "task" and self.completed is None:
            raise ValueError("할 일에는 완료 여부가 필요합니다.")
        if self.kind != "task" and self.actions:
            raise ValueError("일정과 맡긴 일은 읽기 전용입니다.")
        return self


class WidgetDetail(WidgetRow):
    body: str | None = Field(default=None, max_length=100_000)
    due_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_editable_body(self) -> Self:
        if "edit" in self.actions and len(self.body or "") > MAX_DRAFT_BODY:
            raise ValueError("편집 가능한 본문 길이를 넘었습니다.")
        return self


class WidgetCandidate(WidgetDetail):
    short: Title | None = None
    starts_at: AwareDatetime | None = None
    # 목록에는 남겨도 이미 시작한 일정과 끝난 업무를 다음 행동으로 추천하지 않는다.
    focus: bool = True


class WidgetData(Contract, frozen=True):
    """허용된 오늘 일정·할 일과 맡긴 일 전체. 후보 순서는 Proactivity가 정한다."""

    scope: Scope
    version: WidgetVersion
    updated_at: AwareDatetime
    google_calendar: GoogleStatus = "disconnected"
    available: frozenset[Source]
    candidates: tuple[WidgetCandidate, ...]
    allow_create: StrictBool = False

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        if self.allow_create and "task" not in self.available:
            raise ValueError("할 일 원본이 필요합니다.")
        if any(item.kind not in self.available for item in self.candidates):
            raise ValueError("조회할 수 없는 원본의 항목입니다.")
        if len({item.id for item in self.candidates}) != len(self.candidates):
            raise ValueError("목록 간 항목 ID가 중복됩니다.")
        return self


class WidgetCollection(Contract):
    id: WidgetId
    title: NonBlank
    actions: tuple[Literal["create"], ...] = ()
    items: list[WidgetRow]


class ItemTarget(Contract, frozen=True):
    kind: Literal["item"]
    id: WidgetId


class CollectionTarget(Contract, frozen=True):
    kind: Literal["collection"]
    id: WidgetId


class WidgetText(Contract):
    type: Literal["text"] = "text"
    text: NonBlank


class WidgetLink(Contract):
    short: NonBlank
    accent: Source
    target: ItemTarget | CollectionTarget


class WidgetItem(WidgetLink):
    type: Literal["item"] = "item"
    target: ItemTarget


class WidgetCountdown(WidgetLink):
    type: Literal["countdown"] = "countdown"
    target: ItemTarget
    starts_at: AwareDatetime


class WidgetCount(WidgetLink):
    type: Literal["count"] = "count"
    target: CollectionTarget
    value: WidgetVersion


class WidgetProgress(WidgetLink):
    type: Literal["progress"] = "progress"
    target: CollectionTarget
    value: WidgetVersion
    total: WidgetVersion


Component = Annotated[
    WidgetText | WidgetItem | WidgetCountdown | WidgetCount | WidgetProgress,
    Field(discriminator="type"),
]


class Widget(Contract):
    id: WidgetId
    layout: Literal["focus", "day", "work"]
    components: list[Component] = Field(min_length=1)


class WidgetSnapshot(Contract):
    schema_version: Literal[1] = 1
    version: WidgetVersion
    updated_at: AwareDatetime
    widgets: list[Widget]
    google_calendar: GoogleStatus = "disconnected"


class WidgetDraft(Contract, frozen=True):
    title: Title
    body: str = Field(max_length=MAX_DRAFT_BODY)


class CreateItem(Contract, frozen=True):
    request_id: UUID
    target: CollectionTarget
    action: Literal["create"]
    value: WidgetDraft


class ItemChange(Contract, frozen=True):
    request_id: UUID
    target: ItemTarget
    expected_revision: Revision


class EditItem(ItemChange):
    action: Literal["edit"]
    value: WidgetDraft


class SetCompleted(ItemChange):
    action: Literal["set_completed"]
    value: StrictBool


class DeleteItem(ItemChange):
    action: Literal["delete"]


WidgetAction = Annotated[
    CreateItem | EditItem | SetCompleted | DeleteItem, Field(discriminator="action")
]


class WidgetNotFound(Exception):
    """공개되지 않았거나 소유 범위가 다른 대상."""


class WidgetForbidden(Exception):
    """읽을 수 있지만 변경을 허용하지 않은 대상."""


class WidgetConflict(Exception):
    """원본 버전이 달라졌거나 같은 요청 ID로 다른 변경을 시도했다."""


class WidgetUnavailable(Exception):
    """원본 조회 또는 변경 확인에 실패했다."""
