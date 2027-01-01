"""한 업무의 실행 흐름과 장애 복구에 사용할 테스트 대역."""

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from langchain_core.tools import InjectedToolArg, tool
from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.contracts import Action, ApprovalField, ApprovalPreview, Scope, ToolResult
from app.contracts.interfaces import (
    Arguments,
    CalendarIntegration,
    OperationStore,
    PreparedChange,
    ToolSpec,
)
from app.runtime.executor import execute_change
from app.runtime.recovery import recover_change


class StartChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime


class CalendarSnapshot(BaseModel, frozen=True):
    """같은 계정에서 한 번에 읽은 원본. 모델의 도구 인자에는 포함하지 않는다."""

    revision: str
    account_name: str
    title: str
    start: AwareDatetime


def calendar_change_spec(
    scope: Scope,
    revisions: Mapping[str, str | CalendarSnapshot],
    store: OperationStore,
    calendar: CalendarIntegration,
) -> ToolSpec:
    """가상 조회 결과에 포함된 일정만 변경할 수 있는 승인 도구 예시."""
    observed = dict(revisions)

    def display_time(value: datetime) -> str:
        local = value.astimezone(ZoneInfo("Asia/Seoul"))
        clock = local.time().isoformat(
            timespec="auto" if local.second or local.microsecond else "minutes"
        )
        return f"{local.year}년 {local.month}월 {local.day}일 {clock} (한국 시간)"

    def prepare(arguments: Arguments) -> PreparedChange:
        event = observed.get(str(arguments["event_id"]))
        revision = event.revision if isinstance(event, CalendarSnapshot) else event
        if not revision:
            raise ValueError("먼저 변경할 일정을 조회해 주세요.")
        return PreparedChange(arguments=arguments, scope=scope, expected_revision=revision)

    def preview(action: Action) -> ApprovalPreview:
        event_id = str(action.arguments["event_id"])
        event = observed[event_id]
        start = display_time(StartChange.model_validate(action.arguments["changes"]).start)
        if isinstance(event, CalendarSnapshot):
            fields = (
                ApprovalField(label="계정", value=event.account_name),
                ApprovalField(label="일정", value=event.title),
                ApprovalField(label="시작 시각", before=display_time(event.start), value=start),
            )
        else:
            # 버전만 제공하는 기존 시험에서는 원래 시각이나 제목을 추측하지 않는다.
            fields = (
                ApprovalField(label="일정 ID", value=event_id),
                ApprovalField(label="새 시작 시각", value=start),
            )
        return ApprovalPreview(title="일정 변경", fields=fields, approve_label="일정 변경 승인")

    @tool
    async def update_calendar_event(
        event_id: str, changes: StartChange, *, action: Annotated[Action, InjectedToolArg]
    ) -> ToolResult:
        """조회한 일정의 시작 시각을 사용자 승인 후 변경한다."""
        return await execute_change(action, store, calendar)

    async def recover(action: Action) -> ToolResult:
        return await recover_change(action, store, calendar)

    return ToolSpec(
        tool=update_calendar_event,
        display_name="일정 변경",
        needs_approval=True,
        prepare=prepare,
        target_key=lambda args: args["event_id"],
        preview=preview,
        recover=recover,
    )
