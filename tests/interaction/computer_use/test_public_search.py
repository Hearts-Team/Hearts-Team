"""The model proposes actions. Chromium renders local, synthetic responses only."""

import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from app.interaction.computer_use import transport
from app.runtime import runs

from .test_preview import Script, task, tool

pytestmark = pytest.mark.chromium

SHOP = "https://shop.example.invalid/"
FORM = """
<form action="/search" method="get">
  <input aria-label="상품 검색" type="search" name="q">
  <button>검색</button>
  <select name="sort" aria-label="정렬">
    <option>기본</option><option value="price">낮은 가격순</option>
  </select>
  <label><input type="checkbox" name="stock">재고 있음</label>
</form>
<div id="results">이전 가격 999원</div>
<a href="/item">상품 상세</a>
"""
DYNAMIC = """
<script>
document.querySelector('form').onsubmit = event => {
  event.preventDefault();
  const f = event.target.elements;
  const results = document.querySelector('#results');
  results.setAttribute('aria-busy', 'true');
  setTimeout(() => {
    results.textContent = [f.q.value, f.sort.selectedOptions[0].label, f.stock.checked, '450원'].join(' / ');
    results.removeAttribute('aria-busy');
  }, 750);
}
</script>
"""


def test_warm_worker_resets_storage_and_restarts_after_a_disconnect(monkeypatch):
    from playwright.async_api import BrowserContext, BrowserType

    from app.interaction.computer_use import agent, worker

    launches = []
    launch = BrowserType.launch
    new_page = BrowserContext.new_page

    async def tracked_launch(self, **kwargs):
        browser = await launch(self, **kwargs)
        launches.append(browser)
        return browser

    async def isolated_page(context):
        async def fixture(route):
            if route.request.url != SHOP:
                return await route.abort()
            await route.fulfill(
                content_type="text/html",
                body="""<main></main><script>
              document.querySelector("main").textContent =
                localStorage.test || document.cookie ? "leaked" : "clean";
              document.cookie="test=1"; localStorage.test="1";
            </script>""",
            )

        await context.route("**/*", fixture)
        return await new_page(context)

    monkeypatch.setattr(BrowserType, "launch", tracked_launch)
    monkeypatch.setattr(BrowserContext, "new_page", isolated_page)

    async def scenario(d):
        service = asyncio.create_task(worker.serve(d))
        try:
            async with asyncio.timeout(20):
                while not (d / "worker.sock").exists():
                    if service.done():
                        await service
                    await asyncio.sleep(0.01)
                assert len(launches) == 1
                for i in range(3):
                    if i == 2:
                        await launches[0].close()
                    answer = await agent.browser_tool(
                        lambda: None, task(), lambda *_: None, d
                    ).ainvoke({"target": SHOP})
                    assert json.loads(answer)["pages"][0]["text"] == "clean"
                    while launches[-1].contexts:
                        await asyncio.sleep(0.01)
                    assert len(launches) == (2 if i == 2 else 1)
        finally:
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)
        assert not launches[-1].is_connected()

    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        asyncio.run(scenario(Path(d)))


@asynccontextmanager
async def synthetic_worker(monkeypatch, pages):
    """One real worker, one isolated run. Observe commands after IPC, before page verification."""
    from playwright.async_api import BrowserContext

    from app.interaction.computer_use import worker

    original = BrowserContext.new_page
    step = worker.Browser.step
    steps = []

    async def fixture(route):
        request = route.request
        if request.method != "GET" or request.url not in pages:
            return await route.abort()
        await route.fulfill(content_type="text/html; charset=utf-8", body=pages[request.url])

    async def new_page(context):
        await context.route("**/*", fixture)
        return await original(context)

    async def observe(browser, command):
        page = await step(browser, command)
        steps.append((command, {k: v for k, v in page.items() if k != "jpeg"}))
        return page

    async def no_egress(host):
        raise ValueError("synthetic pages only")

    monkeypatch.setattr(BrowserContext, "new_page", new_page)
    monkeypatch.setattr(worker.Browser, "step", observe)
    monkeypatch.setattr(transport, "public_address", no_egress)
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory = Path(tmp)
        monkeypatch.setattr(transport, "SOCKET_DIR", directory)
        async with asyncio.TaskGroup() as group:
            server = group.create_task(worker.serve(directory))
            try:
                async with asyncio.timeout(15):
                    while not (directory / "worker.sock").exists():
                        await asyncio.sleep(0.02)
                yield steps
            finally:
                server.cancel()


@pytest.mark.parametrize("automatic", [True, False])
def test_run_uses_separate_planner_and_verifies_delayed_results(monkeypatch, automatic):
    outer = Script(tool("browser_use", target=SHOP), AIMessage(content="450원"))
    inner = Script(tool("NextStep", action="done"))
    if not automatic:
        inner.replies.insert(
            0,
            tool(
                "NextPlan",
                actions=[
                    dict(action="fill", index=0, value="연필"),
                    dict(action="select", index=2, value="낮은 가격순"),
                    dict(action="check", index=3, value="on"),
                ],
            ),
        )
    monkeypatch.setattr(runs, "build_model", lambda _: outer)
    monkeypatch.setattr(runs, "build_browser_model", lambda: inner)
    proposals = [reply.tool_calls[0] for reply in inner.replies]

    async def scenario():
        async with synthetic_worker(monkeypatch, {SHOP: FORM + DYNAMIC}) as steps:
            async with asyncio.timeout(15):
                run = runs.Run(
                    SHOP
                    + (
                        " 에서 연필 검색, 품절 제외, 제일 싼 순으로"
                        if automatic
                        else " 에서 검색할 상품은 연필, 품절 제외하고 제일 싼 순으로"
                    ),
                    "bedrock",
                    task().scope,
                )
                assert run.worker is not None
                await run.worker
            assert run.result is not None and run.result.message == "450원"
            result = json.loads(outer.calls[-1][-1].text)
            assert result["status"] == "observed", result
            assert "연필 / 낮은 가격순 / true / 450원" in result["pages"][-1]["text"]
            assert "999원" not in str(result)
            assert len(outer.calls) == 3 and not inner.replies
            assert run.frame == 5
            assert len(inner.calls) == (2 if automatic else 4)  # bind + invoke per decision
            assert "jpeg" not in str(inner.calls)
            commands = [command for command, _ in steps]
            assert [c["action"] for c in commands] == ["open", "fill", "select", "check", "click"]
            assert [p["revision"] for _, p in steps] == [1, 2, 3, 4, 5]
            assert "999원" in steps[0][1]["text"]
            assert "450원" in steps[-1][1]["text"]
            last = json.loads(inner.calls[-1][-1].text.split("조회 자료\n")[1].splitlines()[0])
            assert last["last_action"] == "click" and last["page"]["text"] == steps[-1][1]["text"]
            print("\n합성 검색:", run.task.goal)
            print("planner 대역:", [(p["name"], p["args"]) for p in proposals])
            print("Chromium 수신:", commands, "→", last["page"]["text"])
            if automatic:
                return
            assert commands[1:4] == [
                {**action, "revision": i}
                for i, action in enumerate(proposals[0]["args"]["actions"], 1)
            ]
            page = json.loads(inner.calls[1][-1].text.split("조회 자료\n")[1].splitlines()[0])[
                "page"
            ]
            assert [c["role"] for c in page["controls"]] == [
                "searchbox",
                "button",
                "combobox",
                "checkbox",
            ]
            assert page["links"] == [{"index": 0, "label": "상품 상세"}]

    asyncio.run(scenario())


async def in_browser(check):
    from app.interaction.computer_use.worker import Browser, browser_driver

    async with browser_driver() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            page.set_default_timeout(3000)

            async def open_shop(html=FORM, status=200, public=True):
                async def fixture(route):
                    if route.request.url.startswith(SHOP + "search?"):
                        return await route.fulfill(
                            content_type="text/html", body='<div id="results">Pencil 450</div>'
                        )
                    if route.request.url != SHOP:
                        return await route.abort()
                    await route.fulfill(
                        content_type="text/html; charset=utf-8", body=html, status=status
                    )

                await page.unroute_all()
                await page.route("**/*", fixture)
                session = Browser(page, public=public)
                return session, await session.step({"action": "open", "url": SHOP})

            await check(page, open_shop)
        finally:
            await browser.close()


def test_fresh_identity_overlay_and_real_get():
    async def scenario(page, open_shop):
        browser, view = await open_shop()
        fill = {"action": "fill", "index": 0, "value": "연필"}
        click = {"action": "click", "index": 1}
        await page.evaluate(
            "document.querySelector('input').outerHTML = document.querySelector('input').outerHTML"
        )
        stale = await browser.step({**fill, "revision": view["revision"]})
        assert stale["state"] == "stale" and not stale["text"]
        assert not await page.locator("input[type=search]").input_value()
        edited = await browser.step({**fill, "revision": stale["revision"]})
        assert edited["state"] == "editing"
        assert "연필" not in str(edited)
        await page.evaluate("""document.body.insertAdjacentHTML("beforeend",
          '<div id="overlay" style="position:fixed;inset:0;background:white"></div>')""")
        covered = await browser.step({**click, "revision": edited["revision"]})
        assert covered["state"] == "stale" and page.url == SHOP
        await page.locator("#overlay").evaluate("el=>el.remove()")
        old = await browser.step({**click, "revision": edited["revision"]})
        assert old["state"] == "stale"
        result = await browser.step({**click, "revision": old["revision"]})
        assert result["state"] == "ready" and result["text"] == "Pencil 450"

    asyncio.run(in_browser(scenario))


def test_sensitive_unknown_and_ambiguous_forms_are_never_executable():
    async def scenario(page, open_shop):
        html = (
            FORM.replace('name="q"', 'name="q" value="PRIVATE_TEXT"')
            + """
        <button disabled>목록 변경</button><input type="password" value="PRIVATE_PASS">
        <textarea>PRIVATE_NOTE</textarea><button hidden>숨김</button>
        <button>결제하기</button><button>검색</button>"""
        )
        browser, view = await open_shop(html)
        assert "PRIVATE_" not in str(view) and "숨김" not in str(view)
        assert "목록 변경" not in str(view["controls"])
        view = await browser.step(
            {"action": "fill", "index": 0, "value": "연필", "revision": view["revision"]}
        )
        assert all(c.get("action") != "click" for c in view["controls"])
        with pytest.raises(ValueError):
            await browser.step({"action": "click", "index": 4, "revision": view["revision"]})
        for unsafe in (
            FORM.replace("get", "post"),
            FORM.replace("/search", "/delete"),
            FORM.replace("/search", "https://other.example.invalid/search"),
            FORM.replace("<button>", '<button formaction="/checkout">'),
            FORM.replace("</form>", '<input type="hidden" name="confirm" value="1"></form>'),
            FORM.replace(">검색<", ">결제하기<"),
        ):
            _, view = await open_shop(unsafe)
            assert not any(c.get("action") for c in view["controls"])
        _, view = await open_shop(public=False)
        assert not any(c.get("action") for c in view["controls"])

    asyncio.run(in_browser(scenario))


def test_busy_empty_unchanged_results_and_blocked(monkeypatch):
    from app.interaction.computer_use import waiting, worker

    async def shortened(page, previous):
        return await waiting.settle(page, previous, timeout=0.55)

    monkeypatch.setattr(worker, "settle", shortened)

    async def scenario(page, open_shop):
        _, blocked = await open_shop(status=403)
        assert blocked == {"error": "site_blocked"}
        browser, view = await open_shop(
            FORM + "<script>document.forms[0].onsubmit=()=>false</script>"
        )
        await browser.step(
            {"action": "fill", "index": 0, "value": "연필", "revision": view["revision"]}
        )
        pending = await browser.step({"action": "click", "index": 1, "revision": 2})
        assert pending["state"] == "loading" and not pending["text"]
        await page.evaluate(
            "document.querySelector('#results').textContent='검색 결과가 없습니다.'"
        )
        done = await browser.step({"action": "wait"})
        assert done["state"] == "empty" and "999" not in done["text"]
        _, busy = await open_shop(FORM.replace('id="results"', 'id="results" aria-busy="true"'))
        assert busy["state"] == "loading" and not busy["text"]

    asyncio.run(in_browser(scenario))


def test_submit_handler_cannot_change_the_destination():
    async def scenario(page, open_shop):
        browser, view = await open_shop(
            FORM.replace("<button>", """<button onclick="this.form.action='/delete'">""")
        )
        requests = []

        async def record(route):
            requests.append(route.request.url)
            await route.abort()

        await page.context.route("**/delete**", record)
        filled = await browser.step(
            {"action": "fill", "index": 0, "value": "연필", "revision": view["revision"]}
        )
        result = await browser.step({"action": "click", "index": 1, "revision": filled["revision"]})
        assert result == {"error": "invalid_action"}
        assert browser.denied and not requests

    asyncio.run(in_browser(scenario))
