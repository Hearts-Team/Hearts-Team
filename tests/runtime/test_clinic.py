"""실제 문의 실행이 남긴 결과로 예약 확정과 일정 반영을 따로 승인한다. 외부 연결은 없다."""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import HTTPException
from psycopg.errors import ReadOnlySqlTransaction

from app.contracts import Scope, TimeWindow
from app.contracts.agenda import AgendaWrite
from app.contracts.inbox import Command
from app.contracts.interfaces import ActionConflict
from app.contracts.operations import ResourceReadError
from app.core.run_access import RunAccess, bind_access
from app.integration.agenda import Agenda, AgendaConflict
from app.interaction import clinic
from app.interaction.booking_partner import Binding, Partner
from app.playground import scope_for
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report
from tools.phone_lab.clinic import Clinic

from .api_helpers import issue, shared_client, wait_for_run
from .test_booking_inquiries import _connect_kat, _device, _korean, _notice, _outcome, _plan
from .test_booking_inquiries import live as live


class Journey:
    def __init__(self, client, scope, headers, saved, slot, *, key_id):
        self.client, self.scope, self.headers = client, scope, headers
        self.access = RunAccess(key_id=UUID(key_id), scope=scope)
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

    def call_clinic(self, handler, *args):
        # 직접 호출일 때만 HTTP 미들웨어가 설정하는 최초 문의 자격을 연결한다.
        with bind_access(self.access, self.client.app.state.verify_access):
            return self.client.portal.call(handler, *args)

    def cards(self, **kwargs):
        return self.call_clinic(clinic.cards, self.request(**kwargs))

    def press(self, card, action):
        command = Command(request_id=uuid4(), target_id=card.id, action=action)
        self.call_clinic(clinic.act, self.request(), command)

    def refused(self, card, action):
        with pytest.raises(HTTPException) as error:
            self.press(card, action)
        assert error.value.status_code == 409

    def events(self):
        now = datetime.now(UTC)
        period = {"start": now.isoformat(), "end": (now + timedelta(days=10)).isoformat()}
        response = self.client.get("/api/calendar/events", headers=self.headers, params=period)
        return {item["event_id"]: item for item in response.raise_for_status().json()}

    async def edit(self, change):
        """캘린더 API와 같은 저장 경로다. 제안함의 소유자 잠금은 거치지 않는다."""
        source, revision = UUID(self.saved["event_id"]), UUID(self.saved["revision"])
        if change == "collision":
            await self.agenda.put(uuid4(), AgendaWrite(title="새 회의", window=self.slot))
        elif change == "revision":
            body = {k: v for k, v in self.saved.items() if k not in ("event_id", "revision")}
            body |= {"title": "치과 재진", "expected_revision": revision}
            await self.agenda.put(source, AgendaWrite.model_validate(body))
        else:
            await self.agenda.delete(source, revision)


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
    def run(*, deadline=False, answer=True, example=False, subject=None):
        with shared_client(proxy) as client:
            _connect_kat(client, kat)
            name = uuid4().hex
            issued = issue(client, name)
            headers = {"X-API-Key": issued["api_key"], BOOKING_HEADER: "2"}
            device = _device(client, headers)
            title = subject or ("건강검진" if deadline else "치과 진료")
            title = "치과 예약" if example and not deadline else title
            if example:
                seoul = ZoneInfo("Asia/Seoul")
                tomorrow = (datetime.now(seoul) + timedelta(days=1)).replace(
                    second=0, microsecond=0
                )
                at = (
                    tomorrow.replace(hour=23, minute=59)
                    if deadline
                    else tomorrow.replace(hour=15, minute=0)
                )
                thursday = tomorrow + timedelta(days=(3 - tomorrow.weekday()) % 7 or 7)
                windows = (
                    [tomorrow.replace(hour=10, minute=30)]
                    if deadline
                    else [
                        thursday.replace(hour=14, minute=0),
                        (thursday + timedelta(days=1)).replace(hour=11, minute=0),
                    ]
                )

                def period(start):
                    return dict(
                        start=start.isoformat(), end=(start + timedelta(minutes=30)).isoformat()
                    )

                def save(**fields):
                    return (
                        client.put(
                            "/api/calendar/events/" + str(uuid4()), headers=headers, json=fields
                        )
                        .raise_for_status()
                        .json()
                    )

                if not deadline:
                    save(title="팀 회의", window=period(at))
                when = dict(deadline=at.isoformat()) if deadline else dict(window=period(at))
                saved = save(
                    title=title,
                    inquiry=dict(
                        destination="시험 공방",
                        phone_number="020000000",
                        windows=[period(w) for w in windows],
                    ),
                    **when,
                )
                label = "건강검진 마감" if deadline else title
                notice = dict(
                    _notice(device, f"{label} {at:%Y-%m-%d %H:%M}"), source="hearts-ios-v1.messages"
                )
            else:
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
            assert not kat.dials
            if example:
                assert [
                    datetime.fromisoformat(row["start"]) for row in approval["allowed_windows"]
                ] == windows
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
                "alternatives": [_korean(approval["allowed_windows"][-1]["start"])]
                if answer
                else [],
            }
            client.post(
                "/kat/result", headers=sample_report(operation)[0], json=report
            ).raise_for_status()
            _outcome(client, path, headers, "ANSWERED" if answer else "DECLINED")
            slot = TimeWindow.model_validate(approval["allowed_windows"][-1])
            assert len(kat.dials) == 1
            yield Journey(client, scope_for("api", name), headers, saved, slot, key_id=issued["id"])

    return run


@pytest.mark.runtime_db
@pytest.mark.parametrize("deadline", [False, True])
def test_booking_and_calendar_need_separate_approvals(journey, deadline):
    with journey(deadline=deadline) as j:
        before = j.events()
        assert j.client.portal.call(clinic.cards, j.request()) == []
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
        if deadline:
            assert not confirmed.actions and "확정" in confirmed.title
            j.refused(confirmed, "clinic_calendar")
            assert j.events() == before
            return
        assert _actions(confirmed) == ["clinic_calendar", "clinic_skip"]

        j.press(confirmed, "clinic_calendar")
        j.refused(confirmed, "clinic_calendar")
        (done,) = j.cards()
        assert not done.actions and "일정을" in done.message
        after = j.events()
        source = j.saved["event_id"]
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
        j.client.portal.call(j.edit, change)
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
@pytest.mark.parametrize("change", ["collision", "revision", "deleted"])
def test_calendar_edit_during_the_claim_stops_the_booking(journey, monkeypatch, change):
    with journey() as j:
        (offer,) = j.cards()
        operations = j.client.app_state["operations"]
        claim, book = operations.try_claim, AsyncMock(wraps=j.desk.book)
        monkeypatch.setattr(j.desk, "book", book)

        async def edited(action):
            claimed = await claim(action)
            await j.edit(change)
            return claimed

        with monkeypatch.context() as patch:
            patch.setattr(operations, "try_claim", edited)
            j.press(offer, "clinic_book")
        book.assert_not_awaited()
        (unsent,) = j.cards()
        assert not unsent.actions and "요청하지 않았어요" in unsent.title
        # 선점한 시도는 남는다. 이전 버튼으로 다시 보내거나 다른 선택으로 바꾸지 않는다.
        j.refused(offer, "clinic_book")
        j.refused(offer, "clinic_decline")
        book.assert_not_awaited()


@pytest.mark.runtime_db
def test_store_failure_asks_to_try_again_without_losing_the_offer(journey, monkeypatch):
    class Broken:
        @asynccontextmanager
        async def connection(self):
            raise ReadOnlySqlTransaction("postgresql://비공개 주소")
            yield

    with journey() as j:
        (offer,) = j.cards()
        with monkeypatch.context() as patch:
            patch.setattr(j.client.app_state["operations"], "pool", Broken())
            with pytest.raises(HTTPException) as error:
                j.cards()
        assert error.value.status_code == 503 and "postgresql" not in error.value.detail
        assert j.cards() == [offer]


@pytest.mark.runtime_db
def test_server_without_the_store_never_books_or_hides_the_clinic(journey, monkeypatch):
    with journey() as j:
        (offer,) = j.cards()
        monkeypatch.setattr(j.desk, "book", book := AsyncMock())
        with monkeypatch.context() as patch:
            patch.setitem(j.client.app_state, "operations", None)
            for attempt in (j.cards, lambda: j.press(offer, "clinic_book")):
                with pytest.raises(HTTPException) as error:
                    attempt()
                assert error.value.status_code == 503
            # 예약처가 없는 공용 서버의 제안함은 그대로 열린다.
            assert j.cards(desk=False) == []
        book.assert_not_awaited()
        assert j.cards() == [offer]


@pytest.mark.runtime_db
def test_calendar_writers_wait_until_the_clinic_answers(journey, monkeypatch):
    with journey() as j:
        (offer,) = j.cards()
        pool, book, writers = j.agenda.pool, j.desk.book, []

        async def answer(*args):
            # 남은 연결을 모두 잠금 대기에 쓴다. 잠금 안에서 연결을 더 요구하면 서로 막힌다.
            writers.extend(asyncio.create_task(j.edit("collision")) for _ in range(pool.max_size))
            done, _ = await asyncio.wait(writers, timeout=0.2)
            assert not done and pool.get_stats()["requests_waiting"]
            return await book(*args)

        async def finish():
            await asyncio.gather(*writers)

        monkeypatch.setattr(j.desk, "book", answer)
        j.press(offer, "clinic_book")
        j.client.portal.call(finish)
        # 예약은 확정됐다. 뒤늦게 겹친 일정은 별도 승인인 일정 반영만 막는다.
        (blocked,) = j.cards()
        assert _actions(blocked) == ["clinic_skip"]


@pytest.mark.runtime_db
@pytest.mark.parametrize("sent", [False, True])
def test_lost_calendar_lock_keeps_what_really_happened(journey, monkeypatch, sent):
    with journey() as j:
        (offer,) = j.cards()
        original, book = Agenda.locked_context, AsyncMock(wraps=j.desk.book)
        monkeypatch.setattr(j.desk, "book", book)

        @asynccontextmanager
        async def lost(self, *args):
            if sent:
                async with original(self, *args) as held:
                    yield held
            raise ResourceReadError("unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(Agenda, "locked_context", lost)
            j.press(offer, "clinic_book")
        j.refused(offer, "clinic_book")
        assert book.await_count == sent
        (card,) = j.cards()
        assert ("clinic_calendar" in _actions(card)) == sent
        # 예약처 기록이 없어져도 확정된 결과와 보내지 않은 시도를 모르는 결과로 바꾸지 않는다.
        j.desk.discard(j.scope)
        assert j.cards() == ([] if sent else [card])
        j.client.portal.call(j.edit, "collision")


@pytest.mark.runtime_db
@pytest.mark.parametrize("deadline", [False, True])
@pytest.mark.parametrize("written", [False, True])
def test_lost_calendar_response_is_resolved_from_the_saved_event(
    journey, monkeypatch, deadline, written
):
    # 검진 마감에는 추가 버튼 자체가 없다. 일정 추가의 응답 유실은 일반 수업으로 계속 검사한다.
    with journey(deadline=deadline, subject="도예 수업" if deadline else None) as j:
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


@pytest.mark.runtime_db
@pytest.mark.parametrize("case", ["move", "new", "changed", "lost", "write_failed"])
def test_partner_through_public_inbox(journey, monkeypatch, case):
    deadline = case == "new"
    with journey(deadline=deadline, example=case in {"new", "move"}) as j:
        before = j.events()
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "020000000")
        original = j.saved.get("window")
        event = (
            {}
            if deadline
            else {
                "id": "dental001",
                "etag": "v1",
                "summary": "치과 진료",
                "start": {"dateTime": original["start"]},
                "end": {"dateTime": original["end"]},
            }
        )
        meeting = dict(event, id="meeting002", summary="발표 준비")
        unchanged = meeting.copy()
        writes, proofs = [], {}
        b = Binding(
            owner=j.scope,
            source_id=j.saved["event_id"],
            source_revision=j.saved["revision"],
            destination="시험 공방",
            number="020000000",
            origin="https://partner.invalid",
            token="fictional-token-0001",
            clinic="test",
            name="가상인물",
            birthday="2000-01-02" if deadline else None,
            original_reservation=None if deadline else "res01",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            google=None
            if deadline
            else dict(account_id=uuid4(), event_id="dental001", etag="v1", token="example"),
        )

        async def exchange(req):
            if req.url.host == "partner.invalid":
                op = req.url.path.split("/")[-1]
                if req.method == "PUT":
                    assert req.headers["Idempotency-Key"] == op and op not in proofs
                    body = json.loads(req.content)
                    assert set(body["person"]) == (
                        {"name", "date_of_birth"} if deadline else {"name"}
                    )
                    assert TimeWindow.model_validate(body["window"]) == j.slot
                    assert body.get("original_reservation") == b.original_reservation
                    writes.append("reservation")
                    proofs[op] = dict(
                        operation_id=op,
                        receipt_id=str(uuid4()),
                        clinic=b.clinic,
                        window=body["window"],
                        recorded_at=datetime.now(UTC).isoformat(),
                        terms=body["terms"],
                        status="confirmed",
                    )
                    if case == "lost":
                        raise httpx.ReadTimeout("lost reply")
                return httpx.Response(200, json=proofs[op])
            assert not deadline and req.url.host == "www.googleapis.com"
            if req.url.path.endswith("/events"):
                assert req.method == "GET"
                start = datetime.fromisoformat(req.url.params["timeMin"])
                return httpx.Response(
                    200, json={"items": [event, meeting] if start != j.slot.start else []}
                )
            assert req.url.path.endswith("/dental001")
            if req.method == "PUT":
                assert req.headers["If-Match"] == "v1"
                writes.append("calendar")
                if case == "write_failed":
                    return httpx.Response(412)
                event.update(json.loads(req.content))
                event["etag"] = "v2"
            return httpx.Response(200, json=event)

        http = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
        monkeypatch.setitem(j.client.app_state, "booking_partner", Partner(b, http))
        url = "/api/runs/inbox"

        def page():
            return j.client.get(url, headers=j.headers).raise_for_status().json()["cards"]

        def select(key):
            cards = page()
            assert any(a["action"] == key for c in cards for a in c["actions"]), [
                card["title"] for card in cards
            ]
            card = next(c for c in cards if any(a["action"] == key for a in c["actions"]))
            request = dict(action=key, target_id=card["id"], request_id=str(uuid4()))
            for _ in range(2):
                result = j.client.post(url + "/actions", headers=j.headers, json=request)
                assert result.status_code == 200, result.text
                assert "가상인물" not in result.text and "2000-01-02" not in result.text

        assert not writes
        original_request = j.request(desk=False)
        original_request.state.booking_partner = j.client.app_state["booking_partner"]
        (trial,) = j.call_clinic(clinic.cards, original_request)
        assert _actions(trial) == ["clinic_book", "clinic_decline"], trial.title
        select("clinic_book")
        assert writes == ["reservation"]
        if deadline:
            assert "clinic_calendar" not in str(page()) and "확정" in str(page())
        elif case == "changed":
            event["etag"] = "new"
            assert "clinic_calendar" not in str(page()) and "변경 보류" in str(page())
            assert writes == ["reservation"]
        else:
            select("clinic_calendar")
            assert writes == ["reservation", "calendar"]
            if case == "write_failed":
                assert "미확인" in str(page()) and event["etag"] == "v1"
            else:
                assert "변경을 확인" in str(page())
                assert datetime.fromisoformat(event["start"]["dateTime"]) == j.slot.start
            assert meeting == unchanged
        assert j.events() == before
        j.client.portal.call(http.aclose)
