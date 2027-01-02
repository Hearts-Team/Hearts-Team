"""원본에서 허용한 설정 하나를 기존 Agent Loop의 승인 도구로 제공한다."""

from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from langchain_core.tools import InjectedToolArg, tool
from pydantic import AwareDatetime, Field

from app.contracts import Action, ApprovalField, ApprovalPreview, Scope, ToolResult
from app.contracts._base import Contract, NonBlank
from app.contracts.interfaces import (
    ActionConflict,
    Arguments,
    DispatchGate,
    GuardedAction,
    PreparedChange,
    ToolSpec,
)
from app.contracts.operations import ResourceReadError
from app.contracts.settings import SettingChoice, SettingSnapshot


class _SettingInput(Contract):
    option_id: NonBlank = Field(max_length=80)
    target_ref: Annotated[str, InjectedToolArg]
    send_before: Annotated[AwareDatetime, InjectedToolArg]
    action: Annotated[Action, InjectedToolArg]


async def inspect_setting(
    provider: GuardedAction[str, SettingSnapshot],
    *,
    scope: Scope,
    target_ref: str,
    now: Callable[[], datetime],
    expected_revision: str | None = None,
) -> SettingSnapshot:
    """확인 단계에서만 조회한다. 제안의 원본 버전이 바뀌면 다시 판단해야 한다."""
    snapshot = await provider.assess(scope, target_ref)
    if snapshot.scope != scope or snapshot.target_ref != target_ref:
        raise ResourceReadError("not_found")
    if now() >= snapshot.valid_until or (
        expected_revision is not None and snapshot.revision != expected_revision
    ):
        raise ResourceReadError("incomplete")
    return snapshot


def setting_change_spec(
    provider: GuardedAction[str, SettingSnapshot],
    snapshot: SettingSnapshot,
    *,
    now: Callable[[], datetime],
    stopped: Callable[[], bool],
) -> ToolSpec:
    """원래 확인한 자료로 동기 등록한다. 복구를 위해 새 조회를 요구하지 않는다."""
    scope = snapshot.scope
    labels = {item.key: item.label for item in snapshot.options}
    choices = ", ".join(key for key in labels if key != snapshot.current)

    def prepare(arguments: Arguments) -> PreparedChange:
        option = arguments.get("option_id")
        if set(arguments) != {"option_id"} or not isinstance(option, str) or option not in labels:
            raise ValueError("제공자가 확인한 선택지 하나가 필요합니다.")
        choice = SettingChoice(
            target_ref=snapshot.target_ref, option_id=option, send_before=snapshot.valid_until
        )
        if not snapshot.accepts(choice, now()):
            raise ValueError("변경 가능한 값을 다시 확인하세요.")
        return PreparedChange(
            arguments=choice.model_dump(mode="json"),
            scope=scope,
            expected_revision=snapshot.revision,
        )

    def preview(action: Action) -> ApprovalPreview:
        choice = SettingChoice.model_validate(action.arguments)
        if (
            action.scope != scope
            or action.expected_revision != snapshot.revision
            or not snapshot.accepts(choice, now())
        ):
            raise ValueError("조회한 설정과 승인안이 일치하지 않습니다.")
        return ApprovalPreview(
            title="설정 변경",
            fields=(
                ApprovalField(label="계정", value=snapshot.account_label),
                ApprovalField(label="대상", value=snapshot.subject),
                ApprovalField(
                    label=snapshot.field_label,
                    before=labels[snapshot.current],
                    value=labels[choice.option_id],
                ),
            ),
            approve_label="표시한 값으로 변경",
        )

    @tool(
        args_schema=_SettingInput,
        description=f"지정한 설정 한 건을 사용자 승인 후 변경합니다. 가능한 option_id는 {choices}입니다.",
    )
    async def change_setting(
        option_id: str, *, target_ref: str, send_before: datetime, action: Action
    ) -> ToolResult:
        choice = SettingChoice.model_validate(action.arguments)
        if (
            action.tool_name != change_setting.name
            or action.scope != scope
            or choice.target_ref != snapshot.target_ref
            or action.expected_revision != snapshot.revision
            or choice.send_before > snapshot.valid_until
            or (target_ref, option_id, send_before)
            != (choice.target_ref, choice.option_id, choice.send_before)
        ):
            raise ActionConflict("표시한 설정과 실행 대상이 다릅니다.")
        # 재개 시 새 조회의 유효 기한으로 최초 승인 범위를 연장하지 않는다.
        gate = DispatchGate(send_before=choice.send_before, stopped=stopped)
        return await provider.invoke(action, gate=gate)

    return ToolSpec(
        tool=change_setting,
        display_name="설정 변경",
        needs_approval=True,
        prepare=prepare,
        target_key=lambda args: args["target_ref"],
        preview=preview,
        recover=provider.recover,
        retry_on_unknown=False,
    )
