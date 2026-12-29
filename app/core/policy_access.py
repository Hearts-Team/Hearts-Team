"""서버가 매번 다시 확인한 실행 자격·위임·명령과 도구 선택을 S-1 검사로 변환한다."""

import json
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime

from app.contracts import Scope
from app.contracts.policy import (
    Finding,
    PolicyAction,
    PolicyRecord,
    Route,
    Version,
)

from .policy import finding

Mode = Literal["read_only", "direct"]


class _Identity(PolicyRecord):
    scope: Scope
    channel: Literal["api", "web", "local", "independent"]
    key_id: UUID
    session_id: UUID | None = None


class Credential(_Identity):
    """발급 ID에 대한 현재 상태. 키·세션·계정 중 하나라도 조회하지 못하면 미확인이다."""

    active: bool | None
    expires_at: AwareDatetime | None = None


class ExecutionGrant(_Identity):
    """원 요청의 실행 자격과 현재 유효한 범위. 독립 실행은 등록 키와 실행 키가 다르다."""

    target_id: UUID
    operation_id: UUID
    version: Version
    routes: frozenset[Route]
    mode: Mode
    expires_at: AwareDatetime
    active: bool | None
    registration_key_id: UUID | None = None
    registration_safe: bool | None = None


def _session(identity: _Identity) -> bool | None:
    if identity.channel == "web":
        return True if identity.session_id is not None else None
    return identity.session_id is None


def access_findings(
    action: PolicyAction,
    *,
    current: Credential | None,
    grant: ExecutionGrant | None = None,
    command: bool | None = None,
    permitted: bool | None = None,
) -> tuple[Finding, ...]:
    """permitted는 현재 인증 경로·대상별 권한, command는 취소·중복·복구 상태 확인 결과다.

    서버가 확인할 수 없으면 None을 준다. 기한은 PolicyEngine이 같은 시계로 일괄 대조한다.
    """
    active = (
        current.active if current else None,
        current.scope == action.scope if current else None,
        _session(current) if current else None,
    )
    until = current.expires_at if current else None
    if action.authority in ("current", "control"):
        # 요약과 안전한 중단은 원 자격이나 대기 카드의 상태·기한에 의존하지 않는다.
        person = current.channel != "independent" if current else None
        if action.authority == "current":
            return (finding("active", *active, person, permitted, until=until),)
        return (
            finding("active", *active, person, until=until),
            finding("control", permitted),
            finding("command", command),
        )

    independent = action.authority == "independent"
    credentials = [permitted]
    if current:
        credentials.append((current.channel == "independent") == independent)
        if action.credential_ref is not None:
            credentials.append(current.key_id == action.credential_ref)
    if grant:
        credentials.extend((grant.scope == action.scope, _session(grant)))
        credentials.append((grant.channel == "independent") == independent)
        if action.credential_ref is not None:
            credentials.append(grant.key_id == action.credential_ref)
    if not current or not grant or action.credential_ref is None:
        credentials.append(None)
    if current and grant:
        credentials.append(current.channel == grant.channel)
        if current.session_id is not None and grant.session_id is not None:
            credentials.append(current.session_id == grant.session_id)

    delegation = [grant.active if grant else None]
    if grant:
        delegation.extend(
            (
                grant.target_id == action.target_id,
                grant.operation_id == action.operation_id if action.operation_id else None,
                grant.version == action.versions.grant if action.versions.grant else None,
                action.route in grant.routes,
                grant.mode == "direct" or action.route.phase not in ("change", "decide"),
            )
        )
        if independent:
            registration = grant.registration_key_id
            delegation.extend(
                (registration != grant.key_id if registration else None, grant.registration_safe)
            )
        else:
            delegation.append(grant.registration_key_id is None and grant.registration_safe is None)

    return (
        finding("active", *active, until=until),
        finding("credential", *credentials),
        finding("delegation", *delegation, until=grant.expires_at if grant else None),
        finding("command", command),
    )


def tool_permitted(
    name: str, *, needs_approval: bool, selected: frozenset[str] | None, mode: Mode | None
) -> bool:
    """노출·제안·실행 모두 최초에 맡긴 도구로 제한한다. 조회도 임의로 추가하지 않는다."""
    return (
        mode in ("read_only", "direct")
        and selected is not None
        and name in selected
        and (needs_approval is False or (needs_approval is True and mode == "direct"))
    )


def same_arguments(left, right) -> bool:
    # Python에서는 True == 1 == 1.0이다. JSON 키의 순서만 무시하고 값과 형식은 보존한다.
    try:
        return left == right and json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
            right, sort_keys=True, allow_nan=False
        )
    except (TypeError, ValueError, RecursionError):
        return False
