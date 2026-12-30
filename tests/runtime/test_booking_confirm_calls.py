"""허용한 시험 번호에만 예약을 확정하는 경로. 승인부터 결과까지 실제 PostgreSQL과 가상 KAT로 잇는다."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from psycopg import OperationalError
from psycopg.errors import InsufficientPrivilege

from app import playground
from app.integration.connectors.kat import KatClient
from app.interaction import phone
from app.interaction.inquiry import InquiryResources
from app.memory.idempotency import PersistentOperationStore
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report

from .api_helpers import issue, shared_client, wait_for_run
from .openai_helpers import call, message, response
from .run_helpers import until
from .test_bedrock import aws_client as aws_client
from .test_bedrock import response as bedrock_response
from .test_booking_inquiries import (
    NUMBER,
    _calling,
    _device,
    _korean,
    _model,
    _notice,
    _outcome,
    _plan,
)
from .test_booking_inquiries import live as live

pytestmark = pytest.mark.runtime_db
BOTH = ["inquire_only", "confirm_within_limits"]
KST = ZoneInfo("Asia/Seoul")


@pytest.fixture
def kat(live, monkeypatch):
    # 재시작 직후의 결과 재조회도 가상 KAT로만 간다. 앱을 만들 때부터 전송부를 바꿔 둔다.
    fake = live[1]
    monkeypatch.setattr(
        playground, "KatClient", lambda settings: KatClient(settings, httpx.MockTransport(fake))
    )
    return fake


@pytest.fixture
def listed(monkeypatch):
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", "02-000-0000")


@pytest.fixture(params=["auto", "openai"])
def route(request, monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", request.param)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    return request.param


class Visit:
    """알림에서 만든 제안을 확인하고 승인 화면이 열린 상태까지 진행한 한 사용자."""

    def __init__(self, client, title="도예 수업", *, owner=None, **options):
        self.client = client
        self.owner = owner or {
            "X-API-Key": issue(client, uuid4().hex)["api_key"],
            BOOKING_HEADER: "2",
        }
        self.device = _device(client, self.owner)
        self.uri, self.plan, self.saved = _plan(client, self.owner, title, **options)
        self.open(title)

    def rename(self, title):
        """일정의 제목만 고쳐 다시 알린다. 원본의 버전이 바뀌어 새 제안이 된다."""
        change = self.plan | {"title": title, "expected_revision": self.saved["revision"]}
        self.client.put(self.uri, headers=self.owner, json=change).raise_for_status()
        self.open(title)

    def open(self, title):
        received = self.post("/api/notifications", _notice(self.device, title))
        (proposal,) = received["proposal_ids"]
        self.check(proposal)

    def check(self, proposal):
        client, self.proposal = self.client, proposal
        check = self.post(f"/api/proposals/{self.proposal}/check", {"request_id": str(uuid4())})
        self.path = "/api/runs/" + check["run_id"]
        waiting = wait_for_run(
            client, self.path, "waiting_approval", headers=self.owner, timeout=20
        )
        self.view = waiting["booking_state"]["current"]

    def told(self, ending):
        """늦게 갱신된 결과까지 기다려, 사용자가 마지막에 읽는 문장을 확인한다."""
        deadline = time.monotonic() + 15
        while True:
            result = self.closed()
            if result["message"].endswith(ending):
                return result
            assert time.monotonic() < deadline, result["message"]
            time.sleep(0.05)

    def post(self, path, body):
        reply = self.client.post(path, headers=self.owner, json=body)
        return reply.raise_for_status().json()

    def approve(self, option="confirm_within_limits"):
        aid = self.view["approval"]["approval_id"]
        decision = {"approval_id": aid, "approve": True, "option_id": option}
        return self.client.post(self.path + "/decision", headers=self.owner, json=decision)

    def outcome(self, expected):
        return _outcome(self.client, self.path, self.owner, expected)

    def closed(self):
        deadline = time.monotonic() + 15
        while True:
            reply = self.client.get(self.path, headers=self.owner)
            if reply.status_code == 200 and reply.json()["status"] not in (
                "running",
                "waiting_approval",
            ):
                return reply.json()
            assert time.monotonic() < deadline, reply.text
            time.sleep(0.05)

    def entry(self):
        return self.client.get(self.uri, headers=self.owner).raise_for_status().json()

    def report(self, kat, *, finished=True, **changes):
        (dial,) = kat.dials
        operation = dial["inputs"]["operationId"]
        slot = datetime.fromisoformat(self.view["approval"]["allowed_windows"][0]["start"])
        body = {
            "operationId": operation,
            "outcome": "CONFIRMED",
            "booking": "MATCHED",
            "start": slot.astimezone(KST).isoformat(),
            "end": "",
            "alternatives": [],
        } | changes
        headers, _ = sample_report(operation)
        if finished:
            kat.state = "COMPLETED"
        return self.client.post("/kat/result", headers=headers, json=body).status_code

    def still_open(self):
        """목록과 상세를 다시 읽어도 처음 보여 준 선택 그대로 승인을 기다리는지 확인한다."""
        assert self.path[10:] in self._read("/api/pending").text
        view = self._read(self.path).json()
        assert view["status"] == "waiting_approval", view["message"]
        assert view["booking_state"]["current"]["allowed_options"] == BOTH

    def _read(self, path):
        deadline = time.monotonic() + 10
        # 다른 실행의 종료를 저장하거나 재시작 직후 복원하는 동안에는 503을 준다.
        while (reply := self.client.get(path, headers=self.owner)).status_code == 503:
            assert time.monotonic() < deadline, reply.text
            time.sleep(0.05)
        return reply.raise_for_status()

    def dialled(self, kat):
        self.client.portal.call(until, lambda: bool(kat.dials))

    def moved_to(self, slot):
        """시작과 종료만 바뀌고 제목과 문의처는 그대로인지 확인한다."""
        entry = self.entry()
        times = {key: datetime.fromisoformat(entry["window"][key]) for key in ("start", "end")}
        same = {key: entry[key] for key in ("title", "inquiry", "event_id")}
        assert same == {key: self.saved[key] for key in same}
        assert entry["revision"] != self.saved["revision"]
        return times == {key: datetime.fromisoformat(slot[key]) for key in ("start", "end")}


def _finish(api):
    # 발신을 접수한 뒤 남은 일을 정리하는 모델 호출 한 번
    api[1].append(response(message("확정 결과를 기다립니다.")))


def _move(api, slot):
    # 확정 보고를 읽은 모델이 일정 반영을 요청하고 결과를 정리한다.
    api[1].append(response(call("update_booking_calendar", start=slot["start"], end=slot["end"])))
    _finish(api)


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_listed_number_is_confirmed_once_and_reported_back(
    proxy, live, kat, api, listed, route, deadline
):
    sink = live[0]
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=deadline)
        approval = visit.view["approval"]
        window = approval["allowed_windows"][0]
        # 모델에게 묻지 않고 두 선택과 희망 시간 전부를 함께 보여 준다.
        assert not api[0] and not kat.events
        assert visit.view["allowed_options"] == BOTH
        assert len(approval["allowed_windows"]) == 2
        assert approval["disclosure_fields"] == []
        assert NUMBER not in json.dumps(visit.view)
        dial_before = datetime.fromisoformat(visit.view["dial_before"])
        confirm_before = datetime.fromisoformat(visit.view["confirm_before"])
        assert confirm_before - dial_before == timedelta(minutes=5)
        if deadline:
            assert approval["calendar_effect"] == "none"
            assert visit.view.get("calendar_before") is None
            assert visit.view.get("duration_minutes") is None
            assert "허용 시간 안에 시작하는 신규 예약" in approval["objective"]
        else:
            assert approval["calendar_effect"] == "update"
            calendar_before = datetime.fromisoformat(visit.view["calendar_before"])
            assert calendar_before - confirm_before == timedelta(minutes=2)
            assert visit.view["duration_minutes"] == 30
            assert "30분 전체가 허용 시간 안에 들면" in approval["objective"]
            assert "기존 예약 시각을 알립니다" in approval["objective"]
            assert "변경이 확인되면 기존 일정 한 건도 옮깁니다." in approval["objective"]
            _move(api, window)

        assert visit.approve().status_code == 200
        visit.dialled(kat)
        # 통화하는 동안에는 끝났다고 하지 않고, 실행 자리와 일정도 그대로 둔다. 발신부의 최소
        # 조회 간격(2초)보다 오래 기다려, 한 번 읽고 끝내는 것과 구별한다.
        time.sleep(3)
        _calling(client, visit.path, visit.owner)
        assert ("result", visit.path[10:]) not in sink.messages
        (run,) = client.app_state["checks"].runs.values()
        assert not run.active and visit.entry() == visit.saved
        (dial,) = kat.dials
        assert dial["destination"] == NUMBER and dial["record"] is False
        assert "확정된 것이 맞습니까?" in kat.agents[0]["prompt"]
        told = json.dumps(dial["inputs"], ensure_ascii=False)
        assert "도예" not in told and "시험 공방" not in told and NUMBER not in told
        if deadline:
            assert dial["inputs"]["objective"] == "새 예약 한 건을 잡습니다."
        else:
            original = datetime.fromisoformat(visit.plan["window"]["start"]).astimezone(KST)
            assert dial["inputs"]["objective"] == (
                f"{original.isoformat()}에 시작하는 기존 예약 한 건의 시간을 변경합니다. "
                "소요 시간은 30분입니다."
            )

        (scope,) = sink.owners
        changed = []
        client.app_state["booking"].storage.evidence_listeners.append(changed.append)
        for _ in range(2):
            assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "completed"
        # 일정을 옮겼으면 그 일정으로 만들어 둔 다른 글도 다시 확인하게 한다.
        assert changed == ([] if deadline else [scope])
        # 결과는 처음부터 한 번만 알린다. 미확인을 먼저 알리고 고치지 않는다.
        assert done["result_version"] == 1
        booked = done["booking_result"]
        assert datetime.fromisoformat(booked["confirmed_start"]) == datetime.fromisoformat(
            window["start"]
        )
        if deadline:
            assert booked.get("confirmed_end") is None
            assert booked["calendar"] == "not_requested"
            assert visit.entry() == visit.saved
        else:
            assert booked["calendar"] == "updated"
            assert booked["summary"].endswith("Hearts 일정에도 같은 시간으로 표시돼요.")
            assert visit.moved_to(window)
        assert "도예" not in json.dumps(api[0], ensure_ascii=False)
        if deadline:
            # 옮길 일정이 없으면 남은 판단도 없다. 확정한 시각을 모델에 보내지 않는다.
            assert not api[0]
        client.portal.call(until, lambda: sink.messages.count(("result", visit.path[10:])) >= 1)

        # 확정한 일은 다시 제안하지 않고 다시 전화하지도 않는다.
        store = client.app_state["booking"].store
        pid = UUID(visit.proposal)
        client.portal.call(until, lambda: store.get_proposal(scope, pid).resolved_at is not None)
        assert client.get("/api/proposals", headers=visit.owner).json() == []
        assert len(kat.dials) == 1
        client.portal.call(client.app_state["booking"].outbox._flush)
        assert sink.messages.count(("result", visit.path[10:])) == 1

        # 내 활동은 실행이 끝날 때 한 번만 저장한다. 통화 결과를 보고 끝내야 실패로 남지 않는다.
        limit = time.monotonic() + 5
        while not (
            items := client.get("/api/runs/activities", headers=visit.owner).json()["items"]
        ):
            assert time.monotonic() < limit
            time.sleep(0.05)
        (activity,) = items
        assert activity["status"] == "completed"
        assert {action["outcome"] for action in activity["actions"]} == {"succeeded"}


def test_confirmation_outside_the_approval_is_kept_but_not_told_as_done(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        outside = (datetime.now(KST) + timedelta(days=3)).replace(microsecond=0)
        assert visit.report(kat, start=outside.isoformat()) == 200
        latest = visit.outcome("UNKNOWN")
        summary = latest["booking_result"]["summary"]
        assert "예약을 옮겼다고 연락받았어요. 승인한 시간대를 벗어났어요." in summary
        assert summary.endswith("예약처에 확인해 주세요.") and latest["status"] == "failed"
        assert latest["booking_result"].get("confirmed_start") is None
        assert visit.entry() == visit.saved and len(kat.dials) == 1


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_taking_back_the_confirmation_leaves_it_unconfirmed(
    proxy, live, kat, api, listed, deadline
):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=deadline)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat, finished=False) == 200
        # 상대가 말을 바꿨다. 처음 보고를 바꾸지 않되 확정했다고도 하지 않는다.
        assert visit.report(kat, finished=False, outcome="DECLINED", start="") == 409
        kat.state = "COMPLETED"
        result = visit.told("예약처에 확인해 주세요.")
        assert result["status"] == "failed" and result["booking_result"]["outcome"] == "UNKNOWN"
        assert result["booking_result"].get("confirmed_start") is None
        (scope,) = live[0].owners
        record = client.app_state["booking"].store.get_proposal(scope, UUID(visit.proposal))
        assert record.resolved_at is None and len(kat.dials) == 1
        assert visit.entry() == visit.saved


def test_renamed_entry_cannot_be_confirmed_twice(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, "건강검진", deadline=True, single=True)
        assert visit.view["allowed_options"] == BOTH
        visit.approve().raise_for_status()
        visit.dialled(kat)
        first = visit.proposal
        # 아직 통화 중이다. 제목을 고쳐 새로 제안받아도 같은 예약을 또 확정할 수 없다.
        visit.rename("건강검진 예약")
        assert visit.proposal != first
        assert visit.view["allowed_options"] == ["inquire_only"]
        assert visit.approve().status_code == 422
        assert len(kat.dials) == 1


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_an_offer_made_during_the_call_is_closed_once_it_is_booked(
    proxy, live, kat, api, listed, deadline
):
    """통화하는 동안 일정을 고치고 같은 문자가 또 왔다. 확정했다고 하면서 옛 시각이나 마감을 또 알리지 않는다."""
    title = "건강검진" if deadline else "도예 수업"
    with shared_client(proxy) as client:
        visit = Visit(client, title, deadline=deadline, single=True)
        if deadline:
            _finish(api)
        else:
            _move(api, visit.view["approval"]["allowed_windows"][0])
        visit.approve().raise_for_status()
        visit.dialled(kat)
        contact = visit.plan["inquiry"] | {"destination": "시험 공방 접수처"}
        change = visit.plan | {"inquiry": contact, "expected_revision": visit.saved["revision"]}
        client.put(visit.uri, headers=visit.owner, json=change).raise_for_status()

        def tell():
            notice = _notice(visit.device, title)
            return visit.post("/api/notifications", notice)["proposal_ids"]

        def shown():
            found = client.get("/api/proposals", headers=visit.owner).raise_for_status()
            return [item["proposal_id"] for item in found.json()]

        new = tell()
        assert len(new) == 1 and shown() == new
        assert visit.report(kat) == 200
        visit.outcome("CONFIRMED")
        store, (scope,) = client.app_state["booking"].store, live[0].owners
        pid = UUID(visit.proposal)
        client.portal.call(until, lambda: store.get_proposal(scope, pid).resolved_at is not None)
        assert shown() == [] and tell() == [] and len(kat.dials) == 1


@pytest.mark.parametrize("ended", ["FAILED", "CANCELED"])
def test_a_booking_whose_call_was_cut_off_can_only_be_asked_about(
    proxy, kat, api, listed, monkeypatch, ended
):
    """보고 없이 끊긴 확정 전화는 이미 예약했을 수 있다. 확정은 다시 걸지 않고 문의만 남긴다."""
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.1)
    with shared_client(proxy) as client:
        visit = Visit(client, "건강검진", deadline=True, single=True)
        visit.approve().raise_for_status()
        _calling(client, visit.path, visit.owner)
        kat.state = ended
        assert visit.outcome("UNKNOWN")["message"] == "예약 처리 결과를 확인하지 못했어요."
        visit.rename("건강검진 예약")
        assert visit.view["allowed_options"] == ["inquire_only"]
        assert visit.approve().status_code == 422 and len(kat.dials) == 1
        # 예약됐는지 물어볼 길은 남는다. 가상 KAT는 도구 목록을 하나만 기억해 새로 준비한다.
        kat.state, kat.tools = "ACCEPTED", []
        visit.approve("inquire_only").raise_for_status()
        client.portal.call(until, lambda: len(kat.dials) == 2)
        assert kat.dials[1]["inputs"]["objective"] == "예약 가능한 시간만 문의합니다."
        _calling(client, visit.path, visit.owner)


def test_two_bookings_are_not_confirmed_at_the_same_time(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        checkup = Visit(client, "건강검진", deadline=True, single=True)
        lesson = Visit(client, owner=checkup.owner, single=True)
        # 두 승인 화면이 함께 열려 있다. 둘 다 같은 시간에 확정할 수 있다고 보여 준다.
        assert checkup.view["allowed_options"] == lesson.view["allowed_options"] == BOTH
        checkup.approve().raise_for_status()
        checkup.dialled(kat)
        # 통화 중에 화면을 다시 읽어도 선택은 그대로다. 겹치는지는 발신 직전에 확인한다.
        lesson.still_open()
        lesson.approve().raise_for_status()
        blocked = lesson.closed()
        assert blocked["message"].startswith("지금은 전화를 걸 수 없어요.")
        assert len(kat.dials) == 1 and lesson.entry() == lesson.saved

        assert checkup.report(kat) == 200
        done = checkup.outcome("CONFIRMED")
        # 일정에 적지 않은 예약이라 다음 제안의 빈 시간에서는 빠지지 않는다.
        assert done["message"].endswith(
            "Hearts 일정에는 적지 않았으니 다른 약속을 잡을 때 확인해 주세요."
        )
        # 확정할 수 없게 된 예약 변경은 고정 모델이 문의를 제안한다.
        _model(api)
        later = Visit(client, "피아노 수업", owner=checkup.owner, single=True)
        assert later.view["allowed_options"] == ["inquire_only"]
        assert len(kat.dials) == 1


@pytest.mark.parametrize("restarted", [False, True])
def test_open_offer_outlives_another_call_nobody_answered(
    proxy, kat, api, listed, monkeypatch, restarted
):
    """둘 다 열어 두고 하나만 전화했다. 받지 않아 아무도 잡지 않은 시간은 다른 예약이 쓸 수 있다."""
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.1)
    for _ in range(2):
        _finish(api)

    def finish(client):
        checkup.client = lesson.client = client
        lesson.still_open()
        kat.state = "NO_ANSWER"
        checkup.told("필요하면 직접 연락해 주세요.")
        lesson.still_open()
        assert len(kat.dials) == 1
        lesson.approve().raise_for_status()
        client.portal.call(until, lambda: len(kat.dials) == 2)

    with shared_client(proxy) as client:
        checkup = Visit(client, "건강검진", deadline=True, single=True)
        lesson = Visit(client, owner=checkup.owner, single=True)
        checkup.approve().raise_for_status()
        checkup.dialled(kat)
        _calling(client, checkup.path, checkup.owner)
        if not restarted:
            finish(client)
    if restarted:
        with shared_client(proxy) as client:
            finish(client)


def test_open_offer_still_asks_after_another_booking_took_the_time(proxy, kat, api, listed):
    """다른 예약이 그 시간에 확정돼도 열린 승인 화면은 닫히지 않고, 시간 문의는 그대로 걸 수 있다."""
    with shared_client(proxy) as client:
        checkup = Visit(client, "건강검진", deadline=True, single=True)
        lesson = Visit(client, owner=checkup.owner, single=True)
        checkup.approve().raise_for_status()
        checkup.dialled(kat)
        assert checkup.report(kat) == 200
        checkup.outcome("CONFIRMED")
        lesson.still_open()
        # 가상 KAT는 도구 목록을 하나만 기억한다. 처음 쓰는 문의 에이전트에는 아직 도구가 없다.
        kat.state, kat.tools = "ACCEPTED", []
        lesson.approve("inquire_only").raise_for_status()
        client.portal.call(until, lambda: len(kat.dials) == 2)
        assert kat.dials[1]["inputs"]["objective"] == "예약 가능한 시간만 문의합니다."
        _calling(client, lesson.path, lesson.owner)


def test_cancelled_run_still_tells_what_the_call_confirmed(proxy, kat, api, listed, monkeypatch):
    with shared_client(proxy) as client:
        service = client.app.state.phone
        visit = Visit(client, deadline=True)
        (run,) = client.app_state["checks"].runs.values()
        dial = service.client.make_phone_call
        cancelling = []

        async def cancelled_while_dialling(*args):
            receipt = await dial(*args)
            cancelling.append(asyncio.create_task(run.cancel()))
            await asyncio.sleep(0.05)
            return receipt

        monkeypatch.setattr(service.client, "make_phone_call", cancelled_while_dialling)
        visit.approve().raise_for_status()
        assert visit.closed()["status"] == "cancelled"
        assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "cancelled"
        assert done["message"].startswith("실행을 중단했어요. ")
        assert "예약을 확정했어요." in done["message"]
        assert len(cancelling) == len(kat.dials) == 1


def test_choosing_only_the_inquiry_never_confirms(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client)
        assert visit.view["allowed_options"] == BOTH
        visit.approve("inquire_only").raise_for_status()
        visit.dialled(kat)
        assert kat.dials[0]["inputs"]["objective"] == "예약 가능한 시간만 문의합니다."
        assert visit.report(kat, finished=False) == 400
        operation = kat.dials[0]["inputs"]["operationId"]
        slot = _korean(visit.view["approval"]["allowed_windows"][0]["start"])
        answer = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [slot]}
        headers, _ = sample_report(operation)
        assert client.post("/kat/result", headers=headers, json=answer).status_code == 200
        kat.state = "COMPLETED"
        assert visit.outcome("ANSWERED")["status"] == "completed"
        assert len(kat.dials) == 1


def test_number_removed_after_approval_is_not_dialled(proxy, kat, api, listed, monkeypatch):
    _finish(api)
    with shared_client(proxy) as client:
        service = client.app.state.phone
        visit = Visit(client)
        prepare = service.client.setup

        async def removed(**kwargs):
            # 승인과 발신 전 검사를 모두 통과한 뒤, KAT 준비를 기다리는 동안 목록에서 빠진다.
            ready = await prepare(**kwargs)
            service.client.settings = replace(service.client.settings, confirm_numbers=frozenset())
            return ready

        monkeypatch.setattr(service.client, "setup", removed)
        visit.approve().raise_for_status()
        closed = visit.closed()
        assert closed["status"] == "failed" and not closed.get("booking_result")
        assert closed["message"] == (
            "지금은 전화를 걸 수 없어요. 전화하거나 일정을 바꾸지 않았어요."
        )
        assert not kat.dials


def test_restart_without_the_number_closes_the_waiting_approval(
    proxy, kat, api, listed, monkeypatch
):
    with shared_client(proxy) as client:
        visit = Visit(client)
    monkeypatch.delenv("HEARTS_KAT_CONFIRM_NUMBERS")
    _finish(api)
    with shared_client(proxy) as client:
        visit.client = client
        closed = visit.closed()
        assert "조건이 달라져" in closed["message"]
        assert closed["message"].endswith("전화하거나 일정을 바꾸지 않았습니다.")
        assert client.get("/api/pending", headers=visit.owner).raise_for_status().json() == []
        assert visit.approve().status_code == 409
        assert not kat.events


def test_report_after_restart_finishes_the_same_call(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        time.sleep(0.5)
        # 통화 중에 서버가 내려가기 직전 보고만 저장된다. 결과로 옮기는 일은 다음 서버가 한다.
        slot = datetime.fromisoformat(visit.view["approval"]["allowed_windows"][1]["start"])
        start = slot.astimezone(KST).isoformat()
        assert visit.report(kat, finished=False, start=start) == 200
    kat.state = "COMPLETED"
    with shared_client(proxy) as client:
        visit.client = client
        done = visit.outcome("CONFIRMED")
        assert datetime.fromisoformat(done["booking_result"]["confirmed_start"]) == slot
        # 다시 기다리지 않으므로 일정은 옮기지 않고, 옮기지 않았다고 알린다.
        assert done["booking_result"]["calendar"] == "failed"
        assert done["message"].endswith("캘린더 수정 요청을 보내지 않았어요.")
        assert visit.entry() == visit.saved
        assert len(kat.dials) == 1


def test_restart_after_the_write_checks_the_entry_instead_of_writing_again(
    proxy, kat, api, listed, monkeypatch
):
    write = InquiryResources.update_guarded
    sent = []

    async def stuck(self, action, **kwargs):
        reply = await write(self, action, **kwargs)
        sent.append(reply.dispatch)
        await asyncio.Event().wait()

    monkeypatch.setattr(InquiryResources, "update_guarded", stuck)
    with shared_client(proxy) as client:
        visit = Visit(client)
        slot = visit.view["approval"]["allowed_windows"][0]
        _move(api, slot)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat) == 200
        client.portal.call(until, lambda: bool(sent))
    with shared_client(proxy) as client:
        visit.client = client
        done = visit.outcome("CONFIRMED")
        assert done["booking_result"]["calendar"] == "updated" and done["status"] == "completed"
        assert visit.moved_to(slot)
        assert sent == ["sent"] and len(kat.dials) == 1


@pytest.mark.parametrize(
    "broken,calendar", [("record_result", "updated"), ("try_claim", "unknown")]
)
def test_store_failure_still_ends_with_a_result(
    proxy, kat, api, listed, monkeypatch, broken, calendar
):
    async def failed(self, *args):
        raise ConnectionError("실행권 저장소에 연결하지 못했습니다.")

    monkeypatch.setattr(PersistentOperationStore, broken, failed)
    with shared_client(proxy) as client:
        visit = Visit(client)
        slot = visit.view["approval"]["allowed_windows"][0]
        _move(api, slot)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["booking_result"]["calendar"] == calendar
        if calendar == "updated":
            # 기록만 실패했다. 다시 쓰지 않고 원본의 버전으로 반영을 확인한다.
            assert visit.moved_to(slot) and done["status"] == "completed"
        else:
            assert visit.entry() == visit.saved and done["status"] == "partial_failed"
        assert len(kat.dials) == 1


def test_entry_edited_during_the_call_is_left_alone(proxy, kat, api, listed):
    with shared_client(proxy) as client:
        visit = Visit(client)
        _move(api, visit.view["approval"]["allowed_windows"][0])
        visit.approve().raise_for_status()
        visit.dialled(kat)
        change = visit.plan | {
            "title": "직접 고친 수업",
            "expected_revision": visit.saved["revision"],
        }
        edited = client.put(visit.uri, headers=visit.owner, json=change).raise_for_status().json()
        assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "partial_failed"
        assert done["booking_result"]["calendar"] == "failed"
        assert done["message"].endswith("캘린더 수정 요청을 보내지 않았어요.")
        assert visit.entry() == edited and len(kat.dials) == 1


@pytest.mark.parametrize(
    "state,deadline,told",
    [
        ("COMPLETED", False, "예약 처리 결과를 확인하지 못했어요."),
        ("COMPLETED", True, "예약 처리 결과를 확인하지 못했어요."),
        ("NO_ANSWER", False, "상대가 전화를 받지 않았거나 통화 중이어서 예약을 옮기지 못했어요."),
        ("BUSY", True, "상대가 전화를 받지 않았거나 통화 중이어서 예약하지 못했어요."),
    ],
)
def test_call_without_a_report_is_told_as_unknown_or_not_reached(
    proxy, live, kat, api, listed, monkeypatch, state, deadline, told
):
    sink = live[0]
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.1)
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=deadline)
        visit.approve().raise_for_status()
        _calling(client, visit.path, visit.owner)
        assert ("result", visit.path[10:]) not in sink.messages
        kat.state = state
        done = visit.outcome("UNKNOWN")
        assert done["status"] == "failed"
        assert done["message"].startswith(told)
        # 보고가 끝내 없어도 결과 알림은 한 번 간다.
        client.portal.call(until, lambda: ("result", visit.path[10:]) in sink.messages)
        assert done["result_version"] == 1
        assert visit.entry() == visit.saved and len(kat.dials) == 1


@pytest.mark.parametrize("error", [OperationalError, InsufficientPrivilege])
def test_server_starts_and_promises_no_calendar_without_the_operation_store(
    proxy, kat, api, listed, monkeypatch, caplog, error
):
    async def denied(self):
        raise error("비공개 원문")

    monkeypatch.setattr(PersistentOperationStore, "setup", denied)
    with shared_client(proxy) as client:
        visit = Visit(client)
        assert visit.view["allowed_options"] == BOTH
        assert visit.view["approval"]["calendar_effect"] == "none"
        assert "캘린더 일정은 바꾸지 않습니다." in visit.view["approval"]["objective"]
    assert error.__name__ in caplog.text and "비공개 원문" not in caplog.text


def test_bedrock_reads_the_offer_the_server_made(proxy, kat, listed, aws_client, monkeypatch):
    # 고정 모델에서도 서버가 제안을 만든다. 그 호출 기록을 다음 모델 요청에 그대로 실을 수 있어야 한다.
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_unit")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    converse = aws_client.return_value.converse
    converse.side_effect = [bedrock_response({"text": "확정 결과를 확인했습니다."}, "end_turn")] * 2
    with shared_client(proxy) as client:
        visit = Visit(client)
        assert visit.view["allowed_options"] == BOTH
        converse.assert_not_called()
        visit.approve().raise_for_status()
        _calling(client, visit.path, visit.owner)
        converse.assert_not_called()
        assert visit.report(kat) == 200
        # 모델이 일정을 옮기지 않았으므로 확정만 알린다. 한 번 더 물어도 같은 호출 기록을 쓴다.
        assert visit.outcome("CONFIRMED")["status"] == "partial_failed"
        blocks = [b for m in converse.call_args.kwargs["messages"] for b in m["content"]]
        used = [b["toolUse"]["name"] for b in blocks if "toolUse" in b]
        assert used == ["inspect_booking", "check_availability", "propose_booking"]
        assert len([b for b in blocks if "toolResult" in b]) == 3
        assert len(kat.dials) == 1


@pytest.mark.parametrize("numbers", ["", "02-000-0001"], ids=["empty", "other-number"])
def test_every_other_number_still_only_asks(proxy, kat, monkeypatch, numbers):
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", numbers)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    with shared_client(proxy) as client:
        visit = Visit(client, single=True)
        assert visit.view["allowed_options"] == ["inquire_only"]
        assert visit.view.get("confirm_before") is None
        assert visit.view.get("duration_minutes") is None
        assert visit.approve().status_code == 422
        assert not kat.events


def test_inbox_confirmation_requires_listed_option_and_current_card(proxy, live, kat, api, listed):
    from .test_booking_inbox import _actions, _post, _wait

    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=True)
        action = "booking_confirm_within_limits"
        card = _wait(client, visit.owner, action)
        assert _actions(card) == {"booking_decline", "booking_inquire_only", action}
        assert "확정" in card["message"]
        assert any("확정할 수 있는 기한" in line for line in card["details"])
        assert not kat.dials
        _post(client, visit.owner, card, action)
        visit.dialled(kat)
        _post(client, visit.owner, card, action, 409)
        assert len(kat.dials) == 1
