"""원 자격과 별도 위임의 범위는 키·회차·명령과 함께 확인한다."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts import Scope
from app.contracts.policy import PolicyAction, Route, Versions
from app.core.policy_access import Credential, ExecutionGrant, access_findings, same_arguments


@pytest.mark.parametrize("channel", ["web", "independent"])
def test_grant_is_bound_to_its_own_session_and_operation(channel):
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    route = Route(phase="read", action="tools.list", destination="runtime", purpose="select")
    authority = "original" if channel == "web" else "independent"
    action = PolicyAction(
        route=route,
        scope=scope,
        target_id=uuid4(),
        operation_id=uuid4(),
        credential_ref=uuid4(),
        authority=authority,
        versions=Versions(rule=1, contract=1, source=1, grant=1),
    )
    current = Credential(
        scope=scope,
        channel=channel,
        key_id=action.credential_ref,
        session_id=uuid4() if channel == "web" else None,
        active=True,
    )
    registration = (
        {} if channel == "web" else {"registration_key_id": uuid4(), "registration_safe": True}
    )
    grant = ExecutionGrant(
        **current.model_dump(exclude={"expires_at"}),
        target_id=action.target_id,
        operation_id=action.operation_id,
        version=1,
        routes=frozenset({route}),
        mode="direct",
        expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        **registration,
    )

    def facts(who=current, delegation=grant):
        return {
            f.check: f.state
            for f in access_findings(
                action, current=who, grant=delegation, command=True, permitted=True
            )
        }

    assert set(facts().values()) == {"verified"}
    assert facts(current.model_copy(update={"key_id": uuid4()}))["credential"] == "blocked"
    assert (
        facts(delegation=grant.model_copy(update={"operation_id": uuid4()}))["delegation"]
        == "blocked"
    )
    assert facts(delegation=grant.model_copy(update={"active": None}))["delegation"] == "unknown"
    if channel == "web":
        assert facts(current.model_copy(update={"session_id": uuid4()}))["credential"] == "blocked"
    else:
        for change, state in (
            ({"registration_key_id": current.key_id}, "blocked"),
            ({"registration_safe": False}, "blocked"),
            ({"registration_safe": None}, "unknown"),
        ):
            assert facts(delegation=grant.model_copy(update=change))["delegation"] == state


def test_approval_does_not_coerce_boolean_to_number():
    assert not same_arguments({"value": True}, {"value": 1})
    assert same_arguments({"a": 1, "b": 2}, {"b": 2, "a": 1})


@pytest.mark.parametrize("reverse", [False, True])
def test_bad_restoration_does_not_cancel_sibling(reverse):
    from app.core.run_access import RunAccess
    from app.runtime import runs

    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    access = RunAccess(key_id=uuid4(), scope=scope)
    verify = AsyncMock(return_value=True)

    def make(bad):
        run = object.__new__(runs.Run)
        run._unknown_origin = bad
        run._access_hold = None
        run.access, run.verify_access = access, verify
        run.task = SimpleNamespace(scope=scope)
        run.cancel = AsyncMock()
        return run

    bad, good = make(True), make(False)
    asyncio.run(runs._inspect_access_group([good, bad] if reverse else [bad, good]))
    good.cancel.assert_not_awaited()
    bad.cancel.assert_awaited_once_with(revoked=True)
    verify.assert_awaited_once_with(access)
