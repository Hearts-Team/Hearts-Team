"""전화하지 않고 끝난 확인 뒤에 같은 일을 다시 돕기. 실제 PostgreSQL과 가상 KAT로 승인까지 잇는다."""

import asyncio
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.integration.connectors.kat import KatClient, KatError
from app.interaction import phone
from app.runtime import graph

from .api_helpers import shared_client
from .test_booking_confirm_calls import Visit, _finish
from .test_booking_confirm_calls import kat as kat
from .test_booking_inquiries import _calling, _notice
from .test_booking_inquiries import live as live
from .test_notice_proposals import put_event

pytestmark = pytest.mark.runtime_db
TITLE = "도예 수업"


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
            clock.setattr(graph, "APPROVAL_TTL", timedelta(seconds=3))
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
        clock.setattr(graph, "APPROVAL_TTL", timedelta(seconds=3))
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
