"""같은 예약 근거에서 모델 문장과 무관한 결과와 미리보기를 만든다."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Action, Approval, ApprovalStatus, TaskStatus, ToolOutcome
from app.contracts.booking import CallEvidence
from app.contracts.operations import RecheckPolicy
from app.runtime import checkpoint
from app.runtime.check_end import build_closed_check
from app.runtime.check_execution import _digest
from app.runtime.check_results import project_result, review_check
from app.runtime.check_state import (
    CheckRef,
    ClosedCheck,
    DecisionRecord,
    ExecutionState,
    ExecutionStep,
)
from app.runtime.grants import authorize_request, review_grant, select_option
from app.runtime.previews import RunPreviews

from .check_fakes import CheckExample
from .run_helpers import call
from .test_check_acceptance import serve
from .test_check_execution import (
    SLOT,
    approve_with_lost_calendar_reply,
    enable_execution,
    prepare,
    start,
)
from .test_check_grants import candidate_for


def approved(*, inquiry=False, name="dental"):
    scene = CheckExample(name)
    candidate, decision = candidate_for(scene)
    if inquiry:
        decision = decision.model_copy(update={"option_id": "inquire_only"})
    grant = select_option(candidate, decision, scene.now())
    op = candidate.operation_id
    action = Action(
        operation_id=op,
        task_id=scene.task.task_id,
        scope=scene.scope,
        tool_name=candidate.phone_tool,
        arguments={"candidate_id": str(op)},
    )
    approval = Approval(
        action=action,
        approval_id=decision.approval_id,
        status=ApprovalStatus.APPROVED,
        expires_at=candidate.view.approval.expires_at,
    )
    selected = scene.inquiry if inquiry else scene.confirm
    original = action.model_copy(update={"arguments": selected.model_dump(mode="json")})
    evidence = CallEvidence.model_validate(
        scene.raw["inquiry_report" if inquiry else "report"] | {"operation_id": op}
    )
    decided = DecisionRecord(
        run_id=scene.run_id,
        candidate_version=1,
        decision=decision,
        status=ApprovalStatus.APPROVED,
        decided_at=scene.now(),
        transition_id=uuid4(),
    )
    phone = ExecutionStep(
        action=action,
        call_id="proposal",
        action_digest=_digest(original),
        entered_at=scene.now(),
        observed_at=scene.dial_before + timedelta(minutes=1),
        outcome=evidence.tool_outcome(),
        evidence=evidence,
    )
    execution = ExecutionState(
        approval=approval,
        interrupt_id="approval",
        candidate=candidate,
        decision=decided,
        grant=grant,
        phone=phone,
        target_until=scene.basis.reference_until,
    )
    state = CheckRef(
        run_id=scene.run_id,
        task_id=scene.task.task_id,
        scope=scene.scope,
        request_id=uuid4(),
        proposal_id=candidate.proposal_id,
        problem_key="a" * 64,
        execution=execution,
        decision=decided,
    )
    return state, original


def test_calendar_requires_same_account_event_and_entire_verified_interval():
    state, original = approved()
    execution, phone = state.execution, state.execution.phone
    review = review_check(state, can_repair=True)
    assert review.repair and review.missing == ("calendar",)
    assert not review_check(state, can_repair=True, waiting=True).repair
    # 실행 상태가 보완을 막기 전에도 불확실한 통화나 이미 시도한 쓰기는 재요청하지 않는다.
    flags = dict(version=state.version, can_repair=True, confirmed=True)
    assert not review_grant(execution.grant, **flags, phone_unknown=True).repair
    for status in ("failed", "unknown", "updated"):
        assert not review_grant(execution.grant, **flags, calendar=status).repair
    attempted = execution.model_copy(update={"repair_entered": True})
    assert not review_check(
        state.model_copy(update={"execution": attempted}), can_repair=True
    ).repair
    missing = project_result(state, TaskStatus.COMPLETED)
    assert missing.result.status == TaskStatus.PARTIAL_FAILED
    assert missing.booking.outcome == "CONFIRMED" and missing.booking.calendar == "failed"
    assert missing.missing == ("calendar",) and missing.resolve
    action = authorize_request(
        execution.grant,
        execution.candidate,
        original,
        phone.evidence,
        phone.evidence.model_dump(include={"start", "end"}, mode="json"),
        phone.observed_at,
        operation_id=uuid4(),
        entered_at=phone.entered_at,
        observed_at=phone.observed_at,
    )
    calendar = ExecutionStep(
        action=action,
        call_id="update",
        turn=3,
        entered_at=phone.observed_at,
        observed_at=phone.observed_at,
        outcome=ToolOutcome.SUCCEEDED,
        action_digest=_digest(action),
        recheck=RecheckPolicy(
            available_until=execution.target_until, min_interval_seconds=1, max_attempts=1
        ),
    )
    changed = action.model_copy(update={"arguments": {**action.arguments, "event_id": "other"}})
    for fields, expected in (
        ({}, "updated"),
        ({"recheck": None}, "unknown"),
        ({"observed_at": execution.target_until}, "unknown"),
        ({"action": changed, "action_digest": _digest(changed)}, "unknown"),
        ({"outcome": ToolOutcome.UNKNOWN}, "unknown"),
        ({"outcome": ToolOutcome.FAILED, "dispatch": "not_sent"}, "failed"),
    ):
        current = execution.model_copy(update={"calendar": calendar.model_copy(update=fields)})
        updated = state.model_copy(update={"execution": current})
        assert not review_check(updated, can_repair=True).repair
        result = project_result(updated, TaskStatus.FAILED, "error")
        assert result.booking.outcome == "CONFIRMED" and result.booking.calendar == expected
        assert result.resolve and result.booking.summary == result.result.message
        assert result.preview.status == result.result.status
        if expected == "updated":
            assert result.result.status == TaskStatus.COMPLETED and not result.missing
            after = "Iris 일정에도 같은 시간으로 표시돼요."
            assert result.result.message.endswith(after)
            for before in ("캘린더에도 같은 시간으로 표시돼요.", after.replace("Iris", "Hearts")):
                row = _closed_as(updated, before, after)
                assert ClosedCheck.model_validate(row).booking_result.summary.endswith(before)
            stopped = project_result(updated, TaskStatus.CANCELLED)
            assert (
                stopped.result.status == TaskStatus.CANCELLED
                and stopped.booking
                == result.booking.model_copy(update={"summary": stopped.result.message})
            )
        else:
            assert result.result.status == TaskStatus.PARTIAL_FAILED and result.preview.notice


def test_inquiry_without_slots_does_not_claim_a_time_was_found():
    state, _ = approved(inquiry=True)
    phone = state.execution.phone
    report = phone.evidence.model_copy(update={"answer": "answered", "alternatives": ()})
    state.execution = state.execution.model_copy(
        update={"phone": phone.model_copy(update={"evidence": report})}
    )
    projected = project_result(state, TaskStatus.COMPLETED)
    assert projected.booking.outcome == "ANSWERED"
    assert "가능한 시각은 확인되지 않았어요" in projected.booking.summary
    assert projected.booking.confirmed_start is None and not projected.resolve


def test_only_matching_timely_confirmation_and_no_unpromised_calendar():
    inquiry, _ = approved(inquiry=True)
    answered = project_result(inquiry, TaskStatus.COMPLETED)
    assert answered.booking.outcome == "ANSWERED" and answered.booking.alternatives
    assert not answered.resolve and answered.booking.calendar == "not_requested"
    checkup, _ = approved(name="checkup")
    booked = project_result(checkup, TaskStatus.COMPLETED)
    assert booked.booking.outcome == "CONFIRMED" and booked.booking.confirmed_end is None
    assert booked.result.status == TaskStatus.COMPLETED
    assert booked.booking.calendar == "not_requested" and booked.resolve and not booked.missing
    for unpromised in (inquiry, checkup):
        review = review_check(unpromised, can_repair=True)
        assert not review.repair and not review.unmet and review.excluded == ("calendar",)
    # 일정에 적지 않은 시간은 다음 제안에서 빈 시간으로 보인다. 사용자가 알 수 있어야 한다.
    now = "Iris 일정에는 적지 않았으니 다른 약속을 잡을 때 확인해 주세요."
    assert booked.booking.summary.endswith("예약을 확정했어요. " + now)
    for before in ("캘린더 일정은 바꾸지 않았어요.", now.replace("Iris", "Hearts")):
        row = _closed_as(checkup, before, now)
        assert ClosedCheck.model_validate(row).result.message.endswith(before)
    # 확정됐다고 들었어도 승인과 맞지 않으면 끝난 일로 닫지 않는다.
    called = checkup.execution.phone
    outside = called.evidence.model_copy(
        update={"start": called.evidence.start + timedelta(days=1)}
    )
    checkup.execution = checkup.execution.model_copy(
        update={"phone": called.model_copy(update={"evidence": outside})}
    )
    unsure = project_result(checkup, TaskStatus.COMPLETED)
    assert unsure.booking.outcome == "UNKNOWN" and not unsure.resolve
    state, _ = approved()
    phone = state.execution.phone
    assert answered.booking.alternatives == (phone.evidence.start,)
    assert answered.booking.confirmed_start is None
    deadline = state.execution.grant.phone.requirements.confirm_before
    overreach = phone.evidence.model_copy(
        update={"operation_id": inquiry.execution.phone.action.operation_id}
    )
    called = inquiry.execution.phone.model_copy(update={"evidence": overreach})
    inquiry.execution = inquiry.execution.model_copy(update={"phone": called})
    result = project_result(inquiry, TaskStatus.COMPLETED)
    assert (
        result.booking.outcome == "UNKNOWN"
        and "문의" in result.result.message
        and not result.resolve
    )
    for change in (
        {"confirmed_at": deadline},
        {"confirmed_at": deadline + timedelta(seconds=1)},
        {"confirmed_at": None},
        {"start": None, "end": None},
        {"target_match": "different"},
        {"end": phone.evidence.end + timedelta(minutes=5)},
        {"operation_id": uuid4()},
    ):
        evidence = phone.evidence.model_copy(update=change)
        invalid = phone.model_copy(
            update={"evidence": evidence, "outcome": evidence.tool_outcome()}
        )
        execution = state.execution.model_copy(update={"phone": invalid})
        unverified = state.model_copy(update={"execution": execution})
        assert not review_check(unverified, can_repair=True).repair
        rejected = project_result(unverified, TaskStatus.COMPLETED)
        assert rejected.result.status == TaskStatus.FAILED and rejected.booking.outcome == "UNKNOWN"
        assert not rejected.resolve and rejected.booking.calendar == "not_requested"
    assert (
        "synthetic" not in booked.model_dump_json() and "report_ref" not in booked.model_dump_json()
    )


def test_followup_refusal_preserves_alternative_but_a_missing_report_cannot_confirm():
    state, _ = approved()
    execution, phone = state.execution, state.execution.phone
    for answer, expected, status in (
        ("alternatives", "ALTERNATIVE", TaskStatus.PARTIAL_FAILED),
        ("needs_user", "NEEDS_USER", TaskStatus.PARTIAL_FAILED),
        ("declined", "DECLINED", TaskStatus.FAILED),
    ):
        report = phone.evidence.model_copy(
            update={
                "start": None,
                "end": None,
                "confirmed_at": None,
                "answer": answer,
                "effect": "unchanged",
                "alternatives": (phone.evidence.start + timedelta(hours=3),)
                if answer == "alternatives"
                else (),
            }
        )
        step = phone.model_copy(update={"evidence": report, "outcome": report.tool_outcome()})
        current = state.model_copy(
            update={"execution": execution.model_copy(update={"phone": step})}
        )
        if answer == "alternatives":
            result = project_result(current, TaskStatus.CANCELLED, "rejected")
            assert "거절" in result.result.message
            expired = project_result(current, TaskStatus.CANCELLED, "expired")
            assert expired.result.status == status and "기한" in expired.result.message
        else:
            result = project_result(current, TaskStatus.FAILED, "error")
        assert result.result.status == status and result.booking.outcome == expected
        assert not result.resolve and result.booking.alternatives == report.alternatives
        if answer == "needs_user":
            assert "예약처에 필요한 정보" in result.result.message
            assert result.booking.calendar == "not_requested" and not current.execution.calendar
            # 이전 안내로 저장한 결과와 무결성 값도 재시작 뒤에 그대로 읽는다.
            old = "예약을 진행하려면 추가 확인이 필요해요."
            original = result.model_copy(
                update={
                    "result": result.result.model_copy(update={"message": old}),
                    "booking": result.booking.model_copy(update={"summary": old}),
                    "preview": result.preview.model_copy(update={"notice": old}),
                }
            )
            closed = build_closed_check(
                current, status, "error", view_version=3, expires_at=execution.target_until
            )
            saved = closed.model_dump()
            saved.update(
                result=original.result,
                booking_result=original.booking,
                result_preview=original.preview,
                first_result_digest=original.digest(),
            )
            assert ClosedCheck.model_validate(saved).result.message == old
    unknown = phone.model_copy(update={"evidence": None, "outcome": None, "observed_at": None})
    uncertain = state.model_copy(
        update={"execution": execution.model_copy(update={"phone": unknown})}
    )
    assert project_result(uncertain, TaskStatus.FAILED).booking.outcome == "UNKNOWN"
    blocked = CallEvidence(
        dispatch="not_sent",
        reason="expired",
        report="unavailable",
        target_match="unknown",
        effect="unknown",
        answer="unknown",
        alternatives=(),
    )
    step = phone.model_copy(update={"evidence": blocked, "outcome": ToolOutcome.FAILED})
    stopped = state.model_copy(update={"execution": execution.model_copy(update={"phone": step})})
    rejected = project_result(stopped, TaskStatus.COMPLETED)
    assert not rejected.booking and rejected.result.status == TaskStatus.FAILED
    assert "발신 기한" in rejected.result.message
    before = state.model_copy(update={"execution": None, "decision": None})
    assert project_result(before, TaskStatus.CANCELLED, "rejected").booking is None
    resolved = project_result(before, TaskStatus.CANCELLED, "resolved")
    assert (
        resolved.result.status == TaskStatus.COMPLETED and resolved.resolve and not resolved.booking
    )


def _closed_as(state, before, after):
    """문구를 고치기 전의 서버가 저장한 종료 기록을 만든다."""
    result = project_result(state, TaskStatus.COMPLETED)
    now = result.result.message
    assert after in now
    old = now.replace(after, before)
    saved = result.model_copy(
        update={
            "result": result.result.model_copy(update={"message": old}),
            "booking": result.booking and result.booking.model_copy(update={"summary": old}),
            "preview": RunPreviews.check_result(result.result.status, old),
        }
    )
    closed = build_closed_check(
        state,
        TaskStatus.COMPLETED,
        None,
        view_version=3,
        expires_at=state.execution.target_until,
    )
    return closed.model_dump() | {
        "result": saved.result,
        "booking_result": saved.booking,
        "result_preview": saved.preview,
        "first_result_digest": saved.digest(),
    }


@pytest.mark.parametrize(
    "name,change,told,old",
    [
        ("dental", {}, "오전 9시 30분으로 옮겼어요.", ("분으로 옮", "분로 옮")),
        (
            "checkup",
            {},
            "오전 9시 30분으로 예약을 확정했어요. "
            "Iris 일정에는 적지 않았으니 다른 약속을 잡을 때 확인해 주세요.",
            (
                "분으로 예약을 확정했어요. "
                "Iris 일정에는 적지 않았으니 다른 약속을 잡을 때 확인해 주세요.",
                "분로 예약을 확정했어요. 캘린더 일정은 바꾸지 않았어요.",
            ),
        ),
        (
            "checkup",
            {"target_match": "different"},
            "오전 9시 30분으로 새로 예약했다고",
            ("분으로 새로", "분로 새로"),
        ),
    ],
)
def test_time_with_minutes_reads_naturally_and_earlier_results_still_load(name, change, told, old):
    state, _ = approved(name=name)
    phone = state.execution.phone
    start = phone.evidence.start.replace(hour=9, minute=30)
    end = phone.evidence.end and start + timedelta(minutes=30)
    evidence = phone.evidence.model_copy(update={"start": start, "end": end} | change)
    step = phone.model_copy(update={"evidence": evidence, "outcome": evidence.tool_outcome()})
    state = state.model_copy(
        update={"execution": state.execution.model_copy(update={"phone": step})}
    )
    assert told in project_result(state, TaskStatus.COMPLETED).result.message
    after, before = old
    assert before in ClosedCheck.model_validate(_closed_as(state, before, after)).result.message
    with pytest.raises(ValueError):
        ClosedCheck.model_validate(_closed_as(state, "분에 ", after))


def test_blocked_call_is_told_as_for_now_and_the_earlier_sentence_still_loads():
    state, _ = approved()
    blocked = CallEvidence(
        dispatch="not_sent",
        reason="unsupported",
        report="unavailable",
        target_match="unknown",
        effect="unknown",
        answer="unknown",
        alternatives=(),
    )
    step = state.execution.phone.model_copy(
        update={"evidence": blocked, "outcome": ToolOutcome.FAILED}
    )
    state = state.model_copy(
        update={"execution": state.execution.model_copy(update={"phone": step})}
    )
    told = project_result(state, TaskStatus.COMPLETED)
    after = "지금은 전화를 걸 수 없어요."
    assert told.result.message == after + " 전화하거나 일정을 바꾸지 않았어요."
    before = "승인한 방식으로 전화할 수 없어요."
    # 배포 직전에 끝난 실행을 격리하면 그 사용자의 승인 목록까지 503이 된다.
    row = _closed_as(state, before, after)
    assert ClosedCheck.model_validate(row).result.message.startswith(before)
    with pytest.raises(ValueError):
        ClosedCheck.model_validate(_closed_as(state, "다른 문구.", after))


def test_contradictory_closed_result_is_hidden_and_quarantined_after_restart(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")

    def wrong_time(row):
        return dict(row["booking_result"], confirmed_start="2030-04-12T10:00:00+09:00")

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            await approve_with_lost_calendar_reply(monkeypatch, client, run, scene)
            first = (await checks.ledger.body(run.id))["closed_check"]
            assert first["result_version"] == 1 and first["status"] == "partial_failed"
            with pytest.raises(ValidationError):
                ClosedCheck.model_validate(dict(first, first_result_digest="0" * 64))
            scene.resources.incomplete = False
            scene.clock = run.closed_check.recheck.next_at
            await checks.rechecks.drain_once()
            latest = (await checks.ledger.body(run.id))["closed_check"]
            assert latest["result_version"] == 2 and latest["status"] == "completed"
            assert latest["first_result_digest"] == first["first_result_digest"]
            assert ClosedCheck.model_validate_json(json.dumps(latest, sort_keys=True)).resolve
            for row in (first, latest):
                for change in (
                    {"booking_result": wrong_time(row)},
                    {"result": dict(row["result"], message="다른 결과")},
                    {"result_preview": dict(row["result_preview"], title="다른 결과")},
                    {"missing": ["phone"]},
                    {"resolve": False},
                ):
                    with pytest.raises(ValidationError, match="현재 실행 근거"):
                        ClosedCheck.model_validate(row | change)
            # 같은 실행의 최신 행이 손상돼도 예전 메모리 결과로 대신 응답하지 않는다.
            damaged = {"closed_check": dict(latest, booking_result=wrong_time(latest))}
            storage.store.put(checkpoint.RUNS, str(run.id), damaged)
            assert (await client.get(address)).status_code == 503
            calls = model.ainvoke.await_count
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            assert run.id in checks.ledger.quarantined
            assert (await client.get(address)).status_code == 503
            assert (await client.get(address + "/events")).status_code == 503
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 10))
