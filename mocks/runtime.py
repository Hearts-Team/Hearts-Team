"""한 업무의 실행 흐름과 장애 복구에 사용할 테스트 대역."""

from typing import Annotated

from langchain_core.tools import InjectedToolArg, tool
from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.contracts import Action, Scope, ToolResult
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


def calendar_change_spec(
    scope: Scope, revisions: dict[str, str], store: OperationStore, calendar: CalendarIntegration
) -> ToolSpec:
    """가상 조회 결과에 포함된 일정만 변경할 수 있는 승인 도구 예시."""
    observed = revisions.copy()

    def prepare(arguments: Arguments) -> PreparedChange:
        revision = observed.get(str(arguments["event_id"]))
        if not revision:
            raise ValueError("먼저 변경할 일정을 조회해 주세요.")
        return PreparedChange(arguments=arguments, scope=scope, expected_revision=revision)

    @tool
    async def update_calendar_event(
        event_id: str, changes: StartChange, *, action: Annotated[Action, InjectedToolArg]
    ) -> ToolResult:
        """조회한 일정의 시작 시각을 사용자 승인 후 변경한다."""
        return await execute_change(action, store, calendar)

    async def recover(action: Action) -> ToolResult:
        return await recover_change(action, store, calendar)

    return ToolSpec(
        tool=update_calendar_event, needs_approval=True, prepare=prepare, recover=recover
    )
