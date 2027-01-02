"""본인용 활동 내역. 대화, SSE, 개발자 로그를 읽거나 복사하지 않는다."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from langgraph.store.base import BaseStore
from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.contracts import ApprovalStatus, Scope, TaskSource, TaskStatus, ToolOutcome

from .previews import RunPreviews


class ActivityKind(StrEnum):
    SCHEDULE = "가상 일정 조회"
    CALENDAR = "일정 조회"
    SEARCH = "웹 검색"
    BROWSER = "브라우저 탐색"
    PUBLIC = "공공데이터 조회"
    PHONE = "전화 발신"
    OTHER = "도구"


class ActivityAction(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")
    kind: ActivityKind
    outcome: ToolOutcome


class Activity(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid")
    activity_id: UUID
    finished_at: AwareDatetime
    source: TaskSource
    status: Literal[
        TaskStatus.COMPLETED, TaskStatus.PARTIAL_FAILED, TaskStatus.FAILED, TaskStatus.CANCELLED
    ]
    last_approval: ApprovalStatus | None
    actions: tuple[ActivityAction, ...]


class ActivityPage(BaseModel):
    items: list[Activity]
    has_more: bool
    retention_minutes: int | None


def _namespace(scope: Scope) -> tuple[str, ...]:
    return (
        "activities",
        str(scope.user_id),
        str(scope.assistant_id),
        str(scope.account_id or "none"),
    )


class ActivityHistory:
    """실행이 끝날 때 한 번만 저장한다. 조회·삭제는 서버에서 인증한 Scope로 제한한다."""

    def __init__(self, store: BaseStore | None = None, *, minutes: int | None = None):
        if (store is None) != (minutes is None) or (minutes is not None and minutes < 1):
            raise ValueError("활동 내역을 영속화하려면 DB와 양의 보관 시간(분)이 필요합니다.")
        self.store = store
        self.minutes = minutes
        # 보관 기간이 미정인 환경에서는 프로세스 안에서만 최근 내역을 제공한다.
        self.recent: dict[Scope, dict[UUID, Activity]] = {}

    async def record(
        self,
        scope: Scope,
        source: TaskSource,
        status: TaskStatus,
        previews: RunPreviews,
        approval: ApprovalStatus | None,
    ) -> None:
        # 승인 후 재확인이 있으면 RunPreviews가 정리한 마지막 결과만 사용한다.
        actions = []
        for _, field in sorted(previews.calls.items()):
            try:
                kind = ActivityKind(field.label)
            except ValueError:
                kind = ActivityKind.OTHER
            actions.append(ActivityAction(kind=kind, outcome=field.outcome))
        entry = Activity(
            activity_id=uuid4(),
            finished_at=datetime.now(UTC),
            source=source,
            status=status,
            last_approval=None if approval == ApprovalStatus.PENDING else approval,
            actions=tuple(actions),
        )
        if self.store is None:
            entries = self.recent.setdefault(scope, {})
            entries[entry.activity_id] = entry
            if len(entries) > 50:
                del entries[next(iter(entries))]
            return
        await self.store.aput(
            _namespace(scope),
            str(entry.activity_id),
            entry.model_dump(mode="json"),
            index=False,
            ttl=self.minutes,
        )

    async def page(self, scope: Scope, *, limit: int, offset: int) -> ActivityPage:
        if self.store is None:
            items = list(reversed(self.recent.get(scope, {}).values()))[offset:]
        else:
            namespace = _namespace(scope)
            rows = await self.store.asearch(
                namespace,
                limit=limit + 1,
                offset=offset,
                refresh_ttl=False,
            )
            # asearch는 하위 namespace까지 반환한다. 다른 계정이나 확장 레코드는 제외한다.
            items = [
                Activity.model_validate(row.value) for row in rows if row.namespace == namespace
            ]
        return ActivityPage(
            items=items[:limit], has_more=len(items) > limit, retention_minutes=self.minutes
        )

    async def delete(self, scope: Scope, activity_id: UUID) -> bool:
        if self.store is None:
            entries = self.recent.get(scope)
            if not entries or entries.pop(activity_id, None) is None:
                return False
            if not entries:
                del self.recent[scope]
            return True
        namespace, key = _namespace(scope), str(activity_id)
        if await self.store.aget(namespace, key, refresh_ttl=False) is None:
            return False
        await self.store.adelete(namespace, key)
        if await self.store.aget(namespace, key, refresh_ttl=False) is not None:
            raise RuntimeError("활동 내역이 남아 있습니다.")
        return True
