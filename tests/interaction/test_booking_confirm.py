"""확정을 승인한 통화의 보고만 구조화해 받고, 같은 보고의 재전송과 다른 보고를 구별한다."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.contracts import Action, Approval, ApprovalStatus
from app.contracts.operations import RecheckPolicy
from app.integration.connectors.kat import KatClient, KatSettings, Receipt
from app.interaction.phone import ConfirmReport, InquiryState, PhoneService
from mocks.check_fixtures import CheckExample

from .test_phone import FakeKat, sample_report


class Confirmation:
    """이미 접수된 확정 통화 한 건. 승인과 발신은 거치지 않는다."""

    def __init__(self, name="dental", *, inquiry=False):
        self.scene = CheckExample(name)
        self.fake = FakeKat()
        settings = KatSettings("fake", "https://example.org/kat/result", "z" * 40)
        self.client = KatClient(settings, transport=httpx.MockTransport(self.fake))
        self.service = PhoneService(self.client)
        call = self.scene.inquiry if inquiry else self.scene.confirm
        self.action = Action(
            operation_id=uuid4(),
            task_id=self.scene.task.task_id,
            scope=self.scene.scope,
            tool_name="propose_booking",
            arguments=call.model_dump(mode="json"),
        )
        # 승인한 마지막 구간의 첫 시각
        self.start = self.scene.windows[-1].start

    def body(self, **changes):
        return {
            "operationId": str(self.action.operation_id),
            "outcome": "CONFIRMED",
            "booking": "MATCHED",
            "start": self.start.isoformat(),
            "end": "",
            "alternatives": [],
        } | changes

    @asynccontextmanager
    async def dialled(self):
        record = await self.service._add(
            Approval(
                approval_id=uuid4(),
                action=self.action,
                status=ApprovalStatus.CONSUMED,
                expires_at=self.scene.dial_before,
            ),
            inquiry=InquiryState(
                recheck=RecheckPolicy(
                    available_until=self.scene.dial_before + timedelta(minutes=5),
                    min_interval_seconds=2,
                    max_attempts=150,
                )
            ),
        )
        record.group, record.agent = 1, 3
        record.receipt = Receipt(
            requestId=self.fake.request_id, status="ACCEPTED", callHistoryId="history"
        )
        await self.service._save(record)
        headers, _ = sample_report(str(self.action.operation_id))
        app = FastAPI()
        app.post("/kat/result")(self.service.receive)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as http:

            async def send(body, **extra):
                reply = await http.post("/kat/result", headers=headers | extra, json=body)
                return reply.status_code

            yield record, send

    async def restored(self):
        service = PhoneService(self.client)
        await service.restore(self.service.store)
        return service.calls[self.action.operation_id]


def _run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"start": "2030-04-20T09:00:00+09:00"},
        {"booking": "MISMATCHED"},
        {"start": ""},
        {"end": "2030-04-12T09:30:00+09:00"},
        {"outcome": "ALTERNATIVE", "start": "", "alternatives": ["2030-04-13T10:00:00+09:00"]},
        {"outcome": "DECLINED", "booking": "UNKNOWN", "start": ""},
    ],
    ids=["in-window", "outside", "wrong-booking", "no-time", "with-end", "alternative", "declined"],
)
def test_report_is_kept_as_told_and_survives_restart(changes):
    case = Confirmation()

    async def scenario():
        async with case.dialled() as (record, send):
            body = case.body(**changes)
            before = datetime.now().astimezone()
            assert await send(body) == 200
            kept = record.report
            assert isinstance(kept, ConfirmReport)
            for name in ("start", "end"):
                told = body[name]
                assert getattr(kept, name) == (datetime.fromisoformat(told) if told else None)
            assert (kept.outcome, kept.booking) == (body["outcome"], body["booking"])
            assert before <= record.received_at <= datetime.now().astimezone()
            received = record.received_at
            # 재전송은 받은 시각만 다르다. 같은 보고로 보고 처음 받은 시각을 유지한다.
            assert await send(body) == 200
            assert record.received_at == received
            assert await send(body, **{"Idempotency-Key": "other"}) == 409
            other = {"outcome": "UNKNOWN", "booking": "UNKNOWN", "start": "", "end": ""}
            assert await send(body | other | {"alternatives": []}) == 409
            again = await case.restored()
            assert again.report == kept and again.received_at == received
            assert not case.fake.events

    _run(scenario)


@pytest.mark.parametrize(
    "changes",
    [
        {"start": "2030-04-12T09:00:00"},
        {"start": "2030-04-12T00:00:00Z"},
        {"start": "2030-04-12"},
        {"start": "내일 오전 9시"},
        {"start": 1902182400},
        {"end": "2030-04-12T09:00:00+09:00"},
        {"start": "", "end": "2030-04-12T09:30:00+09:00"},
        {"alternatives": ["2030-04-13T10:00:00+09:00"]},
        {"outcome": "ALTERNATIVE", "alternatives": ["2030-04-13T10:00:00+09:00"]},
        {"outcome": "ALTERNATIVE", "start": ""},
        {"outcome": "ALTERNATIVE", "start": "", "alternatives": ["2030-04-13T01:00:00Z"]},
        {"outcome": "UNKNOWN"},
        {"outcome": "ANSWERED", "start": ""},
        {"booking": "same"},
        {"summary": "확정했습니다."},
    ],
)
def test_ambiguous_or_malformed_report_is_refused_and_can_be_sent_again(changes):
    case = Confirmation()

    async def scenario():
        async with case.dialled() as (record, send):
            assert await send(case.body(**changes)) == 400
            missing = case.body()
            del missing["booking"]
            assert await send(missing) == 400
            assert record.report is None and record.received_at is None
            # 저장한 것이 없으므로 고친 보고를 처음 보고로 받는다.
            assert await send(case.body()) == 200
            assert record.report.start == case.start

    _run(scenario)


def test_each_call_accepts_only_the_report_it_was_approved_for():
    async def scenario():
        asked = Confirmation(inquiry=True)
        slot = asked.start.isoformat()
        async with asked.dialled() as (record, send):
            answer = {
                "operationId": str(asked.action.operation_id),
                "outcome": "ANSWERED",
                "alternatives": [slot],
            }
            assert await send(asked.body()) == 400
            assert await send(answer | {"outcome": "CONFIRMED"}) == 400
            assert record.report is None
            assert await send(answer) == 200
            # 문의 통화에는 쓰지 않는 받은 시각을 남기지 않는다.
            assert record.received_at is None
            assert "received_at" not in record.model_dump(mode="json")
        confirming = Confirmation()
        async with confirming.dialled() as (record, send):
            operation = {"operationId": str(confirming.action.operation_id)}
            assert await send(answer | operation) == 400
            free = operation | {"outcome": "CONFIRMED", "summary": "확정했습니다."}
            assert await send(free) == 400
            assert record.report is None

    _run(scenario)


def test_lost_write_reply_keeps_the_first_report_and_its_time(monkeypatch):
    case = Confirmation()

    async def scenario():
        async with case.dialled() as (record, send):
            store = type(case.service.store)
            put = store.aput

            async def lost(*args, **kwargs):
                await put(*args, **kwargs)
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(store, "aput", lost)
                assert await send(case.body()) == 200
            assert record.report.start == case.start and record.received_at
            assert (await case.restored()).received_at == record.received_at

    _run(scenario)
