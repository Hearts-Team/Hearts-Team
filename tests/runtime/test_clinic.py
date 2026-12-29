"""실제 문의 실행이 남긴 결과로 예약 확정과 일정 반영을 따로 승인한다. 외부 연결은 없다."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.contracts import Scope, TimeWindow
from app.contracts.agenda import AgendaWrite
from app.contracts.inbox import Command
from app.contracts.interfaces import ActionConflict
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda, AgendaConflict
from app.interaction import clinic
from app.playground import scope_for
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report
from tools.phone_lab.clinic import Clinic

from .api_helpers import issue, shared_client, wait_for_run
from .test_booking_inquiries import _connect_kat, _device, _notice, _outcome, _plan
from .test_booking_inquiries import live as live


class Journey:
    def __init__(self, client, scope, headers, saved, slot):
        self.client, self.scope, self.headers = client, scope, headers
        self.saved, self.slot, self.desk = saved, slot, Clinic()
        self.agenda = Agenda(client.app_state["storage"].store, scope)

    def request(self, scope=None, desk=True):
        state = self.client.app_state
        lab = SimpleNamespace(clinic=self.desk) if desk else None
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(journey_lab=lab)),
            state=SimpleNamespace(
                scope=scope or self.scope,
                storage=state["storage"],
                booking=state["booking"],
                checks=state["checks"],
                operations=state["operations"],
            ),
        )

    def cards(self, **kwargs):
        return self.client.portal.call(clinic.cards, self.request(**kwargs))

    def press(self, card, action):
        command = Command(request_id=uuid4(), target_id=card.id, action=action)
        self.client.portal.call(clinic.act, self.request(), command)

    def refused(self, card, action):
        with pytest.raises(HTTPException) as error:
            self.press(card, action)
        assert error.value.status_code == 409

    def events(self):
        now = datetime.now(UTC)
        period = {"start": now.isoformat(), "end": (now + timedelta(days=1)).isoformat()}
        response = self.client.get("/api/calendar/events", headers=self.headers, params=period)
        return {item["event_id"]: item for item in response.raise_for_status().json()}

    def put(self, body, event_id=None):
        return self.client.portal.call(
            self.agenda.put, event_id or uuid4(), AgendaWrite.model_validate(body)
        )


def _actions(card):
    return [button.action for button in card.actions]


def _start(value):
    return datetime.fromisoformat(value["window"]["start"])


@pytest.fixture
def journey(proxy, live, monkeypatch):
    """승인, 발신, 결과 보고까지 실제 경로로 마친 문의를 만든다."""
    _, kat = live
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)

    @contextmanager
    def run(*, deadline=False, answer=True):
        with shared_client(proxy) as client:
            _connect_kat(client, kat)
            name = uuid4().hex
            headers = {"X-API-Key": issue(client, name)["api_key"], BOOKING_HEADER: "2"}
            device = _device(client, headers)
            title = "건강검진" if deadline else "치과 진료"
            _, _, saved = _plan(client, headers, title, deadline=deadline, single=True)
            notice = _notice(device, title)
            received = client.post("/api/notifications", headers=headers, json=notice)
            (proposal,) = received.raise_for_status().json()["proposal_ids"]
            check = client.post(
                f"/api/proposals/{proposal}/check",
                headers=headers,
                json={"request_id": str(uuid4())},
            ).raise_for_status()
            path = "/api/runs/" + check.json()["run_id"]
            waiting = wait_for_run(client, path, "waiting_approval", headers=headers, timeout=20)
            approval = waiting["booking_state"]["current"]["approval"]
            decision = {
                "approval_id": approval["approval_id"],
                "approve": True,
                "option_id": "inquire_only",
            }
            client.post(path + "/decision", headers=headers, json=decision).raise_for_status()
            _outcome(client, path, headers, "UNKNOWN")
            kat.state = "COMPLETED"
            operation = kat.dials[-1]["inputs"]["operationId"]
            report = {
                "operationId": operation,
                "outcome": "ANSWERED" if answer else "DECLINED",
                "alternatives": [approval["allowed_windows"][0]["start"]] if answer else [],
            }
            client.post(
                "/kat/result", headers=sample_report(operation)[0], json=report
            ).raise_for_status()
            _outcome(client, path, headers, "ANSWERED" if answer else "DECLINED")
            slot = TimeWindow.model_validate(approval["allowed_windows"][0])
            yield Journey(client, scope_for("api", name), headers, saved, slot)

    return run


@pytest.mark.runtime_db
@pytest.mark.parametrize("deadline", [False, True])
def test_booking_and_calendar_need_separate_approvals(journey, deadline):
    with journey(deadline=deadline) as j:
        before = j.events()
        assert j.cards(desk=False) == []
        assert j.cards(scope=scope_for("api", uuid4().hex)) == []
        (offer,) = j.cards()
        assert _actions(offer) == ["clinic_book", "clinic_decline"]
        assert j.cards() == [offer]
        j.refused(offer, "clinic_calendar")

        j.press(offer, "clinic_book")
        j.refused(offer, "clinic_book")
        assert j.events() == before
        (confirmed,) = j.cards()
        assert _actions(confirmed) == ["clinic_calendar", "clinic_skip"]

        j.press(confirmed, "clinic_calendar")
        j.refused(confirmed, "clinic_calendar")
        (done,) = j.cards()
        assert not done.actions and "일정을" in done.message
        after = j.events()
        source = j.saved["event_id"]
        if deadline:
            (added,) = after.keys() - before.keys()
            assert {k: v for k, v in after.items() if k != added} == before
            assert _start(after[added]) == j.slot.start
            assert after[added]["title"] == j.saved["title"]
            assert after[added]["inquiry"] is None
        else:
            assert after.keys() == before.keys()
            assert {k: v for k, v in after.items() if k != source} == {
                k: v for k, v in before.items() if k != source
            }
            assert _start(after[source]) == j.slot.start
            same = ("title", "inquiry", "deadline")
            assert all(after[source][name] == before[source][name] for name in same)


@pytest.mark.runtime_db
def test_skipping_the_calendar_keeps_the_confirmed_booking(journey):
    with journey() as j:
        before = j.events()
        (offer,) = j.cards()
        j.press(offer, "clinic_book")
        (confirmed,) = j.cards()
        j.press(confirmed, "clinic_skip")
        j.refused(confirmed, "clinic_calendar")
        (done,) = j.cards()
        assert not done.actions and j.events() == before


@pytest.mark.runtime_db
def test_declining_the_offer_never_reaches_the_clinic(journey):
    with journey() as j:
        (offer,) = j.cards()
        j.press(offer, "clinic_decline")
        assert j.cards() == []
        j.refused(offer, "clinic_book")


@pytest.mark.runtime_db
def test_a_declined_inquiry_offers_nothing_to_book(journey):
    with journey(answer=False) as j:
        assert j.cards() == []


@pytest.mark.runtime_db
@pytest.mark.parametrize("change", ["collision", "revision", "deleted"])
@pytest.mark.parametrize("booked", [False, True])
def test_changed_calendar_blocks_the_old_button(journey, change, booked):
    with journey() as j:
        (card,) = j.cards()
        if booked:
            j.press(card, "clinic_book")
            (card,) = j.cards()
        source, revision = UUID(j.saved["event_id"]), UUID(j.saved["revision"])
        if change == "collision":
            j.put({"title": "새 회의", "window": j.slot})
        elif change == "revision":
            body = {k: v for k, v in j.saved.items() if k not in ("event_id", "revision")}
            j.put(body | {"title": "치과 재진", "expected_revision": revision}, source)
        else:
            j.client.portal.call(j.agenda.delete, source, revision)
        before = j.events()
        j.refused(card, "clinic_calendar" if booked else "clinic_book")

        async def write():
            await j.agenda.book(source, revision, j.slot, event_id=source, revision=uuid4())

        # 화면 검사를 지난 직후에 바뀐 경우도 저장 단계에서 막는다.
        with pytest.raises(AgendaConflict):
            j.client.portal.call(write)
        (blocked,) = j.cards()
        assert _actions(blocked) == ["clinic_skip" if booked else "clinic_decline"]
        j.press(blocked, _actions(blocked)[0])
        assert j.events() == before


@pytest.mark.runtime_db
@pytest.mark.parametrize("deadline", [False, True])
@pytest.mark.parametrize("written", [False, True])
def test_lost_calendar_response_is_resolved_from_the_saved_event(
    journey, monkeypatch, deadline, written
):
    with journey(deadline=deadline) as j:
        before = j.events()
        (offer,) = j.cards()
        j.press(offer, "clinic_book")
        (confirmed,) = j.cards()
        original = Agenda.book

        async def lost(self, *args, **kwargs):
            if written:
                await original(self, *args, **kwargs)
            raise ResourceReadError("unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(Agenda, "book", lost)
            j.press(confirmed, "clinic_calendar")
        (card,) = j.cards()
        if not written:
            assert _actions(card) == ["clinic_calendar"] and j.events() == before
            j.press(card, "clinic_calendar")
            (card,) = j.cards()
        assert not card.actions
        after = j.events()
        assert len(after) == len(before) + deadline
        assert sum("window" in e and bool(e["window"]) for e in after.values()) == 1 + (
            not deadline
        )


@pytest.mark.runtime_db
def test_lost_clinic_response_reads_the_receipt_and_never_books_again(journey, monkeypatch):
    with journey() as j:
        (offer,) = j.cards()
        calls = []
        original = j.desk.book

        async def lost(*args):
            calls.append(args)
            await original(*args)
            raise ResourceReadError("unavailable")

        monkeypatch.setattr(j.desk, "book", lost)
        j.press(offer, "clinic_book")
        (confirmed,) = j.cards()
        assert "clinic_calendar" in _actions(confirmed)
        # 예약처 기록이 없으면 일정을 바꾸거나 다시 예약하는 버튼을 만들지 않는다.
        j.desk.discard(j.scope)
        j.refused(confirmed, "clinic_calendar")
        (unknown,) = j.cards()
        assert not unknown.actions and len(calls) == 1


def test_clinic_keeps_owned_receipts_and_refuses_a_second_move():
    async def scenario():
        clock = datetime(2030, 4, 8, tzinfo=UTC)
        desk = Clinic(now=lambda: clock)
        owner = Scope(user_id=uuid4(), assistant_id=uuid4())
        start = clock + timedelta(hours=5)
        booking = clinic.Reservation(
            owner=owner,
            run_id=uuid4(),
            inquiry_id=uuid4(),
            clinic_ref="clinic",
            source_id=uuid4(),
            source_revision=uuid4(),
            window=TimeWindow(start=start, end=start + timedelta(minutes=30)),
        )
        key = uuid4()
        first = await desk.book(key, booking)
        assert first.status == "confirmed" and await desk.book(key, booking) == first
        with pytest.raises(ActionConflict):
            await desk.book(key, booking.model_copy(update={"run_id": uuid4()}))
        other = Scope(user_id=uuid4(), assistant_id=uuid4())
        assert await desk.receipt(other, key) is None
        later = TimeWindow(start=start + timedelta(hours=1), end=start + timedelta(hours=2))
        again = await desk.book(uuid4(), booking.model_copy(update={"window": later}))
        assert again.status == "declined"
        assert await desk.receipt(owner, key) == first
        clock += timedelta(hours=2)
        assert await desk.receipt(owner, key) is None

    asyncio.run(scenario())
