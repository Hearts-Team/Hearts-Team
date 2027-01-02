"""One warm Chromium, one isolated context per request, no credentials or direct network."""

import asyncio
import base64
import json
import os
import sys
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qsl, quote_plus, urlsplit
from uuid import UUID, uuid4

from playwright.async_api import BrowserContext, Page, Route, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.core.config import MAX_BROWSER_STEPS

from .actions import FORM_ACTIONS, NextStep, google_maps
from .interactions import (
    NATIVE_DATE,
    SearchFields,
    Tabs,
    contains_typing,
    search_url,
    type_query,
)
from .observation import FIND, PLACE, Observation, Reading, StaleTarget
from .sites import same_site
from .transport import SOCKET_DIR, https, source, tunnel
from .waiting import SAMPLE, settle

VIEWPORT = {"width": 960, "height": 600}
MASK_COLOR = "#CDD2DA"
MASK_FIELDS = (
    "input:not([type=checkbox]):not([type=radio]),textarea,select,"
    "[contenteditable],[role=textbox],[role=searchbox]"
)
# The opaque Playwright mask always covers the full rectangle. Extend its edge
# by 2px with a 3px inner radius so the 5px outer corners reveal no source pixels.
MASK_EDGE = """(fields, color) => {
    const edge = {borderRadius: "3px", boxShadow: "0 0 0 2px " + color};
    for (const field of fields) {
        field.animate([edge, edge], {id: "hearts-mask-edge", duration: 5000});
    }
}"""
CLEAR_EDGE = """() => {
    for (const effect of document.getAnimations()) {
        if (effect.id === "hearts-mask-edge") effect.cancel();
    }
}"""


async def capture(page: Page, public: bool) -> bytes:
    selector = MASK_FIELDS + " >> heartsMask=private" if public else MASK_FIELDS
    frames = page.frames
    try:
        # The decorative edge is optional. Always resolve the opaque mask afresh,
        # including frames that appeared while preparing the screenshot.
        await asyncio.gather(
            *(frame.locator(selector).evaluate_all(MASK_EDGE, MASK_COLOR) for frame in frames),
            return_exceptions=True,
        )
        return await page.screenshot(
            type="jpeg",
            quality=58,
            timeout=5000,
            mask_color=MASK_COLOR,
            mask=[frame.locator(selector) for frame in page.frames],
        )
    finally:
        await asyncio.gather(
            *(frame.evaluate(CLEAR_EDGE) for frame in frames), return_exceptions=True
        )


@asynccontextmanager
async def browser_driver():
    async with async_playwright() as playwright:
        # Resolve each field at screenshot time in Playwright's isolated world.
        await playwright.selectors.register(
            "heartsMask", path=Path(__file__).with_name("mask.js"), content_script=True
        )
        yield playwright


# Show a real result rather than the search engine's still-loading introductory panel.
FIRST_RESULT = """() => {
    const root = document.querySelector('#main_pack');
    if (!root?.innerText.trim() || !root.getClientRects().length) return false;
    const result = [...root.querySelectorAll('a[href]')]
        .find(a => a.protocol === 'https:' && a.innerText.trim() && a.getClientRects().length);
    result?.scrollIntoView({block: 'center', behavior: 'instant'});
    return true;
}"""


# The map draws its panel late, then rewrites its own address once. A target that was read
# before the new address is stale.
MAPS_READY = """() => new URLSearchParams(location.search).has("entry") &&
    (!/^\\/maps\\/(search|place|dir)\\/./.test(location.pathname) ||
     [...document.querySelectorAll("[role=main]")]
       .some(panel => panel.getClientRects().length && panel.innerText.trim().length > 20))"""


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


# The same conditions as a link in snapshot.js: seen, and named by text or a label.
OFFERED_LINK = """() => [...document.querySelectorAll("a[href]:not([download])")].some(a => {
  const r = a.getBoundingClientRect();
  return (a.innerText || a.getAttribute("aria-label") || "").trim() &&
    r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight * 4 &&
    r.right > 0 && r.left < innerWidth && !a.closest("[hidden],[inert],[aria-hidden=true]") &&
    a.checkVisibility({opacityProperty: true, visibilityProperty: true});
})"""


class Browser:
    def __init__(self, page: Page, *, public: bool = True):
        self.page = page
        self.tabs = Tabs(page)
        self.quick = False
        self.pending_frame = None
        self.editing = False
        self.post_blocked = False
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
        self.place = None
        self.found = None
        self.fields: SearchFields | None = None
        self.typed = None  # The box that received the search words.
        self.destination = None  # Where that box sent a search before Hearts typed.
        self.sent = None  # The address from which the search was sent.
        self.moving = None  # The approved navigation.
        self.typed_over = None  # What the page showed before Hearts typed.
        self.stayed = False  # Enter only tried to open the same page again.
        self.answered = self.arrived = False
        self.loading = set()  # Approved requests of a page that shows results in place.
        self.fetched = False
        self._listen(page)

    def _listen(self, page: Page):
        page.on("response", self._status)
        page.on("framenavigated", self._arrive)
        page.on("requestfinished", self._loaded)
        page.on("requestfailed", self._loaded)

    def _loaded(self, request):
        if request in self.loading:
            self.loading.discard(request)
            self.fetched = self.fetched or request.resource_type in {"xhr", "fetch"}

    async def _guard_popup(self, route: Route):
        """A page's own route does not see the first request of a window that it opens."""
        if self.endpoint is not None and not self.arrived:
            try:
                known = route.request.frame.page in (self.page, *self.tabs.stack)
            except PlaywrightError:
                known = False
            if not known:
                self.denied = True
                return await route.abort()
        await route.fallback()

    async def _guard_search(self, route: Route):
        """Check the actual request too. A submit handler can change the form's action."""
        request = route.request
        parts = urlsplit(request.url)
        if self.local_widget:
            if request.is_navigation_request():
                self.denied = True
            return await route.abort()
        if request.method == "POST" and (
            (parts.hostname == "map.kakao.com" and parts.path.startswith("/api/v1/"))
            or (parts.hostname == "www.korail.com" and request.resource_type == "xhr")
        ):
            self.post_blocked = True
        if self.endpoint is None or self.arrived:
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
        if request.method == "GET" and self.query and await self._approved(request):
            if request.is_navigation_request():
                self.moving = request
            else:
                self.loading.add(request)
            return await route.fallback()
        # An advertisement can load its own frame meanwhile. That ends no search.
        if request.is_navigation_request() and request.frame in (
            self.page.main_frame,
            self.pending_frame,
        ):
            if self._reopens(request):
                self.stayed = True
                # Any other error code would replace the results with an error page.
                return await route.abort("aborted")
            self.denied = True
        await route.abort()

    def _reopens(self, request) -> bool:
        """A list that filters while typing has a form without a purpose. Enter would only
        reload the page and lose the results. It is stopped, but it is no other search."""
        return (
            self.sent is not None
            and self.fields is not None
            and self.typed_over is not None
            and request.frame == self.pending_frame
            and request.method == "GET"
            and source(request.url) == source(self.sent)
            and self.fields.idle(request.url, self.query)
        )

    async def _approved(self, request) -> bool:
        """Let through what the search needs, judged by the request and not by the form."""
        url, term, fields = request.url, self.query, self.fields
        moves = request.is_navigation_request()
        if not https(url) or fields is None or (moves and request.frame != self.pending_frame):
            return False
        if self.endpoint not in {"site", "typing"} and source(url) == source(self.endpoint):
            submit = moves and self.sent is not None and request.frame == self.page.main_frame
            return fields.declared(url, term, self.dates, submit=submit)
        kind = request.resource_type
        # Some pages load the code of their search only when the box gets the focus.
        code = kind in {"script", "stylesheet"} and not contains_typing(url, term, fields.charset)
        if not code:
            # Before the search is sent, a page may not pass on what is being typed.
            # A form that names its address is searched only there.
            if self.sent is None or self.endpoint != "site":
                return False
            if not moves and kind not in {"xhr", "fetch"}:
                return False
            if not fields.undeclared(url, term, self.dates):
                return False
        start = self.sent or self.pending_frame.url
        return await same_site(
            self.page.context.browser, urlsplit(start).hostname, urlsplit(url).hostname
        )

    def _status(self, response):
        request = response.request
        if request.resource_type == "document" and response.frame == self.page.main_frame:
            self.document_status = response.status
        self.answered = self.answered or (self.moving is not None and request == self.moving)

    def _http_error(self) -> dict | None:
        if self.document_status < 400:
            return None
        blocked = self.document_status in (401, 403, 429, 451)
        return {"error": "site_blocked" if blocked else "http_error"}

    def _arrive(self, frame):
        # The results document replaced the page that knew the typed text. It loads like
        # any other page. A changed address in the same document does not count.
        if self.sent and self.answered and frame == self.pending_frame:
            self.arrived = True

    async def _navigate(self, url: str):
        if not https(url):
            raise ValueError("unsupported destination")
        self._clear()
        self.document_status = 0
        self.post_blocked = False
        await self.page.goto(url, wait_until="domcontentloaded")

    async def _has_previous(self) -> bool:
        """The entry before the first page is Chromium's blank page, not a page of the run."""
        if self.tabs.stack:
            return True
        session = await self.page.context.new_cdp_session(self.page)
        try:
            history = await session.send("Page.getNavigationHistory")
        finally:
            await session.detach()
        current = history["currentIndex"]
        return current > 0 and https(history["entries"][current - 1]["url"])

    def _clear(self):
        self.query = self.pending = self.endpoint = self.pending_frame = None
        self.fields = self.sent = self.moving = self.typed_over = None
        self.typed = self.destination = None
        self.stayed = False
        self.quick = self.editing = self.answered = self.arrived = self.fetched = False
        self.dates.clear()
        self.loading.clear()

    async def _send(self, ref, press):
        """The one place that submits a typed search. Never submit a value a page replaced."""
        if (
            self.sent is not None
            or not self.query
            or not await ref.query_matches(self.query, self.typed)
        ):
            raise StaleTarget
        own = {}
        for name, value in self.fields.own:
            own.setdefault(name, []).append(value)
        if not await ref.handle.evaluate(
            """(s,[i,dates,own]) => {
              const form = s.controls[i].query.form;
              const all = form ? Reflect.get(HTMLFormElement.prototype, "elements", form) : [];
              const fields = [...all].filter(el => !el.matches(":disabled") &&
                /^(date|time|datetime-local|month|week)$/.test(el.type));
              return fields.every(el => el.name in dates ? el.value === dates[el.name]
                  : (own[el.name] || [""]).includes(el.value)) &&
                Object.keys(dates).every(name => fields.some(el => el.name === name));
            }""",
            [ref.position, self.dates, own],
        ):
            raise StaleTarget
        self.endpoint, self.pending_frame = ref.endpoint, ref.frame
        self.pending = await ref.frame.evaluate(SAMPLE)
        # Whatever the page loaded while Hearts was typing is not the answer.
        self.moving, self.answered, self.fetched = None, False, False
        self.loading.clear()
        self.sent = ref.frame.url
        await press()
        return "submitted"

    async def _settle_search(self) -> str:
        """Confirm changed results, and only after the page has actually searched."""
        deadline = monotonic() + 6
        previous = self.pending
        while True:
            # Closing a suggestion list also changes the text of a page. Without a results
            # area, wait for the new document, a new address or an answered request.
            while not (self.denied or self.arrived or self.stayed) and monotonic() < deadline:
                if self.moving is None and not self.loading:
                    if previous["present"] or self.pending_frame.url != self.sent or self.fetched:
                        break
                await asyncio.sleep(0.05)
            else:
                if self.stayed:
                    return await self._settle_typed()
                if not self.arrived:
                    return "loading"
            if arrived := self.arrived:
                # A list on the old page says nothing about the new document.
                previous = {**previous, "present": False}
            state = await settle(self.pending_frame, previous)
            if self.stayed:
                continue
            if arrived and state == "ready":
                await self._await_results()
            if arrived or not (self.arrived or self.loading or self.moving):
                return state

    async def _await_results(self) -> None:
        """A results document can open as an empty frame and draw its list later. A list
        normally names the searched word and has links that the page view can offer. A
        heading alone can name the word. Without both, give the page a little longer."""
        words = self.query.casefold().split()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with suppress(PlaywrightError):
                body = (await self.pending_frame.evaluate(SAMPLE, True))["body"].casefold()
                if any(word in body for word in words) and await self.pending_frame.evaluate(
                    OFFERED_LINK
                ):
                    return
            await asyncio.sleep(0.1)

    async def _settle_typed(self) -> str:
        """The page searched while Hearts typed, or it did nothing. Compare the whole page:
        an empty results area can belong to another search box."""
        deadline, last, since = monotonic() + 4, None, monotonic()
        while monotonic() < deadline:
            sample = await self.pending_frame.evaluate(SAMPLE, True)
            if sample["body"] != last:
                last, since = sample["body"], monotonic()
            if last and last != self.typed_over and not sample["busy"]:
                if monotonic() - since >= 0.25:
                    return "ready"
            await asyncio.sleep(0.1)
        return "loading"

    async def _child(self, calendar=None):
        self.page = await self.tabs.open(calendar)
        self._clear()
        self.document_status = 0
        await self.page.route("**/*", self._guard_search)
        self._listen(self.page)

    async def _widget(self, ref, target, value):
        mode = ref.mode
        if mode == "quick":
            if not self.quick:
                self.fields = await SearchFields.read(ref)
                self.pending_frame = ref.frame
                self.query = value
                self.endpoint = "typing"
                self.destination = ref.endpoint
                self.quick = True
                self.typed_over = (await ref.frame.evaluate(SAMPLE, True))["body"]
                self.typed = await type_query(target, value)
                return "editing"
            if ref.endpoint != self.destination:
                raise StaleTarget
            if ref.endpoint:
                press = partial(target.press, "Enter", timeout=2000, no_wait_after=True)
                return await self._send(ref, press)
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
        elif mode == "popup":
            await self._child(target)
        elif mode == "popup-day":
            self.page = await self.tabs.select_day(target, value)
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
        current = await Observation.read(
            self.page, self.origin, quick=self.quick, reading=self.snapshot.reading
        )
        try:
            ref, target = await self.snapshot.resolve(current, command)
            if kind == "follow":
                if target["tab"] and self.public:
                    await self._child()
                await self._navigate(target["url"])
                return "ready"

            try:
                value = command.get("value")
                if ref.mode:
                    return await self._widget(ref, target, value)
                if self.pending_frame and (
                    self.pending_frame != ref.frame or self.endpoint != ref.endpoint
                ):
                    raise StaleTarget
                self.endpoint = ref.endpoint
                self.pending_frame = ref.frame
                if self.fields is None:
                    self.fields = await SearchFields.read(ref)
                if kind == "click":
                    # A slow results page is waited for later. It is not a failed click.
                    press = partial(target.click, timeout=2500, no_wait_after=True)
                    return await self._send(ref, press)

                if self.pending is None:
                    self.pending = await ref.frame.evaluate(SAMPLE)
                if kind == "fill":
                    # A filter that was set first can have changed the address.
                    self.fields.address = ref.frame.url
                    self.query = value
                    self.typed = await type_query(target, value)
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
                if kind != "fill":
                    await self.fields.edited(target)
                return "editing"
            finally:
                with suppress(PlaywrightError):
                    await target.dispose()
        finally:
            await current.dispose()

    async def _go(self, place, reading: Reading) -> Reading:
        """Move the reading line to a place on the page. The line can pass the last scroll position."""
        if self.place:
            with suppress(PlaywrightError):
                await self.place.dispose()
        self.place = place
        return replace(reading, line=await place.evaluate(PLACE, True))

    async def _scroll(self) -> Reading:
        """Continue where the last view stopped, so nothing that a limit cut off is skipped."""
        last = self.snapshot
        offered = last.reading.offered
        if last.view["links"]:
            offered |= {ref.link for ref in last.links}
        return await self._go(await last.next_place(), Reading(offered=offered))

    async def _find(self, value: str) -> Reading:
        """Ctrl+F. The word stays in Chromium: no request, no input event, no log."""
        reading = self.snapshot.reading
        term = " ".join(value.split())
        again = self.place is not None and reading.term == term.casefold()
        self.found = {"found": False}
        try:
            hit = await self.page.evaluate_handle(FIND, [term, self.place, again])
        except PlaywrightError:
            # The old place went away with a document that the site has replaced.
            self.place, reading = None, Reading()
            hit = await self.page.evaluate_handle(FIND, [term, None, False])
        match = await hit.evaluate("hit => hit?.match")
        if not match:
            await hit.dispose()
            return reading
        self.found = {"found": True, "match": match}
        return await self._go(hit, Reading(term=term.casefold()))

    async def _resume(self, reading: Reading, move: bool) -> Reading:
        """Content that loads after a move can push its target away from the reading line."""
        if self.place:
            try:
                return replace(reading, line=await self.place.evaluate(PLACE, move))
            except PlaywrightError:
                self.place = self.found = None
        return Reading()

    async def step(self, action: dict) -> dict:
        started = monotonic()
        kind = action["action"]
        page = self.page
        state = "ready"
        reading = self.snapshot.reading if self.snapshot else Reading()
        if kind != "wait":
            self.found = None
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
                await page.context.route("**/*", self._guard_popup)
                await page.route("**/*", self._guard_search)
            await self._navigate(url)
            if kind == "search" and urlsplit(page.url).hostname == "search.naver.com":
                with suppress(PlaywrightTimeout):
                    await page.wait_for_function(FIRST_RESULT, timeout=2000)
        else:
            args = {k: v for k, v in action.items() if k != "revision"}
            choice = NextStep.model_validate(args)
            if kind == "back":
                # A link that failed has already moved the page since the last view.
                self.snapshot.view["can_go_back"] = await self._has_previous()
            choice.command(self.snapshot.view)
            if kind in FORM_ACTIONS or kind == "follow":
                try:
                    state = await self._apply(action)
                    self.editing = state == "editing"
                except StaleTarget:
                    state = "stale"
            elif kind in {"scroll", "find"}:
                # The site can replace its document at any time. Read the new one from its start.
                with suppress(PlaywrightError):
                    reading = await (
                        self._scroll() if kind == "scroll" else self._find(choice.value)
                    )
            elif kind == "back":
                self._clear()
                self.document_status = 0
                if self.tabs.stack:
                    self.page = await self.tabs.back()
                else:
                    # Returning from an anchor has no response, but it did go back.
                    await page.go_back(wait_until="domcontentloaded")
            elif kind != "wait":
                raise ValueError("unsupported worker action")

        page = self.page
        acted = monotonic()
        if self.denied:
            return {"error": "invalid_action"}
        if error := self._http_error():
            return error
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
        if kind not in {"wait", "scroll", "find"} and state in {"ready", "submitted"}:
            if google_maps(page.url):
                with suppress(PlaywrightTimeout):
                    await page.wait_for_function(MAPS_READY, timeout=6000)
        if state not in {"editing", "stale"}:
            state = (
                "editing"
                if self.editing
                else await self._settle_search()
                if self.sent
                else await settle(self.pending_frame or page, self.pending)
            )
            if self.post_blocked and urlsplit(page.url).hostname == "map.kakao.com" and self.quick:
                return {"error": "unsupported_request"}
            if state not in {"loading", "editing"}:
                self._clear()
        if self.denied:
            return {"error": "invalid_action"}
        if error := self._http_error():
            return error
        if kind in {"scroll", "find", "wait"} or state == "stale":
            moved = kind == "scroll" or (kind == "find" and self.found["found"])
            reading = await self._resume(reading, moved)
        else:
            self.place, reading = None, Reading()
        settled = monotonic()
        previous = self.snapshot
        self.revision += 1
        try:
            self.snapshot = await Observation.read(
                page, self.origin, quick=self.quick, reading=reading
            )
            if (
                previous
                and state == "editing"
                and previous.view.get("form")
                and kind in {"fill", "select", "check", "date"}
            ):
                self.snapshot.view["form_continues"] = await previous.continues_form(
                    self.snapshot, action
                )
        finally:
            if previous:
                await previous.dispose()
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
        if page.url.split("?")[0] == "https://etk.srail.kr/main.do" and state == "ready":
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
        view["can_go_back"] = await self._has_previous()
        view["state"] = state
        view.update(self.found or {})
        # A staged filter, an unchanged list or a stale target is not new evidence.
        if state in {"editing", "loading", "stale"}:
            view["text"] = ""
            view["frames"] = []
        if state in {"editing", "loading"} or self.pending is not None:
            view["links"] = []
        if state == "empty":
            view["text"] = "검색 결과가 없습니다."
        if any(t.mode == "quick" and t.info.get("action") for t in self.snapshot.controls):
            view["quick_search"] = True
        for key, i in view.get("form", {}).items():
            field = key.removeprefix("date:")
            if field in self.dates:
                ref = self.snapshot.controls[i]
                view["controls"][i]["verified"] = await ref.handle.evaluate(
                    "(s,[i,v])=>s.controls[i].node.value===v", [ref.position, self.dates[field]]
                )
        for ref, control in zip(self.snapshot.controls, view["controls"], strict=True):
            # Another box on the page can hold an older search. Only the typed one is sent.
            if control.get("action") == "enter" and not (
                ref.endpoint == self.destination and await ref.query_matches(self.query, self.typed)
            ):
                control.pop("action")
            if self.quick and control.get("action") != "enter":
                control.pop("action", None)
            if self.sent and control.get("action") in {"click", "enter"}:
                control.pop("action")
            if control.get("action") == "click" and not self.query:
                control.pop("action")
            if control.get("action") == "fill" and self.query and control["filled"]:
                control.pop("action")
        observed = monotonic()
        jpeg = b""
        with suppress(PlaywrightError, TimeoutError):
            async with asyncio.timeout(5):
                jpeg = await capture(page, self.public)
        self.timings_ms = {
            "action": round((acted - started) * 1000),
            "wait": round((settled - acted) * 1000),
            "observe": round((observed - settled) * 1000),
            "capture": round((monotonic() - observed) * 1000),
        }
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


def _error_code(exc, browser=None):
    if isinstance(exc, StaleTarget):
        return "stale"
    if isinstance(exc, (PlaywrightTimeout, TimeoutError)):
        return "navigation_timeout"
    if isinstance(exc, ValueError):
        return "invalid_action"
    if not browser or not browser.is_connected():
        return "browser_closed"
    return "navigation_failed"


async def operate(
    context: BrowserContext, reader, writer, line: bytes, *, started=None, session_id=None
):
    await context.route("**/*", guard)
    await context.route_web_socket("**/*", lambda ws: ws.close())
    page = await context.new_page()
    page.set_default_timeout(15_000)
    session = Browser(page, public=session_id is not None or "scope" not in json.loads(line))
    context.on("page", session.tabs.guard)
    setup = round((monotonic() - started) * 1000) if started is not None else 0
    for seq in range(1, MAX_BROWSER_STEPS + 1):
        if not line:
            return
        command = json.loads(line)
        if session_id:
            if command == {"close": session_id}:
                return
            if (
                command.get("session") != session_id
                or type(command.get("seq")) is not int
                or command["seq"] != seq
                or not isinstance(command.get("command"), dict)
                or "scope" in command["command"]
            ):
                raise ValueError("invalid public session step")
            command = command["command"]
        step = asyncio.create_task(session.step(command))
        # A disconnect or cancellation releases Chromium even during a slow navigation.
        next_request = asyncio.create_task(reader.readline())
        try:
            await asyncio.wait([step, next_request], return_when=asyncio.FIRST_COMPLETED)
            if next_request.done():
                return
            try:
                snapshot = step.result()
            except Exception as exc:
                if not session_id:
                    raise
                # 원 순번에 오류를 돌려주고 정상 종료와 동일하게 close를 기다린다.
                snapshot = {"error": _error_code(exc, context.browser)}
            snapshot["timings_ms"] = (
                {"setup": setup, **session.timings_ms}
                if "error" not in snapshot
                else {"setup": setup}
            )
            setup = 0
            if session_id:
                snapshot = {"session": session_id, "seq": seq, "observation": snapshot}
            writer.write(json.dumps(snapshot, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
            line = await next_request
            if not session_id and line and json.loads(line) == {"action": "finish"}:
                return True
        finally:
            step.cancel()
            next_request.cancel()
            await asyncio.gather(step, next_request, return_exceptions=True)


class Chromium:
    """The worker holds the lock through context teardown, including interrupted runs."""

    def __init__(self, playwright, port: int):
        self.playwright = playwright
        self.port = port
        self.browser = None
        self.lock = asyncio.Lock()

    async def ready(self):
        if self.browser and self.browser.is_connected() and not self.browser.contexts:
            return self.browser
        # A crashed process or an incomplete cleanup must not carry over to the next run.
        await self.close()
        started = monotonic()
        self.browser = await self.playwright.chromium.launch(
            chromium_sandbox=sys.platform.startswith("linux"),
            proxy={"server": f"http://127.0.0.1:{self.port}", "bypass": "<-loopback>"},
            args=["--disable-quic", "--disable-background-networking"],
        )
        print(json.dumps({"chromium_start_ms": round((monotonic() - started) * 1000)}), flush=True)
        return self.browser

    async def close(self):
        if self.browser is not None:
            with suppress(PlaywrightError):
                await self.browser.close()
            self.browser = None


@asynccontextmanager
async def _slot(lock, reader, session_id):
    if not session_id or not lock.locked():
        async with lock:
            yield True
        return
    # 선행 컨텍스트가 닫히기 전에 대기자가 취소해도 새 컨텍스트를 열지 않는다.
    claim = asyncio.create_task(lock.acquire())
    stop = asyncio.create_task(reader.readline())
    try:
        await asyncio.wait((claim, stop), return_when=asyncio.FIRST_COMPLETED)
        if stop.done():
            line = stop.result()
            if line and json.loads(line) != {"close": session_id}:
                raise ValueError("invalid queued session")
            yield False
            return
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
        yield True
    finally:
        claim.cancel()
        stop.cancel()
        if claim.done() and not claim.cancelled() and claim.result():
            lock.release()
        await asyncio.gather(claim, stop, return_exceptions=True)


async def _cleaned(writer, session_id, error=None):
    frame = {"cleaned": session_id, "proof": str(uuid4())}
    if error:
        frame["error"] = error
    writer.write(json.dumps(frame).encode() + b"\n")
    await writer.drain()


async def handle(reader, writer, *, engine: Chromium, store=None):
    try:
        async with asyncio.timeout(5):
            line = await reader.readline()
        if not line:
            return
        first = json.loads(line)
        session_id = first.get("session")
        if "session" in first and (
            store is not None
            or not isinstance(session_id, str)
            or str(UUID(session_id)) != session_id
            or type(first.get("version")) is not int
            or first != {"session": session_id, "version": 1}
        ):
            raise ValueError("invalid public session")
        queued = engine.lock.locked()
        if queued:
            writer.write(b'{"queue":"waiting"}\n')
            await writer.drain()
        async with asyncio.timeout(130), _slot(engine.lock, reader, session_id) as acquired:
            if not acquired:
                await _cleaned(writer, session_id)
                return
            if reader.at_eof():
                return
            if queued:
                writer.write(b'{"queue":"acquired"}\n')
                await writer.drain()
            started = monotonic()
            browser = await engine.ready()
            try:
                async with session_context(browser, first, store) as context:
                    if session_id:
                        error = None
                        try:
                            writer.write(json.dumps({"ready": session_id}).encode() + b"\n")
                            await writer.drain()
                            line = await reader.readline()
                            if line and json.loads(line) != {"close": session_id}:
                                await operate(
                                    context,
                                    reader,
                                    writer,
                                    line,
                                    started=started,
                                    session_id=session_id,
                                )
                        except Exception as exc:
                            error = _error_code(exc, browser)
                        finished = False
                    else:
                        finished = await operate(context, reader, writer, line, started=started)
                    if "scope" in first and not finished:
                        raise ConnectionAbortedError("do not persist an interrupted task")
                if session_id:
                    # Chromium의 컨텍스트 종료가 끝난 뒤에만 이 세션의 정리 증거를 보낸다.
                    await _cleaned(writer, session_id, error)
                elif finished:
                    writer.write(b'{"saved":true}\n')
                    await writer.drain()
            finally:
                # Private preview profiles retain their original process boundary.
                if store is not None or browser.contexts:
                    await engine.close()
    except Exception as exc:
        # Do not log navigation URLs or the contents of a browser error.
        print(f"browser stopped ({type(exc).__name__})", flush=True)
        with suppress(OSError):
            code = _error_code(exc, getattr(engine, "browser", None))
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
    async with proxy, browser_driver() as playwright:
        engine = Chromium(playwright, port)
        try:
            await engine.ready()
            worker = await asyncio.start_unix_server(
                partial(handle, engine=engine, store=store), directory / "worker.sock", limit=8192
            )
            async with worker:
                await worker.serve_forever()
        finally:
            await engine.close()


if __name__ == "__main__":
    os.umask(0o077)
    store = None
    if origin := os.getenv("BROWSER_PROFILE_ORIGIN"):
        from .profiles import ProfileStore

        store = ProfileStore(
            Path("/profiles"), Path("/run/secrets/profile-key").read_bytes(), origin
        )
    asyncio.run(serve(store=store))
