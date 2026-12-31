"""Gateway가 내부 원 기록과 대조하는 혼합 모델 배정 전 판정."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core import gateway
from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole
from app.core.plan_routing import (
    Decision,
    Evidence,
    Execution,
    Origin,
    PlanCall,
    Position,
    Registration,
    Review,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def registration(purpose):
    first = purpose == "initial_read"
    version = 2 if first else 1
    return Registration(
        purpose=purpose,
        role=ModelRole.AGENT if first else ModelRole.REASON,
        model_id=LUNA_MODEL_ID if first else OPENAI_MODEL_ID,
        registration_version=version,
        input_schema_version=version,
        output_schema_version=version,
        receiver_version=version,
    )


def scenario(purpose="dependent_plan"):
    run_id = uuid4()
    ticket = Execution(run_id=run_id, job_id=uuid4(), generation=37, claim_id=uuid4(), kind="think")
    first = purpose == "initial_read"
    position = Position(
        scope="scope",
        run_id=run_id,
        goal="trip",
        basis_version=5,
        decision_slot="plan" if first else "followup",
    )
    call = PlanCall(
        position=position,
        model_call_id="M1" if first else "M2",
        input_ref="selected-A" if first else "selected-B",
        input_version=7,
    )
    review = {}
    if purpose == "dependent_plan":
        origin = Origin(
            call=PlanCall(
                position=position.model_copy(update={"decision_slot": "plan", "basis_version": 3}),
                model_call_id="M1",
                input_ref="selected-A",
                input_version=4,
            ),
            attempt_id="A1",
            result_version=8,
            registration=registration("initial_read"),
        )
        review = dict(
            current_origin=origin,
            review_state="ready",
            review=Review(
                origin=origin,
                destination=position,
                code="dependent_constraints",
                targets=("departure", "transfer"),
            ),
            unresolved=frozenset({"departure", "transfer"}),
        )
    return Evidence(
        policy_version="hybrid.v1",
        purpose=purpose,
        call=call,
        execution=ticket,
        current_execution=ticket,
        current_position=position,
        deadline=NOW + timedelta(seconds=1),
        registration_state="confirmed",
        registration=registration(purpose),
        authorized=True,
        input_allowed=True,
        provider_allowed=True,
        capacity_available=True,
        cost_available=True,
        escalation_available=None if first else True,
        slot="free",
        need="first_plan" if first else "deep_plan",
        **review,
    )


def request(evidence):
    return {
        "schema": "feature.v1",
        "model_call_id": evidence.call.model_call_id,
        "role": "agent" if evidence.purpose == "initial_read" else "reason",
        "input_ref": evidence.call.input_ref,
        "input_version": evidence.call.input_version,
        "output": "plan_candidate",
    }


def decide(evidence, **changes):
    return gateway.select_plan(
        request(evidence), evidence=evidence.model_copy(update=changes), now=NOW
    )


@pytest.mark.parametrize(
    ("purpose", "model"),
    [
        ("initial_read", LUNA_MODEL_ID),
        ("dependent_plan", OPENAI_MODEL_ID),
        ("required_plan", OPENAI_MODEL_ID),
    ],
)
def test_selection_is_repeatable_and_does_not_dispatch(monkeypatch, purpose, model):
    evidence = scenario(purpose)
    before = evidence.model_dump()
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.setattr(gateway, "build", lambda *a, **kw: pytest.fail("SDK 생성"))
    monkeypatch.setattr(gateway, "invoke", lambda *a, **kw: pytest.fail("송신"))
    for _ in range(2):
        assert decide(evidence) == Decision("select", purpose, model)
    assert evidence.model_dump() == before


def test_only_the_original_six_fields_are_accepted():
    e = scenario("initial_read")
    body = request(e)
    for field, other in {
        "schema": "chat.v1",
        "model_call_id": "M2",
        "role": "tool_select",
        "input_ref": "other",
        "input_version": 7.0,
        "output": "tool_candidates",
        "review": {},
        "model": "luna",
        "job_id": "made-up",
        "priority": 1,
    }.items():
        assert gateway.select_plan(body | {field: other}, evidence=e, now=NOW) == Decision(
            "deny", "request_mismatch"
        )
    del body["role"]
    assert gateway.select_plan(body, evidence=e, now=NOW) == Decision("deny", "request_mismatch")


def test_registered_versions_and_model_must_match_both_sides():
    e = scenario("initial_read")
    assert decide(e, policy_version="auto") == Decision("deny", "wrong_policy")
    for field, wrong in {
        "registration_version": 1,
        "input_schema_version": 1,
        "output_schema_version": 1,
        "receiver_version": 1,
        "model_id": OPENAI_MODEL_ID,
        "role": ModelRole.TOOL_SELECT,
        "purpose": "required_plan",
    }.items():
        changed = e.registration.model_copy(update={field: wrong})
        assert decide(e, registration=changed) == Decision("deny", "registration_mismatch")
    assert decide(e, registration_state="missing", registration=None) == Decision(
        "deny", "unregistered"
    )
    assert decide(e, registration_state="unknown") == Decision("hold", "registration_unknown")


def test_current_runtime_ticket_and_position_are_required():
    e = scenario()
    for field, wrong in {
        "job_id": uuid4(),
        "claim_id": uuid4(),
        "run_id": uuid4(),
        "generation": 38,
        "kind": "verify",
    }.items():
        current = e.execution.model_copy(update={field: wrong})
        assert decide(e, current_execution=current) == Decision("deny", "stale_execution")
    for field, wrong in {
        "scope": "other",
        "run_id": uuid4(),
        "basis_version": 6,
        "decision_slot": "alternative",
        "goal": "other",
    }.items():
        current = e.current_position.model_copy(update={field: wrong})
        assert decide(e, current_position=current) == Decision("deny", "stale_position")
    assert decide(e, current_execution=None) == Decision("hold", "runtime_unknown")
    assert decide(e, current_position=None) == Decision("hold", "runtime_unknown")
    assert decide(e, deadline=NOW) == Decision("deny", "expired")


def test_deadline_uses_absolute_time_when_local_clocks_repeat():
    zone = ZoneInfo("America/New_York")
    deadline = datetime(2026, 11, 1, 1, 50, tzinfo=zone, fold=0)
    later = datetime(2026, 11, 1, 1, 10, tzinfo=zone, fold=1)
    e = scenario().model_copy(update={"deadline": deadline})
    assert gateway.select_plan(request(e), evidence=e, now=later) == Decision("deny", "expired")
    assert gateway.select_plan(request(e), evidence=e, now=later.replace(tzinfo=None)) == Decision(
        "hold", "time_unknown"
    )


def test_origin_and_target_both_have_to_match():
    e = scenario()
    origin = e.current_origin
    for field, wrong in {
        "model_call_id": "M3",
        "input_ref": "different",
        "input_version": 5,
    }.items():
        changed = origin.call.model_copy(update={field: wrong})
        other = origin.model_copy(update={"call": changed})
        assert decide(e, current_origin=other) == Decision("deny", "stale_origin")
    for field, wrong in {"attempt_id": "A2", "result_version": 9}.items():
        changed = origin.model_copy(update={field: wrong})
        assert decide(e, current_origin=changed) == Decision("deny", "stale_origin")
    for field, wrong in {
        "destination": origin.call.position,
        "code": "none",
        "targets": ("transfer", "transfer"),
    }.items():
        changed = e.review.model_copy(update={field: wrong})
        assert decide(e, review=changed) == Decision("deny", "review_mismatch")
    assert decide(e, unresolved=frozenset({"other", "departure"})) == Decision(
        "deny", "review_mismatch"
    )


def test_matching_origin_cannot_reuse_a_call_or_a_different_run():
    e = scenario()
    source = e.current_origin
    same_slot = source.call.position.model_copy(update={"decision_slot": "followup"})
    other_run = source.call.position.model_copy(update={"run_id": uuid4()})
    for changes in (
        {"call": source.call.model_copy(update={"model_call_id": e.call.model_call_id})},
        {"call": source.call.model_copy(update={"position": same_slot})},
        {"call": source.call.model_copy(update={"position": other_run})},
        {"registration": registration("required_plan")},
    ):
        wrong = source.model_copy(update=changes)
        review = e.review.model_copy(update={"origin": wrong})
        assert decide(e, current_origin=wrong, review=review) == Decision("deny", "review_mismatch")


def test_only_an_independent_need_can_use_a_valid_review():
    e = scenario()
    for state in ("absent", "invalid", "consumed"):
        assert decide(e, review_state=state) == Decision("deny", "review_unusable")
    assert decide(e, review_state="unknown") == Decision("hold", "review_unknown")
    assert decide(e, current_origin=None) == Decision("hold", "review_unknown")
    for need in (
        "local",
        "complete",
        "cancelled",
        "repair",
        "resume",
        "alternative",
        "provider_failure",
    ):
        assert decide(e, need=need) == Decision("deny", "ineligible")
    for need in ("ask", "verify", "unknown"):
        assert decide(e, need=need) == Decision("hold", need)
    assert decide(scenario("required_plan"), review=e.review) == Decision(
        "deny", "unexpected_review"
    )


def test_missing_targets_do_not_mean_that_the_work_is_complete():
    e = scenario()
    data = e.model_dump()
    del data["unresolved"]
    missing = Evidence.model_validate(data)
    assert decide(missing) == Decision("hold", "targets_unknown")
    assert decide(missing, need="verify") == Decision("hold", "verify")
    assert decide(missing, need="unknown") == Decision("hold", "unknown")
    assert decide(missing, authorized=False) == Decision("deny", "authorization")
    assert decide(missing, unresolved=frozenset()) == Decision("deny", "no_remaining_targets")
    other = e.review.model_copy(update={"code": "none", "targets": ()})
    assert decide(missing, review=other) == Decision("deny", "review_mismatch")


@pytest.mark.parametrize("purpose", ["dependent_plan", "required_plan"])
def test_no_switch_on_prohibition_or_uncertainty(purpose):
    e = scenario(purpose)
    for field, reason in {
        "authorized": "authorization",
        "input_allowed": "input",
        "provider_allowed": "provider",
        "capacity_available": "capacity",
        "cost_available": "cost",
        "escalation_available": "escalation",
    }.items():
        assert decide(e, **{field: None}) == Decision("hold", reason)
        assert decide(e, **{field: False}) == Decision("deny", reason)
    assert decide(e, current_execution=None, cost_available=False) == Decision("deny", "cost")
    assert decide(e, slot="unknown", authorized=False) == Decision("deny", "authorization")
    assert decide(e, authorized=1) == Decision("deny", "invalid_evidence")
    for slot in ("assigned", "alternative", "consumed"):
        assert decide(e, slot=slot) == Decision("deny", "slot_taken")
    assert decide(e, slot="unknown") == Decision("hold", "inspect_original")
