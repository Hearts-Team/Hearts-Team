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

from app import playground
from app.integration.connectors.kat import KatClient
from app.runtime.router import BOOKING_HEADER
from tests.interaction.test_phone import sample_report

from .api_helpers import issue, shared_client, wait_for_run
from .openai_helpers import message, response
from .run_helpers import until
from .test_bedrock import aws_client as aws_client
from .test_bedrock import response as bedrock_response
from .test_booking_inquiries import (
    NUMBER,
    _device,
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

    def __init__(self, client, title="도예 수업", **options):
        self.client = client
        self.owner = {"X-API-Key": issue(client, uuid4().hex)["api_key"], BOOKING_HEADER: "2"}
        self.device = _device(client, self.owner)
        self.uri, self.plan, self.saved = _plan(client, self.owner, title, **options)
        self.open(title)

    def rename(self, title):
        """일정의 제목만 고쳐 다시 알린다. 원본의 버전이 바뀌어 새 제안이 된다."""
        change = self.plan | {"title": title, "expected_revision": self.saved["revision"]}
        self.client.put(self.uri, headers=self.owner, json=change).raise_for_status()
        self.open(title)

    def open(self, title):
        client = self.client
        received = self.post("/api/notifications", _notice(self.device, title))
        (self.proposal,) = received["proposal_ids"]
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


def _finish(api):
    # 발신을 접수한 뒤 남은 일을 정리하는 모델 호출 한 번
    api[1].append(response(message("확정 결과를 기다립니다.")))


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_listed_number_is_confirmed_once_and_reported_back(
    proxy, live, kat, api, listed, route, deadline
):
    sink = live[0]
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=deadline)
        approval = visit.view["approval"]
        # 모델에게 묻지 않고 두 선택과 희망 시간 전부를 함께 보여 준다.
        assert not api[0] and not kat.events
        assert visit.view["allowed_options"] == BOTH
        assert len(approval["allowed_windows"]) == 2
        assert approval["calendar_effect"] == "none" and approval["disclosure_fields"] == []
        assert NUMBER not in json.dumps(visit.view)
        dial_before = datetime.fromisoformat(visit.view["dial_before"])
        confirm_before = datetime.fromisoformat(visit.view["confirm_before"])
        assert confirm_before - dial_before == timedelta(minutes=5)
        if deadline:
            assert visit.view.get("duration_minutes") is None
            assert "허용 시간 안에 시작하는 신규 예약" in approval["objective"]
        else:
            assert visit.view["duration_minutes"] == 30
            assert "30분 전체가 허용 시간 안에 들면" in approval["objective"]
            assert "기존 예약 시각을 알립니다" in approval["objective"]
            assert "캘린더 일정은 바꾸지 않습니다." in approval["objective"]

        assert visit.approve().status_code == 200
        first = visit.outcome("UNKNOWN")
        assert first["booking_result"]["summary"] == "예약 처리 결과를 확인하지 못했어요."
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

        for _ in range(2):
            assert visit.report(kat) == 200
        done = visit.outcome("CONFIRMED")
        assert done["status"] == "completed"
        assert done["result_version"] == first["result_version"] + 1
        booked = done["booking_result"]
        window = approval["allowed_windows"][0]
        assert datetime.fromisoformat(booked["confirmed_start"]) == datetime.fromisoformat(
            window["start"]
        )
        if deadline:
            assert booked.get("confirmed_end") is None
        else:
            assert datetime.fromisoformat(booked["confirmed_end"]) == datetime.fromisoformat(
                window["end"]
            )
            assert booked["summary"].endswith("캘린더 일정은 바꾸지 않았어요.")
        assert booked["calendar"] == "not_requested"
        assert visit.entry() == visit.saved
        client.portal.call(until, lambda: sink.messages.count(("result", visit.path[10:])) >= 1)

        # 확정한 일은 다시 제안하지 않고 다시 전화하지도 않는다.
        store = client.app_state["booking"].store
        (scope,) = sink.owners
        pid = UUID(visit.proposal)
        client.portal.call(until, lambda: store.get_proposal(scope, pid).resolved_at is not None)
        assert client.get("/api/proposals", headers=visit.owner).json() == []
        assert len(kat.dials) == 1


def test_confirmation_outside_the_approval_is_kept_but_not_told_as_done(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client)
        visit.approve().raise_for_status()
        first = visit.outcome("UNKNOWN")
        outside = (datetime.now(KST) + timedelta(days=3)).replace(microsecond=0)
        assert visit.report(kat, start=outside.isoformat()) == 200
        deadline = time.monotonic() + 10
        while (latest := visit.outcome("UNKNOWN"))["result_version"] == first["result_version"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        summary = latest["booking_result"]["summary"]
        assert "예약을 옮겼다고 연락받았어요. 승인한 시간대를 벗어났어요." in summary
        assert summary.endswith("예약처에 확인해 주세요.") and latest["status"] == "failed"
        assert latest["booking_result"].get("confirmed_start") is None
        assert visit.entry() == visit.saved and len(kat.dials) == 1


def test_taking_back_the_confirmation_leaves_it_unconfirmed(proxy, live, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=True)
        visit.approve().raise_for_status()
        visit.outcome("UNKNOWN")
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


def test_renamed_entry_cannot_be_confirmed_twice(proxy, kat, api, listed):
    _finish(api)
    with shared_client(proxy) as client:
        visit = Visit(client, "건강검진", deadline=True, single=True)
        assert visit.view["allowed_options"] == BOTH
        visit.approve().raise_for_status()
        visit.outcome("UNKNOWN")
        first = visit.proposal
        # 아직 통화 중이다. 제목을 고쳐 새로 제안받아도 같은 예약을 또 확정할 수 없다.
        visit.rename("건강검진 예약")
        assert visit.proposal != first
        assert visit.view["allowed_options"] == ["inquire_only"]
        assert visit.approve().status_code == 422
        assert len(kat.dials) == 1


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
        visit.outcome("UNKNOWN")
        assert kat.dials[0]["inputs"]["objective"] == "예약 가능한 시간만 문의합니다."
        assert visit.report(kat) == 400
        operation = kat.dials[0]["inputs"]["operationId"]
        slot = visit.view["approval"]["allowed_windows"][0]["start"]
        answer = {"operationId": operation, "outcome": "ANSWERED", "alternatives": [slot]}
        headers, _ = sample_report(operation)
        assert client.post("/kat/result", headers=headers, json=answer).status_code == 200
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
            "승인한 방식으로 전화할 수 없어요. 전화하거나 일정을 바꾸지 않았어요."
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
        visit.outcome("UNKNOWN")
        # 서버가 내려가기 직전에 보고만 저장된다. 결과로 옮기는 일은 다음 서버가 한다.
        slot = datetime.fromisoformat(visit.view["approval"]["allowed_windows"][1]["start"])
        start = slot.astimezone(KST).isoformat()
        assert visit.report(kat, finished=False, start=start) == 200
    kat.state = "COMPLETED"
    with shared_client(proxy) as client:
        visit.client = client
        done = visit.outcome("CONFIRMED")
        assert datetime.fromisoformat(done["booking_result"]["confirmed_start"]) == slot
        assert len(kat.dials) == 1


def test_bedrock_reads_the_offer_the_server_made(proxy, kat, listed, aws_client, monkeypatch):
    # 고정 모델에서도 서버가 제안을 만든다. 그 호출 기록을 다음 모델 요청에 그대로 실을 수 있어야 한다.
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_unit")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    converse = aws_client.return_value.converse
    converse.side_effect = [bedrock_response({"text": "확정 결과를 기다립니다."}, "end_turn")]
    with shared_client(proxy) as client:
        visit = Visit(client, deadline=True)
        assert visit.view["allowed_options"] == BOTH
        converse.assert_not_called()
        visit.approve().raise_for_status()
        visit.outcome("UNKNOWN")
        converse.assert_called_once()
        blocks = [b for m in converse.call_args.kwargs["messages"] for b in m["content"]]
        used = [b["toolUse"]["name"] for b in blocks if "toolUse" in b]
        assert used == ["inspect_booking", "check_availability", "propose_booking"]
        assert len([b for b in blocks if "toolResult" in b]) == 3
        assert visit.report(kat) == 200
        assert visit.outcome("CONFIRMED")["status"] == "completed"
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
        visit = Visit(client)
        action = "booking_confirm_within_limits"
        card = _wait(client, visit.owner, action)
        assert _actions(card) == {"booking_decline", "booking_inquire_only", action}
        assert "확정" in card["message"]
        assert any("확정할 수 있는 기한" in line for line in card["details"])
        assert not kat.dials
        _post(client, visit.owner, card, action)
        visit.outcome("UNKNOWN")
        _post(client, visit.owner, card, action, 409)
        assert len(kat.dials) == 1
