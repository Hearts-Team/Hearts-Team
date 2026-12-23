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

from .actions import FORM_ACTIONS, SRT_HOME, NextStep
from .interactions import NATIVE_DATE, Tabs, search_url, type_query
from .observation import Observation, StaleTarget
from .timetable import Timetable, TimetableError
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
        self.tabs = Tabs(page)
        self.quick = False
        self.pending_frame = None
        self.editing = False
        self.post_blocked = False
        self.timetable = Timetable()
        self.dates = {}
        self.local_widget = False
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
        request = route.request
        parts = urlsplit(request.url)
        if self.local_widget:
            if request.is_navigation_request():
                self.denied = True
            return await route.abort()
        if request.method == "POST" and self.public and self.timetable.active:
            return await self.timetable.intercept(route, self.page)
        if request.method == "POST" and (
            (parts.hostname == "map.kakao.com" and parts.path.startswith("/api/v1/"))
            or (parts.hostname == "www.korail.com" and request.resource_type == "xhr")
        ):
            self.post_blocked = True
        if self.endpoint is None:
            return await route.fallback()
        if self.quick and self.endpoint == "kakao":
            if (
                request.method == "GET"
                and parts.hostname == "map.kakao.com"
                and parts.path == "/api/v1/mapsearch/map"
            ):
                if self.query in [v for _, v in parse_qsl(parts.query)]:
                    return await route.fallback()
            return await route.abort()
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
            optional = sum(
                k.lower() in extras
                or (k in self.dates and v == self.dates[k])
                or (
                    k in {"date", "time", "week", "month", "datetime", "start_date", "end_date"}
                    and not v
                )
                for k, v in fields
            )
            if (
                terms == [self.query]
                and optional == len(fields) - 1
                and all(fields.count(item) == 1 for item in self.dates.items())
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
        self._clear()
        self.document_status = 0
        self.post_blocked = False
        await self.page.goto(url, wait_until="domcontentloaded")

    def _clear(self):
        self.query = self.pending = self.endpoint = self.pending_frame = None
        self.quick = self.editing = False
        self.dates.clear()

    async def _child(self, calendar=None):
        self.page = await self.tabs.open(calendar)
        self._clear()
        self.document_status = 0
        await self.page.route("**/*", self._guard_search)
        self.page.on("response", self._status)

    async def _widget(self, ref, target, value):
        mode = ref.mode
        if mode == "quick":
            if not self.quick:
                self.query = value
                self.endpoint = "typing"
                self.quick = True
                await type_query(target, value)
                return "editing"
            if not self.query or not await ref.query_matches(self.query):
                raise StaleTarget
            host = urlsplit(ref.url).hostname
            if host == "map.kakao.com":
                self.post_blocked = False
                self.endpoint = "kakao"
                self.pending = await self.page.evaluate(SAMPLE)
                await target.press("Enter", timeout=2000)
            else:
                await self._navigate(search_url(host, self.query))
            return "submitted"
        if mode == "station":
            await target.select_option(label=value, timeout=2200)
            if not await target.evaluate("(n,v)=>n.selectedOptions[0]?.label===v", value):
                raise StaleTarget
            field = {"dptRsStnCd": "departure", "arvRsStnCd": "arrival"}.get(
                await target.get_attribute("name")
            )
            if field and ref.url == SRT_HOME and ref.frame == self.page.main_frame:
                self.timetable.stations[field] = (await target.input_value(), value)
        elif mode == "schedule":
            if (
                not self.public
                or self.origin != "etk.srail.kr"
                or ref.frame != self.page.main_frame
            ):
                raise TimetableError("unsupported_request")
            await self.timetable.submit(self.page, target, ref.info)
            return "submitted"
        elif mode == "popup":
            await self._child(target)
        elif mode == "popup-day":
            self.page = await self.tabs.select_day(target, value)
            if self.page.url == SRT_HOME:
                self.timetable.day = value
            self.document_status = 0
        elif mode in {"directions", "timetable"}:
            self.post_blocked = False
            await target.click(timeout=2200)
        elif mode in {"expand", "month", "option", "day", "native"}:
            self.local_widget = True
            try:
                if mode == "native":
                    if not await target.evaluate(NATIVE_DATE, value):
                        raise StaleTarget
                else:
                    await target.click(timeout=2200)
                    if mode == "expand":
                        with suppress(PlaywrightTimeout):
                            await ref.frame.wait_for_function(
                                """owner => {
                                  const panel = owner.getRootNode().getElementById(owner.getAttribute('aria-controls'));
                                  return !owner.isConnected || (panel?.checkVisibility({visibilityProperty:true}) &&
                                    panel.querySelector('[role=option],[role=gridcell],button')!==null);
                                }""",
                                arg=target,
                                timeout=1200,
                            )
            finally:
                self.local_widget = False
        else:
            raise StaleTarget
        return "editing" if self.editing else "ready"

    async def _apply(self, command: dict) -> str:
        kind = command["action"]
        if command.get("revision") != self.revision:
            raise StaleTarget
        current = await Observation.read(self.page, self.origin, quick=self.quick)
        try:
            target = await self.snapshot.resolve(current, command)
            if kind == "follow":
                if target["tab"] and self.public:
                    await self._child()
                await self._navigate(target["url"])
                return "ready"

            try:
                value = command.get("value")
                ref = current.controls[command["index"]]
                if ref.mode:
                    return await self._widget(ref, target, value)
                if self.pending_frame and (
                    self.pending_frame != ref.frame or self.endpoint != ref.endpoint
                ):
                    raise StaleTarget
                self.endpoint = ref.endpoint
                self.pending_frame = ref.frame
                if kind == "click":
                    # Never submit a prefilled value, including one replaced by page script.
                    if not self.query or not await ref.query_matches(self.query):
                        raise StaleTarget
                    if not await target.evaluate(
                        """(node,dates)=>{
                        const fields=[...node.form.elements].filter(el=>['date','time','datetime-local','month','week'].includes(el.type));
                        return fields.every(el=>el.value===(dates[el.name]||'')) &&
                            Object.keys(dates).every(key=>fields.some(el=>el.name===key));
                    }""",
                        self.dates,
                    ):
                        raise StaleTarget
                    self.pending = await ref.frame.evaluate(SAMPLE)
                    await target.click(timeout=2500)
                    return "submitted"

                if self.pending is None:
                    self.pending = await ref.frame.evaluate(SAMPLE)
                if kind == "fill":
                    self.query = value
                    await type_query(target, value)
                elif kind == "date":
                    if not await target.evaluate(NATIVE_DATE, value):
                        raise StaleTarget
                    self.dates[await target.get_attribute("name")] = value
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
                with suppress(PlaywrightError):
                    await target.dispose()
        finally:
            await current.dispose()

    async def step(self, action: dict) -> dict:
        if self.timetable.used:
            return {"error": "unsupported_request"}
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
                # The SRT desktop form places its query button beyond x=1070.
                if self.origin == "etk.srail.kr":
                    await page.set_viewport_size({"width": 1280, "height": 800})
            await self._navigate(url)
            if kind == "search" and urlsplit(page.url).hostname == "search.naver.com":
                with suppress(PlaywrightTimeout):
                    await page.wait_for_function(FIRST_RESULT, timeout=2000)
        else:
            args = {k: v for k, v in action.items() if k != "revision"}
            choice = NextStep.model_validate(args)
            choice.command({**self.snapshot.view, "url": self.snapshot.url})
            if kind in FORM_ACTIONS or kind == "follow":
                try:
                    state = await self._apply(action)
                    self.editing = state == "editing"
                except StaleTarget:
                    state = "stale"
                except TimetableError as exc:
                    return {"error": str(exc)}
            elif kind == "scroll":
                await page.evaluate("window.scrollBy(0, 485)")
            elif kind == "back":
                self._clear()
                if self.tabs.stack:
                    self.page = await self.tabs.back()
                    self.document_status = 0
                elif not await page.go_back(wait_until="domcontentloaded"):
                    raise ValueError("no previous page")
            elif kind != "wait":
                raise ValueError("unsupported worker action")

        page = self.page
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
        if state == "submitted" and urlsplit(page.url).hostname == "map.naver.com":
            # Naver changes its route before the actual result document appears.
            with suppress(PlaywrightTimeout):
                await (
                    page.frame_locator("iframe#searchIframe")
                    .locator("body")
                    .wait_for(state="visible", timeout=4500)
                )
        if state not in {"editing", "stale"}:
            state = (
                "editing"
                if self.editing
                else await settle(self.pending_frame or page, self.pending)
            )
            if self.post_blocked and urlsplit(page.url).hostname == "map.kakao.com" and self.quick:
                return {"error": "unsupported_request"}
            if state not in {"loading", "editing"}:
                self._clear()
        if self.denied:
            return {"error": "invalid_action"}
        if self.snapshot:
            await self.snapshot.dispose()
        self.revision += 1
        if self.timetable.used:
            # Do not expose the temporary URL or any further actions on a booking site.
            try:
                text = await self.timetable.result(page)
            except TimetableError as exc:
                return {"error": str(exc)}
            return {
                "state": "ready",
                "url": SRT_HOME,
                "title": "SRT 열차 조회",
                "text": text,
                "at_end": True,
                "links": [],
                "controls": [],
                "frames": [],
                "revision": self.revision,
                "jpeg": "",
            }
        self.snapshot = await Observation.read(page, self.origin, quick=self.quick)
        if self.snapshot.blocked:
            return {"error": "site_blocked"}
        if (
            urlsplit(page.url).hostname == "map.naver.com"
            and urlsplit(page.url).path.startswith("/p/search/")
            and state == "ready"
            and not any(
                urlsplit(f["url"]).hostname == "pcmap.place.naver.com"
                for f in self.snapshot.view["frames"]
            )
        ):
            state = "loading"
        if (
            self.post_blocked
            and urlsplit(page.url).hostname == "www.korail.com"
            and urlsplit(page.url).path == "/ticket/search/list"
        ):
            return {"error": "unsupported_request"}
        view = self.snapshot.view
        if page.url.split("?")[0] == SRT_HOME and state == "ready":
            # Export only the two public station labels and the displayed date.
            choices = [
                c["selected"]
                for c in view["controls"]
                if c.get("action") == "pick" and c["name"] in {"출발역 선택", "도착역 선택"}
            ]
            day = await page.evaluate(
                r"""()=>document.getElementById("cal")?.value.match(/^\d{4}[-.]?\d{2}[-.]?\d{2}/)?.[0]"""
            )
            if len(choices) == 2 and day:
                view["text"] = (
                    f"조회 조건 {' → '.join(choices)} {day}. 시간표·좌석 미확인. " + view["text"]
                )
                view["conditions_only"] = True
        if self.tabs.stack:
            view["can_return_to_tab"] = True
        view["state"] = state
        # A staged filter, an unchanged list or a stale target is not new evidence.
        if state in {"editing", "loading", "stale"}:
            view["text"] = ""
            view["frames"] = []
        if state in {"editing", "loading"} or self.pending is not None:
            view["links"] = []
        if state == "empty":
            view["text"] = "검색 결과가 없습니다."
        for control in view["controls"]:
            if control.get("action") == "lookup" and (
                not self.public
                or page.url != SRT_HOME
                or state != "ready"
                or control.get("frame")
                or not self.timetable.ready(control)
            ):
                control.pop("action")
                control.pop("trip", None)
            if page.url == SRT_HOME and control.get("action") == "pick":
                key = {"출발역 선택": "departure", "도착역 선택": "arrival"}.get(control["name"])
                if key in self.timetable.stations:
                    control["confirmed"] = self.timetable.stations[key][1] == control.get(
                        "selected"
                    )
            if self.quick and control.get("action") != "enter":
                control.pop("action", None)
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
                    frame.locator(
                        "input:not([type=checkbox]):not([type=radio]),textarea,[contenteditable]"
                    )
                    for frame in page.frames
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
    page.set_default_timeout(15_000)
    session = Browser(page, public="scope" not in json.loads(line))
    context.on("page", session.tabs.guard)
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
