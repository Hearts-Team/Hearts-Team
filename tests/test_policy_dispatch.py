"""공통 판정부터 검증용 수신처·결과 사용·감사까지. 실자료와 외부 통신을 쓰지 않는다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest

from app.contracts import Scope
from app.contracts.policy import PolicyAction, Versions
from app.core.policy_access import Credential, ExecutionGrant
from app.core.policy_audit import AuditTrail, AuditUnavailable
from app.core.policy_dispatch import Basis, IsolatedDispatch
from app.core.policy_io import (
    ANSWER_STORE,
    CHAT_DISPLAY,
    CHAT_SEND,
    ModelResponse,
    SourceState,
    select_input,
)
from app.integration.connectors.kat import KatClient, KatError, KatSettings

NOW = datetime(2030, 1, 1, tzinfo=UTC)
END = NOW + timedelta(minutes=5)
ROUTES = frozenset({CHAT_SEND, CHAT_DISPLAY, ANSWER_STORE})


def scenario(owner=None, **fields):
    scope = Scope(user_id=owner or uuid4(), assistant_id=uuid4())
    action = PolicyAction(
        route=CHAT_SEND,
        scope=scope,
        target_id=uuid4(),
        operation_id=uuid4(),
        authority="original",
        credential_ref=uuid4(),
        final_ref=uuid4(),
        expires_at=END,
        versions=Versions(rule=1, contract=1, source=1, restriction=0, grant=1),
    )
    source = SourceState(
        scope=scope,
        source_id=uuid4(),
        version=1,
        consent_version=1,
        restriction=0,
        expires_at=END,
        routes=ROUTES,
        consented=True,
        deleted=False,
        origin="synthetic" if fields else "public",
        topic="날씨·환경",
        **fields,
    )
    credential = Credential(scope=scope, channel="api", key_id=action.credential_ref, active=True)
    grant = ExecutionGrant(
        **credential.model_dump(exclude={"expires_at"}),
        target_id=action.target_id,
        operation_id=action.operation_id,
        version=1,
        mode="read_only",
        routes=ROUTES,
        expires_at=END,
    )
    selected = select_input(action, source, attempt_id=uuid4())
    reply = ModelResponse(
        operation_id=action.operation_id,
        attempt_id=selected.attempt_id,
        input_ref=action.final_ref,
        final_ref=uuid4(),
        complete=True,
        text=source.topic,
    )
    show = action.model_copy(update={"route": CHAT_DISPLAY, "final_ref": reply.final_ref})
    return Basis(credential, grant, source, True), selected, reply, show


def test_end_to_end_and_late_revocation(tmp_path):
    path = tmp_path / "audit"
    audit = AuditTrail.create(path)
    basis, selected, reply, show = scenario()
    service = IsolatedDispatch(audit, lambda _: basis, lambda: NOW)
    calls, used = [], []

    def model(payload):
        calls.append(payload)
        return reply

    assert service.send(selected, selected.payload, model)[0].outcome == "ALLOW"
    assert service.send(selected, selected.payload, model)[0].outcome == "DENY"
    assert calls == [selected.payload]
    # 같은 참조를 붙인 다른 객체에는 결과를 넘기지 않는다.
    assert (
        service.use(show, selected, reply.model_copy(), reply.payload(), used.append).outcome
        == "DENY"
    )
    assert service.use(show, selected, reply, reply.payload(), used.append).outcome == "ALLOW"
    assert service.use(show, selected, reply, reply.payload(), used.append).outcome == "DENY"
    store = show.model_copy(update={"route": ANSWER_STORE})
    basis = replace(
        basis, source=basis.source.model_copy(update={"deleted": True, "restriction": 1})
    )
    assert service.use(store, selected, reply, reply.payload(), used.append).outcome == "DENY"
    assert used == [reply.payload()]
    with audit.transaction() as db:
        outcomes = [row[0] for row in db.execute("SELECT outcome FROM events ORDER BY seq")]
        assert outcomes == ["ALLOW", "DONE", "DENY", "DENY", "ALLOW", "DONE", "DENY", "DENY"]
        assert db.execute("SELECT count(*) FROM starts WHERE result IS NOT NULL").fetchone()[0] == 2
    assert reply.payload() not in path.read_bytes()


def test_unknown_result_after_restart_never_repeats(tmp_path):
    path = tmp_path / "audit"
    basis, selected, reply, show = scenario()
    service = IsolatedDispatch(AuditTrail.create(path), lambda _: basis, lambda: NOW)

    def lost(_):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        service.send(selected, selected.payload, lost)
    restarted = IsolatedDispatch(AuditTrail(path), lambda _: basis, lambda: NOW)
    other = selected.model_copy(update={"attempt_id": uuid4()})
    assert restarted.send(other, other.payload, pytest.fail)[0].outcome == "DENY"
    assert restarted.use(show, selected, reply, reply.payload(), pytest.fail).outcome == "HOLD"
    # 늦은 완료가 중복 도착해도 한 번만 기록하고 본문 사용 권한을 복원하지 않는다.
    for _ in range(2):
        restarted.audit.finish(
            show.operation_id, selected.attempt_id, "send", NOW, output_ref=reply.final_ref
        )
    with pytest.raises(AuditUnavailable):
        restarted.audit.finish(
            show.operation_id, selected.attempt_id, "send", NOW, output_ref=uuid4()
        )
    with restarted.audit.transaction() as db:
        assert db.execute("SELECT count(*) FROM events WHERE outcome='DONE'").fetchone()[0] == 1
    assert restarted.use(show, selected, reply, reply.payload(), pytest.fail).outcome == "HOLD"


def test_failure_to_record_is_not_permission(tmp_path):
    path = tmp_path / "audit"
    basis, selected, reply, _ = scenario()
    audit = AuditTrail.create(path)
    service = IsolatedDispatch(audit, lambda _: basis, lambda: NOW)
    with audit.transaction() as db:
        db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON starts BEGIN SELECT RAISE(ABORT,'full'); END"
        )
    with pytest.raises(AuditUnavailable):
        service.send(selected, selected.payload, pytest.fail)
    with audit.transaction() as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail")

    def lose_result(_):
        with audit.transaction() as db:
            db.execute(
                "CREATE TRIGGER fail BEFORE UPDATE ON starts BEGIN SELECT RAISE(ABORT,'full'); END"
            )
        return reply

    with pytest.raises(AuditUnavailable):
        service.send(selected, selected.payload, lose_result)
    assert service.send(selected, selected.payload, pytest.fail)[0].outcome == "DENY"
    path.unlink()
    with pytest.raises(AuditUnavailable):
        service.send(selected, selected.payload, pytest.fail)
    assert not path.exists()


@pytest.mark.parametrize("same_operation", [False, True])
def test_concurrent_dispatch_prevents_combination_and_duplicate(tmp_path, same_operation):
    path = tmp_path / "audit"
    AuditTrail.create(path)
    owner = uuid4()
    first = scenario(owner, district="서울")
    second = first if same_operation else scenario(owner, hour=14)
    ready, calls = Barrier(2), []

    def send(case):
        basis, selected, reply, _ = case
        service = IsolatedDispatch(AuditTrail(path), lambda _: basis, lambda: NOW)
        ready.wait(timeout=5)

        def model(payload):
            calls.append(payload)
            return reply

        return service.send(selected, selected.payload, model)[0].outcome

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, [first, second])) == ["ALLOW", "DENY"]
    assert len(calls) == 1


def test_recheck_permission_and_source_after_wait(tmp_path):
    basis, selected, _, _ = scenario()
    current = basis
    service = IsolatedDispatch(
        AuditTrail.create(tmp_path / "audit"), lambda _: current, lambda: NOW
    )
    for change, expected in (
        ({"source": None}, "HOLD"),
        ({"credential": basis.credential.model_copy(update={"active": False})}, "DENY"),
        ({"command_active": None}, "HOLD"),
        ({"source": basis.source.model_copy(update={"restriction": 1})}, "DENY"),
    ):
        current = replace(basis, **change)
        assert service.send(selected, selected.payload, pytest.fail)[0].outcome == expected


def test_real_phone_setup_and_dial_are_held(monkeypatch):
    client = KatClient(KatSettings("fake"))

    async def unexpected(*args, **kwargs):
        pytest.fail("외부 요청")

    monkeypatch.setattr(client, "_request", unexpected)
    with pytest.raises(KatError, match="보류"):
        asyncio.run(client.setup())
    with pytest.raises(KatError, match="보류"):
        asyncio.run(client.request("POST", "/group/1/ai-outbound/calls"))
