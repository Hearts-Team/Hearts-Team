"""공용 실행의 시작 권한. 키 원문, 로그인 쿠키, 사용량 가명은 사용하지 않는다."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.contracts import Scope
from app.contracts.policy import PolicyAction, PolicyContext, Route, Versions

from .policy import PolicyEngine, PolicyRule
from .policy_access import Credential, access_findings


class RunAccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key_id: UUID
    scope: Scope | None = None
    session_id: UUID | None = None


AccessVerifier = Callable[[RunAccess], Awaitable[bool]]


class AccessRevoked(RuntimeError):
    """시작 키 또는 세션의 권한이 끝났다."""


class AccessUnavailable(RuntimeError):
    """현재 권한을 확인할 수 없어 전송할 수 없다."""


_bound: ContextVar[tuple[RunAccess | None, AccessVerifier | None]] = ContextVar(
    "run_access", default=(None, None)
)


@contextmanager
def bind_access(access: RunAccess | None, verify: AccessVerifier | None) -> Iterator[None]:
    # 승인·재시작으로 만든 새 Task도 최초 실행의 권한으로 처리한다.
    token = _bound.set((access, verify))
    try:
        yield
    finally:
        _bound.reset(token)


def current_access() -> RunAccess | None:
    return _bound.get()[0]


async def check_access(access: RunAccess | None, verify: AccessVerifier | None) -> None:
    if access is None:
        return
    if verify is None:
        raise AccessUnavailable
    try:
        active = await verify(access)
    except (AccessRevoked, AccessUnavailable):
        raise
    except Exception:
        raise AccessUnavailable from None
    if active is False:
        raise AccessRevoked
    if active is not True:
        raise AccessUnavailable


async def require_access() -> None:
    """외부 전송 직전 호출한다. 다른 키로 재개해도 실행 권한을 교체하지 않는다."""
    await check_access(*_bound.get())


_STOP = Route(action="runtime.stop", phase="stop", purpose="cancel", destination="runtime")
_control = PolicyEngine(
    (
        PolicyRule(
            rule_id="runtime.stop",
            route=_STOP,
            version=1,
            contract=1,
            authority="control",
            role="owner",
            permission="stop_own",
            checks=frozenset(),
            requires_approval=False,
        ),
    )
)


async def require_control(owner: Scope, target: UUID) -> None:
    """소유 범위와 실행·통화 한 건을 대조한 경로에서 사용한다. 시작 키를 승계하지 않는다."""
    await require_access()
    access = current_access()
    if access is None:
        # 발급 ID가 없는 로컬 및 프록시는 라우터에서 확인한 소유 범위를 사용한다.
        return
    action = PolicyAction(
        route=_STOP,
        scope=owner,
        target_id=target,
        versions=Versions(rule=1, contract=1, source=1),
        authority="control",
    )
    current = Credential(
        scope=access.scope or owner,
        channel="web" if access.session_id else "api",
        key_id=access.key_id,
        session_id=access.session_id,
        active=True,
    )
    context = PolicyContext(
        now=datetime.now(UTC),
        actor=current.scope,
        role="owner",
        permission="stop_own",
        checked_action=action,
        findings=access_findings(
            action, current=current, permitted=current.scope == owner, command=True
        ),
    )
    if _control.authorize(context, action).outcome != "ALLOW":
        raise AccessRevoked
