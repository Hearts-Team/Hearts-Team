"""Real Chromium, synthetic sites only. Opt in after installing the browser extra."""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.contracts import Scope, Task
from app.interaction.computer_use import agent

from .test_preview import Script, tool

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_CHROMIUM_TESTS"), reason="needs the optional Chromium install"
)

ORIGIN = "https://shop.example.invalid"


def test_real_worker_recovers_from_a_broken_link_once(monkeypatch):
    from playwright.async_api import BrowserContext

    from app.interaction.computer_use import worker

    from .test_preview import task

    original = BrowserContext.new_page
    requests = []

    async def new_page(self):
        async def fixture(route):
            path = urlsplit(route.request.url).path
            requests.append(path)
            status, html = {
                "/": (200, '<a href="/missing">A</a><a href="/second">B</a>'),
                "/missing": (404, "<p>unavailable</p>"),
                "/second": (200, "<p>verified</p>"),
            }[path]
            await route.fulfill(status=status, content_type="text/html", body=html)

        await self.route("**/*", fixture)
        return await original(self)

    monkeypatch.setattr(BrowserContext, "new_page", new_page)

    async def run(directory):
        server = asyncio.create_task(worker.serve(directory))
        try:
            async with asyncio.timeout(20):
                while not (directory / "worker.sock").exists():
                    if server.done():
                        await server
                    await asyncio.sleep(0.01)
                inner = Script(
                    tool("NextStep", action="follow", index=0),
                    tool("NextStep", action="follow", index=1),
                )
                answer = await agent.browser_tool(
                    lambda: inner, task(), lambda *_: None, directory
                ).ainvoke({"target": ORIGIN + "/"})
                assert json.loads(answer)["status"] == "observed"
                assert "verified" in answer and "unavailable" not in answer
                assert requests.count("/missing") == requests.count("/second") == 1
                prompt = json.loads(
                    inner.calls[-1][-1].text.split("조회 자료\n")[1].splitlines()[0]
                )
                assert prompt["tried"] == [{"action": "follow", "index": 0}]
                assert "timings_ms" not in str(inner.calls)
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        asyncio.run(run(Path(tmp)))


def test_profile_isolation_and_fresh_pricing(tmp_path):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from playwright.async_api import async_playwright

    from app.interaction.computer_use.profiles import ProfileStore
    from app.interaction.computer_use.worker import session_context

    first = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    second = first.model_copy(update={"user_id": uuid4()})
    vault = ProfileStore(tmp_path, AESGCM.generate_key(bit_length=256), ORIGIN)
    prices = {"연필": 300, "지우개": 500}
    users = {first.user_id: "fixture-A", second.user_id: "fixture-B"}

    async def shop(route):
        url = urlsplit(route.request.url)
        if url.hostname != "shop.example.invalid":
            return await route.abort()
        if url.path == "/":
            return await route.fulfill(
                content_type="text/html; charset=utf-8",
                body="""
            <form action="/search" method="get"><input aria-label="상품 검색" type="search" name="q">
            <button>검색</button></form>""",
            )
        query = parse_qs(url.query)["q"][0]
        price = prices[query]
        await route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f"<h1>{query}</h1><output>{price}</output><p>재고 있음</p>",
        )

    def open_session(browser, scope):
        return session_context(
            browser,
            {"scope": scope.model_dump(mode="json"), "action": "open", "url": ORIGIN + "/"},
            vault,
        )

    async def check(browser, scope, name, expected, returning):
        async with open_session(browser, scope) as context:
            # Mock HTTP only. Fill, submit, rendering, and storage state all run in Chromium.
            await context.route("**/*", shop)
            page = await context.new_page()
            await page.goto(ORIGIN + "/")
            state = await page.evaluate("localStorage.getItem('testUser')")
            assert state == (users[scope.user_id] if returning else None)
            cookie = await page.evaluate("document.cookie")
            assert cookie == (f"fixture={users[scope.user_id]}" if returning else "")
            if not returning:
                await page.evaluate(
                    """v => {localStorage.setItem('testUser', v);
                                       document.cookie = 'fixture='+v+'; Secure; SameSite=Strict; path=/'}""",
                    users[scope.user_id],
                )
            with pytest.raises(BlockingIOError):
                async with open_session(browser, scope):
                    pytest.fail("concurrent profile access")
            await page.get_by_role("searchbox", name="상품 검색").fill(name)
            await page.get_by_role("button", name="검색").click()
            assert await page.get_by_role("heading").inner_text() == name
            assert await page.locator("output").inner_text() == str(expected)

    async def run():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                await check(browser, first, "연필", 300, False)
                await check(browser, second, "지우개", 500, False)
                prices["연필"] = 450
                with pytest.raises(asyncio.CancelledError):
                    async with open_session(browser, first) as context:
                        await context.clear_cookies()
                        raise asyncio.CancelledError
                await check(browser, first, "연필", 450, True)
                await check(browser, second, "연필", 450, True)
                a, b = [p for p in tmp_path.iterdir() if not p.suffix]
                assert all(b"fixture" not in p.read_bytes() for p in (a, b))
                left, right = a.read_bytes(), b.read_bytes()
                a.write_bytes(right)
                b.write_bytes(left)
                with pytest.raises(InvalidTag):
                    async with open_session(browser, first):
                        pytest.fail("swapped state accepted")
            finally:
                await browser.close()

    asyncio.run(run())


def test_graph_through_worker_with_real_chromium(monkeypatch):
    from playwright.async_api import BrowserContext

    from app.interaction.computer_use import worker

    original = BrowserContext.new_page

    async def new_page(self):
        async def page_response(route):
            if route.request.url == ORIGIN + "/":
                await route.fulfill(
                    content_type="text/html",
                    body='<a href="/product">Shop</a> <a href="/product">Item</a>',
                )
            elif route.request.url == ORIGIN + "/product":
                await route.fulfill(content_type="text/html", body="<h1>Pencil 450</h1>")
            else:
                await route.abort()

        await self.route("**/*", page_response)
        return await original(self)

    monkeypatch.setattr(BrowserContext, "new_page", new_page)

    async def run(root):
        server = asyncio.create_task(worker.serve(root))
        for _ in range(100):
            if (root / "worker.sock").exists():
                break
            await asyncio.sleep(0.02)
        updates = []
        model = Script(
            tool("browser_use", target=ORIGIN + "/"),
            AIMessage(content="450"),
        )
        task = Task(
            task_id=uuid4(),
            scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
            goal=ORIGIN + "/ 에서 Item 링크를 열어줘",
            source="user",
        )
        try:
            result = await agent.run(model, task, lambda *args: updates.append(args), root)
            assert result.status == "completed"
            assert "Pencil 450" in model.calls[-1][-1].text
            images = [item[1] for item in updates if item[1]]
            assert len(set(images)) == 2 and all(jpeg.startswith("/9j/") for jpeg in images)
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)
            await asyncio.sleep(0.4)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        asyncio.run(run(Path(tmp)))
