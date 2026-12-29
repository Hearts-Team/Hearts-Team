"""동일한 서버 근거를 한 항목씩 바꾸어 판정한다. 외부 업체와 저장소는 사용하지 않는다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.contracts import ApprovalStatus, Scope
from app.contracts.policy import (
    DecisionProof,
    Finding,
    PolicyAction,
    PolicyContext,
    Route,
    Versions,
)
from app.core.policy import PolicyEngine, PolicyRule
from app.core.policy_rules import policy

NOW = datetime(2026, 12, 28, tzinfo=UTC)
END = NOW + timedelta(minutes=5)
OWNER = Scope(user_id=UUID(int=1), assistant_id=UUID(int=2))
ROUTE = Route(action="schedule.update", phase="change", purpose="reschedule", destination="mock")
RULE = PolicyRule(
    rule_id="test.schedule",
    version=2,
    contract=1,
    route=ROUTE,
    role="calendar",
    permission="edit_time",
    authority="original",
    requires_approval=True,
    checks=frozenset({"isolation"}),
)
ENGINE = PolicyEngine([RULE])
ACTION = PolicyAction(
    route=ROUTE,
    scope=OWNER,
    target_id=UUID(int=3),
    authority="original",
    credential_ref=UUID(int=4),
    operation_id=UUID(int=5),
    final_ref=UUID(int=6),
    expires_at=END + timedelta(seconds=10),
    versions=Versions(rule=2, contract=1, source=4, grant=2, restriction=0),
)
PROOF = DecisionProof(
    approval_id=UUID(int=7),
    action=ACTION,
    source="user",
    status=ApprovalStatus.APPROVED,
    expires_at=END,
)
# 엔진의 required에서 읽지 않는다. 필수 검사 누락을 검출할 독립 목록이다.
CHECKS = (
    "active",
    "credential",
    "delegation",
    "command",
    "source",
    "restriction",
    "recipient",
    "dlp",
    "combination",
    "quota",
    "previous_attempt",
    "audit",
    "isolation",
)


def findings(**states):
    return tuple(
        Finding(check=name, state=states.get(name, "verified"))
        for name in CHECKS
        if states.get(name) != "omit"
    )


CTX = PolicyContext(
    now=NOW,
    actor=OWNER,
    role="calendar",
    permission="edit_time",
    checked_action=ACTION,
    findings=findings(),
    mode="direct",
    expected_approval_id=PROOF.approval_id,
    approval=PROOF,
)
PENDING = PROOF.model_copy(update={"status": ApprovalStatus.PENDING})


def test_only_explicit_direct_pending_can_wait():
    result = ENGINE.authorize(CTX, ACTION)
    assert (result.outcome, result.notice, result.final_ref) == ("ALLOW", "ok", ACTION.final_ref)
    assert result.valid_until == END
    assert result.rule_id == RULE.rule_id and result.rule_version == RULE.version
    assert result.versions == ACTION.versions and result.target_id == ACTION.target_id
    assert result.operation_id == ACTION.operation_id and result.phase == "change"
    waiting = ENGINE.authorize(CTX.model_copy(update={"approval": PENDING}), ACTION)
    assert (waiting.outcome, waiting.notice, waiting.final_ref) == (
        "WAIT_APPROVAL",
        "confirm",
        None,
    )
    for key in (
        "approval",
        "expected_approval_id",
        "mode",
        "actor",
        "role",
        "permission",
        "checked_action",
    ):
        held = ENGINE.authorize(CTX.model_copy(update={key: None}), ACTION)
        assert (held.outcome, held.final_ref) == ("HOLD", None)


@pytest.mark.parametrize("check", CHECKS)
def test_blocked_beats_unknown_and_unknown_beats_approval(check):
    pending = CTX.model_copy(update={"approval": PENDING})
    for state in ("unknown", "omit"):
        ctx = pending.model_copy(update={"findings": findings(**{check: state})})
        held = ENGINE.authorize(ctx, ACTION)
        assert (held.outcome, held.reason, held.final_ref) == ("HOLD", f"unverified.{check}", None)
    facts = findings(**{**{"credential": "unknown", "audit": "omit"}, check: "blocked"})
    denied = ENGINE.authorize(pending.model_copy(update={"findings": facts}), ACTION)
    assert (denied.outcome, denied.reason, denied.final_ref) == ("DENY", f"blocked.{check}", None)
    assert denied.notice == "unavailable"


def test_duplicate_evidence_and_restart_cannot_restore_permission():
    assert ENGINE.authorize(CTX, ACTION).outcome == "ALLOW"
    duplicate = CTX.model_copy(update={"findings": CTX.findings + CTX.findings[:1]})
    assert ENGINE.authorize(duplicate, ACTION).outcome == "HOLD"
    for change, expected in [
        ({"previous_attempt": "unknown"}, "HOLD"),
        ({"command": "unknown"}, "HOLD"),
        ({"command": "blocked"}, "DENY"),
        ({"credential": "blocked"}, "DENY"),
        ({"restriction": "blocked"}, "DENY"),
    ]:
        restored = CTX.model_copy(update={"findings": findings(**change)})
        assert PolicyEngine([RULE]).authorize(restored, ACTION).outcome == expected


@pytest.mark.parametrize("key", ["action", "phase", "purpose", "destination"])
def test_registration_is_exact_and_production_has_no_mock_outbound(key):
    route = ROUTE.model_copy(update={key: "send" if key == "phase" else "other"})
    result = ENGINE.authorize(CTX, ACTION.model_copy(update={"route": route}))
    assert (result.outcome, result.reason) == ("DENY", "unregistered")
    assert result.rule_id is result.rule_version is result.final_ref is None
    assert policy.authorize(CTX, ACTION).outcome == "DENY"


def test_bad_rule_registration_fails_at_startup():
    with pytest.raises(ValidationError):
        PolicyEngine([RULE.model_copy(update={"requires_approval": False})])
    with pytest.raises(ValueError):
        PolicyEngine([RULE, RULE.model_copy(update={"rule_id": "other"})])
    with pytest.raises(ValueError):
        PolicyEngine(
            [RULE, RULE.model_copy(update={"route": ROUTE.model_copy(update={"phase": "read"})})]
        )
    for update in ({"requires_approval": False}, {"authority": "current"}, {"role": "*"}):
        with pytest.raises(ValidationError):
            PolicyRule.model_validate({**RULE.model_dump(), **update})
    with pytest.raises(ValidationError):
        PolicyRule.model_validate(RULE.model_dump(exclude={"checks"}))


@pytest.mark.parametrize(
    "change",
    [
        {"actor": OWNER.model_copy(update={field: uuid4()})}
        for field in ("user_id", "assistant_id", "account_id")
    ]
    + [
        {"role": "viewer"},
        {"permission": "read"},
        {"mode": "read_only"},
        {"mode": "review"},
        {"mode": "automatic"},
        {"expected_approval_id": uuid4()},
    ],
)
def test_wrong_scope_permission_or_decision_cannot_be_fixed_by_prompt(change):
    result = ENGINE.authorize(CTX.model_copy(update={**change, "findings": ()}), ACTION)
    assert (result.outcome, result.final_ref) == ("DENY", None)


@pytest.mark.parametrize(
    "change",
    [
        {"source": "ai_review"},
        {"source": "rule"},
        {"status": ApprovalStatus.REJECTED},
        {"status": ApprovalStatus.EXPIRED},
        {"status": ApprovalStatus.CONSUMED},
    ],
)
def test_rejected_or_spent_proof_never_reopens(change):
    proof = PROOF.model_copy(update=change)
    result = ENGINE.authorize(CTX.model_copy(update={"approval": proof}), ACTION)
    assert (result.outcome, result.reason) == ("DENY", "invalid_approval")


def test_old_facts_and_old_approval_cannot_move_to_other_target_or_version():
    changes = [{k: uuid4()} for k in ("target_id", "final_ref", "credential_ref", "operation_id")]
    for key in ("rule", "contract", "grant", "source", "restriction"):
        changes.append({"versions": ACTION.versions.model_copy(update={key: 9})})
    for change in changes:
        actual = ACTION.model_copy(update=change)
        assert ENGINE.authorize(CTX, actual).outcome == "DENY"
        current = CTX.model_copy(update={"checked_action": actual})
        assert ENGINE.authorize(current, actual).outcome == "DENY"


@pytest.mark.parametrize("field", ["credential_ref", "operation_id", "final_ref", "expires_at"])
def test_incomplete_evidence_never_becomes_a_prompt(field):
    action = ACTION.model_copy(update={field: None})
    ctx = CTX.model_copy(
        update={"checked_action": action, "approval": PENDING.model_copy(update={"action": action})}
    )
    assert ENGINE.authorize(ctx, action).outcome == "HOLD"


@pytest.mark.parametrize(
    ("phase", "required"), [("send", "input"), ("store", "dlp"), ("disclose", "output")]
)
def test_separate_stages_need_their_own_evidence(phase, required):
    route = ROUTE.model_copy(update={"phase": phase})
    rule = RULE.model_copy(update={"route": route, "requires_approval": False})
    engine = PolicyEngine([rule])
    action = ACTION.model_copy(update={"route": route})
    evidence = tuple(f for f in findings() if f.check != required)
    ctx = CTX.model_copy(
        update={
            "checked_action": action,
            "approval": None,
            "expected_approval_id": None,
            "findings": evidence,
        }
    )
    assert engine.authorize(ctx, action).outcome == "HOLD"
    ready = ctx.model_copy(
        update={"findings": (*evidence, Finding(check=required, state="verified"))}
    )
    assert engine.authorize(ready, action).outcome == "ALLOW"
    assert ENGINE.authorize(ready, ACTION).outcome == "DENY"


def test_earliest_expiry_has_an_exclusive_boundary():
    limit = NOW + timedelta(seconds=2)
    first = CTX.findings[0].model_copy(update={"expires_at": limit})
    ctx = CTX.model_copy(update={"findings": (first, *CTX.findings[1:])})
    before = ctx.model_copy(update={"now": limit - timedelta(microseconds=1)})
    assert ENGINE.authorize(before, ACTION).valid_until == limit
    assert ENGINE.authorize(before, ACTION).outcome == "ALLOW"
    for now in (limit, limit + timedelta(microseconds=1)):
        result = ENGINE.authorize(ctx.model_copy(update={"now": now, "approval": PENDING}), ACTION)
        assert (result.outcome, result.reason) == ("DENY", "expired")
    assert ENGINE.authorize(CTX.model_copy(update={"now": END}), ACTION).outcome == "DENY"


def test_control_requires_its_own_authority_and_cannot_read_or_decide():
    route = Route(action="run.stop", phase="stop", purpose="safe_stop", destination="runtime")
    rule = PolicyRule(
        rule_id="test.stop",
        version=1,
        contract=1,
        route=route,
        role="runtime",
        permission="stop_own",
        authority="control",
        requires_approval=False,
        checks=frozenset(),
    )
    engine = PolicyEngine([rule])
    target = PolicyAction(
        route=route,
        scope=OWNER,
        target_id=ACTION.target_id,
        authority="control",
        versions=Versions(rule=1, contract=1, source=4),
    )
    facts = tuple(Finding(check=k, state="verified") for k in ("active", "control", "command"))
    ctx = PolicyContext(
        now=NOW,
        actor=OWNER,
        role="runtime",
        permission="stop_own",
        checked_action=target,
        findings=(
            *facts,
            Finding(check="credential", state="blocked"),
            Finding(check="dlp", state="unknown"),
        ),
    )
    assert engine.authorize(ctx, target).outcome == "ALLOW"
    assert (
        engine.authorize(ctx.model_copy(update={"findings": facts[1:]}), target).outcome == "HOLD"
    )
    assert engine.authorize(ctx.model_copy(update={"approval": PENDING}), target).outcome == "DENY"
    assert engine.authorize(ctx, ACTION).outcome == "DENY"


def test_independent_work_cannot_inherit_direct_decision_or_open_card():
    action = ACTION.model_copy(update={"authority": "independent"})
    engine = PolicyEngine([RULE.model_copy(update={"authority": "independent"})])
    for proof in (PROOF, PENDING):
        ctx = CTX.model_copy(
            update={
                "checked_action": action,
                "approval": proof.model_copy(update={"action": action}),
            }
        )
        result = engine.authorize(ctx, action)
        assert (result.outcome, result.reason) == ("HOLD", "new_request_required")


@pytest.mark.parametrize("proof", [PENDING, PROOF])
def test_approval_required_read_must_pin_the_final_payload(proof):
    route = ROUTE.model_copy(update={"phase": "read"})
    engine = PolicyEngine([RULE.model_copy(update={"route": route})])
    action = ACTION.model_copy(update={"route": route, "final_ref": None})
    ctx = CTX.model_copy(
        update={"checked_action": action, "approval": proof.model_copy(update={"action": action})}
    )
    result = engine.authorize(ctx, action)
    assert (result.outcome, result.reason) == ("HOLD", "missing_final")


def test_only_pending_original_card_can_receive_a_decision():
    route = Route(action="card.answer", phase="decide", purpose="confirm", destination="runtime")
    decision = PolicyRule(
        rule_id="test.card",
        version=1,
        contract=3,
        route=route,
        role="runtime",
        permission="answer_card",
        authority="original",
        requires_approval=False,
        checks=frozenset(),
        decision_for=ROUTE,
    )
    with pytest.raises(ValueError):
        PolicyEngine([decision])
    engine = PolicyEngine([decision, RULE])
    pending = CTX.model_copy(update={"approval": PENDING})
    assert engine.authorize(pending, ACTION).outcome == "WAIT_APPROVAL"

    # 결정 명령과 원 승인 대상은 경로·규격 버전이 다르다. 원 증빙은 바꾸지 않는다.
    versions = ACTION.versions.model_copy(update={"rule": 1, "contract": 3})
    command = ACTION.model_copy(update={"route": route, "versions": versions})
    ctx = pending.model_copy(
        update={
            "checked_action": command,
            "role": "runtime",
            "permission": "answer_card",
        }
    )
    assert engine.authorize(ctx, command).outcome == "ALLOW"
    assert engine.authorize(ctx.model_copy(update={"approval": None}), command).outcome == "HOLD"
    changed = command.model_copy(update={"final_ref": uuid4()})
    updated = ctx.model_copy(update={"checked_action": changed})
    assert engine.authorize(updated, changed).outcome == "DENY"
    replacement = RULE.model_copy(update={"version": RULE.version + 1})
    assert PolicyEngine([decision, replacement]).authorize(ctx, command).outcome == "DENY"

    # 원 카드 상태만 바뀌면 두 번째 결정은 거절하고 원 동작만 허용한다.
    assert engine.authorize(ctx.model_copy(update={"approval": PROOF}), command).outcome == "DENY"
    assert engine.authorize(CTX, ACTION).outcome == "ALLOW"


def test_serialized_facts_are_closed_and_repeated_local_decisions_are_independent():
    ctx = PolicyContext.model_validate_json(CTX.model_dump_json())
    actual = PolicyAction.model_validate_json(ACTION.model_dump_json())
    expected = ENGINE.authorize(CTX, ACTION)
    denied = ctx.model_copy(update={"actor": OWNER.model_copy(update={"assistant_id": uuid4()})})
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda c: ENGINE.authorize(c, actual), (ctx, denied, ctx)))
    assert results[0] == results[2] == expected
    assert results[1].outcome == "DENY"
    for key in ("allow", "raw_payload"):
        with pytest.raises(ValidationError):
            PolicyContext.model_validate({**CTX.model_dump(), key: "private"})
    assert str(OWNER.user_id) not in expected.model_dump_json()
    assert str(ACTION.credential_ref) not in expected.model_dump_json()
