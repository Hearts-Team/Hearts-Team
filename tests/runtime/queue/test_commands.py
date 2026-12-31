"""Runtime 접수 경로, 등록 버전과 실행 결과의 권한 경계."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Scope
from app.runtime.queue.commands import (
    Decision,
    Done,
    Handler,
    Next,
    Producer,
    Registry,
    Rejected,
    Request,
    Submissions,
    Ticket,
    Tool,
    Wait,
    Work,
)


def handler(*producers, version=1, authorize=None, **options):
    return Handler(
        "calendar",
        version,
        frozenset(producers),
        AsyncMock(),
        authorize or Mock(return_value=True),
        **options,
    )


@pytest.fixture
def scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


@pytest.fixture
def work(scope):
    return Work(
        ticket=Ticket(
            claim_id=uuid4(),
            run_id=uuid4(),
            job_id=uuid4(),
            generation=1,
            kind="think",
            instance_id=uuid4(),
            worker_id=0,
        ),
        scope=scope,
        task_id=uuid4(),
        input_id=uuid4(),
        voice=False,
        checkpoint_id=None,
        value_id=None,
        operation_id=None,
        tool=None,
    )


@pytest.mark.parametrize("field", ["scope", "producer", "job_id", "generation", "prompt"])
def test_request_refuses_server_fields_and_raw_input(field):
    with pytest.raises(ValidationError) as error:
        Request(name="calendar", input_id=uuid4(), **{field: "forged"})
    assert error.value.errors()[0]["type"] == "extra_forbidden"


@pytest.mark.parametrize(
    "action,wait,choice",
    [
        ("approve", False, True),
        ("answer", True, False),
        ("reject", True, True),
        ("cancel", True, False),
    ],
)
def test_decision_fields_cannot_change_action_semantics(action, wait, choice):
    with pytest.raises(ValidationError):
        Decision(
            command_id=uuid4(),
            action=action,
            wait_id=uuid4() if wait else None,
            value_id=uuid4() if choice else None,
        )


def test_new_submission_selects_latest_supported_version_and_resume_pins_the_key():
    old = handler(Producer.DIRECT)
    current = handler(Producer.DIRECT, version=10)
    scheduled = handler(Producer.SCHEDULE, version=11)
    registry = Registry(current, scheduled, old, handler(Producer.DIRECT, version=2))
    assert registry.current("calendar", Producer.DIRECT) is current
    assert registry.current("calendar", Producer.SCHEDULE) is scheduled
    assert registry.lookup("calendar@1") is old
    with pytest.raises(Rejected, match="UNSUPPORTED_VERSION") as error:
        registry.lookup("calendar@3")
    assert error.value.status == 503
    with pytest.raises(Rejected, match="FORBIDDEN"):
        registry.current("calendar", Producer.READ)
    with pytest.raises(ValueError):
        Registry(old, handler(Producer.SCHEDULE))


@pytest.mark.parametrize(
    "producers,options",
    [
        ((), {}),
        ((Producer.DIRECT,), {"version": 0}),
        ((Producer.DIRECT,), {"tools": frozenset({Tool.PHONE})}),
        ((Producer.READ, Producer.DIRECT), {}),
        ((Producer.READ,), {"change": True}),
        ((Producer.READ,), {"model": AsyncMock()}),
        ((Producer.READ,), {"tools": frozenset({Tool.PHONE})}),
    ],
)
def test_invalid_registrations_fail_before_execution(producers, options):
    with pytest.raises(ValueError):
        handler(*producers, **options)


def test_adapters_assign_the_producer_and_deduplication_key(scope):
    submissions = Submissions()
    submissions._submit = AsyncMock()
    request = Request(name="calendar", input_id=uuid4())
    request_id, schedule_id, collection_id = uuid4(), uuid4(), uuid4()
    asyncio.run(submissions.direct(scope, request, request_id))
    submissions._submit.assert_awaited_once_with(
        scope, Producer.DIRECT, str(request_id), request, None
    )
    asyncio.run(submissions.direct(scope, request))
    first = UUID(submissions._submit.await_args.args[2])
    asyncio.run(submissions.direct(scope, request))
    assert UUID(submissions._submit.await_args.args[2]) != first

    job = handler(Producer.SCHEDULE)
    submissions.registry = Registry(job)
    due = datetime(2026, 1, 2, 1, tzinfo=timezone(timedelta(hours=9)))
    asyncio.run(submissions.scheduled(scope, request, schedule_id, due))
    job.authorize.assert_called_once_with(
        scope, Producer.SCHEDULE, "calendar", "schedule", schedule_id
    )
    submissions._submit.assert_awaited_with(
        scope,
        Producer.SCHEDULE,
        f"{schedule_id}/2026-01-01T16:00:00+00:00",
        request,
        due.astimezone(UTC),
    )
    asyncio.run(submissions.read(scope, request, collection_id))
    submissions._submit.assert_awaited_with(scope, Producer.READ, str(collection_id), request, None)


def test_invalid_schedule_or_read_never_reaches_storage(scope):
    submissions = Submissions()
    submissions._submit = AsyncMock()
    submissions.registry = Registry(handler(Producer.SCHEDULE, authorize=Mock(return_value=False)))
    request = Request(name="calendar", input_id=uuid4())
    with pytest.raises(Rejected, match="TIMEZONE_REQUIRED"):
        asyncio.run(submissions.scheduled(scope, request, uuid4(), datetime(2026, 1, 1)))
    with pytest.raises(Rejected, match="FORBIDDEN"):
        asyncio.run(submissions.scheduled(scope, request, uuid4(), datetime.now(UTC)))
    with pytest.raises(Rejected, match="INVALID_READ"):
        asyncio.run(
            submissions.read(scope.model_copy(update={"account_id": None}), request, uuid4())
        )
    with pytest.raises(Rejected, match="INVALID_READ"):
        asyncio.run(submissions.read(scope, request.model_copy(update={"voice": True}), uuid4()))
    submissions._submit.assert_not_awaited()


def test_reference_is_bound_to_scope_producer_handler_and_role(work):
    allowed = (work.scope, Producer.DIRECT, "calendar", "input", work.input_id)
    job = handler(Producer.DIRECT, authorize=lambda *args: args == allowed)
    job.require(work.scope, Producer.DIRECT, "input", work.input_id)
    other = work.scope.model_copy(update={"account_id": uuid4()})
    with pytest.raises(Rejected, match="FORBIDDEN"):
        job.require(other, Producer.DIRECT, "input", work.input_id)
    with pytest.raises(Rejected, match="FORBIDDEN"):
        job.validate(work, Producer.DIRECT, Done(result_id=work.input_id))
    with pytest.raises(Rejected, match="FORBIDDEN"):
        handler(Producer.DIRECT).require(work.scope, Producer.READ, "input", work.input_id)


def test_read_needs_authorized_result_event_and_cursor_together(work):
    work = work.model_copy(update={"ticket": work.ticket.model_copy(update={"kind": "read"})})
    result = Done(result_id=uuid4(), event_id=uuid4(), cursor_id=uuid4())
    refs = {"result": result.result_id, "event": result.event_id, "cursor": result.cursor_id}
    job = handler(Producer.READ, authorize=lambda s, p, name, role, ref: refs.get(role) == ref)
    job.validate(work, Producer.READ, result)
    for role in refs:
        with pytest.raises(Rejected, match="FORBIDDEN"):
            job.validate(work, Producer.READ, result.model_copy(update={f"{role}_id": uuid4()}))
    for field in ("event_id", "cursor_id"):
        with pytest.raises(Rejected, match="MISSING_CURSOR"):
            job.validate(work, Producer.READ, result.model_copy(update={field: None}))
    with pytest.raises(Rejected, match="UNEXPECTED_CURSOR"):
        handler(Producer.DIRECT).validate(work, Producer.DIRECT, result)


def test_approval_checks_each_reference_and_tool_before_a_change(work):
    checkpoint, choice = uuid4(), uuid4()
    refs = {"checkpoint": checkpoint, "approval": choice}
    job = handler(
        Producer.DIRECT,
        change=True,
        tools=frozenset({Tool.PHONE}),
        authorize=lambda s, p, name, role, ref: refs.get(role) == ref,
    )
    wait = Wait(
        reason="approval",
        checkpoint_id=checkpoint,
        choices=(choice,),
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
        tool=Tool.PHONE,
    )
    job.validate(work, Producer.DIRECT, wait)
    with pytest.raises(Rejected, match="CHANGE_DENIED"):
        handler(Producer.DIRECT).validate(
            work, Producer.DIRECT, wait.model_copy(update={"tool": None})
        )
    for change, error in [
        ({"choices": (uuid4(),)}, "FORBIDDEN"),
        ({"checkpoint_id": uuid4()}, "FORBIDDEN"),
        ({"choices": (choice, uuid4())}, "CHANGE_DENIED"),
        ({"tool": Tool.SEARCH}, "TOOL_DENIED"),
        ({"reason": "question"}, "UNAPPROVED_TOOL"),
    ]:
        with pytest.raises(Rejected, match=error):
            job.validate(work, Producer.DIRECT, wait.model_copy(update=change))
    direct = Next(checkpoint_id=checkpoint, tool=Tool.PHONE)
    with pytest.raises(Rejected, match="UNAPPROVED_TOOL"):
        job.validate(work, Producer.DIRECT, direct)
    read = work.model_copy(update={"ticket": work.ticket.model_copy(update={"kind": "read"})})
    for result in (wait, direct):
        with pytest.raises(Rejected, match="TRANSITION_DENIED"):
            handler(Producer.READ).validate(read, Producer.READ, result)
