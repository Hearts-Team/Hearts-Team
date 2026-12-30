"""기억으로 만든 제안. 모두 가상 자료이고 모델과 네트워크는 부르지 않는다."""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.contracts import Memory, NotificationFacts, Proposal, Scope, TimeWindow
from app.contracts.agenda import AgendaEntry, AgendaWrite, Inquiry
from app.contracts.proactivity import ConflictRef, ProposalSource
from app.core import gateway
from app.core.bedrock_limiter import verify_evidence
from app.core.quota import QuotaSubject
from app.core.usage import active_usage
from app.integration.agenda import Agenda
from app.integration.notice_times import SEOUL
from app.integration.venues import NAMESPACE as VENUES
from app.integration.venues import Book, FixtureRequest
from app.integration.widget_store import owner_key
from app.interaction import booking
from app.main import create_app
from app.memory.evidence import MemoryInput
from app.memory.store import MemoryStore
from app.playground import scope_for
from app.proactivity.memory_proposals import (
    NAMESPACE,
    Draft,
    Item,
    MemoryProposals,
    ProposalChoice,
    ProposalClosed,
    ProposalNotFound,
    ProposalRecord,
)
from app.proactivity.store import ProposalRecord as BookingRecord
from app.proactivity.store import StoredProposal
from app.runtime.checkpoint import memory_storage

from .api_helpers import (
    HOST,
    issue,
    local_client,
    shared_client,
    shared_proxy,
    wait_for_run,
    web,
)
from .openai_helpers import call, message, response
from .run_helpers import until
from .test_booking_inquiries import _device, _notice
from .test_booking_inquiries import live as live
from .test_notice_proposals import judges, offered, put_event, reads, soon, spoken, submit

# 서울 시각으로 2030년 4월 8일 월요일 12시
NOW = datetime(2030, 4, 8, 3, tzinfo=UTC)
PATH = "/runs/proposals"
OFFER = "금요일 저녁 모임 자리가 있는지 전화로 물어볼까요?"
REQUEST = "4월 12일 금요일 저녁 7시에 두 명 자리가 있는지 가상 식당에 전화로 확인해 줘."
NONE = ProposalChoice(kind="none", memories=[], schedule=[], message="", request="", last_day=None)


def offer(memories, schedule=(), **fields):
    values = {"message": OFFER, "request": REQUEST, "last_day": None} | fields
    return ProposalChoice(
        kind="propose", memories=list(memories), schedule=list(schedule), **values
    )


def new_scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


def said(text, **fields):
    return Memory(text=text, source="chat:1", **{"about_user": True} | fields)


def appointment(title, start):
    window = TimeWindow(start=start, end=start + timedelta(hours=1))
    return AgendaEntry(event_id=uuid4(), revision=uuid4(), title=title, window=window)


def booked(subject, *, starts=None, deadline=None, clash=None, entry=None, hold=None):
    """예약 제안 하나. clash는 겹친 일정, entry는 문의처를 등록해 연결한 일정이다."""
    event = uuid4()
    kind = "schedule_conflict" if starts else "deadline_approaching"
    source = ProposalSource(
        event_id=event,
        resource_id=str(entry.event_id if entry else event),
        revision=str(entry.revision if entry else event),
        source="notification",
        occurred_at=NOW,
        facts=NotificationFacts(subject=subject, starts_at=starts, deadline=deadline),
    )
    conflict = clash and ConflictRef(
        account_id=uuid4(), event_id=str(clash.event_id), revision=str(clash.revision)
    )
    proposal = Proposal(
        proposal_id=uuid4(), kind=kind, message="가상 제안", expires_at=starts or deadline
    )
    saved = StoredProposal(proposal, event, conflict, deadline, None)
    return BookingRecord(saved, problem_id=uuid4(), source=source, starts_at=starts, hold=hold)


class Model:
    """정해 둔 답을 차례로 돌려주고 받은 요청을 남긴다. 답이 없으면 제안하지 않는다."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent = []
        self.usage = []
        self.ready = asyncio.Event()
        self.ready.set()

    def with_structured_output(self, schema):
        assert schema is ProposalChoice
        return self

    async def ainvoke(self, messages, **options):
        await verify_evidence()  # transmission이 SDK 호출 직전에 하는 확인
        self.sent.append(messages[-1].text)
        self.usage.append(active_usage.get())
        await self.ready.wait()
        answer = self.answers.pop(0) if self.answers else NONE
        if isinstance(answer, Exception):
            raise answer
        return answer


class Lab:
    """한 소유자의 제안 서비스. 시각과 일정은 시험에서 직접 바꾼다."""

    def __init__(self, service, model, scope):
        self.service = service
        self.model = model
        self.scope = scope
        self.storage = service.storage
        self.memories = MemoryStore(self.storage.store, scope)
        self.now = NOW
        self.events = []
        service.clock = lambda: self.now

        async def schedule(scope, period):
            return list(self.events)

        service._schedule = schedule

    async def remember(self, *memories):
        for memory in memories:
            await self.memories.remember(uuid4(), [memory])

    async def key(self, text):
        return next(k for k, m in (await self.memories.load()).items() if m.text == text)

    async def rewrite(self, text, new):
        """같은 키의 글만 바꾼다."""
        await self.storage.store.aput(
            self.memories.namespace, await self.key(text), new.model_dump(mode="json"), ttl=None
        )

    async def read(self, **keys):
        return await self.service.read(self.scope, **keys)

    async def finished(self):
        await asyncio.gather(*self.service._checks.values())
        return (await self.read()).items

    async def check(self, **keys):
        """확인 하나를 시작해 끝까지 기다린다."""
        assert (await self.read(**keys)).checking
        return await self.finished()

    def stored(self):
        row = self.storage.store.get(NAMESPACE, owner_key(self.scope))
        return json.dumps(row.value, ensure_ascii=False)

    async def erased(self):
        await until(lambda: OFFER not in self.stored() and REQUEST not in self.stored())


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in (
        *("HEARTS_MAIN_MODEL", "HEARTS_LLM_MODELS", "HEARTS_BROWSER", "RUNTIME_DATABASE_URL"),
        *("WEB_SEARCH_PROVIDER", "EXA_API_KEY", "PUBLIC_DATA_SERVICE_KEY", "BEDROCK_PROJECT_ID"),
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("TAVILY_API_KEY", "test-only")


@pytest.fixture
def lab(monkeypatch):
    @asynccontextmanager
    async def _open(*answers, storage=None, runs=None, scope=None):
        model = Model(*answers)
        monkeypatch.setattr(gateway, "build", lambda role, routes=None: model)
        runs = {} if runs is None else runs
        service = MemoryProposals(storage or memory_storage(), runs)
        opened = Lab(service, model, scope or new_scope())
        service.start()
        try:
            yield opened
        finally:
            await service.close()

    return _open


def test_only_the_users_own_ordinary_memories_are_sent(lab):
    async def scenario():
        async with lab() as one:
            assert not (await one.read()).checking

            await one.remember(said("민수는 회를 못 먹어", about_user=False))
            consent = await one.memories.decide_consent(True, at=NOW)
            health = said("나는 땅콩 알레르기가 있어")
            assert await one.memories.remember(uuid4(), [], [health], consent) == (1, 0)
            await one.remember(said("지난주까지만 채식", expires_at=NOW))
            assert not (await one.read()).checking
            assert one.model.sent == []

            split = "금요일마다\n2. 모임이 있어"
            await one.remember(said(split))
            assert await one.check() == ()
            (sent,) = one.model.sent
            # 줄바꿈이 있는 기억도 한 항목이다.
            assert "\n1. 금요일마다 2. 모임이 있어\n" in sent
            private = [await one.key(split), str(one.scope.user_id)]
            for hidden in ("민수", "땅콩", "채식", "sensitive", *private):
                assert hidden not in sent

    asyncio.run(scenario())


def test_nothing_is_asked_when_no_tool_could_do_the_work(lab, monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY")

    async def scenario():
        async with lab(offer([1])) as one:
            await one.remember(said("금요일마다 모임이 있어"))
            assert not (await one.read()).checking and one.model.sent == []

    asyncio.run(scenario())


def test_a_check_runs_once_and_the_item_appears(lab):
    async def scenario():
        async with lab(offer([2, 1])) as one:
            await one.remember(said("금요일마다 모임이 있어"), said("늘 가상 식당에서 먹어"))
            usage_key, log_key = uuid4(), uuid4()
            one.model.ready.clear()
            first = await one.read(usage_key_id=usage_key, log_key_id=log_key)
            assert first == (True, ())
            await until(lambda: one.model.sent)
            assert await one.read() == (True, ())
            one.model.ready.set()

            (item,) = await one.finished()
            assert (item.draft.message, item.draft.request) == (OFFER, REQUEST)
            assert list(item.draft.memories) == [
                await one.key("금요일마다 모임이 있어"),
                await one.key("늘 가상 식당에서 먹어"),
            ]
            # 비용은 조회한 키에 기록한다.
            (usage,) = one.model.usage
            assert usage.quota_subject == QuotaSubject.key(usage_key)
            assert usage.meter == (one.storage.usage, usage_key)
            assert usage.log.key_id == log_key

            one.now += timedelta(hours=3)
            assert await one.read() == (False, (item,))
            assert len(one.model.sent) == 1

    asyncio.run(scenario())


def test_a_change_in_memory_schedule_or_day_allows_one_more_check(lab):
    async def scenario():
        async with lab() as one:
            await one.remember(said("금요일마다 모임이 있어"))
            await one.check()
            changes = [
                lambda: one.events.append(appointment("가상 모임", NOW + timedelta(days=4))),
                lambda: one.events.clear(),
                lambda: setattr(one, "now", NOW + timedelta(days=1)),
            ]
            for number, change in enumerate(changes, 2):
                one.now += timedelta(hours=1)
                assert not (await one.read()).checking
                change()
                await one.check()
                assert len(one.model.sent) == number
            assert "가상 모임" in one.model.sent[1] and "가상 모임" not in one.model.sent[2]

    asyncio.run(scenario())


def test_checks_without_own_ledger_keep_the_interval_and_daily_limit(lab):
    async def scenario():
        async with lab() as one:
            other = one.scope.model_copy(update={"account_id": uuid4()})
            await Book(one.storage, other).seed(FixtureRequest(request_id=uuid4()), NOW)
            for number in range(24):
                await one.remember(said(f"가상 습관 {number}"))
                if number:
                    one.now += timedelta(seconds=59)
                    assert not (await one.read()).checking
                    one.now += timedelta(seconds=1)
                await one.check()
            assert len(one.model.sent) == 24

            await one.remember(said("하나 더"))
            assert await one.service.page(one.scope) == ((False, ()), None)
            one.now += timedelta(hours=1)
            assert not (await one.read()).checking
            # 서울의 다음 날에는 다시 확인한다.
            one.now = datetime(2030, 4, 8, 14, 59, 59, tzinfo=UTC)
            assert not (await one.read()).checking
            one.now += timedelta(seconds=1)
            await one.check()
            assert len(one.model.sent) == 25
            assert json.loads(one.stored())["count"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("chat_only, seconds", [(False, 1), (True, 60)])
def test_only_an_active_venue_ledger_lifts_the_daily_check_limit(lab, chat_only, seconds):
    async def scenario():
        async with lab(NONE, offer([1])) as one:
            await one.remember(said("아침에는 산책을 좋아해"))
            await one.service._save(ProposalRecord(scope=one.scope, day=NOW.date(), count=24))
            assert await one.service.page(one.scope) == ((False, ()), None)

            book = Book(one.storage, one.scope)
            await book.seed(FixtureRequest(request_id=uuid4(), chat_only=chat_only), NOW)
            # 25번째 검토에서도 모델이 보류하면 제안은 없다.
            key = uuid4()
            assert await one.check(usage_key_id=key) == ()
            assert one.model.usage[0].quota_subject == QuotaSubject.key(key)
            assert json.loads(one.stored())["count"] == 25
            one.now += timedelta(seconds=seconds)
            assert await one.read() == (False, ())
            assert len(one.model.sent) == 1

            await one.remember(said("주말에는 조용한 곳이 좋아"))
            (item,) = await one.check()
            assert item.draft.message == OFFER
            assert len(one.model.sent) == 2
            assert json.loads(one.stored())["count"] == 26

            await one.remember(said("산책 후에 책을 읽어"))
            one.now += timedelta(seconds=seconds - 1)
            assert await one.service.page(one.scope) == ((False, (item,)), 1)
            await one.storage.store.adelete(VENUES, book.key)
            one.now += timedelta(minutes=1)
            assert await one.service.page(one.scope) == ((False, ()), None)
            assert len(one.model.sent) == 2

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_expired_venue_ledger_cannot_lift_the_limit_before_cleanup(reopen, lab):
    async def scenario():
        async with reopen() as storage, lab(storage=storage) as one:
            book = Book(storage, one.scope)
            await book.seed(FixtureRequest(request_id=uuid4()), NOW)
            await one.remember(said("아침에 책 읽는 걸 좋아해"))
            await one.service._save(ProposalRecord(scope=one.scope, day=NOW.date(), count=24))
            async with storage.store.conn.connection() as conn:
                result = await conn.execute(
                    "UPDATE store SET expires_at=now() WHERE prefix=%s AND key=%s",
                    (VENUES[0], book.key),
                )
                assert result.rowcount == 1
            assert await one.service.page(one.scope) == ((False, ()), None)
            assert not one.model.sent

    asyncio.run(scenario())


@pytest.mark.parametrize("venue", [False, True])
def test_a_failed_check_waits_ten_minutes_without_logging_the_words(lab, caplog, venue):
    async def scenario():
        async with lab(RuntimeError("금요일마다 모임이 있어"), offer([1])) as one:
            if venue:
                await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            await one.remember(said("금요일마다 모임이 있어"))
            assert await one.check() == ()
            one.now += timedelta(minutes=9, seconds=59)
            assert await one.service.page(one.scope) == ((False, ()), 1 if venue else None)
            one.now += timedelta(seconds=1)
            assert len(await one.check()) == 1

    asyncio.run(scenario())
    assert "제안 확인 실패" in caplog.text and "모임" not in caplog.text


@pytest.mark.parametrize("venue", [False, True])
def test_a_check_cut_off_by_a_restart_counts_as_failed(lab, venue):
    async def scenario():
        async with lab(offer([1])) as one:
            if venue:
                await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
                await one.service._save(ProposalRecord(scope=one.scope, day=NOW.date(), count=24))
            await one.remember(said("금요일마다 모임이 있어"))
            one.model.ready.clear()
            assert (await one.read()).checking
            await until(lambda: one.model.sent)
        async with lab(offer([1]), storage=one.storage, scope=one.scope) as again:
            assert not (await again.read()).checking
            again.now += timedelta(minutes=9, seconds=59)
            assert not (await again.read()).checking
            again.now += timedelta(seconds=1)
            assert len(await again.check()) == 1

    asyncio.run(scenario())


def test_a_memory_deleted_during_the_check_is_not_used(lab):
    async def scenario():
        async with lab(offer([1, 2]), offer([1])) as one:
            await one.remember(said("금요일마다 모임이 있어"), said("늘 가상 식당에서 먹어"))
            one.model.ready.clear()
            assert (await one.read()).checking
            await until(lambda: one.model.sent)
            await one.memories.forget([await one.key("금요일마다 모임이 있어")])
            one.model.ready.set()
            assert await one.finished() == ()
            assert OFFER not in one.stored()

            # 장애가 아니므로 남은 기억으로 1분 뒤에 다시 확인한다.
            one.now += timedelta(seconds=60)
            (item,) = await one.check()
            assert "금요일마다" not in one.model.sent[1]
            assert list(item.draft.memories) == [await one.key("늘 가상 식당에서 먹어")]

    asyncio.run(scenario())


def test_an_appointment_deleted_before_sending_is_not_sent(lab):
    async def scenario():
        async with lab(offer([1], [1]), offer([1], [2])) as one:
            gone = appointment("지운 모임", NOW + timedelta(days=2))
            kept = appointment("가상 모임", NOW + timedelta(days=3))
            await one.remember(said("금요일마다 모임이 있어"))
            reads = [[gone, kept], [kept]]

            async def schedule(scope, period):
                return reads.pop(0) if len(reads) > 1 else reads[0]

            one.service._schedule = schedule
            # 첫 답의 1번은 지운 일정이라 버린다. 남은 일정의 번호는 바뀌지 않는다.
            assert await one.check() == ()
            assert "지운 모임" not in one.model.sent[0]
            assert "\n2. 2030-04-11 목요일 12:00 가상 모임" in one.model.sent[0]

    asyncio.run(scenario())


@pytest.mark.parametrize("lost", ["memory", "appointment"])
def test_what_is_deleted_during_the_last_check_is_not_sent(lab, monkeypatch, lost):
    async def scenario():
        async with lab() as one:
            await one.remember(said("지운 습관이 있어"), said("금요일마다 모임이 있어"))
            gone = appointment("지운 모임", NOW + timedelta(days=2))
            one.events = [gone]
            verify, reads = MemoryInput.verify, 0

            async def schedule(scope, period):
                nonlocal reads
                reads += 1
                found = list(one.events)
                # 목록과 요청을 만든 뒤 세 번째 조회가 보내기 직전의 확인이다.
                if lost == "memory" and reads == 3:
                    await one.memories.forget([await one.key("지운 습관이 있어")])
                    one.storage.evidence_changed(one.scope)
                return found

            async def verified(self):
                await verify(self)
                if lost == "appointment" and one.events:
                    one.events.clear()
                    one.storage.evidence_changed(one.scope)

            one.service._schedule = schedule
            monkeypatch.setattr(MemoryInput, "verify", verified)
            await one.check()
            (sent,) = one.model.sent
            assert ("지운 습관" in sent) == (lost == "appointment")
            assert ("지운 모임" in sent) == (lost == "memory")
            assert "금요일마다 모임이 있어" in sent

    asyncio.run(scenario())


def test_an_appointment_changed_during_the_answer_drops_it(lab):
    async def scenario():
        async with lab(offer([1]), offer([1], [1])) as one:
            plan = appointment("가상 모임", NOW + timedelta(days=2))
            one.events = [plan]
            await one.remember(said("금요일마다 모임이 있어"))
            one.model.ready.clear()
            assert (await one.read()).checking
            await until(lambda: one.model.sent)
            one.events = [plan.model_copy(update={"revision": uuid4(), "title": "옮긴 모임"})]
            one.model.ready.set()
            assert await one.finished() == ()
            one.now += timedelta(seconds=60)
            assert len(await one.check()) == 1
            assert "옮긴 모임" in one.model.sent[1]

    asyncio.run(scenario())


def test_what_booking_proposals_handle_is_not_offered_again(lab):
    async def scenario():
        async with lab(offer([1], [1])) as one:
            at, tonight = NOW + timedelta(days=2), NOW.replace(hour=14, minute=59)
            clinic = appointment("스케일링", at)
            meeting = appointment("팀 회의", at - timedelta(minutes=30))
            # 예약 제안은 겹친 일정을 하나만 적는다. 예약 전에 끝난 일정은 겹치지 않는다.
            second = appointment("가상 면접", at - timedelta(minutes=10))
            before = appointment("아침 운동", at - timedelta(hours=1))
            linked = appointment("도예 수업", at + timedelta(days=1))
            ids = {"event_id": uuid4(), "revision": uuid4()}
            checkup = AgendaEntry(title="건강검진", deadline=tonight, **ids)
            # 마감 시각이 같아도 다른 일이면 그대로 제안한다.
            essay = AgendaEntry(title="과제 제출", deadline=tonight, **ids | {"event_id": uuid4()})
            asked = appointment("미용실", at + timedelta(days=2))
            inquiry = Inquiry(
                destination="가상 미용실", phone_number="020000000", windows=(asked.window,)
            )
            asked = asked.model_copy(update={"inquiry": inquiry})
            one.events += [clinic, meeting, second, linked, checkup, asked, essay, before]
            one.service.booked = lambda owner: [
                booked("치과 예약", starts=at, clash=meeting),
                booked("수업", starts=at + timedelta(days=3), entry=linked),
                booked("건강검진 마감", deadline=tonight - timedelta(hours=5)),
            ]
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            (sent,) = one.model.sent
            assert sent.endswith(
                "일정:\n1. 2030-04-08 월요일 23:59 마감 과제 제출\n2. 2030-04-10 수요일 11:00 아침 운동"
            )
            for title in ("스케일링", "팀 회의", "가상 면접", "도예 수업", "건강검진", "미용실"):
                assert title not in sent
            assert list(item.draft.schedule) == [str(essay.event_id)]
            assert (await one.read()).items == (item,)

    asyncio.run(scenario())


def test_an_all_day_entry_with_another_name_is_not_the_booking(lab):
    """생신 날에 치과 문자가 와도 생신 제안은 남는다. 종일로 적어 둔 치과는 그 예약이다."""

    async def scenario():
        async with lab(offer([1], [1])) as one:
            at = NOW + timedelta(days=2)
            midnight = at.astimezone(SEOUL).replace(hour=0, minute=0)
            day = TimeWindow(start=midnight, end=midnight + timedelta(days=1))
            birthday = appointment("엄마 생신", at).model_copy(update={"window": day})
            clinic = appointment("치과", at).model_copy(update={"window": day})
            one.events += [birthday, clinic]
            one.service.booked = lambda owner: [booked("치과", starts=at)]
            await one.remember(said("엄마는 한식을 좋아하셔"))
            (item,) = await one.check()
            (sent,) = one.model.sent
            assert "엄마 생신" in sent and "치과" not in sent
            assert list(item.draft.schedule) == [str(birthday.event_id)]
            assert (await one.read()).items == (item,)

    asyncio.run(scenario())


@pytest.mark.parametrize("when", ["offered", "asking"])
def test_an_offer_is_refused_once_a_booking_proposal_handles_it(lab, when):
    async def scenario():
        async with lab(offer([1], [1])) as one:
            clinic = appointment("치과 예약", NOW + timedelta(days=2))
            one.events.append(clinic)
            handled = [booked("치과 예약", starts=clinic.window.start)]
            await one.remember(said("금요일마다 모임이 있어"))
            if when == "asking":
                one.model.ready.clear()
                assert (await one.read()).checking
                await until(lambda: one.model.sent)
                one.service.booked = lambda owner: handled
                one.model.ready.set()
                assert await one.finished() == ()
                return
            (item,) = await one.check()
            # 조회하지 않고 바로 수락해도 실행하지 않는다.
            one.service.booked = lambda owner: handled
            with pytest.raises(ProposalClosed):
                await one.service.accept(one.scope, item.proposal_id, pytest.fail)
            assert OFFER not in one.stored() and REQUEST not in one.stored()

    asyncio.run(scenario())


def test_an_offer_returns_when_nobody_answers_the_booking_proposal(lab):
    """예약 제안에 양보했을 뿐 아직 돕지 못한 일이다."""

    async def scenario():
        async with lab(offer([1], [1]), offer([1], [1])) as one:
            clinic = appointment("치과 예약", NOW + timedelta(days=2))
            one.events.append(clinic)
            await one.remember(said("금요일마다 모임이 있어"))
            await one.check()
            one.service.booked = lambda owner: [booked("치과 예약", starts=clinic.window.start)]
            assert (await one.read()).items == ()
            assert OFFER not in one.stored() and REQUEST not in one.stored()

            # 그사이 조회하지 않아 기억과 일정이 처음 확인한 그대로여도 다시 확인한다.
            one.service.booked = lambda owner: []
            one.now += timedelta(hours=1)
            (item,) = await one.check()
            assert list(item.draft.schedule) == [str(clinic.event_id)]
            assert len(one.model.sent) == 2 and "치과 예약" in one.model.sent[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["dismissed", "dismissed late", "accepted"])
def test_an_answered_offer_does_not_return_after_the_booking_proposal(lab, end):
    async def scenario():
        async with lab(offer([1], [1]), offer([1], [1])) as one:
            clinic = appointment("치과 예약", NOW + timedelta(days=2))
            one.events.append(clinic)
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            if end == "dismissed":
                await one.service.dismiss(one.scope, item.proposal_id)
            elif end == "accepted":

                async def start(request):
                    return uuid4()

                await one.service.accept(one.scope, item.proposal_id, start)
            one.service.booked = lambda owner: [booked("치과 예약", starts=clinic.window.start)]
            assert (await one.read()).items == ()
            if end == "dismissed late":
                # 목록에서 이미 빠졌지만 화면에 남아 있던 제안을 거절했다.
                await one.service.dismiss(one.scope, item.proposal_id)

            one.service.booked = lambda owner: []
            await one.remember(said("조용한 자리가 좋아"))
            one.now += timedelta(hours=1)
            assert await one.check() == ()
            assert len(one.model.sent) == 2 and "치과 예약" in one.model.sent[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("hold", [None, "accepted"])
@pytest.mark.parametrize("edit", ["meeting", "no meeting", "clinic"])
def test_a_booking_proposal_hidden_by_an_edit_no_longer_handles_the_clash(lab, edit, hold):
    """근거로 삼은 일정을 고치면 앱에서 예약 제안이 사라진다. 맡긴 제안은 전화했을 수 있다."""

    async def scenario():
        async with lab(offer([1], [1])) as one:
            at = NOW + timedelta(days=2)
            clinic = appointment("치과 예약", at)
            meeting = appointment("팀 회의", at - timedelta(minutes=30))
            linked = clinic if edit == "clinic" else None
            record = booked("치과 예약", starts=at, clash=meeting, entry=linked, hold=hold)
            one.service.booked = lambda owner: [record]
            if edit == "clinic":
                clinic = clinic.model_copy(update={"revision": uuid4()})
            meeting = meeting.model_copy(update={"revision": uuid4()} if edit == "meeting" else {})
            one.events += [clinic] if edit == "no meeting" else [clinic, meeting]
            await one.remember(said("금요일마다 모임이 있어"))
            items = await one.check()
            (sent,) = one.model.sent
            assert len(items) == (0 if hold else 1)
            for entry in one.events:
                assert (entry.title in sent) == (hold is None)

    asyncio.run(scenario())


def test_an_unreadable_booking_store_is_not_an_empty_one(lab):
    def broken(owner):
        raise ConnectionError

    async def scenario():
        async with lab(offer([1], [1])) as one:
            one.events.append(appointment("가상 모임", NOW + timedelta(days=2)))
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            one.service.booked = broken
            with pytest.raises(ConnectionError):
                await one.read()
            with pytest.raises(ConnectionError):
                await one.service.accept(one.scope, item.proposal_id, pytest.fail)
            # 닫지는 않았으므로 다시 읽을 수 있으면 그대로 보여 준다.
            one.service.booked = lambda owner: []
            assert (await one.read()).items == (item,)

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["dismissed", "accepted", "closed"])
def test_an_ended_item_never_returns_for_the_same_evidence(lab, end):
    async def scenario():
        answers = [offer([1, 2]), offer([2]), offer([1, 2]), offer([1, 3])]
        async with lab(*answers) as one:
            await one.remember(said("금요일마다 모임이 있어"), said("늘 가상 식당에서 먹어"))
            (item,) = await one.check()
            if end == "dismissed":
                await one.service.dismiss(one.scope, item.proposal_id)
            elif end == "accepted":
                run_id = uuid4()

                async def start(request):
                    return run_id

                assert await one.service.accept(one.scope, item.proposal_id, start) == run_id
            else:
                await one.rewrite("늘 가상 식당에서 먹어", said("요즘은 집에서 먹어"))
            assert (await one.read()).items == ()
            await one.erased()

            for text in ("조용한 자리가 좋아", "일찍 자는 편이야"):
                await one.remember(said(text))
                one.now += timedelta(seconds=60)
                assert await one.check() == ()
            # 새 근거가 더해진 일은 제안할 수 있다.
            await one.remember(said("걸어가는 게 좋아"))
            one.now += timedelta(seconds=60)
            (new,) = await one.check()
            assert new.proposal_id != item.proposal_id
            assert len(one.model.sent) == 4

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["deleted", "rewritten", "expired"])
def test_losing_the_evidence_erases_the_text_without_a_read(lab, change):
    async def scenario():
        async with lab(offer([1])) as one:
            until_then = NOW + timedelta(milliseconds=100)
            text = "이번 주는 가상 식당에서 먹어"
            await one.remember(said(text, expires_at=until_then if change == "expired" else None))
            await one.check()
            assert OFFER in one.stored() and REQUEST in one.stored()

            if change == "deleted":
                await one.memories.forget([await one.key(text)])
                one.storage.evidence_changed(one.scope)
            elif change == "rewritten":
                await one.rewrite(text, said("이번 주는 집에서 먹어"))
                one.storage.evidence_changed(one.scope)
            else:
                one.now = until_then
            await one.erased()

    asyncio.run(scenario())


def test_a_change_nobody_announced_is_caught_on_read_and_accept(lab):
    async def start(request):
        pytest.fail("근거가 바뀐 부탁은 실행하지 않는다.")

    async def scenario():
        async with lab(offer([1], [1]), offer([1, 2])) as one:
            plan = appointment("가상 모임", NOW + timedelta(days=2))
            one.events = [plan]
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            one.events = [plan.model_copy(update={"revision": uuid4()})]
            with pytest.raises(ProposalClosed):
                await one.service.accept(one.scope, item.proposal_id, start)
            await one.erased()

            await one.remember(said("늘 가상 식당에서 먹어"))
            one.now += timedelta(seconds=60)
            (item,) = await one.check()
            await one.memories.forget([await one.key("늘 가상 식당에서 먹어")])
            assert (await one.read()).items == ()
            await one.erased()

    asyncio.run(scenario())


def test_simultaneous_accepts_start_one_run(lab):
    async def scenario():
        async with lab(offer([1])) as one:
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            started = []

            async def start(request):
                await asyncio.sleep(0)
                started.append(request)
                return UUID(int=len(started))

            accept = one.service.accept
            ids = await asyncio.gather(
                *(accept(one.scope, item.proposal_id, start) for _ in range(3))
            )
            assert set(ids) == {UUID(int=1)} and started == [REQUEST]

    asyncio.run(scenario())


def test_a_run_started_before_a_lost_save_is_found_again(lab, monkeypatch):
    async def scenario():
        runs = {}
        async with lab(offer([1]), runs=runs) as one:
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            run_id = uuid4()

            async def start(request):
                assert not runs
                runs[run_id] = SimpleNamespace(
                    id=run_id,
                    request_id=item.proposal_id,
                    accepted=True,
                    task=SimpleNamespace(scope=one.scope),
                )
                return run_id

            save = one.service._save

            async def lost(record):
                if runs:
                    raise ConnectionError
                await save(record)

            with monkeypatch.context() as patch:
                patch.setattr(one.service, "_save", lost)
                with pytest.raises(ConnectionError):
                    await one.service.accept(one.scope, item.proposal_id, start)
            assert OFFER in one.stored()
        # 서버를 다시 시작하면 조회가 없어도 글을 지우고 같은 실행을 돌려준다.
        async with lab(storage=one.storage, runs=runs, scope=one.scope) as again:
            await again.erased()
            assert await again.service.accept(again.scope, item.proposal_id, start) == run_id

    asyncio.run(scenario())


@pytest.mark.parametrize("demo", [False, True])
def test_an_accept_that_was_never_confirmed_does_not_run_again(lab, monkeypatch, demo):
    async def scenario():
        async with lab(NONE if demo else offer([1])) as one:
            if demo:
                await one.remember(preference())
                one.events = [appointment("외출", NOW + timedelta(hours=1))]
                await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            else:
                await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            save, started = one.service._save, []

            async def lost(record):
                if started:
                    raise ConnectionError
                await save(record)

            async def start(request):
                started.append(request)
                return uuid4()

            with monkeypatch.context() as patch:
                patch.setattr(one.service, "_save", lost)
                with pytest.raises(ConnectionError):
                    await one.service.accept(one.scope, item.proposal_id, start)
        # 그 실행은 이미 끝나 기록이 지워졌다.
        async with lab(storage=one.storage, scope=one.scope) as again:
            again.events = one.events
            await again.erased()
            with pytest.raises(ProposalClosed):
                await again.service.accept(again.scope, item.proposal_id, start)
            assert await again.read() == (False, ())
            assert not again.model.sent and started == [item.draft.request]

    asyncio.run(scenario())


def test_a_request_that_could_not_start_stays_open(lab):
    async def scenario():
        async with lab(offer([1])) as one:
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            run_id = uuid4()

            async def full(request):
                raise RuntimeError

            async def start(request):
                return run_id

            with pytest.raises(RuntimeError):
                await one.service.accept(one.scope, item.proposal_id, full)
            assert (await one.read()).items == (item,)
            assert await one.service.accept(one.scope, item.proposal_id, start) == run_id
            await one.erased()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "draft",
    [
        offer([1], request="비밀번호 hunter22로 로그인해 줘."),
        offer([1], message="카드 4111 1111 1111 1111로 결제할까요?"),
        offer([2]),
        offer([0, 1]),
        offer([]),
        offer([1], [1]),
        offer([1], message=" "),
        offer([1], request="가" * 1001),
        offer([1], last_day=date(2030, 4, 7)),
    ],
)
def test_a_draft_that_breaks_a_rule_is_dropped(lab, draft):
    async def scenario():
        async with lab(draft) as one:
            await one.remember(said("금요일마다 모임이 있어"))
            assert await one.check() == ()
            assert not json.loads(one.stored())["items"]
            one.now += timedelta(hours=1)
            assert not (await one.read()).checking

    asyncio.run(scenario())


SEOUL_MIDNIGHT = datetime(2030, 4, 9, 15, tzinfo=UTC)  # 4월 9일이 끝나는 때


@pytest.mark.parametrize(
    ("fields", "expires"),
    [
        ({}, NOW + timedelta(days=7)),
        ({"schedule": [1]}, NOW + timedelta(days=2)),
        ({"last_day": date(2030, 4, 9)}, SEOUL_MIDNIGHT),
        ({"last_day": date.max}, NOW + timedelta(days=7)),
        ({"memories": [1, 2]}, NOW + timedelta(days=1)),
        ({"memories": [1, 2], "schedule": [1], "last_day": date(2030, 4, 8)}, None),
    ],
)
def test_an_item_ends_at_the_earliest_limit(lab, fields, expires):
    async def scenario():
        async with lab(offer(**{"memories": [1]} | fields)) as one:
            one.events = [
                appointment("이미 시작한 모임", NOW),
                appointment("가상 모임", NOW + timedelta(days=2)),
            ]
            await one.remember(
                said("금요일마다 모임이 있어"),
                said("내일까지는 채식", expires_at=NOW + timedelta(days=1)),
            )
            (item,) = await one.check()
            # 이미 시작한 일정은 근거로 고를 수 없다.
            assert "이미 시작한" not in one.model.sent[0]
            limit = expires or SEOUL_MIDNIGHT - timedelta(days=1)
            assert item.draft.expires_at == limit

            one.now = limit - timedelta(seconds=1)
            assert (await one.read()).items == (item,)
            one.now = limit
            assert (await one.read()).items == ()
            await one.erased()

    asyncio.run(scenario())


def test_items_are_listed_oldest_first_and_stop_at_three(lab):
    async def scenario():
        async with lab(*(offer([number]) for number in range(1, 5))) as one:
            made = []
            for number in range(3):
                await one.remember(said(f"가상 습관 {number}"))
                one.now += timedelta(seconds=60)
                items = await one.check()
                made.append(items[-1].proposal_id)
                assert [item.proposal_id for item in items] == made

            await one.remember(said("하나 더"))
            one.now += timedelta(seconds=60)
            assert not (await one.read()).checking
            await one.service.dismiss(one.scope, made[0])
            page = await one.read()
            assert [item.proposal_id for item in page.items] == made[1:] and page.checking

    asyncio.run(scenario())

    # 만든 시각이 같으면 저장한 순서와 관계없이 ID 순서다.
    draft = Draft(
        message=OFFER, request=REQUEST, created_at=NOW, expires_at=NOW, memories={}, schedule={}
    )
    later = draft.model_copy(update={"created_at": NOW + timedelta(seconds=1)})
    items = [
        Item(proposal_id=UUID(int=number), changed_at=NOW, evidence=(), draft=body)
        for number, body in ((1, later), (3, draft), (2, draft))
    ]
    record = ProposalRecord(scope=new_scope(), items=items)
    assert [item.proposal_id.int for item in record.open] == [2, 3, 1]


def test_another_owner_can_neither_see_nor_answer(lab):
    async def start(request):
        pytest.fail("다른 소유자의 제안은 실행하지 않는다.")

    async def scenario():
        async with lab(offer([1])) as one:
            await one.remember(said("금요일마다 모임이 있어"))
            (item,) = await one.check()
            others = [
                new_scope(),
                one.scope.model_copy(update={"assistant_id": uuid4()}),
                one.scope.model_copy(update={"account_id": uuid4()}),
            ]
            for other in others:
                assert await one.service.read(other) == (False, ())
                with pytest.raises(ProposalNotFound):
                    await one.service.accept(other, item.proposal_id, start)
                with pytest.raises(ProposalNotFound):
                    await one.service.dismiss(other, item.proposal_id)
            assert (await one.read()).items == (item,)

    asyncio.run(scenario())


def remember(client, owner, *memories):
    async def save():
        store = MemoryStore(client.app_state["storage"].store, owner)
        for memory in memories:
            await store.remember(uuid4(), [memory])

    client.portal.call(save)


def proposals(client, path=PATH, **kwargs):
    """확인이 끝날 때까지 앱처럼 다시 조회한다."""
    deadline = time.monotonic() + 5
    while (page := client.get(path, **kwargs).raise_for_status().json())["checking"]:
        assert time.monotonic() < deadline, "제안 확인 대기 시간 초과"
        time.sleep(0.01)
    return page["items"]


def drafted(*memories, schedule=()):
    values = offer(memories, schedule).model_dump(mode="json")
    return response(call("ProposalChoice", **values))


@pytest.fixture
def replies(api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    return api


ME = scope_for("local", "local")


def test_accepting_twice_runs_once_and_learns_nothing(replies):
    sent, responses = replies
    responses.extend([drafted(1), response(message("확인했습니다."))])
    with local_client() as client:
        remember(client, ME, said("금요일마다 모임이 있어"))
        assert client.get(PATH).json() == {"checking": True, "items": []}
        (item,) = proposals(client)
        (memory,) = client.get("/runs/memory").json()["items"]
        assert (item["message"], item["request"]) == (OFFER, REQUEST)
        assert item["memory_ids"] == [memory["memory_id"]]
        lasts = [datetime.fromisoformat(item[name]) for name in ("expires_at", "created_at")]
        assert lasts[0] - lasts[1] == timedelta(days=7)

        url = f"{PATH}/{item['proposal_id']}/accept"
        first, again = client.post(url), client.post(url)
        assert (first.status_code, again.status_code) == (202, 202)
        run_id = first.json()["run_id"]
        assert again.json()["run_id"] == run_id
        view = wait_for_run(client, f"/runs/{run_id}", "completed", timeout=10)
        assert view["message"] == "확인했습니다."
        assert client.post(url).json()["run_id"] == run_id
        assert proposals(client) == []

        # 제안 확인과 답변만 보냈다. 서버가 쓴 문장에서 기억할 말을 고르지 않는다.
        assert len(sent) == 2 and REQUEST in json.dumps(sent[1], ensure_ascii=False)
        assert client.get("/runs/memory").json()["items"] == [memory]

        client.app_state["runs"].pop(UUID(run_id))
        assert client.post(url).status_code == 404


def test_dismissing_and_deleting_through_the_api(replies):
    _, responses = replies
    responses.extend([drafted(1), drafted(1, 2)])
    with local_client() as client:
        service = client.app_state["memory_proposals"]
        remember(client, ME, said("금요일마다 모임이 있어"))
        client.get(PATH)
        (item,) = proposals(client)
        url = f"{PATH}/{item['proposal_id']}"
        assert [client.post(url + "/dismiss").status_code for _ in range(2)] == [204, 204]
        assert client.post(url + "/accept").status_code == 409
        for action in ("accept", "dismiss"):
            assert client.post(f"{PATH}/{uuid4()}/{action}").status_code == 404

        service.clock = lambda: datetime.now(UTC) + timedelta(minutes=1)
        remember(client, ME, said("늘 가상 식당에서 먹어"))
        assert client.get(PATH).json()["checking"]
        (item,) = proposals(client)

        def stored():
            row = client.app_state["storage"].store.get(NAMESPACE, owner_key(ME))
            return json.dumps(row.value, ensure_ascii=False)

        assert OFFER in stored()
        assert client.delete(f"/runs/memory/{item['memory_ids'][0]}").status_code == 204
        client.portal.call(until, lambda: OFFER not in stored())
        assert client.post(f"{PATH}/{item['proposal_id']}/accept").status_code == 409


def test_editing_the_memory_through_the_api_erases_the_text(replies):
    _, responses = replies
    responses.append(drafted(1))
    with local_client() as client:
        remember(client, ME, said("금요일마다 모임이 있어"))
        client.get(PATH)
        (item,) = proposals(client)

        def stored():
            row = client.app_state["storage"].store.get(NAMESPACE, owner_key(ME))
            return json.dumps(row.value, ensure_ascii=False)

        assert OFFER in stored()
        responses.append(response(call("Judgement", about_user=True, sensitive=False)))
        url = f"/runs/memory/{item['memory_ids'][0]}"
        edited = client.put(url, json={"text": "토요일마다 모임이 있어"})
        assert edited.status_code == 200, edited.text
        client.portal.call(until, lambda: OFFER not in stored())
        assert client.post(f"{PATH}/{item['proposal_id']}/accept").status_code == 409


def test_each_person_sees_only_their_own(replies, monkeypatch):
    replies[1].append(drafted(1))
    proxy = shared_proxy(monkeypatch)
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as client:
        remember(client, scope_for("basic", "dev1"), said("금요일마다 모임이 있어"))
        client.get(PATH, headers=web("dev1"))
        (item,) = proposals(client, headers=web("dev1"))
        assert client.get(PATH, headers=web("dev2")).json() == {"checking": False, "items": []}
        for action in ("accept", "dismiss"):
            url = f"{PATH}/{item['proposal_id']}/{action}"
            assert client.post(url, headers=web("dev2")).status_code == 404
        assert proposals(client, headers=web("dev1")) == [item]


def test_the_api_is_absent_while_memory_is_off(monkeypatch):
    monkeypatch.delenv("HEARTS_MEMORY")
    with local_client() as client:
        assert client.get(PATH).status_code == 404
        for action in ("accept", "dismiss"):
            assert client.post(f"{PATH}/{uuid4()}/{action}").status_code == 404


def test_errors_do_not_show_the_words(monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("금요일마다 모임이 있어")

    with local_client() as client:
        monkeypatch.setattr(MemoryProposals, "_load", broken)
        answers = [client.get(PATH)]
        answers += [client.post(f"{PATH}/{uuid4()}/{name}") for name in ("accept", "dismiss")]
        for answer in answers:
            assert answer.status_code == 503 and "모임" not in answer.text


@pytest.mark.runtime_db
@pytest.mark.parametrize("change", ["moved", "deleted"])
def test_changing_the_appointment_erases_the_text_without_a_read(
    proxy, engine, reopen, replies, change
):
    replies[1].append(drafted(1, schedule=[1]))
    name = uuid4().hex
    owner = scope_for("api", name)
    start = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    window = {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()}
    plan = {"title": "가상 모임", "window": window}
    uri = f"/api/calendar/events/{uuid4()}"
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client, name)["api_key"]}
        saved = client.put(uri, headers=me, json=plan).raise_for_status().json()
        remember(client, owner, said("금요일마다 모임이 있어"))
        assert len(proposals(client, "/api" + PATH, headers=me)) == 1

        async def stored():
            row = await client.app_state["storage"].store.aget(NAMESPACE, owner_key(owner))
            return json.dumps(row.value, ensure_ascii=False)

        async def erased():
            async with asyncio.timeout(5):
                while OFFER in await stored():
                    await asyncio.sleep(0.01)

        assert OFFER in client.portal.call(stored)
        revision = saved["revision"]
        if change == "deleted":
            reply = client.delete(uri, headers=me, params={"revision": revision})
        else:
            body = plan | {"title": "다른 모임", "expected_revision": revision}
            reply = client.put(uri, headers=me, json=body)
        reply.raise_for_status()
        client.portal.call(erased)


@pytest.mark.runtime_db
def test_the_same_conflict_is_offered_by_one_side_only(proxy, live, api):
    """양쪽에서 제안하면 둘 다 승인했을 때 같은 치과에 두 번 전화한다."""
    sent, replies = api
    at, name, path = soon(3), uuid4().hex, "/api" + PATH
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client, name)["api_key"]}
        # 예약 제안은 먼저 시작한 면접과 겹친다고만 알린다. 기억 제안은 함께 겹친 회의를 근거로 쓴다.
        uri, plan, interview = put_event(client, me, "가상 면접", at - timedelta(minutes=30))
        put_event(client, me, "팀 회의", at - timedelta(minutes=10))
        put_event(client, me, "치과 예약", at)
        titles = ("가상 면접", "팀 회의", "치과 예약")
        remember(client, scope_for("api", name), said("목요일 회의는 빠지면 안 돼"))
        replies.append(drafted(1, schedule=[2]))
        (item,) = proposals(client, path, headers=me)
        before = json.dumps(sent[-1], ensure_ascii=False)
        assert all(title in before for title in titles)

        replies.append(reads("치과 예약", starts=at))
        text = f"{spoken(at)} 치과 예약입니다"
        received = submit(client, me, _notice(_device(client, me), text))
        (booking_id,) = received.raise_for_status().json()["proposal_ids"]

        assert client.post(f"{path}/{item['proposal_id']}/accept", headers=me).status_code == 409
        assert proposals(client, path, headers=me) == []
        (visible,) = offered(client, me)
        assert visible["proposal_id"] == booking_id and "가상 면접" in visible["message"]

        # 다음 확인에도 예약과 겹친 일정을 모두 보내지 않는다.
        service = client.app_state["memory_proposals"]
        service.clock = lambda: datetime.now(UTC) + timedelta(minutes=1)
        replies.append(response(call("ProposalChoice", **NONE.model_dump(mode="json"))))
        assert client.get(path, headers=me).json()["checking"]
        assert proposals(client, path, headers=me) == []
        after = json.dumps(sent[-1], ensure_ascii=False)
        assert "빠지면 안 돼" in after and not any(title in after for title in titles)

        # 면접을 조금 옮겨 예약 제안이 숨었지만 여전히 겹친다. 기억 제안이 다시 돕는다.
        moved = plan | {
            "window": {
                "start": (at - timedelta(minutes=40)).isoformat(),
                "end": (at + timedelta(minutes=20)).isoformat(),
            },
            "expected_revision": interview["revision"],
        }
        client.put(uri, headers=me, json=moved).raise_for_status()
        assert offered(client, me) == []
        service.clock = lambda: datetime.now(UTC) + timedelta(minutes=3)
        replies.append(drafted(1, schedule=[2]))
        (again,) = proposals(client, path, headers=me)
        assert again["proposal_id"] != item["proposal_id"]
        assert all(title in json.dumps(sent[-1], ensure_ascii=False) for title in titles)


@pytest.mark.runtime_db
def test_an_unanswered_booking_proposal_gives_the_deadline_back(proxy, live, api, monkeypatch):
    _, replies = api
    clock = [datetime.now(UTC).replace(microsecond=0)]
    monkeypatch.setattr(booking, "now", lambda: clock[0])
    day = clock[0].astimezone(SEOUL) + timedelta(days=1)
    due = day.replace(hour=23, minute=59, second=0)
    name, path = uuid4().hex, "/api" + PATH
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client, name)["api_key"]}
        client.app_state["memory_proposals"].clock = lambda: clock[0]
        event = {"title": "건강검진", "deadline": due.isoformat()}
        client.put(f"/api/calendar/events/{uuid4()}", headers=me, json=event).raise_for_status()
        remember(client, scope_for("api", name), said("올해 검진은 꼭 받아야 해"))
        replies.append(drafted(1, schedule=[1]))
        (item,) = proposals(client, path, headers=me)

        replies.extend([reads("건강검진", deadline=due), judges()])
        text = f"건강검진은 {spoken(due)}까지입니다"
        submit(client, me, _notice(_device(client, me), text)).raise_for_status()
        (visible,) = offered(client, me)
        assert proposals(client, path, headers=me) == []

        # 답하지 않은 예약 제안은 17시에 끝난다. 마감은 아직 남았다.
        clock[0] = datetime.fromisoformat(visible["expires_at"]) + timedelta(minutes=1)
        assert clock[0] < due and offered(client, me) == []
        replies.append(drafted(1, schedule=[1]))
        (again,) = proposals(client, path, headers=me)
        assert again["proposal_id"] != item["proposal_id"]


@pytest.mark.runtime_db
def test_database_uses_the_real_schedule_and_erases_after_a_restart(reopen, monkeypatch):
    model = Model(offer([1], [1]))
    monkeypatch.setattr(gateway, "build", lambda role, routes=None: model)
    # 일정 조회만으로도 제안할 수 있다.
    monkeypatch.delenv("TAVILY_API_KEY")
    scope = new_scope()

    @asynccontextmanager
    async def opened():
        async with reopen() as storage:
            service = MemoryProposals(replace(storage, shared=True), {})
            service.start()
            try:
                yield service
            finally:
                await service.close()

    async def stored(service):
        row = await service.storage.store.aget(NAMESPACE, owner_key(scope), refresh_ttl=False)
        return json.dumps(row.value, ensure_ascii=False)

    async def scenario():
        start = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
        plan = AgendaWrite(
            title="가상 모임", window=TimeWindow(start=start, end=start + timedelta(hours=1))
        )
        async with opened() as service:
            store = service.storage.store
            await Agenda(store, scope).put(uuid4(), plan)
            memories = MemoryStore(store, scope)
            await memories.remember(uuid4(), [said("금요일마다 모임이 있어")])
            assert (await service.read(scope)).checking
            await asyncio.gather(*service._checks.values())
            (item,) = (await service.read(scope)).items
            assert "가상 모임" in model.sent[0] and item.draft.expires_at == start
            async with store.conn.connection() as conn:
                rows = await conn.execute(
                    "SELECT ttl_minutes FROM store WHERE prefix=%s AND key=%s",
                    (NAMESPACE[0], owner_key(scope)),
                )
                assert (await rows.fetchone())["ttl_minutes"] == 30 * 24 * 60

        # 서버가 멈춘 사이에 지운 기억도 다시 시작하면 조회 없이 정리한다.
        async with reopen() as storage:
            memories = MemoryStore(storage.store, scope)
            await memories.forget(await memories.load())
        async with opened() as service:
            async with asyncio.timeout(5):
                while OFFER in await stored(service):
                    await asyncio.sleep(0.01)
            assert REQUEST not in await stored(service)
            with pytest.raises(ProposalClosed):
                await service.accept(scope, item.proposal_id, pytest.fail)
            await service.storage.store.adelete(NAMESPACE, owner_key(scope))

    asyncio.run(scenario())


def test_venue_data_does_not_choose_a_proposal_or_a_run_path(replies, monkeypatch):
    sent, responses = replies
    event = appointment("친구들과 기념 모임", datetime.now(SEOUL) + timedelta(days=2))

    async def schedule(self, scope, period):
        return [event]

    monkeypatch.setattr(MemoryProposals, "_schedule", schedule)
    request = "모임 때 할 수 있는 활동을 정리해 줘."
    choice = offer([1], [1], message="모임 준비를 도와드릴까요?", request=request)
    responses.extend(
        [
            response(call("ProposalChoice", **choice.model_dump(mode="json"))),
            response(message("이미 정한 활동이 있으면 알려 주세요.")),
        ]
    )
    with local_client() as client:
        data = {"request_id": str(uuid4())}
        receipt = client.post("/runs/venue-data", json=data).raise_for_status().json()
        assert receipt == {"round_id": data["request_id"], "reservations": []}
        assert proposals(client) == [] and not sent
        remember(client, ME, said("친구들과 만나면 함께 만드는 공예를 좋아해"))
        (item,) = proposals(client)
        assert item["request"] == request and "kind" not in item
        basis = json.dumps(sent[0], ensure_ascii=False)
        assert event.title in basis and "visit_history" in basis
        assert "다락 공방" not in basis and data["request_id"] not in basis
        url = f"{PATH}/{item['proposal_id']}/accept"
        view = client.post(url).raise_for_status().json()
        run = wait_for_run(client, f"/runs/{view['run_id']}", "completed", timeout=10)
        assert client.post(url).json()["run_id"] == run["run_id"]
        assert run["message"] == "이미 정한 활동이 있으면 알려 주세요."
        assert "venue_calendar" not in run and "venue_follow_up" not in run
        assert client.get("/runs/venue-data").json() == receipt
        assert len(sent) == 2 and request in json.dumps(sent[1], ensure_ascii=False)
        assert {
            "get_schedule",
            "ask_user",
            "visit_history",
            "venue_availability",
            "reserve_venue",
            "venue_reservations",
            "prepare_venue_calendar",
        } <= {t["name"] for t in sent[1]["tools"]}
        assert len(client.get("/runs/memory").json()["items"]) == 1


def test_previously_checked_appointment_gets_one_review_with_new_visit_evidence(lab):
    async def scenario():
        async with lab(NONE) as one:
            event = appointment("모임", NOW + timedelta(days=3))
            one.events = [event]
            await one.remember(said("함께 만들 수 있는 활동이 좋아"))
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), one.now)
            # 이전 서버는 이미 같은 일정, 기억, 장부 회차를 보고 제안을 보류했다.
            record = ProposalRecord(scope=one.scope, day=one.now.date(), count=1)
            snapshot = await one.service._snapshot(record)
            old = replace(snapshot, visits=()).digest
            await one.service._save(
                record.model_copy(
                    update={"checked": old, "next_check_at": NOW + timedelta(seconds=5)}
                )
            )
            assert await one.service.page(one.scope) == ((False, ()), 5)
            one.now += timedelta(seconds=5)
            one.model.ready.clear()
            assert (await one.read()).checking
            await until(lambda: one.model.sent)
            assert (await one.read()).checking
            one.model.ready.set()
            assert await one.finished() == ()
            (sent,) = one.model.sent
            assert "공예" in sent and event.title in sent
            assert "공예" not in one.stored()
            assert json.loads(one.stored())["count"] == 2

        async with lab(storage=one.storage, scope=one.scope) as again:
            # 재시작하고 일정이 달라졌다면 저장된 기본 대기를 그대로 따른다.
            again.now = one.now + timedelta(seconds=1)
            assert await again.service.page(one.scope) == ((False, ()), 59)
            again.now = NOW + timedelta(minutes=5)
            again.events = [event]
            assert await again.read() == (False, ())
            assert not again.model.sent

    asyncio.run(scenario())


@pytest.mark.parametrize("with_summary", [False, True])
def test_starting_the_last_appointment_does_not_trigger_another_check(lab, with_summary):
    async def scenario():
        async with lab() as one:
            one.events = [appointment("모임", NOW + timedelta(hours=1))]
            await one.remember(said("친구와 같이 할 활동을 좋아해"))
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            record = ProposalRecord(scope=one.scope, day=NOW.date(), count=1)
            snapshot = await one.service._snapshot(record)
            assert snapshot.visits
            checked = snapshot.digest if with_summary else replace(snapshot, visits=()).digest
            await one.service._save(record.model_copy(update={"checked": checked}))
            one.now += timedelta(hours=1)
            assert await one.service.page(one.scope) == ((False, ()), None)
            assert not one.model.sent
            # 다른 근거가 생기면 평소대로 검토하되 지난 약속과 요약은 보내지 않는다.
            await one.remember(said("아침마다 산책해"))
            assert await one.check() == ()
            (sent,) = one.model.sent
            assert "산책" in sent and "모임" not in sent and "과거 방문 요약" not in sent

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "omit", ["other_owner", "chat_only", "past", "starts", "deleted", "replaced"]
)
def test_only_send_visit_summary_for_current_owner_and_future_window(lab, monkeypatch, omit):
    async def scenario():
        async with lab() as one:
            await one.remember(said("친구와 같이 할 활동을 좋아해"))
            other = omit == "other_owner"
            book = Book(one.storage, new_scope() if other else one.scope)
            seed = FixtureRequest(request_id=uuid4(), chat_only=omit == "chat_only")
            await book.seed(seed, one.now)
            start = NOW if omit == "past" else NOW + timedelta(hours=1)
            one.events = [appointment("친구와 외출", start)]
            verify = MemoryInput.verify

            async def change_before_send(memory):
                await verify(memory)
                if omit == "starts":
                    one.now = start
                if omit == "deleted" and one.events:
                    one.events.clear()
                    one.storage.evidence_changed(one.scope)
                if omit == "replaced" and (await book.read()).round_id == seed.request_id:
                    await book.seed(
                        FixtureRequest(request_id=uuid4(), previous_round_id=seed.request_id), NOW
                    )
                    one.storage.evidence_changed(one.scope)

            monkeypatch.setattr(MemoryInput, "verify", change_before_send)
            assert await one.check() == ()
            if omit == "replaced":
                assert not one.model.sent
            else:
                (sent,) = one.model.sent
                assert "과거 방문 요약" not in sent and "중식당" not in sent

    asyncio.run(scenario())


def test_proposal_result_log_distinguishes_abstention_from_filtering(lab, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.hearts.proposals")

    async def scenario():
        # 기억 번호는 1부터 시작한다. 0은 기억이 추가되어도 유효해지지 않는다.
        async with lab(NONE, offer([0]), offer([1], last_day=date(2030, 4, 7)), offer([1])) as one:
            for i in range(4):
                await one.remember(said(f"오늘의 선택 {i}"))
                assert len(await one.check()) == (1 if i == 3 else 0)
                one.now += timedelta(minutes=1)

    asyncio.run(scenario())
    logs = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error.hearts.proposals"]
    assert logs == [
        f"memory_proposal outcome={value}" for value in ("none", "invalid", "expired", "saved")
    ]


def test_venue_answer_revised_during_review_gets_one_prompt_recheck(lab):
    async def scenario():
        async with lab(offer([1], [1]), offer([1], [1])) as one:
            one.events = [appointment("주말 모임", NOW + timedelta(days=2))]
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            # 24번째 검토 도중 이유를 저장해도 새 근거를 한 번만 다시 검토한다.
            await one.service._save(ProposalRecord(scope=one.scope, day=NOW.date(), count=23))
            await one.remember(said("산책이 좋아"))
            one.model.ready.clear()
            assert await one.service.page(one.scope) == ((True, ()), None)
            await until(lambda: one.model.sent)
            await one.rewrite("산책이 좋아", said("조용한 길이라 걷기 편해"))
            assert await one.service.page(one.scope) == ((True, ()), None)
            one.model.ready.set()
            assert await one.finished() == ()
            assert await one.service.page(one.scope) == ((False, ()), 1)
            assert len(one.model.sent) == 1

            one.now += timedelta(seconds=1)
            one.model.ready.clear()
            pages = await asyncio.gather(one.service.page(one.scope), one.service.page(one.scope))
            assert pages == [((True, ()), None)] * 2
            one.model.ready.set()
            (item,) = await one.finished()
            one.now += timedelta(seconds=2)
            assert await one.service.page(one.scope) == ((False, (item,)), None)
            first, second = one.model.sent
            assert "산책이 좋아" in first and "산책이 좋아" not in second
            assert "조용한 길" in second and one.events[0].title in second
            assert json.loads(one.stored())["count"] == 25

    asyncio.run(scenario())


def test_venue_deadline_crossed_during_poll_does_not_stop_polling(lab, monkeypatch):
    async def scenario():
        async with lab() as one:
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            await one.remember(said("아침에는 걸어서 출근해"))
            assert await one.check() == ()
            await one.remember(said("비 오는 날에는 버스를 타"))
            deadline = NOW + timedelta(seconds=1)
            settle = one.service._settle

            async def just_before_deadline(record):
                result = await settle(record)
                ticks = iter([deadline - timedelta(microseconds=1)])
                one.service.clock = lambda: next(ticks, deadline)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(one.service, "_settle", just_before_deadline)
                assert await one.service.page(one.scope) == ((False, ()), 1)
            assert await one.check() == ()
            assert len(one.model.sent) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["chat_only", "switch_to_chat", "removed"])
def test_only_active_regular_venue_ledgers_get_a_short_interval(lab, mode):
    async def scenario():
        async with lab() as one:
            book = Book(one.storage, one.scope)
            seed = FixtureRequest(request_id=uuid4(), chat_only=mode == "chat_only")
            await book.seed(seed, NOW)
            await one.remember(said("아침 산책을 좋아해"))
            assert await one.check() == ()
            if mode == "removed":
                await one.storage.store.adelete(VENUES, book.key)
            elif mode == "switch_to_chat":
                await book.seed(
                    FixtureRequest(
                        request_id=uuid4(), previous_round_id=seed.request_id, chat_only=True
                    ),
                    NOW,
                )
            await one.remember(said("한적한 곳을 좋아해"))
            one.now += timedelta(seconds=1)
            assert await one.service.page(one.scope) == (
                (False, ()),
                None if mode == "removed" else 59,
            )
            one.now += timedelta(seconds=59)
            assert await one.check() == ()
            assert len(one.model.sent) == 2

    asyncio.run(scenario())


def preference(text="숲길이 좋아"):
    return Memory(
        text=text, source=f"balance_game_preference:walk@{NOW.isoformat()}", about_user=True
    )


def test_checked_demo_recovers_one_offer_across_polls_restart_and_rounds(lab):
    async def scenario():
        early = appointment("비공개 모임", NOW + timedelta(hours=4))
        events = [appointment("나중 약속", NOW + timedelta(days=2)), early]
        async with lab() as one:
            one.events = events
            await one.remember(preference())
            book = Book(one.storage, one.scope)
            seed = FixtureRequest(request_id=uuid4())
            await book.seed(seed, NOW)
            # 이전 서버가 같은 자료로 보류한 상태. 다시 모델에 보내지 않는다.
            record = ProposalRecord(scope=one.scope)
            snapshot = await one.service._snapshot(record)
            await one.service._save(record.model_copy(update={"checked": snapshot.digest}))
            pages = await asyncio.gather(one.read(), one.read(), one.read())
            (item,) = pages[0].items
            assert all(page == (False, (item,)) for page in pages)
            assert item.draft.schedule == {str(early.event_id): str(early.revision)}
            assert item.draft.expires_at == early.window.start
            assert "16:00" in item.draft.message and "16:00" in item.draft.request
            assert not item.draft.memories and not one.model.sent
            assert all(
                word not in one.stored() for word in (early.title, preference().text, "여울반점")
            )

        async with lab(storage=one.storage, scope=one.scope) as again:
            again.events = events
            await book.seed(seed, NOW)
            await again.rewrite(preference().text, preference("다른 답"))
            assert await again.read() == (False, (item,))
            await again.service.dismiss(again.scope, item.proposal_id)
            await again.remember(said("새 기억"))
            assert await again.read() == (False, ())
            assert not again.model.sent
            await book.seed(
                FixtureRequest(request_id=uuid4(), previous_round_id=seed.request_id), NOW
            )
            (new,) = await again.check()
            assert new.proposal_id != item.proposal_id
            await again.memories.forget([await again.key("다른 답")])
            with pytest.raises(ProposalClosed):
                await again.service.accept(again.scope, new.proposal_id, pytest.fail)
            assert not (await again.read()).items

    asyncio.run(scenario())


@pytest.mark.parametrize("answer", [NONE, offer([0]), offer([1]), RuntimeError("제공자 오류")])
def test_demo_default_never_uses_rejected_output_or_clears_failure_wait(lab, answer):
    async def scenario():
        async with lab(answer) as one:
            await one.remember(preference())
            one.events = [appointment("외출", NOW + timedelta(hours=1))]
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            (item,) = await one.check()
            assert not item.draft.memories
            assert OFFER not in one.stored() and REQUEST not in one.stored()
            record = await one.service._load(one.scope)
            failed = isinstance(answer, Exception)
            assert record.next_check_at == NOW + timedelta(minutes=10 if failed else 1)
            assert bool(record.checked) != failed
            assert len(one.model.sent) == 1

    asyncio.run(scenario())


def test_dismissing_a_memory_only_offer_does_not_hide_a_later_appointment(lab):
    async def scenario():
        async with lab(offer([1]), NONE) as one:
            await one.remember(preference())
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            (other,) = await one.check()
            assert not other.draft.schedule
            await one.service.dismiss(one.scope, other.proposal_id)
            event = appointment("산책", NOW + timedelta(hours=1))
            one.events = [event]
            one.now += timedelta(seconds=1)
            (item,) = await one.check()
            assert item.draft.schedule == {str(event.event_id): str(event.revision)}

    asyncio.run(scenario())


def test_existing_visit_offer_still_counts_after_first_preference_and_dismissal(lab):
    async def scenario():
        async with lab(offer([1], [1])) as one:
            await one.remember(said("함께 산책하는 게 좋아"))
            one.events = [appointment("약속", NOW + timedelta(hours=h)) for h in (1, 3)]
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            (first,) = await one.check()
            await one.remember(preference())
            (current,) = (await one.read()).items
            assert current.proposal_id == first.proposal_id and current.draft == first.draft
            await one.service.dismiss(one.scope, first.proposal_id)
            one.now += timedelta(minutes=1)
            assert await one.read() == (False, ())
            assert len(one.model.sent) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["reading", "closing", "saving"])
def test_demo_refresh_does_not_notify_after_last_answer_disappears(lab, phase):
    async def scenario():
        async with lab(offer([1], [1])) as one:
            await one.remember(preference())
            one.events = [appointment("외출", NOW + timedelta(hours=1))]
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            key = await one.key(preference().text)
            if phase == "closing":
                (old,) = await one.check()
                assert old.draft.message == OFFER
                await one.rewrite(preference().text, preference("바뀐 답"))
            else:
                record = ProposalRecord(scope=one.scope)
                snapshot = await one.service._snapshot(record)
                await one.service._save(record.model_copy(update={"checked": snapshot.digest}))
            original = one.service._schedule if phase == "reading" else one.service._save
            changed = False

            async def remove_answer(*args):
                nonlocal changed
                if not changed:
                    changed = True
                    await one.memories.forget([key])
                    one.storage.evidence_changed(one.scope)
                return await original(*args)

            if phase == "reading":
                one.service._schedule = remove_answer
            else:
                one.service._save = remove_answer
            assert not (await one.read()).items and changed
            assert await one.read() == (False, ())
            assert len(one.model.sent) == (1 if phase == "closing" else 0)
            assert not (await one.service._load(one.scope)).open

    asyncio.run(scenario())


@pytest.mark.parametrize("accepted", [False, True])
def test_late_model_cannot_replace_or_repeat_the_demo_offer(lab, accepted):
    async def scenario():
        async with lab(offer([1], [1])) as one:
            await one.remember(preference())
            one.events = [appointment("외출", NOW + timedelta(hours=1))]
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            one.model.ready.clear()
            assert (await one.read()).checking
            await until(lambda: one.model.sent)
            one.now += timedelta(seconds=2)
            assert await one.read() == (True, ())
            one.now += timedelta(seconds=2)
            (item,) = (await one.read()).items
            expected = (item,)
            if accepted:

                async def start(request):
                    assert request == item.draft.request
                    return uuid4()

                run = await one.service.accept(one.scope, item.proposal_id, start)
                assert await one.service.accept(one.scope, item.proposal_id, pytest.fail) == run
                expected = ()
            one.model.ready.set()
            assert await one.finished() == expected
            assert OFFER not in one.stored() and len(one.model.sent) == 1

    asyncio.run(scenario())


def test_changed_model_evidence_closes_old_offer_before_schedule_only_replacement(lab):
    async def scenario():
        async with lab(offer([1], [1])) as one:
            await one.remember(preference())
            one.events = [appointment("외출", NOW + timedelta(hours=1))]
            await Book(one.storage, one.scope).seed(FixtureRequest(request_id=uuid4()), NOW)
            (old,) = await one.check()
            assert old.draft.message == OFFER
            await one.rewrite(preference().text, preference("바뀐 답"))
            (new,) = (await one.read()).items
            assert new.proposal_id != old.proposal_id and not new.draft.memories
            assert OFFER not in one.stored()
            with pytest.raises(ProposalClosed):
                await one.service.accept(one.scope, old.proposal_id, pytest.fail)
            assert await one.read() == (False, (new,))

    asyncio.run(scenario())


@pytest.mark.parametrize("missing", ["other_owner", "chat_only", "past", "deadline", "handled"])
def test_demo_default_requires_own_regular_ledger_and_free_future_appointment(lab, missing):
    async def scenario():
        async with lab() as one:
            await one.remember(preference())
            book = Book(one.storage, new_scope() if missing == "other_owner" else one.scope)
            await book.seed(
                FixtureRequest(request_id=uuid4(), chat_only=missing == "chat_only"), NOW
            )
            start = NOW if missing == "past" else NOW + timedelta(hours=1)
            entry = appointment("산책", start)
            if missing == "deadline":
                entry = entry.model_copy(update={"window": None, "deadline": start})
            if missing == "handled":
                one.service.booked = lambda scope: [booked(entry.title, starts=start)]
            one.events = [entry]
            assert await one.check() == ()

    asyncio.run(scenario())


def test_venue_proposals_use_current_evidence_and_the_model_can_abstain(lab):
    async def scenario():
        async with lab(NONE, offer([1], [1]), NONE, offer([1], [1])) as one:
            one.events = [appointment("아침 약속", NOW + timedelta(days=3))]
            await one.remember(said("아침에는 걸어갈 수 있는 곳이 좋아"))
            book = Book(one.storage, one.scope)
            seed = FixtureRequest(request_id=uuid4())
            await book.seed(seed, one.now)
            assert await one.check() == ()
            assert one.events[0].title in one.model.sent[-1]
            await one.remember(said("같이 가는 곳은 한적하면 좋겠어"))
            page, retry = await one.service.page(one.scope)
            assert not page.checking and retry == 1
            one.now += timedelta(seconds=1)
            (item,) = await one.check()
            await one.service.dismiss(one.scope, item.proposal_id)
            await one.remember(said("이번 모임은 세 명이야"))
            one.now += timedelta(seconds=60)
            assert await one.check() == ()
            assert one.events[0].title not in one.model.sent[-1]
            assert "과거 방문 요약" not in one.model.sent[-1]
            second = FixtureRequest(request_id=uuid4(), previous_round_id=seed.request_id)
            await book.seed(second, one.now)
            one.now += timedelta(seconds=1)
            (new,) = await one.check()
            assert new.proposal_id != item.proposal_id
            await book.seed(
                FixtureRequest(request_id=uuid4(), previous_round_id=second.request_id), one.now
            )
            with pytest.raises(ProposalClosed):
                await one.service.accept(one.scope, new.proposal_id, pytest.fail)

    asyncio.run(scenario())
