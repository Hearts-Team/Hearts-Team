"""Single-use, read-only Chromium sessions. This process has no credentials or direct network."""

import asyncio
import base64
import json
import os
import sys
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from playwright.async_api import BrowserContext, Page, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.core.config import MAX_BROWSER_STEPS

from .transport import SOCKET_DIR, https, tunnel

VIEWPORT = {"width": 960, "height": 600}


# Only extract text and ordinary anchors. No instructions, selectors or JS from the model.
OBSERVE = """() => {
  const visible = node => {
    const rect = node.getBoundingClientRect();
    return rect.width && rect.height && rect.bottom >= 0 && rect.top <= 4 * innerHeight;
  };
  const root = document.body || document.documentElement;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const lines = [];
  let size = 0, scanned = 0;
  while (walker.nextNode() && size < 4800 && ++scanned < 12000) {
    const node = walker.currentNode;
    const line = node.textContent.trim();
    if (line && node.parentElement && visible(node.parentElement)) {
      lines.push(line);
      size += line.length;
    }
  }
  return {
    text: lines.join(" ").slice(0, 4800),
    at_end: window.scrollY + innerHeight + 5 >= document.documentElement.scrollHeight,
    links: [...document.querySelectorAll('a[href]')].slice(0, 2000)
      .filter(a => visible(a) && a.innerText.trim() && !a.hasAttribute("download"))
      .slice(0, 100)
      .map(a => ({title: a.innerText.trim().slice(0, 100), url: a.href.slice(0, 2049)}))
  };
}"""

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
    def __init__(self, page: Page):
        self.page = page
        self.links: list[str] = []

    async def step(self, action: dict) -> dict:
        kind = action["action"]
        page = self.page
        if kind == "scroll":
            await page.mouse.wheel(0, 485)
        elif kind == "back":
            await page.go_back(wait_until="domcontentloaded")
        else:
            if kind == "open":
                url = action["url"]
            elif kind == "search":
                query = action["query"].strip()
                if not 1 <= len(query) <= 200:
                    raise ValueError("empty or oversized search")
                url = "https://search.naver.com/search.naver?query=" + quote_plus(query)
            elif kind == "follow" and 0 <= action["index"] < len(self.links):
                url = self.links[action["index"]]
            else:
                raise ValueError("invalid action or stale link")
            if not https(url):
                raise ValueError("unsupported destination")
            response = await page.goto(url, wait_until="domcontentloaded")
            if response and response.status >= 400:
                raise ValueError("site refused navigation")

        # Render dynamic results without waiting on trackers or streaming connections.
        await page.wait_for_timeout(450)
        if not https(page.url):
            raise ValueError("unsupported destination")
        if kind == "search" and urlsplit(page.url).hostname == "search.naver.com":
            with suppress(PlaywrightTimeout):
                await page.wait_for_function(FIRST_RESULT, timeout=2000)
        snapshot = await page.evaluate(OBSERVE)
        self.links = []
        seen = set()
        titles = []
        for link in snapshot["links"]:
            url = link["url"]
            # The same destination can have several visible link names on a page.
            pair = (url, link["title"])
            if https(url) and pair not in seen and url != page.url:
                seen.add(pair)
                self.links.append(url)
                titles.append(link["title"])
            if len(titles) == 32:
                break
        # A failed capture should not discard a page we already read.
        jpeg = b""
        with suppress(PlaywrightError):
            jpeg = await page.screenshot(type="jpeg", quality=58, timeout=5000)
        return {
            "url": page.url,
            "title": (await page.title())[:200],
            "text": snapshot["text"],
            "links": titles,
            "at_end": snapshot["at_end"],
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
    session = Browser(page)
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
        async with asyncio.timeout(130), lock, async_playwright() as playwright:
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
            writer.write(b'{"error":"navigation_failed"}\n')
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
