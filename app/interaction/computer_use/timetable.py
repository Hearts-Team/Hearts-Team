"""One user-requested, anonymous SRT timetable submission. No general POST tool."""

import asyncio
import json
import re
from contextlib import suppress
from pathlib import Path

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Route

from .actions import SRT_HOME, valid_date

RESULT = "https://etk.srail.kr/hpg/hra/01/selectScheduleList.do"
DIRECT = RESULT + "?pageId=TK0101011000"
TRANSPORT = re.compile(
    r"https://etk\.srail\.kr/dynaPath/[a-zA-Z0-9_-]{40,64}/[a-zA-Z0-9_-]{12,64}\?pageId=TK0101011000"
)
WATCH = Path(__file__).with_name("srt_form.js").read_text(encoding="utf-8")
SCHEDULE = r"""() => {
    const visible = n => n.getClientRects().length &&
        n.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
        !n.closest('[hidden],[aria-hidden=true]');
    const text = document.body?.innerText || "";
    if (/접속\s*제한\s*안내|접속이\s*일시적으로\s*제한|비정상적인\s*접근|접근이?\s*제한|access denied|captcha/i.test(text))
        return {blocked:true};
    const dates = [...document.querySelectorAll('input[name=dptDt],select[name=dptDt],input#cal')]
        .filter(visible).map(n=>n.value.replace(/\D/g,"").slice(0,8));
    const tables = [...document.querySelectorAll("table")].filter(t=>visible(t) &&
        /열차.*출발.*도착/.test([...t.querySelectorAll('th')].map(n=>n.innerText).join("").replace(/\s/g,"")));
    const rows = tables.flatMap(t=>[...t.rows].filter(visible).slice(0,100)
        .map(r=>[...r.cells].filter(visible).map(n=>n.innerText.trim().replace(/\s+/g," ").slice(0,60))));
    return {dates,rows};
}"""


class TimetableError(Exception):
    """Only a stable reason code crosses IPC. Never log transport URLs or payloads."""


def matches_request(request, page, submission):
    """Require the exact bytes witnessed from a trusted click on the inspected form."""
    url, body = submission
    headers = request.headers
    if (
        page.url != SRT_HOME
        or request.method != "POST"
        or request.resource_type != "document"
        or not request.is_navigation_request()
        or request.frame != page.main_frame
        or request.redirected_from is not None
        or headers.get("origin") != "https://etk.srail.kr"
        or headers.get("referer") != SRT_HOME
        or headers.get("content-type") != "application/x-www-form-urlencoded"
        or any(
            k in headers for k in ("authorization", "x-http-method-override", "x-method-override")
        )
        or request.url != url
        or not 0 < len(body) <= 16384
        or request.post_data_buffer != body.encode("utf-8")
    ):
        return False
    if url == DIRECT:
        # srt_form.js has already matched every field name and value in the
        # isolated world. Only that full form can use the public direct action.
        return body.startswith("stlbTrnClsfCd=05&") and body.count("&") == 12
    return bool(TRANSPORT.fullmatch(url) and re.fullmatch(r"jba_=[^&]+", body))


class Timetable:
    def __init__(self):
        self.stations = {}
        self.day = None
        self.used = False
        self.active = False
        self.claimed = False
        self.finished = asyncio.Event()
        self.witness = None
        self.error = None

    def ready(self, info):
        trip = info.get("trip", {})
        return bool(
            not self.used
            and self.day
            and valid_date(self.day, "date")
            and trip.get("day") == self.day.replace("-", ".")
            and re.fullmatch(r"(?:[01]\d|2[0-3])0000", trip.get("time") or "")
            and trip.get("departure") != trip.get("arrival")
            and all(
                re.fullmatch(r"[0-9]{4}", trip.get(code) or "")
                and re.fullmatch(r"[가-힣a-zA-Z()]{1,25}", trip.get(label) or "")
                and self.stations.get(code) == (trip[code], trip.get(label))
                for code, label in [("departure", "from"), ("arrival", "to")]
            )
        )

    async def intercept(self, route: Route, page: Page):
        # No await before claiming. Other frames, retries and parallel navigation
        # cannot borrow the permit. Unrelated subrequests still use the default deny.
        request = route.request
        if (
            not self.active
            or self.claimed
            or not request.is_navigation_request()
            or request.frame != page.main_frame
        ):
            return await route.abort()
        self.claimed = True
        self.error = "unsupported_request"
        try:
            submission = await asyncio.wait_for(self.witness, timeout=1)
            if not self.active or not matches_request(request, page, submission):
                return await route.abort()
            # Playwright may not re-route subsequent redirect hops. Never replay
            # a body to a Location supplied by the target (including HTTP 307/308).
            response = await route.fetch(max_redirects=0, max_retries=0, timeout=12000)
            try:
                if response.status in (401, 403, 429, 451):
                    self.error = "site_blocked"
                elif response.status != 200:
                    self.error = "http_error"
                elif (
                    response.headers.get("content-type", "").split(";")[0].strip().lower()
                    == "text/html"
                    and "content-disposition" not in response.headers
                ):
                    await route.fulfill(response=response)
                    self.error = None
                    return
                await route.abort()
            finally:
                await response.dispose()
        except (TimeoutError, PlaywrightError):
            with suppress(PlaywrightError):
                await route.abort()
        finally:
            self.finished.set()

    async def submit(self, page, button, info):
        if page.url != SRT_HOME or not self.ready(info):
            raise TimetableError("unsupported_request")
        self.used = True
        session = await page.context.new_cdp_session(page)
        self.witness = asyncio.get_running_loop().create_future()
        try:
            await session.send("Runtime.enable")
            frame_id = (await session.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
            world = (await session.send("Page.createIsolatedWorld", {"frameId": frame_id}))[
                "executionContextId"
            ]

            def witness(event):
                if (
                    self.active
                    and not self.witness.done()
                    and event["executionContextId"] == world
                    and event["name"] == "heartsSchedule"
                ):
                    self.witness.set_result(json.loads(event["payload"]))

            session.on("Runtime.bindingCalled", witness)
            await session.send(
                "Runtime.addBinding", {"name": "heartsSchedule", "executionContextId": world}
            )
            state = await session.send(
                "Runtime.evaluate",
                {
                    "expression": f"({WATCH})({json.dumps(info['trip'])})",
                    "contextId": world,
                    "returnByValue": True,
                },
            )
            if state["result"].get("value") is not True:
                raise TimetableError("unsupported_request")
            self.active = True
            await button.click(timeout=3000, no_wait_after=True)
            await asyncio.wait_for(self.finished.wait(), timeout=15)
            if self.error:
                raise TimetableError(self.error)
            await page.wait_for_url(
                lambda url: url != SRT_HOME, wait_until="domcontentloaded", timeout=5500
            )
            if page.url not in (DIRECT, RESULT, self.witness.result()[0]):
                raise TimetableError("unverified")
            self.result_url = page.url
            self.start_hour = info["trip"]["time"][:2]
        except (PlaywrightError, TimeoutError):
            raise TimetableError(self.error or "unsupported_request") from None
        finally:
            self.active = False
            self.witness = None
            with suppress(PlaywrightError):
                await session.detach()

    async def result(self, page):
        """Never turn an HTTP 200 restriction notice or an empty form into evidence."""
        result = await page.evaluate(SCHEDULE)
        if result.get("blocked"):
            raise TimetableError("site_blocked")
        if page.url != self.result_url or set(result["dates"]) != {self.day.replace("-", "")}:
            raise TimetableError("unverified")
        departure, arrival = (self.stations[k][1] for k in ("departure", "arrival"))
        times = []
        for row in result["rows"]:
            text = " ".join(row)
            if not re.search(r"\bSRT\b", text):
                continue
            clock = r"((?:[01]\d|2[0-3]):[0-5]\d)"
            pair = re.search(
                rf"(?<!\w){re.escape(departure)}\s*{clock}\s+{re.escape(arrival)}\s*{clock}(?!\d)",
                text,
            )
            if pair and pair[1][:2] >= self.start_hour:
                times.append(f"{pair[1]} → {pair[2]}")
        if not times:
            raise TimetableError("unverified")
        return (
            f"SRT {departure} → {arrival} {self.day} {self.start_hour}시 이후. "
            "확인한 출발 → 도착 시각만 표시. 잔여석 미확인.\n" + "\n".join(times)
        )
