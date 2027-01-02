"""택배 조회는 한도를 지키고 키와 운송장 번호를 요청 본문 밖으로 내보내지 않는다."""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from langgraph.store.memory import InMemoryStore

from app.core.budget import KST
from app.integration import parcels
from tests.runtime.api_helpers import local_client

KEY = "fixture-parcel-key"
NUMBER = "000011112222"  # 가상 번호
SCAN = {
    "kind": "배송출발",
    "where": "가상지점",
    "timeString": "2027-01-02 13:12:00",
    "time": 1798863120000,
    "manName": "가상기사",
    "telno": "000-0000-0001",
    "telno2": "000-0000-0002",
    "remark": "가상비고",
}


def reply(level=5, **fields):
    body = {
        "invoiceNo": NUMBER,
        "level": level,
        "itemName": "가상 책",
        "estimate": "14~16시",
        "result": "Y",
        "trackingDetails": [SCAN],
    }
    return httpx.Response(200, json=body | fields)


def refused(code):
    # 실제 오류 응답의 모양이다. 상위 서비스의 문구가 앱으로 나가지 않는지 확인할 표식을 넣는다.
    body = {"status": False, "msg": f"상위문구 {KEY} {NUMBER}", "code": code}
    return httpx.Response(400, json=body)


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setenv("SWEETTRACKER_API_KEY", KEY)
    mock = AsyncMock(side_effect=lambda request: reply())
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    return mock


@pytest.fixture
def client():
    with local_client() as client:
        client.app.state.parcels = parcels.Parcels()
        yield client


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2027, 1, 2, 0, 0, tzinfo=KST)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(parcels, "datetime", Clock)
    return Clock


def ask(client, number=NUMBER, carrier="04"):
    return client.post("/parcels/lookup", json={"carrier": carrier, "number": number})


def test_returns_what_the_app_reads_and_sends_secrets_only_in_the_body(client, send, caplog):
    caplog.set_level(logging.DEBUG)
    assert client.get("/config").json()["parcel_tracking"] is True
    response = ask(client, number="0000-1111-2222", carrier="cj")
    assert response.status_code == 200
    assert response.json() == {
        "level": 5,
        "item": "가상 책",
        "estimate": "14~16시",
        "scans": [{"at": "2027-01-02T04:12:00Z", "status": "배송출발", "place": "가상지점"}],
    }
    request = send.await_args.args[0]
    assert request.method == "POST"
    assert str(request.url) == "https://info.sweettracker.co.kr/api/v1/trackingInfo"
    assert json.loads(request.content) == {"t_key": KEY, "t_code": "04", "t_invoice": NUMBER}
    assert KEY not in caplog.text and NUMBER not in caplog.text


def test_off_without_a_key(client, send, monkeypatch):
    monkeypatch.setenv("SWEETTRACKER_API_KEY", " ")
    assert client.get("/config").json()["parcel_tracking"] is False
    assert ask(client).status_code == 503
    send.assert_not_awaited()


@pytest.mark.parametrize(
    "answer",
    [
        lambda request: refused("104"),
        lambda request: reply(0, itemName="", trackingDetails=[], result="N"),
    ],
)
def test_unknown_number_is_404_and_remembered(client, send, answer):
    send.side_effect = answer
    response = ask(client)
    assert response.status_code == 404 and "상위문구" not in response.text
    assert ask(client).status_code == 404
    assert send.await_count == 1


def test_registered_item_without_scans_is_getting_ready(client, send):
    send.side_effect = lambda request: reply(0, estimate="", trackingDetails=None)
    assert ask(client).json() == {
        "level": 1,
        "item": "가상 책",
        "estimate": None,
        "scans": [],
    }


@pytest.mark.parametrize(("code", "reason"), [("103", "quota"), ("101", "key"), ("102", "key")])
def test_spent_quota_or_bad_key_pauses_every_number(client, send, caplog, clock, code, reason):
    send.side_effect = lambda request: refused(code)
    for number in (NUMBER, "000033334444"):
        response = ask(client, number)
        assert response.status_code == 503
        assert not any(word in response.text for word in ("상위문구", KEY, NUMBER))
    assert send.await_count == 1
    assert f"PARCEL_LOOKUP_PAUSED {reason}" in caplog.text
    assert KEY not in caplog.text and NUMBER not in caplog.text

    send.side_effect = lambda request: reply()
    clock.current += parcels.PAUSE
    assert ask(client).status_code == 200


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError(f"{KEY} {NUMBER}"),
        httpx.ReadTimeout(""),
        httpx.Response(500, text=f"<html>상위문구 {NUMBER}</html>"),
        httpx.Response(502, json={"message": "상위문구"}),
        httpx.Response(200, json={"level": 9}),
        refused("105"),
        refused("106"),
    ],
)
def test_provider_failure_hides_details_and_keeps_the_last_result(
    client, send, caplog, clock, failure
):
    send.side_effect = [failure, reply(3), failure]
    response = ask(client)
    assert response.status_code == 503
    assert not any(word in response.text for word in ("상위문구", KEY, NUMBER))
    assert ask(client).status_code == 503 and send.await_count == 1

    clock.current += parcels.RETRY
    assert ask(client).json()["level"] == 3
    clock.current += parcels.FRESH
    assert ask(client).json()["level"] == 3
    assert send.await_count == 3
    assert KEY not in caplog.text and NUMBER not in caplog.text


def test_each_person_has_a_request_limit(client, send):
    limit = client.app.state.parcels.requests.count
    assert {ask(client).status_code for _ in range(limit)} == {200}
    assert ask(client).status_code == 429
    assert send.await_count == 1


def test_one_person_cannot_spend_everyones_month(client, send):
    limit = client.app.state.parcels.new_numbers.count
    numbers = [f"{n:012}" for n in range(limit + 1)]
    assert [ask(client, n).status_code for n in numbers] == [200] * limit + [429]
    # 이미 조회한 번호는 계속 볼 수 있다.
    assert ask(client, numbers[0]).status_code == 200
    assert send.await_count == limit


@pytest.mark.parametrize(
    "body",
    [
        {"carrier": "없는곳", "number": NUMBER},
        {"carrier": "04", "number": "12"},
        {"carrier": "04", "number": f"{NUMBER}&t_key=1"},
        {"carrier": "04", "number": 11112222},
        {"carrier": "04"},
    ],
)
def test_malformed_request_never_reaches_the_provider(client, send, body):
    assert client.post("/parcels/lookup", json=body).status_code == 422
    send.assert_not_awaited()


def test_devices_asking_at_once_share_one_call(send):
    async def slow(request):
        await asyncio.sleep(0.01)
        return reply()

    async def run():
        service, store = parcels.Parcels(), InMemoryStore()
        found = await asyncio.gather(
            *(service.find(store, uuid4(), "04", NUMBER) for _ in range(5))
        )
        # 서버를 다시 시작해도 저장한 결과와 횟수를 쓴다.
        found.append(await parcels.Parcels().find(store, uuid4(), "04", NUMBER))
        assert {entry.parcel.level for entry in found} == {5}
        (row,) = store.search(parcels.NAMESPACE)
        assert NUMBER not in f"{row.key}{row.value}" and KEY not in f"{row.key}{row.value}"

    send.side_effect = slow
    asyncio.run(run())
    assert send.await_count == 1


@pytest.mark.parametrize("answer", [lambda request: reply(3), lambda request: refused("106")])
def test_a_number_stays_within_ten_calls_a_day(send, clock, answer):
    """앱 여러 대가 1분마다 다시 물어도 하루 10번을 넘지 않는다."""
    days = []

    def count(request):
        days.append(clock.current.date())
        return answer(request)

    async def run():
        service, store = parcels.Parcels(), InMemoryStore()
        for _ in range(3 * 24 * 60):
            await service.find(store, uuid4(), "04", NUMBER)
            clock.current += timedelta(minutes=1)

    send.side_effect = count
    asyncio.run(run())
    assert len(set(days)) == 3
    assert max(days.count(day) for day in set(days)) == parcels.DAILY_CALLS


def test_delivered_parcel_is_not_asked_again(client, send, clock):
    send.side_effect = lambda request: reply(6)
    for _ in range(3):
        assert ask(client).json()["level"] == 6
        clock.current += timedelta(days=3)
    assert send.await_count == 1


def test_rows_expire(send):
    class Store(InMemoryStore):
        supports_ttl = True
        kept = []

        async def aput(self, namespace, key, value, index=None, *, ttl=None):
            self.kept.append(ttl)
            await super().aput(namespace, key, value, index)

    async def run(level):
        send.side_effect = lambda request: reply(level)
        await parcels.Parcels().find(Store(), uuid4(), "04", NUMBER)
        return Store.kept[-1]

    assert asyncio.run(run(3)) == 2 * 24 * 60
    assert asyncio.run(run(6)) == 30 * 24 * 60
