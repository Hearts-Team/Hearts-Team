"""확정을 승인한 통화의 보고만 구조화해 받고, 같은 보고의 재전송과 다른 보고를 구별한다."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from app.contracts import Action, Approval, ApprovalStatus, TaskStatus, TimeWindow
from app.contracts.booking import CallEvidence
from app.contracts.operations import RecheckPolicy
from app.integration.connectors.kat import KatClient, KatSettings, Receipt
from app.interaction import phone as phone_module
from app.interaction.booking_phone import KatBookingPhone
from app.interaction.phone import ConfirmReport, InquiryState, PhoneService
from app.runtime.check_end import build_closed_check
from app.runtime.check_execution import _phone_phase
from app.runtime.check_results import left_undone, project_result
from mocks.check_fixtures import CheckExample
from tests.runtime.test_check_results import approved

from .test_phone import FakeKat, sample_report

NUMBER = "020000000"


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

        @app.post("/kat/result")
        async def receive(request: Request):
            return await self.service.receive(request)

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

    async def restart(self):
        """저장한 기록만 이어받은 새 서버로 바꾼다. 다음 보고부터 새 서버가 받는다."""
        service = PhoneService(self.client)
        await service.restore(self.service.store)
        self.service = service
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


def test_inquiry_times_in_another_zone_are_returned_but_stored_ones_still_load():
    async def scenario():
        asked = Confirmation(inquiry=True)
        elsewhere = asked.start.astimezone(UTC)
        async with asked.dialled() as (record, send):
            answer = {
                "operationId": str(asked.action.operation_id),
                "outcome": "ANSWERED",
                "alternatives": [asked.start.isoformat(), elsewhere.isoformat()],
            }
            # 상대가 말한 오전 11시를 11:00Z로 적으면 오후 8시로 안내하게 된다.
            assert await send(answer) == 400
            assert record.report is None
            assert await send(answer | {"alternatives": [asked.start.isoformat()]}) == 200
            # 이 검사가 없던 서버가 저장한 보고가 남아 있어도 서버는 켜져야 한다.
            record.report = record.report.model_copy(update={"alternatives": (elsewhere,)})
            await asked.service._save(record)
            assert (await asked.restored()).report.alternatives == (asked.start,)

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


ALTERNATIVE = {"outcome": "ALTERNATIVE", "alternatives": ["2030-04-13T10:00:00+09:00"]}


@pytest.mark.parametrize(
    "name,changes,outcome,phrase",
    [
        ("dental", {}, "CONFIRMED", "예약을 4월 12일 금요일 오전 9시로 옮겼어요."),
        ("checkup", {}, "CONFIRMED", "12월 31일 화요일 오전 9시로 예약을 확정했어요."),
        # 아래는 모두 확정했다는 보고지만 승인과 맞지 않는다. 성사됐다고 하지 않고 확인을 부탁한다.
        (
            "dental",
            {"start": "2030-04-20T09:00:00+09:00"},
            "UNKNOWN",
            "승인한 시간대를 벗어났어요.",
        ),
        (
            "dental",
            {"start": "2030-04-12T12:00:00+09:00"},
            "UNKNOWN",
            "승인한 시간대를 벗어났어요.",
        ),
        ("dental", {"start": "2030-04-12T11:45:00+09:00"}, "UNKNOWN", "승인한 조건과 달라요."),
        ("dental", {"end": "2030-04-12T10:00:00+09:00"}, "UNKNOWN", "승인한 조건과 달라요."),
        ("checkup", {"end": "2030-12-31T12:30:00+09:00"}, "UNKNOWN", "승인한 조건과 달라요."),
        ("dental", {"booking": "MISMATCHED"}, "UNKNOWN", "같은 대상인지 확인하지 못했어요."),
        ("dental", {"booking": "UNKNOWN"}, "UNKNOWN", "같은 대상인지 확인하지 못했어요."),
        ("checkup", {"booking": "UNKNOWN"}, "UNKNOWN", "같은 대상인지 확인하지 못했어요."),
        ("dental", {"start": ""}, "UNKNOWN", "확정된 예약 시각을 확인하지 못했어요."),
        ("dental", {"late": True}, "UNKNOWN", "기한 안에 확정됐는지 확인하지 못했어요."),
        ("dental", {"start": ""} | ALTERNATIVE, "ALTERNATIVE", "다른 시간을 제안받았어요."),
        ("dental", {"start": "", "outcome": "DECLINED"}, "DECLINED", "요청을 거절했어요."),
        ("dental", {"start": "", "outcome": "NEEDS_USER"}, "NEEDS_USER", "추가 확인이 필요해요."),
        ("dental", {"start": "", "outcome": "UNKNOWN"}, "UNKNOWN", "확인하지 못했어요."),
    ],
)
def test_only_a_matching_confirmation_is_told_as_done(name, changes, outcome, phrase):
    state, action = approved(name=name)
    case = Confirmation(name)
    case.action = action
    phone = KatBookingPhone(
        case.service,
        action.scope,
        case.scene.resources,
        inquiry_numbers=frozenset({NUMBER}),
        now=case.scene.now,
    )
    late = "late" in changes
    changes = {key: value for key, value in changes.items() if key != "late"}

    async def scenario():
        async with case.dialled() as (record, send):
            assert await send(case.body(**changes)) == 200
            if late:
                # 마감 정각은 기한 안이 아니다.
                record.received_at = case.scene.confirm.requirements.confirm_before
            # 통화가 끝났다고 확인하기 전에는 보고가 있어도 결과로 쓰지 않는다.
            waiting = CallEvidence.from_result(action, await phone.recover(action))
            assert waiting.report == "pending" and waiting.effect == "unknown"
            case.fake.state = "COMPLETED"
            case.scene.clock += timedelta(seconds=3)
            return CallEvidence.from_result(action, await phone.recover(action))

    evidence = asyncio.run(asyncio.wait_for(scenario(), 10))
    told = evidence.effect in ("rescheduled", "booked")
    assert told == (changes.get("outcome", "CONFIRMED") == "CONFIRMED")
    execution = state.execution
    called = execution.phone.model_copy(
        update={"evidence": evidence, "outcome": evidence.tool_outcome()}
    )
    window = evidence.confirmed_window(
        action, entered_at=called.entered_at, observed_at=called.observed_at
    )
    # 일정을 옮길 수 있는 근거는 확정됐고 전체 길이를 아는 경우에만 생긴다.
    assert bool(window) == (outcome == "CONFIRMED" and name == "dental")
    state.execution = execution.model_copy(update={"phone": called})
    booking = project_result(state, TaskStatus.COMPLETED).booking
    assert booking.outcome == outcome and phrase in booking.summary
    if told and outcome != "CONFIRMED":
        assert booking.summary.endswith("예약처에 확인해 주세요.")
        assert booking.confirmed_start is None and booking.calendar == "not_requested"
    assert not case.fake.dials


FIRST = {"outcome": "CONFIRMED"}
REFUSED = {"outcome": "DECLINED", "start": ""}
CONTACT = "예약처에 확인해 주세요."


@pytest.mark.parametrize(
    "first,later,status,phrase",
    [
        (FIRST, REFUSED, "COMPLETED", CONTACT),
        (FIRST, {"start": "2030-04-12T10:00:00+09:00"}, "COMPLETED", CONTACT),
        (REFUSED, FIRST, "COMPLETED", CONTACT),
        (REFUSED, {"start": ""} | ALTERNATIVE, "COMPLETED", "확인하지 못했어요."),
        # 통화가 끊겼어도 확정했다고 보고했으면 예약됐을 수 있다.
        (FIRST, None, "FAILED", CONTACT),
        (FIRST, None, "CANCELED", CONTACT),
        (FIRST, None, "NO_ANSWER", CONTACT),
        (REFUSED, None, "FAILED", "확인하지 못했어요."),
    ],
    ids=[
        "taken-back",
        "other-time",
        "confirmed-later",
        "never-confirmed",
        "failed",
        "canceled",
        "no-answer",
        "failed-unconfirmed",
    ],
)
def test_contradicting_or_cut_off_calls_are_never_told_as_done(first, later, status, phrase):
    state, action = approved()
    case = Confirmation()
    case.action = action

    async def scenario():
        async with case.dialled() as (record, send):
            assert await send(case.body(**first)) == 200
            kept = record.report
            if later:
                # 두 보고 사이와 결과를 읽기 전에 서버가 각각 다시 시작한다.
                await case.restart()
                assert await send(case.body(**later), **{"Idempotency-Key": "later"}) == 409
                assert await send(case.body(**first)) == 200
            record = await case.restart()
            assert record.report == kept
            case.fake.state = status
            phone = KatBookingPhone(
                case.service,
                action.scope,
                case.scene.resources,
                inquiry_numbers=frozenset({NUMBER}),
                now=case.scene.now,
            )
            return CallEvidence.from_result(action, await phone.recover(action))

    evidence = asyncio.run(asyncio.wait_for(scenario(), 10))
    assert evidence.report == "final" and evidence.start is None
    called = state.execution.phone.model_copy(
        update={"evidence": evidence, "outcome": evidence.tool_outcome()}
    )
    # 일정을 옮길 근거도 남기지 않는다.
    assert not evidence.confirmed_window(
        action, entered_at=called.entered_at, observed_at=called.observed_at
    )
    state.execution = state.execution.model_copy(update={"phone": called})
    result = project_result(state, TaskStatus.COMPLETED)
    assert result.booking.outcome == "UNKNOWN" and not result.resolve
    assert result.booking.summary.endswith(phrase)
    assert not case.fake.dials


@pytest.mark.parametrize(
    "status,reached",
    [("NO_ANSWER", False), ("BUSY", False), ("REJECTED", False), ("FAILED", True)],
)
@pytest.mark.parametrize(
    "name,inquiry,undone",
    [
        ("dental", False, "예약을 옮기지 못했어요."),
        ("checkup", False, "예약하지 못했어요."),
        ("dental", True, "가능한 시간을 묻지 못했어요."),
    ],
)
def test_unanswered_call_is_told_apart_from_a_cut_off_one(status, reached, name, inquiry, undone):
    state, action = approved(name=name, inquiry=inquiry)
    case = Confirmation(name, inquiry=inquiry)
    case.action = action
    phone = KatBookingPhone(
        case.service,
        action.scope,
        case.scene.resources,
        inquiry_numbers=frozenset({NUMBER}),
        now=case.scene.now,
    )

    async def scenario():
        async with case.dialled():
            case.fake.state = status
            return CallEvidence.from_result(action, await phone.recover(action))

    evidence = asyncio.run(asyncio.wait_for(scenario(), 10))
    assert evidence.report == ("pending" if reached else "final")
    called = state.execution.phone.model_copy(
        update={"evidence": evidence, "outcome": evidence.tool_outcome()}
    )
    state.execution = state.execution.model_copy(update={"phone": called})
    result = project_result(state, TaskStatus.COMPLETED)
    assert result.result.status == TaskStatus.FAILED and not result.resolve
    assert result.booking.outcome == "UNKNOWN" and result.booking.confirmed_start is None
    if reached:
        # 끊기기 전에 예약됐을 수 있다. 그대로라고 하지 않는다.
        assert result.booking.summary == "예약 처리 결과를 확인하지 못했어요."
    else:
        assert result.booking.summary == (
            f"상대가 전화를 받지 않았거나 통화 중이어서 {undone} "
            "자동으로 다시 걸지 않으니 필요하면 직접 연락해 주세요."
        )
    # 말하지 못한 예약만 다시 제안하고, 새로 승인한 전화에 자리를 내준다.
    phase = _phone_phase(action, called, evidence, called.observed_at)
    assert phase == ("unknown" if reached else "blocked")

    def released(**changes):
        state.execution = state.execution.model_copy(update=changes)
        until = state.execution.target_until
        closed = build_closed_check(
            state, TaskStatus.FAILED, None, view_version=1, expires_at=until
        )
        return left_undone(closed)

    assert released() != reached
    # 앞서 대안을 들은 통화가 있거나 사용자가 중지했으면 풀지 않는다.
    assert not released(history=(state.execution,))
    assert not released(history=(), cancelled=True)
    assert not case.fake.dials


def test_reported_answer_is_never_told_as_an_unreached_call():
    """답을 보고받았으면 말을 나눈 것이다. 통화 상태가 받지 않음이어도 묻지 못했다고 하지 않는다."""
    case = Confirmation(inquiry=True)
    phone = KatBookingPhone(
        case.service,
        case.action.scope,
        case.scene.resources,
        inquiry_numbers=frozenset({NUMBER}),
        now=case.scene.now,
    )
    answer = {
        "operationId": str(case.action.operation_id),
        "outcome": "ANSWERED",
        "alternatives": [case.start.isoformat()],
    }

    async def scenario():
        async with case.dialled() as (_, send):
            assert await send(answer) == 200
            case.fake.state = "NO_ANSWER"
            return CallEvidence.from_result(case.action, await phone.recover(case.action))

    evidence = asyncio.run(asyncio.wait_for(scenario(), 10))
    assert (evidence.report, evidence.effect) == ("pending", "unknown")


def test_contradiction_that_could_not_be_saved_is_asked_again(monkeypatch):
    case = Confirmation()

    async def scenario():
        async with case.dialled() as (record, send):
            assert await send(case.body()) == 200
            # 내용이 같으면 멱등 키가 달라도 말이 바뀐 것은 아니다.
            assert await send(case.body(), **{"Idempotency-Key": "other"}) == 409
            assert record.conflicting_outcome is None

            async def failed(*args, **kwargs):
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(type(case.service.store), "aput", failed)
                assert await send(case.body(**REFUSED)) == 503
            assert (await case.restored()).conflicting_outcome is None
            assert await send(case.body(**REFUSED)) == 409
            assert (await case.restored()).conflicting_outcome == "DECLINED"

    _run(scenario)


@pytest.mark.parametrize(
    "listed,contacts,supported",
    [
        ({NUMBER}, {NUMBER}, True),
        (set(), {NUMBER}, False),
        ({"020000001"}, {NUMBER}, False),
        # 원본에서 번호를 확인하지 못했으면 허용 목록이 있어도 확정하지 않는다.
        ({NUMBER}, set(), False),
    ],
    ids=["listed", "empty", "other", "no-contact"],
)
def test_confirm_is_supported_only_for_a_listed_number(listed, contacts, supported):
    case = Confirmation()
    case.client.settings = replace(case.client.settings, confirm_numbers=frozenset(listed))
    phone = KatBookingPhone(
        case.service,
        case.scene.scope,
        case.scene.resources,
        inquiry_numbers=frozenset(contacts),
        now=case.scene.now,
    )
    disclosing = case.scene.confirm.requirements
    req = disclosing.model_copy(update={"disclosure_fields": ()})

    async def scenario():
        support = await phone.assess(case.scene.scope, req)
        assert (support.status == "supported") == supported
        assert support.allows(req, case.scene.now()) == supported
        # 이름을 알려야 하는 확정은 시험 번호에도 지원하지 않는다.
        assert (await phone.assess(case.scene.scope, disclosing)).status == "unsupported"
        asked = case.scene.inquiry.requirements
        inquiry = await phone.assess(case.scene.scope, asked)
        assert inquiry.allows(asked, case.scene.now()) == bool(contacts)
        assert not inquiry.allows(req, case.scene.now())

    _run(scenario)
    assert not case.fake.events


def test_waiting_survives_a_store_failure_while_the_status_changes(monkeypatch, caplog):
    monkeypatch.setattr(phone_module, "POLL_SECONDS", 0.01)
    case = Confirmation()
    failures = []

    async def scenario():
        async with case.dialled() as (record, send):
            assert await send(case.body()) == 200
            store = type(case.service.store)
            put = store.aput

            async def flaky(*args, **kwargs):
                if len(failures) < 2:
                    failures.append(record.receipt.status)
                    raise TimeoutError("postgresql://비공개 주소")
                await put(*args, **kwargs)

            monkeypatch.setattr(store, "aput", flaky)
            case.fake.state = "COMPLETED"
            with pytest.raises(HTTPException) as failed:
                await case.service._refresh(record)
            # 저장하지 못한 상태로 통화가 끝났다고 하지 않고, 다음 조회에서 다시 저장한다.
            assert failed.value.status_code == 503 and record.receipt.status == "ACCEPTED"
            await case.service.wait_report(case.action.operation_id)
            assert (await case.restored()).receipt.status == "COMPLETED"

    _run(scenario)
    assert failures == ["COMPLETED", "COMPLETED"] and not case.fake.dials
    assert caplog.text.count("통화 상태 저장 실패 (TimeoutError)") == 2
    assert "postgresql" not in caplog.text


def test_waiting_continues_until_the_call_id_makes_the_report_readable(monkeypatch):
    monkeypatch.setattr(phone_module, "POLL_SECONDS", 0.01)
    case = Confirmation()
    status = case.client.get_call_status
    asked = []

    async def late_id(group, request_id):
        # 종료 상태가 먼저 오고 통화 기록 ID는 두 번 더 물은 뒤에 온다.
        asked.append(request_id)
        receipt = await status(group, request_id)
        done = len(asked) > 3
        return receipt.model_copy(
            update={"status": "COMPLETED", "callHistoryId": "history" if done else None}
        )

    monkeypatch.setattr(case.client, "get_call_status", late_id)

    async def scenario():
        async with case.dialled() as (record, send):
            record.receipt = record.receipt.model_copy(update={"callHistoryId": None})
            assert await send(case.body()) == 200
            await case.service.wait_report(case.action.operation_id)
            assert record.receipt.callHistoryId == record.history_id == "history"

    _run(scenario)
    assert not case.fake.dials


@pytest.mark.parametrize("ending", ["reported", "silent", "NO_ANSWER", "too-long", "gone"])
def test_waiting_for_the_report_only_reads_the_same_call(monkeypatch, ending):
    monkeypatch.setattr(phone_module, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(phone_module, "RESULT_GRACE_SECONDS", 0.05)
    case = Confirmation()

    async def scenario():
        async with case.dialled() as (record, send):
            waiting = asyncio.create_task(case.service.wait_report(case.action.operation_id))
            await asyncio.sleep(0.05)
            assert not waiting.done()
            if ending == "too-long":
                waiting.cancel()
                monkeypatch.setattr(phone_module, "CALL_WAIT_SECONDS", 0.05)
                with pytest.raises(TimeoutError):
                    await case.service.wait_report(case.action.operation_id)
                return
            if ending == "gone":
                case.service._discard(record)
                with pytest.raises(HTTPException, match="404"):
                    await waiting
                return await case.service.wait_report(case.action.operation_id)
            if ending == "reported":
                assert await send(case.body()) == 200
                await asyncio.sleep(0.03)
                # 보고를 받았어도 통화가 끝나기 전에는 돌아오지 않는다.
                assert not waiting.done()
            case.fake.state = "NO_ANSWER" if ending == "NO_ANSWER" else "COMPLETED"
            await waiting
            assert record.finished and bool(record.report) == (ending == "reported")
            assert record.inquiry.reads == 0

    _run(scenario)
    assert not case.fake.dials
    assert {method for method, _ in case.fake.events} == {"GET"}


@pytest.mark.parametrize(
    "own,told,status,supported",
    [
        (True, (), "IN_PROGRESS", True),
        (False, (), "IN_PROGRESS", False),
        (False, ("CONFIRMED",), "COMPLETED", False),
        (False, ("CONFIRMED",), "FAILED", False),
        (False, ("CONFIRMED",), "CANCELED", False),
        (False, ("UNKNOWN",), "COMPLETED", False),
        (False, ("DECLINED",), "COMPLETED", True),
        (False, ("DECLINED", "CONFIRMED"), "COMPLETED", False),
        (False, (), "NO_ANSWER", True),
        (False, (), "BUSY", True),
        (False, (), "REJECTED", True),
        # 끊기기 전에 예약됐을 수 있다. 연결되지 않은 전화와 다르다.
        (False, (), "FAILED", False),
        (False, (), "CANCELED", False),
    ],
)
def test_new_offer_cannot_confirm_what_an_earlier_call_may_have_booked(
    own, told, status, supported
):
    case = Confirmation()
    case.client.settings = replace(case.client.settings, confirm_numbers=frozenset({NUMBER}))
    phone = KatBookingPhone(
        case.service,
        case.scene.scope,
        case.scene.resources,
        inquiry_numbers=frozenset({NUMBER}),
        now=case.scene.now,
    )
    # 일정 글을 고쳐 다시 만든 제안은 같은 원본이어도 연락처 참조가 다르다.
    changes = {"disclosure_fields": ()} | ({} if own else {"contact_ref": "edited"})
    req = case.scene.confirm.requirements.model_copy(update=changes)
    asked = case.scene.inquiry.requirements.model_copy(update={"contact_ref": req.contact_ref})

    async def scenario():
        async with case.dialled() as (record, send):
            for outcome, expected in zip(told, (200, 409), strict=False):
                start = case.start.isoformat() if outcome == "CONFIRMED" else ""
                assert await send(case.body(outcome=outcome, start=start)) == expected
            record.receipt = record.receipt.model_copy(update={"status": status})
            scope = case.scene.scope
            assert ((await phone.assess(scope, req)).status == "supported") == supported
            assert phone.held_by(req, req.windows) == (None if supported else "same")
            assert (await phone.assess(scope, asked)).status == "supported"
            # 다른 예약이어도 그 전화가 잡았을 수 있는 시간은 겹쳐 확정하지 않는다.
            other = req.model_copy(update={"service_ref": "another-entry"})
            free = supported and not own
            assert ((await phone.assess(scope, other)).status == "supported") == free
            assert phone.held_by(other, other.windows) == (None if free else "other")
            week = timedelta(days=7)
            later = tuple(
                TimeWindow(start=window.start + week, end=window.end + week)
                for window in req.windows
            )
            apart = other.model_copy(update={"windows": later})
            assert (await phone.assess(scope, apart)).status == "supported"
            assert phone.held_by(apart, later) is None
            # 원래 시간만 묻는 번호에서는 앞선 전화를 까닭으로 들지 않는다.
            settings = replace(case.client.settings, confirm_numbers=frozenset())
            case.client.settings = settings
            assert phone.held_by(other, other.windows) is None

    _run(scenario)


@pytest.mark.parametrize("told_end", [False, True])
def test_another_booking_avoids_only_the_confirmed_slot(told_end):
    case = Confirmation("checkup")
    case.client.settings = replace(case.client.settings, confirm_numbers=frozenset({NUMBER}))

    def offered_to(scope):
        return KatBookingPhone(
            case.service,
            scope,
            case.scene.resources,
            inquiry_numbers=frozenset({NUMBER}),
            now=case.scene.now,
        )

    def wanted(start, end):
        hour = timedelta(hours=1)
        window = TimeWindow(start=case.start + start * hour, end=case.start + end * hour)
        return case.scene.confirm.requirements.model_copy(
            update={"disclosure_fields": (), "service_ref": "dental", "windows": (window,)}
        )

    async def scenario():
        scope = case.scene.scope
        opened, restored = offered_to(scope), offered_to(scope)
        assert (await opened.assess(scope, wanted(0, 0.5))).status == "supported"
        restored.restored = True
        async with case.dialled() as (record, send):
            end = (case.start + timedelta(hours=1)).isoformat() if told_end else ""
            assert await send(case.body(end=end)) == 200
            record.receipt = record.receipt.model_copy(update={"status": "COMPLETED"})
            for slot, free in (
                (wanted(0, 0.5), False),
                # 끝나는 시각을 듣지 못했으면 시작한 순간만 안다.
                (wanted(0.5, 2), not told_end),
                (wanted(1, 2), True),
            ):
                support = await offered_to(scope).assess(scope, slot)
                assert (support.status == "supported") == free
            # 먼저 보여 준 확정은 거두지 않는다. 서버가 재시작해 다시 읽은 화면도 같다.
            for phone in (opened, restored):
                support = await phone.assess(scope, wanted(0, 0.5))
                assert support.status == "supported"
            # 다른 사용자의 예약은 상관없다.
            stranger = scope.model_copy(update={"user_id": uuid4()})
            support = await offered_to(stranger).assess(stranger, wanted(0, 0.5))
            assert support.status == "supported"

            # 발신을 준비하는 동안에는 곧 걸 전화로 본다. 걸지 않고 끝났으면 자리를 돌려준다.
            record.agent = record.receipt = record.report = None
            async with record._lock:
                support = await offered_to(scope).assess(scope, wanted(0, 0.5))
                assert support.status == "unsupported"
            support = await offered_to(scope).assess(scope, wanted(0, 0.5))
            assert support.status == "supported"

    _run(scenario)
