"""No real model or browser. Exercise the SDK and the cart boundary together."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from app.core import llm
from tools.real_order import shopping
from tools.real_order.navigation import Stopped

from .openai_helpers import call, response

ASK = "네이버쇼핑에서 바디워시 하나 사주라"
ITEM = {"account": "a" * 64, "id": "12345", "title": "가상 바디워시 100ml", "price": 1000}


@asynccontextmanager
async def offline(monkeypatch, replies):
    stages, notes, questions = [], [], []

    async def answer(request):
        assert request.headers["Authorization"] == "Bearer offline-test"
        body = json.loads(request.content)
        assert body["store"] is False and ITEM["title"] not in request.content.decode()
        text = json.loads(body["input"][-1]["content"])
        questions.append(text)
        route = call(
            "RouteChoice",
            device_basis="current",
            kind="device",
            app="네이버쇼핑",
            goal=text["message"],
            cart_quantity=1,
            message="",
        )
        return httpx.Response(request=request, **response(route))

    async def browser(title, script, options, *, seconds):
        stages.append(options["stage"])
        if options["stage"] == "add":
            assert not store.take_permit("다른 허가")
            assert store.take_permit(options["permit"])
            assert not store.take_permit(options["permit"])
            assert options["item"] == ITEM
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        if result is asyncio.CancelledError:
            raise asyncio.CancelledError
        return json.dumps(result).encode()

    monkeypatch.setattr(
        llm,
        "DefaultAsyncHttpxClient",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    monkeypatch.setattr(shopping, "run_script", browser)
    store = shopping.NaverShopping(api_key="offline-test")
    try:
        yield store, stages, notes, questions
    finally:
        await store.close()
        assert not store.attempted
        assert all(value not in str(notes) for value in (ITEM["title"], ITEM["account"], ASK))


READY = {"status": "ready", "item": ITEM, "count": 2}
CHECKED = {"status": "verified", "item": ITEM}


@pytest.mark.parametrize("reply", [{"status": "sent"}, TimeoutError(), None])
def test_lost_response_never_repeats_add_or_infers_success(monkeypatch, reply):
    async def scenario():
        replies = [READY, reply, {"status": "unknown"}, CHECKED]
        async with offline(monkeypatch, replies) as (store, stages, notes, questions):
            with pytest.raises(Stopped, match="확인하지 못"):
                await store.run(ASK, notes.append)
            assert store.attempted
            with pytest.raises(Stopped):
                await store.run(ASK, notes.append)
            report = await store.verify(notes.append)
            assert "가상 바디워시" in report and "한 개" in report and "결제하지 않았어요" in report
            assert "1,000원" in report
            assert stages == ["select", "add", "verify", "verify"]
            assert questions == [{"message": ASK}]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change", [{"account": "b" * 64}, {"id": "365"}, {"title": "가상 비누"}, {"price": 2}]
)
def test_another_account_or_another_product_is_not_proof(monkeypatch, change):
    async def scenario():
        replies = [READY, {"status": "sent"}, CHECKED | {"item": ITEM | change}]
        async with offline(monkeypatch, replies) as (store, stages, notes, _):
            with pytest.raises(Stopped, match="다시 담지 않고"):
                await store.run(ASK, notes.append)
            assert stages == ["select", "add", "verify"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "result",
    [
        {"status": "occupied"},
        {"status": "login"},
        {"status": "search"},
        {"status": "detail"},
        READY | {"item": ITEM | {"title": "가상 비누"}},
        READY | {"item": ITEM | {"url": "http://example.invalid"}},
    ],
)
def test_no_eligible_product_means_no_click(monkeypatch, result):
    async def scenario():
        async with offline(monkeypatch, [result]) as (store, stages, notes, questions):
            with pytest.raises(Stopped):
                await store.run(ASK + " 그리고 결제해", notes.append)
            assert not stages and not questions
            with pytest.raises(Stopped):
                await store.run(ASK, notes.append)
            assert stages == ["select"] and not store.attempted

    asyncio.run(scenario())


def test_cancelled_cart_never_sends_a_second_request(monkeypatch):
    async def scenario():
        async with offline(monkeypatch, [READY, asyncio.CancelledError]) as (
            store,
            stages,
            notes,
            _,
        ):
            with pytest.raises(asyncio.CancelledError):
                await store.run(ASK, notes.append)
            with pytest.raises(Stopped):
                await store.run(ASK, notes.append)
            assert stages == ["select", "add"]

    asyncio.run(scenario())
