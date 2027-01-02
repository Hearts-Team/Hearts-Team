from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import (
    Action,
    Approval,
    ApprovalPreview,
    ApprovalStatus,
    Context,
    Event,
    Memory,
    PreviewField,
    ProgressPreview,
    ResultPreview,
    Scope,
    Task,
    TaskPreview,
    TaskResult,
    TaskStatus,
    ToolOutcome,
    ToolResult,
)


def test_task_round_trip_and_invalid_inputs():
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    task = Task(task_id=uuid4(), scope=scope, source="user", goal="면접 일정 확인")
    assert Task.model_validate_json(task.model_dump_json()) == task
    assert task.constraints == []
    for invalid in ({"goal": "  "}, {"source": "other"}, {"userId": "wrong-field"}):
        with pytest.raises(ValidationError):
            Task.model_validate(task.model_dump() | invalid)


def test_event_and_context_keep_source_and_timezone():
    scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    event = Event(
        event_id=uuid4(),
        scope=scope,
        source="calendar",
        event_type="updated",
        resource_id="interview",
        revision="r1",
        occurred_at="2030-04-08T11:10:00+09:00",
        payload={"hour": 14},
    )
    context = Context(scope=scope, memories=[Memory(text="면접 변경", source=event.resource_id)])
    assert Context.model_validate_json(context.model_dump_json()) == context
    with pytest.raises(ValidationError):
        Event.model_validate(event.model_dump() | {"occurred_at": "2030-04-08T11:10:00"})


def test_approval_keeps_original_action_arguments():
    action = Action(
        task_id=uuid4(),
        operation_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4()),
        tool_name="calendar.update",
        arguments={"event": {"hour": 14}},
        expected_revision="r1",
    )
    approval = Approval(approval_id=uuid4(), action=action, expires_at="2030-04-08T12:00:00+09:00")
    action.arguments["event"]["hour"] = 15
    assert approval.status == ApprovalStatus.PENDING
    assert approval.action.arguments == {"event": {"hour": 14}}
    assert Approval.model_validate_json(approval.model_dump_json()) == approval
    assert Approval.model_validate(approval.model_dump(exclude={"preview"})).preview is None


def test_approval_preview_rejects_ambiguous_or_unsafe_fields():
    row = {"label": "대상", "value": "가상 회의실"}
    edit = {"label": "목적", "key": "purpose", "max_length": 100}
    for changes in (
        {"fields": []},
        {"fields": [row | {"label": " "}]},
        {"fields": [row | {"html": "<button>"}]},
        {"inputs": [edit, edit]},
        {"inputs": [edit | {"key": "nested.field"}]},
    ):
        with pytest.raises(ValidationError):
            ApprovalPreview.model_validate({"title": "예약", "fields": [row]} | changes)


def test_unknown_tool_result_is_distinct_from_task_status():
    tool = ToolResult(operation_id=uuid4(), outcome="unknown", error="응답 유실")
    task = TaskResult(task_id=uuid4(), status="verification_pending", message="원본 확인 대기")
    assert tool.outcome == ToolOutcome.UNKNOWN
    assert task.status == TaskStatus.VERIFICATION_PENDING
    with pytest.raises(ValidationError):
        TaskResult.model_validate(task.model_dump() | {"status": "succeeded"})


def test_run_previews_are_read_only_and_do_not_accept_approval_inputs():
    row = PreviewField(label="업무", value="일정 조회")
    for preview in (
        TaskPreview(title="예약 업무", source="scheduled", fields=[row]),
        ProgressPreview(title="승인 대기", stage="waiting_approval"),
        ResultPreview(title="답변 완료", status="completed"),
    ):
        cls = type(preview)
        assert cls.model_validate_json(preview.model_dump_json()) == preview
        with pytest.raises(ValidationError):
            preview.title = "변경"
        for invalid in ({"title": " "}, {"inputs": []}, {"action": {}}, {"fields": [row] * 33}):
            with pytest.raises(ValidationError):
                cls.model_validate(preview.model_dump() | invalid)
    with pytest.raises(ValidationError):
        ResultPreview(title="실행 중", status="running")
    with pytest.raises(ValidationError):
        ProgressPreview(title="종료", stage="completed")
