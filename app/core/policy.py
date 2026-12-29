"""Security v0.4의 단계별 판정. 저장·승인 발급·실행권 선점과 실제 송신은 호출부 책임이다."""

from collections.abc import Iterable
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Self

from pydantic import model_validator

from app.contracts.approval import ApprovalStatus
from app.contracts.policy import (
    Authority,
    Check,
    Code,
    Finding,
    Outcome,
    PolicyAction,
    PolicyContext,
    PolicyDecision,
    PolicyRecord,
    Route,
    Version,
)

# 등록자가 개별 규칙에서 뺄 수 없는 검사다. 현재 신원의 요약 조회와 안전한
# 중단은 원 실행의 시작 자격이나 본문 검사와 독립해 판단한다.
_BUSINESS = frozenset({"active", "credential", "delegation", "command", "source", "restriction"})
_CONTROL = frozenset({"control", "active", "command"})
_OUTBOUND = frozenset({"recipient", "dlp", "combination", "quota", "previous_attempt", "audit"})
_PHASE_CHECKS = {
    "send": _OUTBOUND | {"input"},
    "change": _OUTBOUND,
    "store": {"dlp", "previous_attempt"},
    "disclose": {"recipient", "output"},
}


class PolicyRule(PolicyRecord):
    rule_id: Code
    version: Version
    contract: Version
    route: Route
    role: Code
    permission: Code
    authority: Authority
    requires_approval: bool
    checks: frozenset[Check]
    decision_for: Route | None = None

    @model_validator(mode="after")
    def validate_boundary(self) -> Self:
        phase = self.route.phase
        if (phase == "stop") != (self.authority == "control"):
            raise ValueError("중단과 일반 작업은 별도 권한이 필요합니다.")
        if self.authority == "current" and phase != "read":
            raise ValueError("현재 신원의 독립 조회를 다른 단계에 쓸 수 없습니다.")
        if phase == "change" and not self.requires_approval:
            raise ValueError("외부 변경에는 승인이 필요합니다.")
        if phase == "decide" and (self.authority != "original" or self.requires_approval):
            raise ValueError("카드 결정은 원 요청의 대기 한 건만 대조합니다.")
        if (phase == "decide") != (self.decision_for is not None):
            raise ValueError("카드 결정 경로에만 승인 대상 경로 하나를 지정해야 합니다.")
        if phase == "stop" and self.checks - _CONTROL:
            raise ValueError("중단을 원 업무의 검사에 의존시킬 수 없습니다.")
        if self.requires_approval and self.authority in ("current", "control"):
            raise ValueError("조회·중단에 원 카드 결정을 요구할 수 없습니다.")
        return self

    @property
    def required(self) -> frozenset[str]:
        if self.authority == "control":
            return _CONTROL
        if self.authority == "current":
            return self.checks | {"active", "source"}
        return self.checks | _BUSINESS | _PHASE_CHECKS.get(self.route.phase, set())


_NOTICE = {
    "DENY": "unavailable",
    "HOLD": "check_pending",
    "WAIT_APPROVAL": "confirm",
    "ALLOW": "ok",
}


def finding(check: Check, *facts: bool | None, until: datetime | None = None) -> Finding:
    """동시에 조회 장애가 있어도 확인된 금지를 유지한다. 근거가 비어 있으면 보류한다."""
    state = "unknown"
    if any(fact is False for fact in facts):
        state = "blocked"
    elif facts and all(fact is True for fact in facts):
        state = "verified"
    return Finding(check=check, state=state, expires_at=until)


class PolicyEngine:
    """시작할 때 검증한 규칙 집합을 사용한다. 매번 새 사실로 판단하며 판정을 저장하지 않는다."""

    def __init__(self, rules: Iterable[PolicyRule]):
        routes = {}
        ids = set()
        for candidate in rules:
            # model_copy(update=...)도 등록 경계에서는 완전한 규칙으로 다시 검증한다.
            rule = PolicyRule.model_validate(candidate.model_dump())
            if rule.route in routes or rule.rule_id in ids:
                raise ValueError("같은 경로나 정책 ID를 중복 등록할 수 없습니다.")
            routes[rule.route] = rule
            ids.add(rule.rule_id)
        for rule in routes.values():
            if rule.decision_for is not None:
                original = routes.get(rule.decision_for)
                if (
                    not original
                    or not original.requires_approval
                    or original.authority != "original"
                ):
                    raise ValueError("등록된 직접 승인 대상에만 카드 결정을 연결할 수 있습니다.")
        self._routes = MappingProxyType(routes)

    def _approval_target(self, rule: PolicyRule, action: PolicyAction) -> PolicyAction:
        """카드 명령만 원 동작에 대조한다. 저장된 승인안과 그 버전은 수정하지 않는다."""
        if rule.decision_for is None:
            return action
        original = self._routes[rule.decision_for]
        versions = action.versions.model_copy(
            update={"rule": original.version, "contract": original.contract}
        )
        return action.model_copy(update={"route": original.route, "versions": versions})

    def authorize(self, context: PolicyContext, action: PolicyAction) -> PolicyDecision:
        rule = self._routes.get(action.route)
        proof = context.approval
        findings = context.findings
        if rule and rule.authority == "control":
            # 원 업무의 차단·검사 장애를 독립 중단 명령에 적용하지 않는다.
            findings = tuple(f for f in findings if f.check in rule.required)
        deadlines = [action.expires_at, *(f.expires_at for f in findings)]
        if proof:
            deadlines.append(proof.expires_at)
        until = min((d.astimezone(UTC) for d in deadlines if d is not None), default=None)

        def result(outcome: Outcome, reason: str) -> PolicyDecision:
            return PolicyDecision(
                outcome=outcome,
                reason=reason,
                notice=_NOTICE[outcome],
                target_id=action.target_id,
                operation_id=action.operation_id,
                phase=action.route.phase,
                rule_id=rule.rule_id if rule else None,
                rule_version=rule.version if rule else None,
                versions=action.versions,
                valid_until=until,
                final_ref=action.final_ref if outcome == "ALLOW" else None,
            )

        if not rule:
            return result("DENY", "unregistered")
        versions = action.versions
        if (versions.rule, versions.contract) != (rule.version, rule.contract):
            return result("DENY", "version_changed")
        if action.authority != rule.authority:
            return result("DENY", "wrong_authority")
        if context.actor is not None and context.actor != action.scope:
            return result("DENY", "wrong_owner")
        if context.role is not None and context.role != rule.role:
            return result("DENY", "wrong_role")
        if context.permission is not None and context.permission != rule.permission:
            return result("DENY", "outside_grant")
        if context.checked_action is not None and context.checked_action != action:
            return result("DENY", "action_changed")
        if until and context.now.astimezone(UTC) >= until:
            return result("DENY", "expired")
        blocked = sorted(f.check for f in findings if f.state == "blocked")
        if blocked:
            return result("DENY", f"blocked.{blocked[0]}")

        # 대리 심사와 자동 실행은 등록하지 않는다. 다른 출처로 직접 승인을 대체할 수 없다.
        deciding = action.route.phase == "decide"
        if rule.requires_approval or deciding:
            if context.mode in ("read_only", "review", "automatic"):
                return result("DENY", "mode_disallowed")
            if proof and (
                proof.action != self._approval_target(rule, action)
                or proof.source != "user"
                or proof.status not in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
                or (deciding and proof.status != ApprovalStatus.PENDING)
                or (
                    context.expected_approval_id is not None
                    and proof.approval_id != context.expected_approval_id
                )
            ):
                return result("DENY", "invalid_approval")
        elif proof or context.expected_approval_id is not None:
            return result("DENY", "unexpected_approval")
        if rule.authority in ("current", "control") and action.final_ref is not None:
            return result("DENY", "unexpected_payload")

        if None in (context.actor, context.role, context.permission, context.checked_action):
            return result("HOLD", "missing_basis")
        if rule.authority in ("original", "independent"):
            if None in (
                action.credential_ref,
                action.operation_id,
                action.expires_at,
                versions.grant,
                versions.restriction,
            ):
                return result("HOLD", "incomplete_binding")
            if (
                rule.requires_approval or action.route.phase != "read"
            ) and action.final_ref is None:
                return result("HOLD", "missing_final")

        seen = {f.check for f in findings}
        if len(seen) != len(findings):
            return result("HOLD", "ambiguous_check")
        missing = sorted(rule.required - {f.check for f in findings if f.state == "verified"})
        if missing:
            return result("HOLD", f"unverified.{missing[0]}")
        if rule.requires_approval or deciding:
            if rule.authority == "independent":
                return result("HOLD", "new_request_required")
            if not proof or not context.expected_approval_id or context.mode != "direct":
                return result("HOLD", "missing_approval")
            if not deciding and proof.status == ApprovalStatus.PENDING:
                return result("WAIT_APPROVAL", "user_decision")
        return result("ALLOW", "verified")
