"""예약처와 말하지 못하고 끝난 확인 뒤에 같은 일을 다시 돕기. 실제 PostgreSQL과 가상 KAT로 승인까지 잇는다."""

import asyncio
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.contracts import IncomingNotification
from app.integration.connectors.kat import KatClient, KatError
from app.interaction import phone
from app.runtime import graph

from .api_helpers import shared_client
from .test_booking_confirm_calls import BOTH, Visit, _finish
from .test_booking_confirm_calls import kat as kat
from .test_booking_confirm_calls import listed as listed
from .test_booking_inquiries import _calling, _notice
from .test_booking_inquiries import live as live
from .test_notice_proposals import put_event

pytestmark = [pytest.mark.runtime_db, pytest.mark.booking_phone_db]
TITLE = "도예 수업"
MISSED = "자동으로 다시 걸지 않으니 필요하면 직접 연락해 주세요."


@pytest.fixture(autouse=True)
def auto(kat, monkeypatch):
    # 처음부터 새로 접수한 확인이면 모델에 묻지 않고 승인 화면을 연다. 모델을 부르면 시험이 실패한다.
    # live가 모델을 고정한 뒤에 바꿔야 하므로 kat 다음에 실행한다.
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)


def again(visit, title=TITLE):
    """같은 예약을 알리는 다음 문자."""
    return visit.post("/api/notifications", _notice(visit.device, title))["proposal_ids"]


def hold(visit, live):
    """종료 기록의 인계를 마친 뒤, 마지막 제안에 남은 보류."""
    client, (scope,) = visit.client, live[0].owners
    client.portal.call(client.app_state["checks"].delivery.drain_once)
    records = client.app_state["booking"].store.problem(scope, UUID(visit.proposal))
    return records[-1].hold


def together(visit, live):
    """같은 예약을 알리는 문자 두 통이 동시에 왔을 때의 제안."""
    client, (scope,) = visit.client, live[0].owners
    notices = [IncomingNotification(**_notice(visit.device, TITLE)) for _ in range(2)]

    async def receive():
        booking = client.app_state["booking"]
        return await asyncio.gather(*(booking.receive(scope, notice) for notice in notices))

    return [str(pid) for received in client.portal.call(receive) for pid in received.proposal_ids]


def unanswered(visit, kat, monkeypatch):
    """통화는 끝났지만 보고가 없어 결과를 모른다."""
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.1)
    visit.approve("inquire_only").raise_for_status()
    _calling(visit.client, visit.path, visit.owner)
    kat.state = "COMPLETED"
    visit.outcome("UNKNOWN")


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
@pytest.mark.parametrize("ending", ["expired", "stale"])
def test_a_check_that_ended_without_a_call_is_offered_again(
    proxy, live, kat, api, monkeypatch, ending, deadline
):
    with shared_client(proxy) as client, monkeypatch.context() as clock:
        if ending == "expired":
            clock.setattr(graph, "APPROVAL_TTL", timedelta(seconds=1.2))
        visit = Visit(client, TITLE, deadline=deadline)
        first, slots = visit.proposal, visit.view["approval"]["allowed_windows"]
        if ending == "stale":
            # 승인을 기다리는 동안에는 또 제안하지 않는다.
            assert again(visit) == []
            start = datetime.fromisoformat(slots[0]["start"])
            uri, _, bank = put_event(client, visit.owner, "은행", start)
        ended = visit.closed()
        assert ended["status"] == "cancelled"
        assert ended["message"].endswith("전화하거나 일정을 바꾸지 않았습니다.")
        assert hold(visit, live) == "released"
        clock.undo()
        if ending == "stale":
            client.delete(uri, headers=visit.owner, params={"revision": bank["revision"]})

        visit.open(TITLE)
        assert visit.proposal != first
        assert visit.view["approval"]["allowed_windows"] == slots
        unanswered(visit, kat, monkeypatch)
        # 전화에 진입한 일은 결과를 몰라도 다시 맡지 않는다.
        assert hold(visit, live) == "accepted" and again(visit) == []
        assert len(kat.dials) == 1 and api[0] == []


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_a_call_that_never_went_out_can_be_approved_again(
    proxy, live, kat, api, monkeypatch, deadline
):
    """승인했지만 KAT를 준비하지 못해 전화가 나가지 않았다. 다음 문자에서 다시 승인하면 한 통만 건다."""
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE, deadline=deadline)
        first, slots = visit.path, visit.view["approval"]["allowed_windows"]

        async def broken(self, **kwargs):
            raise KatError("가상 장애")

        _finish(api)
        with monkeypatch.context() as outage:
            outage.setattr(KatClient, "setup", broken)
            visit.approve("inquire_only").raise_for_status()
            ended = visit.closed()
        assert ended["status"] == "failed" and not ended.get("booking_result")
        assert ended["message"].endswith("전화하거나 일정을 바꾸지 않았어요.")
        assert hold(visit, live) == "released" and not kat.dials

        visit.open(TITLE)
        assert visit.path != first
        assert visit.view["approval"]["allowed_windows"] == slots
        unanswered(visit, kat, monkeypatch)
        assert hold(visit, live) == "accepted" and again(visit) == []
    # 앞 실행의 발신 이력은 새 실행의 것으로 바뀌었다. 다시 켜도 손상으로 보지 않는다.
    with shared_client(proxy) as client:
        assert not client.app_state["checks"].ledger.quarantined
        old = client.get(first, headers=visit.owner).raise_for_status().json()
        assert old["message"] == ended["message"]
        client.get(visit.path, headers=visit.owner).raise_for_status()
        assert len(kat.dials) == 1


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_a_call_the_restart_stopped_before_dialing_can_be_approved_again(
    proxy, live, kat, api, monkeypatch, deadline
):
    """전화를 준비하는 사이 서버가 내려갔다. 걸지 않은 것이 확인되므로 모른다고 하지 않고 다시 돕는다."""
    preparing = asyncio.Event()

    async def stuck(self, **kwargs):
        preparing.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as halt, shared_client(proxy) as client:
        halt.setattr(KatClient, "setup", stuck)
        visit = Visit(client, TITLE, deadline=deadline)
        first = visit.path
        visit.approve("inquire_only").raise_for_status()
        client.portal.call(preparing.wait)
    _finish(api)
    with shared_client(proxy) as client:
        visit.client = client
        ended = visit.closed()
        assert ended["status"] == "failed" and not ended.get("booking_result")
        assert ended["message"].endswith("전화하거나 일정을 바꾸지 않았어요.")
        assert hold(visit, live) == "released" and not kat.events

        visit.open(TITLE)
        assert visit.path != first
        visit.approve("inquire_only").raise_for_status()
        _calling(client, visit.path, visit.owner)
        assert len(kat.dials) == 1


def test_a_call_that_may_have_happened_is_never_repeated(proxy, live, kat, api, monkeypatch):
    """전화한 뒤 일정을 고치면 새 제안이 생긴다. 승인해도 걸지 않고, 그 뒤로는 또 제안하지 않는다."""
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE)
        unanswered(visit, kat, monkeypatch)
        renamed = TITLE + " 확인"
        visit.rename(renamed)
        _finish(api)
        visit.approve("inquire_only").raise_for_status()
        ended = visit.closed()
        assert ended["message"].endswith("전화하거나 일정을 바꾸지 않았어요.")
        assert hold(visit, live) == "released" and again(visit, renamed) == []
        assert len(kat.dials) == 1


def test_two_checks_that_both_never_dialed_are_offered_again(proxy, live, kat, api, monkeypatch):
    """먼저 승인한 전화를 준비하는 사이 고친 일정도 승인했다. 두 전화 모두 나가지 않았으면 다시 돕는다."""
    preparing, ready = asyncio.Event(), asyncio.Event()

    async def broken(self, **kwargs):
        preparing.set()
        await ready.wait()
        raise KatError("가상 장애")

    renamed = TITLE + " 확인"
    with shared_client(proxy) as client:
        with monkeypatch.context() as outage:
            outage.setattr(KatClient, "setup", broken)
            visit = Visit(client, TITLE)
            first = visit.path
            _finish(api)
            _finish(api)
            visit.approve("inquire_only").raise_for_status()
            client.portal.call(preparing.wait)
            visit.rename(renamed)
            visit.approve("inquire_only").raise_for_status()
            # 앞의 전화가 나갔는지 아직 모른다.
            assert visit.closed()["status"] == "failed"
            assert hold(visit, live) == "released" and again(visit, renamed) == []
            client.portal.call(ready.set)
            second, visit.path = visit.path, first
            assert visit.closed()["message"].endswith("전화하거나 일정을 바꾸지 않았어요.")
        assert not kat.dials and hold(visit, live) == "released"
        visit.open(renamed)
        assert visit.path not in (first, second)


@pytest.mark.parametrize("deadline", [False, True], ids=["reschedule", "new-booking"])
def test_an_ignored_check_after_a_call_is_not_offered_with_every_message(
    proxy, live, kat, api, monkeypatch, deadline
):
    """전화했지만 결과를 모른다. 제목을 고쳐 다시 나온 확인을 승인하지 않고 두었다."""
    renamed = TITLE + " 확인"
    with shared_client(proxy) as client, monkeypatch.context() as clock:
        visit = Visit(client, TITLE, deadline=deadline)
        unanswered(visit, kat, monkeypatch)
        clock.setattr(graph, "APPROVAL_TTL", timedelta(seconds=1.2))
        visit.rename(renamed)
        assert visit.closed()["status"] == "cancelled"
        assert hold(visit, live) == "released"
        # 앞의 전화로 이미 예약됐을 수 있다. 문자마다 승인 화면을 새로 열지 않는다.
        assert again(visit, renamed) == [] and len(kat.dials) == 1


@pytest.mark.parametrize("ending", ["rejected", "cancelled"])
def test_a_check_the_user_stopped_stays_quiet(proxy, live, kat, api, ending):
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE)
        if ending == "rejected":
            approval = visit.view["approval"]["approval_id"]
            visit.post(visit.path + "/decision", {"approval_id": approval, "approve": False})
        else:
            visit.post(visit.path + "/cancel", None)
        assert visit.closed()["status"] == "cancelled"
        assert hold(visit, live) == "accepted" and again(visit) == []
        assert not kat.events and api[0] == []


@pytest.mark.parametrize(
    ("state", "deadline", "option"),
    [
        ("NO_ANSWER", False, "confirm_within_limits"),
        ("BUSY", True, "confirm_within_limits"),
        ("REJECTED", False, "inquire_only"),
    ],
)
def test_a_call_nobody_answered_can_be_approved_again(
    proxy, live, kat, api, listed, monkeypatch, state, deadline, option
):
    """받지 않아 돕지 못한 일은 다음 문자에서 다시 돕는다. 저절로 제안하거나 다시 걸지는 않는다."""
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE, deadline=deadline)
        first = visit.path
        for _ in range(2):
            _finish(api)
        visit.approve(option).raise_for_status()
        _calling(client, visit.path, visit.owner)
        # 벨이 울리는 동안에는 또 제안하지 않는다.
        assert again(visit) == []
        kat.state = state
        ended = visit.outcome("UNKNOWN")
        assert ended["message"].endswith(MISSED) and hold(visit, live) == "released"
        client.portal.call(client.app_state["booking"].review_due)
        assert client.get("/api/proposals", headers=visit.owner).json() == []
        assert len(kat.dials) == 1

        (proposal,) = together(visit, live)
        assert again(visit) == []
        visit.check(proposal)
        assert visit.path != first and visit.view["allowed_options"] == BOTH
        assert len(kat.dials) == 1
        kat.state = "ACCEPTED"
        monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.1)
        visit.approve(option).raise_for_status()
        _calling(client, visit.path, visit.owner)
        # 이번에는 통화했지만 결과를 모른다. 이미 바뀌었을 수 있어 더 제안하지 않는다.
        kat.state = "COMPLETED"
        assert visit.outcome("UNKNOWN")["message"] == "예약 처리 결과를 확인하지 못했어요."
        assert hold(visit, live) == "accepted" and again(visit) == []
        assert len(kat.dials) == 2
    # 앞 실행의 발신 이력은 새 실행의 것으로 바뀌었다. 다시 켜도 손상으로 보지 않는다.
    with shared_client(proxy) as client:
        assert not client.app_state["checks"].ledger.quarantined
        old = client.get(first, headers=visit.owner).raise_for_status().json()
        assert old["message"] == ended["message"]
        assert len(kat.dials) == 2


def test_a_call_found_unanswered_after_a_restart_is_offered_again(proxy, live, kat, api):
    """통화 중에 다시 켜져 미확인으로 닫힌 뒤, 받지 않았다고 확인되면 그때 다시 돕는다."""
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE)
        first = visit.path
        visit.approve("inquire_only").raise_for_status()
        _calling(client, visit.path, visit.owner)
    with shared_client(proxy) as client:
        visit.client = client
        visit.outcome("UNKNOWN")
        assert hold(visit, live) == "accepted" and again(visit) == []
        kat.state = "NO_ANSWER"
        visit.told(MISSED)
        assert hold(visit, live) == "released"
        visit.open(TITLE)
        assert visit.path != first
        kat.state = "ACCEPTED"
        visit.approve("inquire_only").raise_for_status()
        _calling(client, visit.path, visit.owner)
        assert len(kat.dials) == 2


def test_a_call_the_user_stopped_stays_quiet_when_nobody_answers(proxy, live, kat, api):
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE)
        visit.approve("inquire_only").raise_for_status()
        _calling(client, visit.path, visit.owner)
        visit.post(visit.path + "/cancel", None)
        kat.state = "NO_ANSWER"
        assert visit.told(MISSED)["status"] == "cancelled"
        assert hold(visit, live) == "accepted" and again(visit) == []
        assert len(kat.dials) == 1


@pytest.mark.parametrize("late", [False, True])
def test_a_reported_booking_is_not_made_again_even_if_the_call_says_unanswered(
    proxy, live, kat, api, listed, late
):
    """통화 상태와 어긋나는 확정 보고가 왔다. 이미 예약됐을 수 있어 확정 전화를 다시 걸지 않는다."""
    with shared_client(proxy) as client:
        # 문의만 남았을 때 모델에 묻지 않고 승인 화면을 여는 것은 희망 시간이 하나일 때다.
        visit = Visit(client, TITLE, deadline=True, single=True)
        visit.approve().raise_for_status()
        _calling(client, visit.path, visit.owner)
        if not late:
            assert visit.report(kat, finished=False) == 200
            kat.state = "NO_ANSWER"
            visit.told("예약처에 확인해 주세요.")
            assert hold(visit, live) == "accepted" and again(visit) == []
        else:
            kat.state = "NO_ANSWER"
            visit.told(MISSED)
            assert hold(visit, live) == "released"
            # 보류를 푼 뒤에 온 보고다. 예약됐는지 묻는 전화만 남긴다.
            assert visit.report(kat, finished=False) == 200
            visit.open(TITLE)
            assert visit.view["allowed_options"] == ["inquire_only"]
            assert visit.approve().status_code == 422
        assert len(kat.dials) == 1


def test_an_unanswered_question_after_an_unknown_call_is_not_offered_again(
    proxy, live, kat, api, monkeypatch
):
    """앞의 전화가 이미 예약했을 수 있는 일은, 다음 전화를 받지 않았어도 문자마다 다시 제안하지 않는다."""
    renamed = TITLE + " 확인"
    with shared_client(proxy) as client:
        visit = Visit(client, TITLE, deadline=True)
        unanswered(visit, kat, monkeypatch)
        visit.rename(renamed)
        kat.state = "ACCEPTED"
        visit.approve("inquire_only").raise_for_status()
        _calling(client, visit.path, visit.owner)
        kat.state = "NO_ANSWER"
        visit.told(MISSED)
        assert hold(visit, live) == "released" and again(visit, renamed) == []
        assert len(kat.dials) == 2
