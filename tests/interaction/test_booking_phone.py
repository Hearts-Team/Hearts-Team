"""승인한 문의 한 건만 발신하고, 중단·통신 오류·재시작 후에는 결과만 조회한다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.contracts import Action
from app.contracts.booking import CallEvidence, DialDestination
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import ResourceReadError
from app.integration.connectors.kat import KatClient, KatSettings
from app.interaction.booking_phone import KatBookingPhone, allowed_destination
from app.interaction.phone import InquiryReport, PhoneService
from mocks.check_fixtures import CheckExample
from tests.runtime.test_check_grants import candidate_for

from .test_phone import FakeKat, sample_report

NUMBER = "020000000"


class Inquiry:
    def __init__(self):
        scene = self.scene = CheckExample()
        candidate, decision = candidate_for(scene)
        self.view = candidate.view.model_copy(
            update={
                "approval": candidate.view.approval.model_copy(
                    update={"destination": scene.target.destination}
                )
            }
        )
        self.decision = decision.model_copy(update={"option_id": "inquire_only"})
        self.action = Action(
            operation_id=candidate.operation_id,
            task_id=candidate.task_id,
            scope=scene.scope,
            tool_name="propose_booking",
            arguments=scene.inquiry.model_dump(mode="json"),
        )
        self.stop = asyncio.Event()
        self.gate = DispatchGate(send_before=scene.dial_before, stopped=self.stop.is_set)
        self.fake = FakeKat()
        settings = KatSettings("fake", "https://example.org/kat/result", "z" * 40)
        self.client = KatClient(settings, transport=httpx.MockTransport(self.fake))
        self.phone = self.provider(PhoneService(self.client))
        refs = scene.target.refs
        self.contact = DialDestination(
            branch_ref=refs.branch_ref, contact_ref=refs.contact_ref, phone_number=NUMBER
        )
        scene.resources.resolve_contact.side_effect = None
        scene.resources.resolve_contact.return_value = self.contact

    def provider(self, service, *, checkup_only=False):
        return KatBookingPhone(
            service,
            self.scene.scope,
            self.scene.resources,
            inquiry_numbers=frozenset({NUMBER}),
            checkup_only=checkup_only,
            now=self.scene.now,
        )

    def bind(self, action):
        return self.phone.bind(
            action,
            self.view,
            self.decision,
            decided_at=self.scene.now(),
            resource_id=self.scene.basis.source.resource_id,
            target=self.scene.target,
        )

    async def dial(self):
        assert self.bind(self.action)
        result = await self.phone.invoke(self.action, gate=self.gate)
        return CallEvidence.from_result(self.action, result)


@pytest.mark.parametrize("listed", [None, "", " , ", "020000001"])
def test_checkup_requires_explicit_team_number_for_review_and_binding(monkeypatch, listed):
    key = "HEARTS_BOOKING_INQUIRY_NUMBERS"
    monkeypatch.setenv(key, NUMBER)
    case = Inquiry()
    case.phone = case.provider(case.phone.service, checkup_only=True)
    if listed is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, listed)

    async def scenario():
        for phone in (case.phone, case.provider(case.phone.service, checkup_only=True)):
            case.phone = phone
            support = await phone.assess(case.scene.scope, case.scene.inquiry.requirements)
            assert support.status == "unsupported"
            assert not case.bind(case.action)
        assert not case.fake.events

    asyncio.run(scenario())


@pytest.mark.parametrize("listed", ["02-000-0000", "번호 없음, +82 2-000-0000"])
def test_listed_number_matches_however_it_is_written(monkeypatch, listed):
    """확정 목록과 같은 방법으로 비교한다. 잘못 적은 항목이 섞여도 나머지 번호는 쓴다."""
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", listed)
    assert allowed_destination(NUMBER, required=True)
    assert not allowed_destination("020000001")


def test_checkup_rejects_confirmation_even_if_kat_can_confirm(monkeypatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", NUMBER)
    case = Inquiry()
    case.client.settings = replace(case.client.settings, confirm_numbers=frozenset({NUMBER}))
    strict = case.provider(case.phone.service, checkup_only=True)
    req = case.scene.confirm.requirements.model_copy(update={"disclosure_fields": ()})
    call = case.scene.confirm.model_copy(update={"requirements": req, "disclosures": ()})
    action = case.action.model_copy(update={"arguments": call.model_dump(mode="json")})
    case.decision = case.decision.model_copy(update={"option_id": "confirm_within_limits"})
    approval = case.view.approval.model_copy(update={"disclosure_fields": ()})
    case.view = case.view.model_copy(update={"approval": approval})

    async def scenario():
        assert (await case.phone.assess(case.scene.scope, req)).status == "supported"
        assert case.bind(action)
        case.phone = strict
        assert (await strict.assess(case.scene.scope, req)).status == "unsupported"
        assert not case.bind(action)
        assert not case.fake.events

    asyncio.run(scenario())


def test_unsetting_checkup_allowlist_during_last_contact_read_prevents_dial(monkeypatch):
    key = "HEARTS_BOOKING_INQUIRY_NUMBERS"
    monkeypatch.setenv(key, NUMBER)
    case = Inquiry()
    case.phone = case.provider(case.phone.service, checkup_only=True)

    async def changed(*args):
        monkeypatch.delenv(key)
        return case.contact

    case.scene.resources.resolve_contact.side_effect = changed
    evidence = asyncio.run(case.dial())
    assert (evidence.dispatch, evidence.reason) == ("not_sent", "target_changed")
    assert not case.fake.dials


@pytest.mark.parametrize("mismatch", ["operation", "history", "missing", "NO_ANSWER", "BUSY"])
def test_checkup_needs_completed_call_and_matching_report(monkeypatch, mismatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", NUMBER)
    case = Inquiry()
    case.phone = case.provider(case.phone.service, checkup_only=True)
    action = case.action

    async def scenario():
        assert (await case.dial()).report == "pending"
        record = case.phone.service.calls[action.operation_id]
        case.fake.state = mismatch if mismatch in ("NO_ANSWER", "BUSY") else "COMPLETED"
        if mismatch != "missing":
            record.history_id = "different" if mismatch == "history" else "history"
            record.report = InquiryReport(
                operationId=uuid4() if mismatch == "operation" else action.operation_id,
                outcome="ANSWERED",
                alternatives=(case.scene.windows[0].start,),
                request_key="report",
            )
        evidence = CallEvidence.from_result(action, await case.phone.recover(action))
        assert evidence.dispatch == "sent" and evidence.report == "pending"
        assert evidence.answer == "unknown" and not evidence.alternatives
        assert len(case.fake.dials) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", [True, False], ids=["stopped", "expired"])
def test_last_contact_read_can_still_abort_dispatch(stop):
    case = Inquiry()

    async def contact(*args):
        if stop:
            case.stop.set()
        else:
            case.scene.clock = case.gate.send_before
        return case.contact

    case.scene.resources.resolve_contact.side_effect = contact

    async def scenario():
        assert (
            await case.phone.assess(case.scene.scope, case.scene.confirm.requirements)
        ).status == "unsupported"
        evidence = await case.dial()
        assert evidence.dispatch == "not_sent"
        assert evidence.reason == ("stopped" if stop else "expired")
        assert case.scene.resources.resolve_contact.await_count == 1
        assert not case.fake.dials

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "code,reason",
    [
        ("not_found", "target_changed"),
        ("revoked", "target_changed"),
        ("unavailable", "unsupported"),
        ("incomplete", "unsupported"),
    ],
)
def test_only_a_changed_source_is_told_as_a_changed_target(code, reason):
    case = Inquiry()
    case.scene.resources.resolve_contact.side_effect = ResourceReadError(code)
    evidence = asyncio.run(case.dial())
    assert (evidence.dispatch, evidence.reason) == ("not_sent", reason)
    assert not case.fake.dials


def test_lost_dial_receipt_does_not_grant_another_send():
    case = Inquiry()
    case.fake.timeout = True
    action = case.action

    async def scenario():
        assert (await case.dial()).dispatch == "unknown"
        assert not case.bind(action.model_copy(update={"operation_id": uuid4()}))
        with pytest.raises(ActionConflict):
            await case.phone.invoke(action, gate=case.gate)
        with pytest.raises(ActionConflict):
            await case.phone.recover(action.model_copy(update={"task_id": uuid4()}))
        events = list(case.fake.events)
        assert (
            CallEvidence.from_result(action, await case.phone.recover(action)).dispatch == "unknown"
        )
        assert len(case.fake.dials) == 1 and case.fake.events == events

    asyncio.run(scenario())


def test_failed_save_replays_only_report_then_recovers_after_restart(monkeypatch):
    case = Inquiry()
    action = case.action
    service = case.phone.service

    async def scenario():
        assert (await case.dial()).report == "pending"
        with pytest.raises(HTTPException, match="404"):
            service.owned(action.scope, action.operation_id)
        headers, _ = sample_report(str(action.operation_id))
        slot = case.scene.windows[0].start
        body = {
            "operationId": str(action.operation_id),
            "outcome": "ALTERNATIVE",
            "alternatives": [slot.isoformat()],
        }
        app = FastAPI()
        app.post("/kat/result")(service.receive)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:

            async def send(changes=None, extra=None):
                return (
                    await client.post(
                        "/kat/result", headers=headers | (extra or {}), json=body | (changes or {})
                    )
                ).status_code

            assert await send({"outcome": "CONFIRMED"}) == 400
            assert await send({"summary": "비공개"}) == 400
            assert await send({"alternatives": ["2030-04-12T09:00:00"]}) == 400
            assert await send(extra={"X-Zerocall-Call-Id": "other"}) == 404
            assert await send(extra={"X-Zerocall-Agent-Id": "99"}) == 404

            async def failed(*args, **kwargs):
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(type(service.store), "aput", failed)
                assert await send() == 503
                assert service.calls[action.operation_id].report is None
            assert await send() == 200
            assert await send() == 200
            assert await send(extra={"Idempotency-Key": "other"}) == 409
            assert await send({"outcome": "ANSWERED"}) == 409
        restarted = PhoneService(case.client)
        await restarted.restore(service.store)
        phone = case.provider(restarted)
        case.fake.state = "COMPLETED"
        first = len(case.fake.events)
        result = CallEvidence.from_result(action, await phone.recover(action))
        assert result.report == "final" and result.alternatives == (slot,)
        assert result.answer == "alternatives" and result.effect == "unknown"
        with pytest.raises(ResourceReadError):
            await phone.recover(action)
        case.scene.clock = case.gate.send_before + timedelta(days=1)
        with pytest.raises(ResourceReadError):
            await phone.recover(action)
        assert [method for method, _ in case.fake.events[first:]] == ["GET"]
        assert len(case.fake.dials) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(("stage", "dispatch"), [("setup", "not_sent"), ("contact", "unknown")])
def test_restart_tells_a_call_undialed_only_when_it_is_certain(monkeypatch, stage, dispatch):
    """발신 직전에 저장하는 값이 없으면 걸지 않은 것이다. 저장한 뒤에 멈췄으면 걸었는지 모른다."""
    case = Inquiry()
    reached = asyncio.Event()

    async def stuck(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    if stage == "setup":
        monkeypatch.setattr(case.client, "setup", stuck)
    else:
        case.scene.resources.resolve_contact.side_effect = stuck

    async def scenario():
        dialing = asyncio.create_task(case.dial())
        await asyncio.wait_for(reached.wait(), 5)
        dialing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dialing
        restarted = PhoneService(case.client)
        await restarted.restore(case.phone.service.store)
        result = await case.provider(restarted).recover(case.action)
        assert CallEvidence.from_result(case.action, result).dispatch == dispatch
        assert not case.fake.dials

    asyncio.run(scenario())


def test_cancellation_after_dispatch_preserves_the_receipt(monkeypatch):
    case = Inquiry()
    started, release = asyncio.Event(), asyncio.Event()
    send = case.client.make_phone_call

    async def paused(*args):
        receipt = await send(*args)
        started.set()
        await release.wait()
        return receipt

    monkeypatch.setattr(case.client, "make_phone_call", paused)

    async def scenario():
        dialing = asyncio.create_task(case.dial())
        await asyncio.wait_for(started.wait(), 5)
        dialing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await dialing
        await case.phone.service.drain()
        action = case.action
        assert CallEvidence.from_result(action, await case.phone.recover(action)).dispatch == "sent"
        assert len(case.fake.dials) == 1

    asyncio.run(scenario())


def test_delayed_history_id_and_changed_history_are_not_trusted(monkeypatch):
    case = Inquiry()
    action = case.action
    service = case.phone.service

    async def scenario():
        await case.dial()
        record = service.calls[action.operation_id]
        case.fake.state = "COMPLETED"
        actual = record.receipt
        record.receipt = actual.model_copy(update={"status": "COMPLETED", "callHistoryId": None})
        await service._save(record)
        with monkeypatch.context() as patch:
            patch.setattr("app.interaction.phone.MAX_CALLS", 1)
            with pytest.raises(HTTPException, match="429"):
                await service._add(
                    record.approval.model_copy(
                        update={"action": action.model_copy(update={"operation_id": uuid4()})}
                    )
                )
        assert (await case.phone.recover(action)).execution_confirmed
        assert record.receipt.callHistoryId == "history" and record.report is None
        case.scene.clock += timedelta(seconds=3)
        record.receipt = actual.model_copy(update={"callHistoryId": "different"})
        with pytest.raises(ResourceReadError):
            await case.phone.recover(action)
        assert record.receipt.callHistoryId == "different"
        assert len(case.fake.dials) == 1

    asyncio.run(scenario())


def test_daily_dial_limit_blocks_recheck_call(monkeypatch):
    monkeypatch.setenv("HEARTS_KAT_DAILY_CALLS", "0")
    case = Inquiry()

    async def scenario():
        evidence = await case.dial()
        assert evidence.dispatch == "not_sent" and evidence.reason == "denied"
        assert "발신 한도" in case.phone.service.calls[case.action.operation_id].error
        assert not case.fake.dials and not case.fake.events

    asyncio.run(scenario())


def test_signup_needs_a_listed_number_for_inquiries(monkeypatch):
    monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS", raising=False)
    case = Inquiry()
    case.phone.service.is_signup = lambda scope: scope == case.action.scope

    async def scenario():
        evidence = await case.dial()
        assert evidence.dispatch == "not_sent" and evidence.reason == "denied"
        assert not case.fake.dials

    asyncio.run(scenario())


def test_removing_pilot_number_between_review_and_dispatch_prevents_dial(monkeypatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", NUMBER)
    case = Inquiry()

    async def changed(*args):
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "")
        return case.contact

    case.scene.resources.resolve_contact.side_effect = changed

    async def scenario():
        result = await case.dial()
        assert result.dispatch == "not_sent"
        assert not case.fake.dials

    asyncio.run(scenario())
