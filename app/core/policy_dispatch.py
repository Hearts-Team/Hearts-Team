"""검토된 가상 수신처에 한해 입력·사용 단계마다 원 근거를 다시 조회한다.

동기 경계 안에서만 사용한다. 실제 외부 SDK나 비동기 대기열을 연결하지 않는다.
원본 변경과 실행권 확정은 같은 서버 잠금 안에서 순서를 정해야 한다.
"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from weakref import WeakValueDictionary

from app.contracts.policy import PolicyAction, PolicyContext, PolicyDecision

from .policy import PolicyEngine, PolicyRule, finding
from .policy_access import Credential, ExecutionGrant, access_findings
from .policy_audit import AuditTrail, AuditUnavailable
from .policy_io import (
    ANSWER_PREPARE,
    ANSWER_REINPUT,
    ANSWER_STORE,
    CHAT_DISPLAY,
    CHAT_SEND,
    EMBED_RANK,
    EMBED_SEND,
    TOOL_PROPOSE,
    ModelResponse,
    RecipientHistory,
    SelectedInput,
    SourceState,
    inspect_input,
    inspect_output,
)

_SEND = (CHAT_SEND, EMBED_SEND)
_USE = (ANSWER_PREPARE, ANSWER_REINPUT, ANSWER_STORE, CHAT_DISPLAY, EMBED_RANK, TOOL_PROPOSE)
_ENGINES = {
    authority: PolicyEngine(
        PolicyRule(
            rule_id=f"isolated.{authority}.{route.action}",
            version=1,
            contract=1,
            route=route,
            role="isolated.adapter",
            permission="synthetic",
            authority=authority,
            requires_approval=False,
            checks=frozenset(
                {
                    "isolation",
                    "audit",
                    "previous_attempt",
                    "combination",
                    "dlp",
                    "recipient",
                    "input" if route in _SEND else "output",
                }
            ),
        )
        for route in (*_SEND, *_USE)
    )
    for authority in ("original", "independent")
}


@dataclass(frozen=True)
class Basis:
    """대상에 배정된 서버 저장소에서 읽는다. 호출자가 전달한 허용 표시는 받지 않는다."""

    credential: Credential | None
    grant: ExecutionGrant | None
    source: SourceState | None
    command_active: bool | None


def _history(db: sqlite3.Connection, owner: UUID) -> RecipientHistory:
    rows = db.execute(
        "SELECT exposure,output_ref FROM sends WHERE owner=? AND exposure IS NOT NULL",
        (owner.hex,),
    ).fetchall()
    return RecipientHistory(
        user_id=owner,
        group="mock",
        sent=frozenset(row[0] for row in rows if row[1]),
        uncertain=frozenset(row[0] for row in rows if not row[1]),
        # 검사와 시작 기록을 같은 쓰기 트랜잭션에서 확정한다.
        reserved=frozenset(),
    )


def _binding(selected: SelectedInput) -> tuple:
    action = selected.action
    scope = action.scope
    return (
        scope.user_id.hex,
        scope.assistant_id.hex,
        scope.account_id.hex if scope.account_id else None,
        action.target_id.hex,
        action.credential_ref.hex,
        action.authority,
        selected.source.source_id.hex,
        selected.source.consent_version,
        action.final_ref.hex,
        action.route.destination,
        next(iter(selected.exposures), None),
    )


def _matches_send(db, selected, response):
    action = selected.action
    original = db.execute(
        "SELECT s.owner,s.assistant,s.account,s.target,s.credential_ref,s.authority,s.source,"
        "s.consent,s.input_ref,s.destination,s.exposure,e.source_version,e.restriction,"
        "e.grant_version,s.output_ref FROM sends s JOIN starts t ON t.attempt=s.attempt "
        "AND t.purpose='send' JOIN events e ON t.event=e.event "
        "WHERE s.operation=? AND s.attempt=? AND t.result IS NOT NULL",
        (action.operation_id.hex, selected.attempt_id.hex),
    ).fetchone()
    if original is None:
        return None
    versions = action.versions
    return tuple(original) == (
        *_binding(selected),
        versions.source,
        versions.restriction,
        versions.grant,
        response.final_ref.hex,
    )


class IsolatedDispatch:
    """검증용 수신처와 용도별 소비를 한 번만 시작한다. 진단 지연과 필수 감사 실패를 구분한다."""

    def __init__(
        self,
        audit: AuditTrail,
        lookup: Callable[[PolicyAction], Basis],
        clock: Callable[[], datetime],
    ):
        self.audit, self.lookup, self.clock = audit, lookup, clock
        # 원문이나 값의 해시를 저장하지 않는다. 재기동 뒤 참조만으로 본문을 복원하지 않는다.
        self._requests = WeakValueDictionary()
        self._responses = WeakValueDictionary()

    def _claim(
        self,
        action: PolicyAction,
        selected: SelectedInput,
        payload: bytes,
        response: ModelResponse | None,
        *,
        sending: bool,
    ) -> PolicyDecision:
        attempt = selected.attempt_id
        op = action.operation_id
        if op is None or action.authority not in _ENGINES:
            raise ValueError("유효한 실행과 자격이 필요합니다.")
        purpose = "send" if sending else action.route.action
        with self.audit.transaction() as db:
            try:
                basis = self.lookup(action)
            except (OSError, TimeoutError):
                basis = Basis(None, None, None, None)
            used = db.execute(
                "SELECT 1 FROM starts WHERE (operation=? OR attempt=?) AND purpose=?",
                (op.hex, attempt.hex, purpose),
            ).fetchone()
            previous = used is None
            if sending:
                owned = (
                    basis.credential is not None
                    and basis.credential.scope == action.scope
                    and basis.grant is not None
                    and basis.grant.scope == action.scope
                    and basis.source is not None
                    and basis.source.scope == action.scope
                    and selected.source.scope == action.scope
                )
                checks = inspect_input(
                    action,
                    selected,
                    basis.source,
                    payload,
                    attempt_id=attempt,
                    history=_history(db, action.scope.user_id)
                    if owned and selected.exposures
                    else None,
                )
            else:
                checks = inspect_output(
                    action,
                    selected,
                    basis.source,
                    response,
                    attempt_id=attempt,
                    payload=payload,
                )
                if attempt not in self._requests or attempt not in self._responses:
                    previous = None if previous else False
                else:
                    previous = (
                        previous
                        and self._requests.get(attempt) is selected
                        and self._responses.get(attempt) is response
                        and _matches_send(db, selected, response)
                    )
            now = self.clock()
            role_ok = action.route in (_SEND if sending else _USE)
            context = PolicyContext(
                now=now,
                actor=basis.credential.scope if basis.credential else None,
                role="isolated.adapter",
                permission="synthetic",
                checked_action=action,
                findings=(
                    *access_findings(
                        action,
                        current=basis.credential,
                        grant=basis.grant,
                        command=basis.command_active,
                        permitted=role_ok,
                    ),
                    *checks,
                    finding("isolation", role_ok),
                    # 검증용 모의 경로는 외부 요금·예약이 없다.
                    finding("quota", role_ok),
                    finding("previous_attempt", previous),
                    finding("audit", db.in_transaction),
                ),
            )
            decision = _ENGINES[action.authority].authorize(context, action)
            event = self.audit.record(db, attempt, decision, now)
            if decision.outcome == "ALLOW":
                self.audit.start(db, op, attempt, purpose, event)
                if sending:
                    db.execute(
                        "INSERT INTO sends(operation,attempt,owner,assistant,account,target,"
                        "credential_ref,authority,source,consent,input_ref,destination,exposure)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (op.hex, attempt.hex, *_binding(selected)),
                    )
        return decision

    def send(
        self, selected: SelectedInput, payload: bytes, receive: Callable[[bytes], ModelResponse]
    ) -> tuple[PolicyDecision, ModelResponse | None]:
        """시작 확정 후 응답을 잃으면 다시 보내지 않는다. 반환 후보는 사용 직전 use에서 검사한다."""
        action = selected.action
        decision = self._claim(action, selected, payload, None, sending=True)
        if decision.outcome != "ALLOW":
            return decision, None
        reply = receive(payload)
        if (
            reply.operation_id != action.operation_id
            or reply.attempt_id != selected.attempt_id
            or reply.input_ref != action.final_ref
            or reply.input_ref == reply.final_ref
            or not reply.complete
        ):
            raise AuditUnavailable("원 시도에 대응하는 최종 결과를 확인하지 못했습니다.")
        self.audit.finish(
            action.operation_id,
            selected.attempt_id,
            "send",
            self.clock(),
            output_ref=reply.final_ref,
        )
        self._requests[selected.attempt_id] = selected
        self._responses[selected.attempt_id] = reply
        return decision, reply

    def use(
        self,
        action: PolicyAction,
        selected: SelectedInput,
        response: ModelResponse,
        payload: bytes,
        consume: Callable[[bytes], None],
    ) -> PolicyDecision:
        decision = self._claim(action, selected, payload, response, sending=False)
        if decision.outcome == "ALLOW":
            consume(payload)
            self.audit.finish(
                action.operation_id, selected.attempt_id, action.route.action, self.clock()
            )
        return decision
