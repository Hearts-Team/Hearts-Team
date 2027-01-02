"""실제 예약 런타임과 문의 전용 발신부를 연결하고 KAT 네트워크만 대체한다."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.contracts import Scope
from app.contracts.booking import DialDestination
from app.integration.connectors.kat import KatClient, KatSettings
from app.interaction.booking_phone import KatBookingPhone
from app.interaction.phone import PhoneService
from app.runtime import checkpoint
from app.runtime.check_execution import ExecutionProviders
from mocks.memory import FakeOperationStore
from tests.interaction.test_phone import FakeKat, sample_report

from .check_fakes import CheckExample
from .run_helpers import call, script
from .test_check_acceptance import body, path, serve
from .test_check_end_recovery import closed_result
from .test_check_execution import approve
from .test_check_models import use_model_route
from .test_proposal_checks import proposal

NUMBER = "020000000"


@pytest.mark.parametrize(
    "name,destination,route,timeout",
    [
        pytest.param("dental", NUMBER, "mock", False, id="allowed"),
        pytest.param("dental", "020000001", "mock", False, id="not-listed"),
        pytest.param("checkup", NUMBER, "mock", False, id="scoped-checkup"),
        # 희망 시간이 하나여도 가상 원본은 서버가 직접 검증한 일정이 아니다.
        pytest.param("checkup", NUMBER, "auto", False, id="auto-untrusted-single-slot"),
        pytest.param("dental", NUMBER, "auto", False, id="auto-receipt"),
        pytest.param("dental", NUMBER, "openai", False, id="fixed-receipt"),
        pytest.param("dental", NUMBER, "auto", True, id="auto-lost-receipt"),
        pytest.param("dental", "020000001", "auto", False, id="auto-not-listed"),
    ],
)
def test_kat_inquiry_checks_contact_then_recovers_only_original_report(
    monkeypatch, name, destination, route, timeout
):
    if name == "checkup":
        # 신규 검진 대상에는 기존 일정의 계정 참조가 없어도 사용자 계정 범위를 유지한다.
        owner = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
        scene = CheckExample(name, scope=owner)
        scene.account = scene.account.model_copy(update={"account_id": owner.account_id})
        scene.resources.accounts = {owner.account_id: scene.account}
        assert scene.target.refs.account_id is None
    else:
        scene = CheckExample(name)
    fake = FakeKat()
    fake.timeout = timeout
    settings = KatSettings("fake", "https://example.org/kat/result", "z" * 40)
    service = PhoneService(KatClient(settings, transport=httpx.MockTransport(fake)))
    # 확인 단계에서는 연락처도 조회하지 않는다. 승인 뒤에는 작업 ID로만 번호를 읽는다.
    del scene.resources.resolve_contact
    resolve = AsyncMock(wraps=scene.resources.resolve_contact)
    monkeypatch.setattr(scene.resources, "resolve_contact", resolve)
    scene.phone = KatBookingPhone(
        service, scene.scope, scene.resources, inquiry_numbers=frozenset({NUMBER}), now=scene.now
    )
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "recover", recover)
    execution = ExecutionProviders(store=FakeOperationStore(), bind=scene.phone.bind)
    model = script(
        [call("inspect_booking", "target"), call("check_availability", "free")],
        [proposal("inquire_only")],
        "문의 결과를 기다리고 있어요.",
    )
    if route != "mock":
        use_model_route(monkeypatch, model, route)

    async def scenario():
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            execution=execution,
            model_mode="mock" if route == "mock" else "openai",
        ) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            if route != "mock":
                assert run.routes.automatic == (route == "auto")
            assert model.ainvoke.await_count == 2
            (view,) = (await client.get("/api/pending")).json()
            assert view["allowed_options"] == ["inquire_only"]
            assert view["approval"]["calendar_effect"] == "none"
            assert not view["approval"]["disclosure_fields"]
            address = f"/api/runs/{run.id}"
            invalid = {
                "approval_id": view["approval"]["approval_id"],
                "approve": True,
                "option_id": "confirm_within_limits",
            }
            assert (await client.post(address + "/decision", json=invalid)).status_code == 422
            resolve.assert_not_called()
            assert not fake.events

            operation = run.approval.action.operation_id
            refs = scene.target.refs
            scene.resources.calls[operation] = (
                scene.scope,
                DialDestination(
                    branch_ref=refs.branch_ref,
                    contact_ref=refs.contact_ref,
                    phone_number=destination,
                ),
            )
            await approve(client, run, "inquire_only")
            resolve.assert_awaited()
            first = await closed_result(checks, run)
            scene.resources.update_guarded.assert_not_called()
            assert first.execution is not None
            if destination != NUMBER:
                assert first.execution.phone.dispatch == "not_sent"
                assert not fake.dials and not first.recheck
                recover.assert_not_awaited()
                return

            (dial,) = fake.dials
            assert dial["destination"] == NUMBER
            assert dial["inputs"]["operationId"] == str(operation)
            assert all(ref.value_ref not in str(dial) for ref in scene.disclosures)
            initial = (await client.get(address)).json()
            assert first.result and first.booking_result and first.execution.phone.evidence
            assert initial["status"] == first.status == "failed"
            assert initial["booking_result"]["outcome"] == first.booking_result.outcome == "UNKNOWN"
            assert initial["message"] == initial["booking_result"]["summary"]
            assert initial["message"] == first.booking_result.summary == first.result.message
            assert initial["message"] == "예약 처리 결과를 확인하지 못했어요."
            assert initial["booking_result"]["calendar"] == "not_requested"
            if timeout:
                assert service.calls[operation].receipt is None
                assert first.execution.phone.dispatch == "unknown"
                assert first.execution.phone.evidence.report == "unavailable"
                assert model.ainvoke.await_count == 3
                return

            assert service.calls[operation].receipt is not None
            assert first.execution.phone.dispatch == "sent"
            assert first.execution.phone.evidence.report == "pending"
            assert first.recheck and first.recheck.operation_id == operation
            attempts = 2 if route == "auto" else 3
            assert model.ainvoke.await_count == attempts

            # 같은 보고가 두 번 와도 결과 재조회만 수행하고 추가 발신은 하지 않는다.
            fake.state = "COMPLETED"
            headers, _ = sample_report(str(operation))
            slot = scene.windows[0].start.isoformat()
            report = {"operationId": str(operation), "outcome": "ANSWERED", "alternatives": [slot]}
            callbacks = FastAPI()
            callbacks.post("/kat/result")(service.receive)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=callbacks), base_url="http://localhost"
            ) as kat:
                wrong = report | {"operationId": str(uuid4())}
                rejected = await kat.post("/kat/result", headers=headers, json=wrong)
                assert rejected.status_code == 404
                for _ in range(2):
                    response = await kat.post("/kat/result", headers=headers, json=report)
                    assert response.status_code == 200
            assert (await client.get(address)).json()["booking_result"] == initial["booking_result"]
            recover.assert_not_awaited()
            scene.clock = first.recheck.next_at
            await checks.rechecks.drain_once()
            latest = await closed_result(checks, run)
            assert latest.result and latest.execution and latest.execution.phone.evidence
            assert latest.recheck and latest.recheck.stopped == "verified"
            assert latest.execution.phone.evidence.operation_id == operation
            assert latest.execution.phone.evidence.report == "final"
            await checks.rechecks.drain_once()
            recover.assert_awaited_once_with(service.calls[operation].approval.action)
            assert model.ainvoke.await_count == attempts
            result = (await client.get(address)).json()
            assert result["result_version"] == first.result_version + 1
            assert result["booking_result"]["outcome"] == "ANSWERED"
            assert result["status"] == latest.status == "completed"
            assert result["message"] == result["booking_result"]["summary"] == latest.result.message
            assert "가능한 시간만 문의했어요." in result["message"]
            assert "안내받은 시간은" in result["message"]
            assert result["booking_result"]["alternatives"] == [slot]
            assert result["booking_result"]["calendar"] == "not_requested"
            assert len(fake.dials) == 1
            scene.resources.update_guarded.assert_not_called()

    asyncio.run(asyncio.wait_for(scenario(), 10))
