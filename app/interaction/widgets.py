"""인증된 사용자에게 허용된 한 버전의 후보로 요약·목록·상세를 만든다."""

import hashlib
from dataclasses import dataclass

from app.contracts import Scope
from app.contracts.interfaces import WidgetProvider
from app.contracts.widget import (
    CollectionTarget,
    Component,
    CreateItem,
    ItemTarget,
    Widget,
    WidgetAction,
    WidgetCandidate,
    WidgetCollection,
    WidgetConflict,
    WidgetCount,
    WidgetCountdown,
    WidgetData,
    WidgetDetail,
    WidgetForbidden,
    WidgetItem,
    WidgetNotFound,
    WidgetProgress,
    WidgetRow,
    WidgetSnapshot,
    WidgetText,
    WidgetUnavailable,
)

TASKS = "today_open_tasks"
GROUPS = {
    TASKS: ("task", "오늘 할 일"),
    "schedule": ("schedule", "오늘 일정"),
    "work": ("work", "맡긴 일"),
}


def _item(data: WidgetData, item_id: str) -> WidgetCandidate:
    for candidate in data.candidates:
        if candidate.id == item_id:
            return candidate
    raise WidgetNotFound


def detail(data: WidgetData, item_id: str) -> WidgetDetail:
    item = _item(data, item_id)
    fields = item.model_dump(include=set(WidgetDetail.model_fields))
    if item.kind == "schedule" and item.due_at is None:
        fields["due_at"] = item.starts_at
    return WidgetDetail(**fields)


def _rows(data: WidgetData, group: str) -> list[WidgetCandidate]:
    if group not in GROUPS:
        raise WidgetNotFound
    source, _ = GROUPS[group]
    if source not in data.available:
        raise WidgetNotFound
    rows = [item for item in data.candidates if item.kind == source]
    if group == TASKS:
        return [item for item in rows if not item.completed]
    if group == "schedule":
        # 시간 미지정 일정을 먼저 두고, 같은 시각에는 후보 순서를 보존한다.
        rows.sort(
            key=lambda item: (
                (item.due_at or item.starts_at) is not None,
                item.due_at or item.starts_at,
            )
        )
    return rows


def collection(data: WidgetData, group: str) -> WidgetCollection:
    rows = _rows(data, group)
    result = WidgetCollection(
        id=group,
        title=GROUPS[group][1],
        actions=("create",) if group == TASKS and data.allow_create else (),
        items=[WidgetRow(**row.model_dump(include=set(WidgetRow.model_fields))) for row in rows],
    )
    if len(result.model_dump_json(exclude_none=True).encode()) > 1_048_576:
        # 모바일 응답 한도를 넘길 때 일부 행만 돌려주면 숫자와 목록이 달라진다.
        raise WidgetUnavailable
    return result


def _link(item: WidgetCandidate) -> WidgetCountdown | WidgetItem:
    target = ItemTarget(kind="item", id=item.id)
    short = item.short or item.title
    if item.starts_at is not None:
        return WidgetCountdown(
            short=short, accent=item.kind, target=target, starts_at=item.starts_at
        )
    return WidgetItem(short=short, accent=item.kind, target=target)


def snapshot(data: WidgetData) -> WidgetSnapshot:
    widgets = []
    focus: list[Component] = []
    schedules = open_tasks = work_total = work_done = 0
    for item in data.candidates:
        if len(focus) < 2 and item.focus and not item.completed:
            focus.append(_link(item))
        if item.kind == "schedule":
            schedules += 1
        elif item.kind == "task":
            if not item.completed:
                open_tasks += 1
        elif item.kind == "work":
            work_total += 1
            if item.completed is True:
                work_done += 1

    counts = []
    for source, group, label, size in (
        ("schedule", "schedule", "일정", schedules),
        ("task", TASKS, "할 일", open_tasks),
    ):
        if source not in data.available:
            continue
        count = WidgetCount(
            short=f"{label} {size}개",
            value=size,
            accent=source,
            target=CollectionTarget(kind="collection", id=group),
        )
        counts.append(count)
        if group == TASKS:
            focus.append(count)
    if focus:
        widgets.append(Widget(id="next", layout="focus", components=focus))
    if counts:
        day: list[Component] = [WidgetText(text="오늘은 "), counts[0]]
        if len(counts) == 2:
            day.extend([WidgetText(text="와 "), counts[1]])
        day.append(WidgetText(text="가 있어요."))
        if data.google_calendar == "unavailable":
            day.append(WidgetText(text=" Google 일정을 불러오지 못했어요."))
        elif data.google_calendar == "expired":
            day.append(WidgetText(text=" Google 일정을 다시 연결해 주세요."))
        widgets.append(Widget(id="today", layout="day", components=day))
    if "work" in data.available and work_total:
        progress = WidgetProgress(
            short=f"맡긴 일 {work_done}/{work_total} 완료",
            value=work_done,
            total=work_total,
            accent="work",
            target=CollectionTarget(kind="collection", id="work"),
        )
        widgets.append(Widget(id="assigned", layout="work", components=[progress]))
    return WidgetSnapshot(
        version=data.version,
        updated_at=data.updated_at,
        widgets=widgets,
        google_calendar=data.google_calendar,
    )


def _authorize(data: WidgetData, widget_id: str, action: WidgetAction) -> None:
    # 완료한 항목도 열려 있는 상세에서 되돌릴 수 있다. 상위 두 건만으로 권한을 판단하지 않는다.
    if widget_id not in ("next", "today"):
        raise WidgetNotFound
    if isinstance(action, CreateItem):
        if action.target.id != TASKS or not data.allow_create:
            raise WidgetForbidden
        return
    item = _item(data, action.target.id)
    if action.action not in item.actions:
        raise WidgetForbidden
    if item.revision != action.expected_revision:
        raise WidgetConflict


@dataclass(frozen=True)
class Widgets:
    provider: WidgetProvider
    scope: Scope

    def _owned(self, data: WidgetData) -> WidgetData:
        if data.scope != self.scope:
            raise WidgetNotFound
        return data

    async def read(self) -> WidgetData:
        return self._owned(await self.provider.read(self.scope))

    async def change(self, widget_id: str, action: WidgetAction) -> WidgetSnapshot:
        # 사용자 본문을 재전송 확인용으로 복사하지 않는다.
        digest = hashlib.sha256(f"{widget_id}\0{action.model_dump_json()}".encode()).hexdigest()
        async with self.provider.transaction(self.scope, action.request_id) as tx:
            current = self._owned(tx.data)
            if tx.previous_digest is not None:
                if tx.previous_digest != digest:
                    raise WidgetConflict
                # 삭제 재전송도 성공한다. 권한이 바뀌었을 수 있어 현재 화면을 반환한다.
                return snapshot(current)
            _authorize(current, widget_id, action)
            updated = self._owned(await tx.commit(action, digest))
            if updated.version <= current.version:
                raise WidgetUnavailable
            return snapshot(updated)
