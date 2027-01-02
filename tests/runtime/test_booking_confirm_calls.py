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
from app.runtime.check_execution import CheckExecution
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
    _polled,
)
from .test_booking_inquiries import live as live

pytestmark = [pytest.mark.runtime_db, pytest.mark.booking_phone_db]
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
            time.sleep(0.01)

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
                "pending",
                "running",
                "verification_pending",
                "waiting_approval",
            ):
                return reply.json()
            assert time.monotonic() < deadline, reply.text
            time.sleep(0.01)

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
            time.sleep(0.01)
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


def _asking_card(visit):
    """시간만 물을 수 있는 승인 카드의 상세 문구."""
    from .test_booking_inbox import _actions, _wait

    card = _wait(visit.client, visit.owner, "booking_inquire_only")
    assert _actions(card) == {"booking_decline", "booking_inquire_only"}
    return card["details"]


def _finish(api):
    # 발신을 접수한 뒤 남은 일을 정리하는 모델 호출 한 번
    api[1].append(response(message("확정 결과를 기다립니다.")))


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

        assert visit.approve().status_code == 200
        visit.dialled(kat)
        # 통화하는 동안에는 끝났다고 하지 않고, 실행 자리와 일정도 그대로 둔다. 발신부의 최소
        # 조회 간격을 지나 상태 조회가 이어진 뒤에도 한 번 읽고 끝내지 않는지 확인한다.
        _polled(client, kat, 2)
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
        # 일정도 서버가 확인한 시각으로 옮겨 남은 판단이 없다. 확정한 시각을 모델에 보내지 않는다.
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


@pytest.mark.parametrize("answer", ["down", "only-text", "other-time"])
def test_confirmed_change_moves_the_entry_whatever_the_model_would_answer(
    proxy, kat, api, listed, answer
):
    """예약만 옮겨지고 일정이 옛 시각에 남지 않는다. 승인한 시각으로 확정됐는지는 서버가 이미 안다."""
    with shared_client(proxy) as client:
        visit = Visit(client)
        slot, other = visit.view["approval"]["allowed_windows"]
        reply = {
            "down": {"status_code": 500, "json": {"error": {"message": "장애"}}},
            "only-text": response(message("예약을 옮겼습니다.")),
            "other-time": response(call("update_booking_calendar", **other)),
        }[answer]
        api[1].extend([reply] * 4)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "completed", done["message"]
        assert done["booking_result"]["calendar"] == "updated"
        assert visit.moved_to(slot) and len(kat.dials) == 1


@pytest.mark.parametrize("saved", ["execute_one", "propose"], ids=["confirmed", "requested"])
def test_restart_before_the_write_still_moves_the_entry_once(
    proxy, kat, api, listed, monkeypatch, saved
):
    """확정이나 일정 요청까지 저장하고 서버가 바뀌었다. 다음 서버가 다시 전화하지 않고 이어서 한 번 옮긴다."""
    step, write = getattr(CheckExecution, saved), InquiryResources.update_guarded
    reached, writes = [], []

    async def stuck(self, *args):
        await step(self, *args)
        reached.append(saved)
        await asyncio.Event().wait()

    async def counted(self, action, **kwargs):
        writes.append(action.operation_id)
        return await write(self, action, **kwargs)

    monkeypatch.setattr(InquiryResources, "update_guarded", counted)
    with monkeypatch.context() as patch, shared_client(proxy) as client:
        patch.setattr(CheckExecution, saved, stuck)
        visit = Visit(client)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat) == 200
        client.portal.call(until, lambda: bool(reached))
        assert not writes
    with shared_client(proxy) as client:
        visit.client = client
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "completed", done["message"]
        assert visit.moved_to(visit.view["approval"]["allowed_windows"][0])
        assert len(writes) == len(kat.dials) == 1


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
        told = "이 예약은 앞선 전화로 이미 처리됐을 수 있어 지금은 시간만 물을 수 있어요."
        assert told in _asking_card(visit)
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
        _finish(api)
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
        # 확정 버튼이 없는 까닭을 승인 화면에서 말한다.
        assert any("잡을 수 있는 시간과 겹쳐" in line for line in _asking_card(later))
        assert len(kat.dials) == 1


def test_times_held_by_an_earlier_call_are_refused_before_they_are_saved(
    proxy, live, kat, api, listed
):
    """앞서 확정한 시간을 또 고르면 저장하기 전에 알린다. 저장하면 시간만 묻고 끝나 고칠 화면이 없다."""
    from . import test_notice_proposals as notices

    with shared_client(proxy) as client:
        visit = Visit(client, "건강검진", deadline=True, single=True)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat) == 200
        visit.outcome("CONFIRMED")
        (taken,) = visit.view["approval"]["allowed_windows"]

        at = notices.soon(3)
        notices.put_event(client, visit.owner, "발표 준비", at - timedelta(minutes=10))
        api[1].extend([notices.reads("도예 수업", starts=at), notices.judges()])
        notice = _notice(visit.device, f"{notices.spoken(at)} 도예 수업 예약입니다")
        (proposal,) = visit.post("/api/notifications", notice)["proposal_ids"]
        before = notices.plans(client, visit.owner)

        def choose(window):
            body = notices.contact(window, ends_at=(at + timedelta(minutes=30)).isoformat())
            return client.put(f"/api/proposals/{proposal}", headers=visit.owner, json=body)

        refused = choose(taken)
        assert refused.status_code == 422 and "겹치지 않는 희망 시간" in refused.json()["detail"]
        assert notices.plans(client, visit.owner) == before
        # 같은 화면에서 다른 시간을 고르면 확정까지 맡길 수 있다.
        free = choose(notices.period(at + timedelta(hours=4))).raise_for_status()
        visit.check(free.json()["proposal_id"])
        assert visit.view["allowed_options"] == BOTH and len(kat.dials) == 1


@pytest.mark.parametrize("kind", ["moved", "written"])
def test_a_held_time_already_in_the_calendar_does_not_refuse_the_free_ones(
    proxy, live, kat, api, listed, kind
):
    """앞서 잡은 시간이 일정에도 있으면 제안에서 저절로 빠진다. 함께 고른 빈 시간은 확정까지 맡길 수 있다."""
    from . import test_notice_proposals as notices

    new = kind == "written"
    with shared_client(proxy) as client:
        visit = Visit(client, "건강검진" if new else "도예 수업", deadline=new, single=True)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        assert visit.report(kat) == 200
        visit.outcome("CONFIRMED")
        (taken,) = visit.view["approval"]["allowed_windows"]

        at = notices.soon(3)
        notices.put_event(client, visit.owner, "주간 회의", at - timedelta(minutes=10))
        api[1].extend([notices.reads("바이올린 수업", starts=at), notices.judges()])
        notice = _notice(visit.device, f"{notices.spoken(at)} 바이올린 수업 예약입니다")
        (proposal,) = visit.post("/api/notifications", notice)["proposal_ids"]
        free = notices.period(at + timedelta(hours=5))
        body = notices.contact(taken, free, ends_at=(at + timedelta(minutes=30)).isoformat())

        def choose():
            return client.put(f"/api/proposals/{proposal}", headers=visit.owner, json=body)

        if new:
            # 새 예약은 일정에 적지 않아 빈 시간으로 보인다. 사용자가 직접 적기 전에는 함께 골라도 거절한다.
            refused = choose()
            assert refused.status_code == 422 and "앞서 맡긴 전화" in refused.json()["detail"]
            entry = {"title": "건강검진 방문", "window": taken}
            uri = f"/api/calendar/events/{uuid4()}"
            client.put(uri, headers=visit.owner, json=entry).raise_for_status()
        else:
            assert visit.moved_to(taken)
        visit.check(choose().raise_for_status().json()["proposal_id"])
        assert visit.view["allowed_options"] == BOTH and len(kat.dials) == 1
        (slot,) = visit.view["approval"]["allowed_windows"]
        assert datetime.fromisoformat(slot["start"]) == datetime.fromisoformat(free["start"])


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
        _calling(client, visit.path, visit.owner)
        _polled(client, kat, 1)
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


@pytest.mark.parametrize("change", ["edited", "taken"])
def test_change_by_the_user_during_the_call_is_left_alone(proxy, kat, api, listed, change):
    """통화하는 동안 본인이 일정을 고쳤거나 확정된 시각에 새 약속을 적었다. 서버가 덮어쓰지 않는다."""
    with shared_client(proxy) as client:
        visit = Visit(client)
        visit.approve().raise_for_status()
        visit.dialled(kat)
        if change == "edited":
            uri, body = visit.uri, visit.plan | {"expected_revision": visit.saved["revision"]}
        else:
            uri = f"/api/calendar/events/{uuid4()}"
            body = {"window": visit.view["approval"]["allowed_windows"][0]}
        body = body | {"title": "직접 적은 일정"}
        client.put(uri, headers=visit.owner, json=body).raise_for_status()
        kept = visit.entry()
        assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "partial_failed"
        assert done["booking_result"]["calendar"] == "failed"
        assert done["message"].endswith("캘린더 수정 요청을 보내지 않았어요.")
        assert visit.entry() == kept and len(kat.dials) == 1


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
        # 변경이 거절되면 옮길 일정이 없다. 마무리는 모델에 맡기며, 이때 앞의 호출 기록을 함께 보낸다.
        assert visit.report(kat, outcome="DECLINED", start="") == 200
        assert visit.outcome("DECLINED")["status"] == "failed"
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


def test_a_number_written_alike_in_both_lists_can_confirm(proxy, live, kat, listed, monkeypatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "02-000-0000")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    with shared_client(proxy) as client:
        assert Visit(client).view["allowed_options"] == BOTH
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
