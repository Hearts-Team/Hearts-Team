"""Single-use, read-only Chromium sessions. This process has no credentials or direct network."""

import asyncio
import base64
import json
import os
import sys
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlsplit

from playwright.async_api import BrowserContext, Page, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.core.config import MAX_BROWSER_STEPS

from .actions import FORM_ACTIONS, NextStep
from .observation import Observation, StaleTarget
from .transport import SOCKET_DIR, https, tunnel
from .waiting import SAMPLE, settle

VIEWPORT = {"width": 960, "height": 600}


# Show a real result rather than the search engine's still-loading introductory panel.
FIRST_RESULT = """() => {
    const result = [...document.querySelectorAll('#main_pack a[href^="https://"]')]
        .find(a => a.innerText.trim() && a.getClientRects().length &&
                   a.hostname !== 'naver.com' && !a.hostname.endsWith('.naver.com'));
    if (!result) return false;
    result.scrollIntoView({block: 'center', behavior: 'instant'});
    return true;
}"""


async def guard(route: Route) -> None:
    request = route.request
    if (
        request.method in {"GET", "HEAD"}
        and request.resource_type not in {"media", "eventsource", "websocket"}
        and https(request.url)
    ):
        await route.fallback()
    else:
        await route.abort()


class Browser:
    def __init__(self, page: Page, *, public: bool = True):
        self.page = page
        self.public = public
        self.origin = None
        self.snapshot: Observation | None = None
        self.revision = 0
        self.query = None
        self.endpoint = None
        self.denied = False
        self.pending = None
        self.document_status = 0
        page.on("response", self._status)

    async def _guard_search(self, route: Route):
        """Check the actual request too. A submit handler can change the form's action."""
        if self.endpoint is None:
            return await route.fallback()
        request = route.request
        parts = urlsplit(request.url)
        if (
            request.method == "GET"
            and parts._replace(query="", fragment="").geturl() == self.endpoint
            and self.query
        ):
            fields = parse_qsl(parts.query, keep_blank_values=True)
            terms = [
                v
                for k, v in fields
                if k.lower() in {"q", "query", "keyword", "search", "search_query"}
            ]
            extras = {
                "sort",
                "sortby",
                "sort_by",
                "order",
                "stock",
                "in_stock",
                "instock",
                "available",
            }
            if (
                terms == [self.query]
                and sum(k.lower() in extras for k, _ in fields) == len(fields) - 1
            ):
                return await route.fallback()
        if request.is_navigation_request():
            self.denied = True
        await route.abort()

    def _status(self, response):
        if response.request.resource_type == "document" and response.frame == self.page.main_frame:
            self.document_status = response.status

    async def _navigate(self, url: str):
        if not https(url):
            raise ValueError("unsupported destination")
        self.query = self.pending = self.endpoint = None
        await self.page.goto(url, wait_until="domcontentloaded")

    async def _apply(self, command: dict) -> str:
        kind = command["action"]
        if command.get("revision") != self.revision:
            raise StaleTarget
        current = await Observation.read(self.page, self.origin)
        try:
            target = await self.snapshot.resolve(current, command)
            if kind == "follow":
                await self._navigate(target)
                return "ready"

            try:
                value = command.get("value")
                self.endpoint = current.endpoints[command["index"]]
                if kind == "click":
                    # Never submit a prefilled value, including one replaced by page script.
                    if not self.query or not await current.handle.evaluate(
                        "(s, [i,q]) => s.controls[i].query.value === q",
                        [command["index"], self.query],
                    ):
                        raise StaleTarget
                    self.pending = await self.page.evaluate(SAMPLE)
                    await target.click(timeout=2500)
                    return "submitted"

                if self.pending is None:
                    self.pending = await self.page.evaluate(SAMPLE)
                if kind == "fill":
                    self.query = value
                    await target.fill(value, timeout=2500)
                    if await target.input_value() != value:
                        raise StaleTarget
                elif kind == "select":
                    await target.select_option(label=value, timeout=2500)
                    if not await target.evaluate(
                        "(el,v) => el.selectedOptions[0]?.label === v", value
                    ):
                        raise StaleTarget
                elif kind == "check":
                    await target.set_checked(value == "on", timeout=2500)
                    if await target.is_checked() != (value == "on"):
                        raise StaleTarget
                return "editing"
            finally:
                await target.dispose()
        finally:
            await current.handle.dispose()

    async def step(self, action: dict) -> dict:
        kind = action["action"]
        page = self.page
        state = "ready"
        if self.snapshot is None:
            if kind == "open":
                url = action["url"]
            elif kind == "search":
                query = action["query"].strip()
                if not 1 <= len(query) <= 200:
                    raise ValueError("empty or oversized search")
                url = "https://search.naver.com/search.naver?query=" + quote_plus(query)
            else:
                raise ValueError("expected open or search")
            if self.public:
                self.origin = urlsplit(url).netloc
                await page.route("**/*", self._guard_search)
            await self._navigate(url)
            if kind == "search" and urlsplit(page.url).hostname == "search.naver.com":
                with suppress(PlaywrightTimeout):
                    await page.wait_for_function(FIRST_RESULT, timeout=2000)
        else:
            args = {k: v for k, v in action.items() if k != "revision"}
            choice = NextStep.model_validate(args)
            choice.command(self.snapshot.view)
            if kind in FORM_ACTIONS or kind == "follow":
                try:
                    state = await self._apply(action)
                except StaleTarget:
                    state = "stale"
            elif kind == "scroll":
                await page.evaluate("window.scrollBy(0, 485)")
            elif kind == "back":
                self.query = self.pending = self.endpoint = None
                if not await page.go_back(wait_until="domcontentloaded"):
                    raise ValueError("no previous page")
            elif kind != "wait":
                raise ValueError("unsupported worker action")

        if self.denied:
            return {"error": "invalid_action"}
        if self.document_status >= 400:
            return {
                "error": "site_blocked"
                if self.document_status in (401, 403, 429, 451)
                else "http_error"
            }
        if not https(page.url):
            raise ValueError("unsupported destination")
        if state not in {"editing", "stale"}:
            state = await settle(page, self.pending)
            if state != "loading":
                self.pending = self.endpoint = self.query = None
        if self.denied:
            return {"error": "invalid_action"}
        if self.snapshot:
            await self.snapshot.handle.dispose()
        self.revision += 1
        self.snapshot = await Observation.read(page, self.origin)
        view = self.snapshot.view
        view["state"] = state
        # A staged filter, an unchanged list or a stale target is not new evidence.
        if state in {"editing", "loading", "stale"}:
            view["text"] = ""
        if state in {"editing", "loading"} or self.pending is not None:
            view["links"] = []
        if state == "empty":
            view["text"] = "검색 결과가 없습니다."
        for control in view["controls"]:
            if control.get("action") == "click" and not self.query:
                control.pop("action")
            if control.get("action") == "fill" and self.query and control["filled"]:
                control.pop("action")
        jpeg = b""
        with suppress(PlaywrightError):
            jpeg = await page.screenshot(
                type="jpeg",
                quality=58,
                timeout=5000,
                mask=[
                    page.locator(
                        "input:not([type=checkbox]):not([type=radio]),textarea,[contenteditable]"
                    )
                ],
            )
        return {
            **view,
            "url": page.url,
            "title": (await page.title())[:200] if state == "ready" else "",
            "revision": self.revision,
            "jpeg": base64.b64encode(jpeg).decode("ascii"),
        }


@asynccontextmanager
async def session_context(browser, first: dict, store):
    options = dict(
        viewport=VIEWPORT,
        locale="ko-KR",
        accept_downloads=False,
        service_workers="block",
        permissions=[],
    )
    if "scope" not in first:
        context = await browser.new_context(**options)
        try:
            yield context
        finally:
            await context.close()
        return
    from app.contracts import Scope

    if (
        store is None
        or first.get("action") != "open"
        or not first["url"].startswith(store.origin + "/")
    ):
        raise ValueError("profile not enabled for destination")
    async with store.context(browser, Scope.model_validate(first["scope"]), **options) as context:
        yield context


async def operate(context: BrowserContext, reader, writer, line: bytes):
    await context.route("**/*", guard)
    await context.route_web_socket("**/*", lambda ws: ws.close())
    page = await context.new_page()
    context.on("page", lambda other: asyncio.create_task(other.close()))
    page.set_default_timeout(15_000)
    session = Browser(page, public="scope" not in json.loads(line))
    for _ in range(MAX_BROWSER_STEPS):
        if not line:
            return
        step = asyncio.create_task(session.step(json.loads(line)))
        # A disconnect or cancellation releases Chromium even during a slow navigation.
        next_request = asyncio.create_task(reader.readline())
        try:
            await asyncio.wait([step, next_request], return_when=asyncio.FIRST_COMPLETED)
            if next_request.done():
                return
            snapshot = step.result()
            writer.write(json.dumps(snapshot, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
            line = await next_request
            if line and json.loads(line) == {"action": "finish"}:
                return True
        finally:
            step.cancel()
            next_request.cancel()
            await asyncio.gather(step, next_request, return_exceptions=True)


async def handle(reader, writer, *, lock: asyncio.Lock, port: int, store=None):
    try:
        async with asyncio.timeout(5):
            line = await reader.readline()
        if not line:
            return
        queued = lock.locked()
        if queued:
            writer.write(b'{"queue":"waiting"}\n')
            await writer.drain()
        async with asyncio.timeout(130), lock, async_playwright() as playwright:
            if queued:
                writer.write(b'{"queue":"acquired"}\n')
                await writer.drain()
            first = json.loads(line)
            browser = await playwright.chromium.launch(
                chromium_sandbox=sys.platform.startswith("linux"),
                proxy={"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"},
                args=["--disable-quic", "--disable-background-networking"],
            )
            try:
                async with session_context(browser, first, store) as context:
                    finished = await operate(context, reader, writer, line)
                    if "scope" in first and not finished:
                        raise ConnectionAbortedError("do not persist an interrupted task")
                if finished:
                    writer.write(b'{"saved":true}\n')
                    await writer.drain()
            finally:
                await browser.close()
    except Exception as exc:
        # Do not log navigation URLs or the contents of a browser error.
        print(f"browser stopped ({type(exc).__name__})", flush=True)
        with suppress(OSError):
            code = (
                "navigation_timeout"
                if isinstance(exc, (PlaywrightTimeout, TimeoutError))
                else "navigation_failed"
            )
            writer.write(json.dumps({"error": code}).encode() + b"\n")
            await writer.drain()
    finally:
        writer.close()


async def serve(directory=SOCKET_DIR, store=None):
    # Egress runs in the other container. No AWS endpoints are mounted into the browser.
    proxy = await asyncio.start_server(
        partial(tunnel, upstream=directory / "egress.sock"), "127.0.0.1", 0
    )
    port = proxy.sockets[0].getsockname()[1]
    worker = await asyncio.start_unix_server(
        partial(handle, lock=asyncio.Lock(), port=port, store=store),
        directory / "worker.sock",
        limit=8192,
    )
    async with proxy, worker:
        await worker.serve_forever()


if __name__ == "__main__":
    os.umask(0o077)
    store = None
    if origin := os.getenv("BROWSER_PROFILE_ORIGIN"):
        from .profiles import ProfileStore

        store = ProfileStore(
            Path("/profiles"), Path("/run/secrets/profile-key").read_bytes(), origin
        )
    asyncio.run(serve(store=store))
