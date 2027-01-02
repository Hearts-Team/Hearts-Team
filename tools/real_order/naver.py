"""사용자가 로그인한 임시 브라우저에서 주문 한 건을 읽고 반품 화면까지만 이동한다.

로그인하고 주문을 고르는 탭은 읽지 않는다. 주문은 별도 탭에서 새로 열어 확인한다.
조회용으로 확인한 링크만 누르고 값은 입력하지 않으며, 로그인 외의 쓰기 요청은 전송 전에 막는다.
"""

import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from html import escape
from urllib.parse import unquote, urljoin, urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    ElementHandle,
    Page,
    Playwright,
    Route,
    WebSocketRoute,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError

from .navigation import (
    ANCHOR,
    CLEARTEXT_ENTRY,
    ENTRY,
    MOBILE_HISTORY,
    ORDER_HOSTS,
    SIGN_IN,
    SNAPSHOT,
    STATIC_DOMAINS,
    STATUSES,
    Assessment,
    Order,
    OrderChanged,
    Screen,
    Selection,
    SignInNeeded,
    Stopped,
    assess,
    host,
    key,
    order_numbers,
    read_order,
    readable,
    require_same,
    same_account,
    within,
)

__all__ = ["NaverOrders", "Order", "OrderChanged", "Preview"]

MAX_STEPS = 5
MAX_REDIRECTS = 10
SAMPLES = 3  # 같은 판단이 연속으로 나와야 화면이 준비된 것으로 본다.
POLL_SECONDS = 0.4
SETTLE_SECONDS = 15
SESSION_SECONDS = 30 * 60
LOAD_MS = 20_000
REDIRECTS = {301, 302, 303, 307, 308}
CODE = {"script", "stylesheet", "font"}
STATIC_FILE = re.compile(r"\.(?:m?js|css|woff2?|ttf|otf|png|jpe?g|gif|svg|webp|avif|ico)")
# 읽는 탭의 화면은 새 창을 열거나 양식을 제출할 수 없고, 탭과 따로 요청하는 워커도 쓰지 못한다.
SANDBOX = "sandbox allow-scripts allow-same-origin; worker-src 'none'"
CLOSED = "PC 브라우저가 닫혀 있어요. 다시 열어 주세요."
UNREAD = "PC 브라우저에서 화면을 확인하지 못했어요."

# 브라우저에 API 키, 프록시, TLS 키 기록 설정을 넘기지 않는다.
BROWSER_ENV = {
    "DBUS_SESSION_BUS_ADDRESS",
    "DISPLAY",
    "HOME",
    "LANG",
    "LD_LIBRARY_PATH",
    "PATH",
    "TMPDIR",
    "TZ",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_CONFIG_DIRS",
    "XDG_DATA_DIRS",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
}

Choose = Callable[[list[str]], Awaitable[int | None]]


@dataclass(frozen=True, eq=False)
class Visit:
    """읽는 탭이 열 수 있는 문서 한 번. 열리기 전이나 열지 못한 탭은 아무것도 보내지 못한다."""

    url: str
    opened: asyncio.Future[bool] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )

    @property
    def loaded(self) -> bool:
        return self.opened.done() and self.opened.result()

    def expects(self, url: str) -> bool:
        return not self.opened.done() and key(url) == key(self.url)

    def finish(self, opened: bool) -> None:
        if not self.opened.done():
            self.opened.set_result(opened)


@dataclass(frozen=True)
class Preview:
    reached: bool
    changed: bool
    writes_blocked: int
    steps: int
    message: str


async def launch(playwright: Playwright) -> Browser:
    return await playwright.chromium.launch(
        headless=False,
        chromium_sandbox=sys.platform.startswith("linux"),
        env={name: value for name, value in os.environ.items() if name in BROWSER_ENV},
        args=["--no-proxy-server", "--disable-quic", "--disable-background-networking"],
    )


def _at[T](url: str, parse: Callable[[Screen], T]) -> Callable[[Screen], tuple[T, dict[str, str]]]:
    """연 주소에 그대로 있는 화면만 판단한다."""

    def check(screen: Screen) -> tuple[T, dict[str, str]]:
        if key(screen.url) != key(url):
            raise Stopped("확인하던 화면이 다른 곳으로 바뀌어 멈췄어요.")
        return parse(screen), screen.account

    return check


def _check_environment() -> None:
    """Playwright 드라이버는 환경 변수를 그대로 받아 TLS 검사를 끄거나 주소를 기록할 수 있다."""
    if (
        os.environ.get("NODE_TLS_REJECT_UNAUTHORIZED") == "0"
        or os.environ.get("NODE_EXTRA_CA_CERTS")
        or os.environ.get("PWDEBUG")
        or "pw:" in os.environ.get("DEBUG", "")
    ):
        raise Stopped("TLS 검사나 디버그 기록을 바꾸는 환경 변수를 지운 뒤 다시 실행해 주세요.")


class NaverOrders:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._generation = 0
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._people: list[Page] = []
        self._own: dict[str, Page] = {}
        self._selection: Selection | None = None
        self._salt = b""
        self._blocked = 0
        self._hops: dict[Page | None, int] = {}
        self._visits: dict[Page, Visit] = {}
        self._signed_out: set[Page] = set()
        self._expiry: asyncio.TimerHandle | None = None
        self._cleanup: set[asyncio.Task] = set()

    async def start(self) -> None:
        """사용자가 직접 로그인하고 주문을 고를 창을 연다. 열려 있으면 그대로 둔다."""
        async with self._operation():
            if self._open_browser() and any(not page.is_closed() for page in self._people):
                return
            await self._teardown()
            _check_environment()
            generation = self._generation
            try:
                self._playwright = await async_playwright().start()
                self._browser = await launch(self._playwright)
                self._context = await self._browser.new_context(
                    accept_downloads=False,
                    locale="ko-KR",
                    no_viewport=True,
                    service_workers="block",
                )
                self._salt = secrets.token_bytes(32)
                self._context.on("page", self._popup)
                await self._context.route("**/*", self._guard)
                await self._context.route_web_socket("**/*", self._refuse_socket)
                # 나중에 새 탭을 열어 사용자의 창을 앞으로 가져오지 않도록 먼저 만들어 둔다.
                for name in ("reader", "preview"):
                    await self._tab(name)
                page = await self._context.new_page()
                self._people.append(page)
                if generation != self._generation:
                    raise Stopped("요청에 따라 브라우저를 닫았어요.")
                self._expiry = asyncio.get_running_loop().call_later(SESSION_SECONDS, self._expire)
                await page.goto(ENTRY, wait_until="domcontentloaded", timeout=LOAD_MS)
            except BaseException:
                await self._teardown()
                raise

    async def read(self) -> Order:
        """원본을 새로 열어 읽는다. 처음 읽은 계정과 주문에서 벗어나면 OrderChanged이다."""
        async with self._operation():
            return await self._confirm()

    async def preview(self, choose: Choose) -> Preview:
        """이동할 때마다 화면을 다시 판단한다. 제출 버튼은 어떤 선택으로도 누르지 않는다."""
        async with self._operation():
            selection = self._selection
            if selection is None:
                raise Stopped("먼저 확인할 주문을 읽어 주세요.")
            await self._confirm()
            blocked = self._blocked
            reached, steps, message = await self._explore(choose, selection)
            changed = await self._original() != selection.order
            if changed:
                message = "탐색한 뒤 주문의 내용이나 상태가 달라졌어요. 원본을 직접 확인해 주세요."
            return Preview(
                reached and not changed, changed, self._blocked - blocked, steps, message
            )

    async def close(self) -> None:
        """진행 중인 작업을 기다리지 않고 브라우저와 로그인 정보를 폐기한다."""
        self._generation += 1
        await self._teardown()

    # 수명

    def _open_browser(self) -> bool:
        return bool(self._context and self._browser and self._browser.is_connected())

    @asynccontextmanager
    async def _operation(self):
        async with self._lock:
            generation = self._generation
            try:
                yield
            except Stopped:
                raise
            except Exception:
                # 도중에 닫으면 Playwright가 일반 Exception도 낸다. 원문에는 주소가 들어 있을 수 있다.
                raise Stopped(UNREAD) from None
            if generation != self._generation:
                raise Stopped(CLOSED)  # 닫힌 뒤에 끝난 결과는 쓰지 않는다.

    def _expire(self) -> None:
        task = asyncio.get_running_loop().create_task(self.close())
        self._cleanup.add(task)
        task.add_done_callback(self._cleanup.discard)

    async def _teardown(self) -> None:
        if self._expiry:
            self._expiry.cancel()
        browser, playwright = self._browser, self._playwright
        self._expiry = self._browser = self._playwright = self._context = None
        self._selection = None
        self._people, self._own, self._salt = [], {}, b""
        for visit in self._visits.values():
            visit.finish(False)
        self._visits, self._hops, self._signed_out = {}, {}, set()

        async def stop():
            if browser:
                with suppress(Exception):
                    await browser.close()
            if playwright:
                with suppress(Exception):
                    await playwright.stop()

        if browser or playwright:
            # 호출한 작업이 취소돼도 로그인된 브라우저를 남기지 않는다.
            task = asyncio.create_task(stop())
            self._cleanup.add(task)
            task.add_done_callback(self._cleanup.discard)
            await asyncio.shield(task)

    def _active(self) -> BrowserContext:
        context = self._context
        if context is None or not self._open_browser():
            raise Stopped(CLOSED)
        return context

    async def _tab(self, name: str) -> Page:
        page = self._own.get(name)
        if page is None or page.is_closed():
            page = self._own[name] = await self._active().new_page()
        return page

    async def _popup(self, page: Page) -> None:
        with suppress(PlaywrightError):
            opener = await page.opener()
            if opener is None:
                return
            if opener in self._people:
                self._people.append(page)
            else:
                await page.close()

    # 요청 차단

    async def _refuse_socket(self, socket: WebSocketRoute) -> None:
        with suppress(PlaywrightError):
            await socket.close()

    async def _guard(self, route: Route) -> None:
        try:
            await self._filter(route)
        except Exception:
            # 판단하지 못한 요청은 보내지 않는다.
            with suppress(PlaywrightError):
                await route.abort()

    async def _filter(self, route: Route) -> None:
        request = route.request
        url, kind, name = request.url, request.resource_type, host(request.url)
        try:
            frame = request.frame
            page, main = frame.page, frame.parent_frame is None
        except PlaywrightError:
            page, main = None, True  # 아직 만들어지지 않은 새 창
        reading = request.method in {"GET", "HEAD"}
        document = kind == "document" and main
        person = page if page is not None and page in self._people else None
        own = page if page is not None and page in self._own.values() else None

        if person and document and reading and url == CLEARTEXT_ENTRY:
            return await self._forward(route, ENTRY)
        if within(name, (SIGN_IN,)):
            # 로그인은 사용자의 탭에서만 한다. 입력한 값은 보지도 남기지도 않는다.
            if person and (host(person.url) == SIGN_IN or (document and reading)):
                return await self._serve(route, person)
            if own and document:
                self._signed_out.add(own)
                self._finish(own, False)
            self._blocked += not reading
            return await route.abort("aborted")

        if own:
            visit = self._visits.get(own)
            approved = document and reading and visit and visit.expects(url)
            # 링크를 누르는 동안에는 고른 문서 말고 아무것도 보내지 않는다.
            # 새 문서를 받았어도 화면이 바뀌기 전의 조회는 이전 화면이 보낸 것이다.
            if not approved and (
                kind == "document"
                or not visit
                or not visit.loaded
                or (kind in {"xhr", "fetch"} and key(own.url) != key(visit.url))
            ):
                self._blocked += not reading or kind == "document"
                if document:
                    self._finish(own, False)
                return await route.abort("aborted")
        if not reading or (name in ORDER_HOSTS and kind not in CODE and not readable(url)):
            self._blocked += 1
            return await route.abort("aborted")

        if kind in CODE or kind == "image":
            # 로그인 쿠키가 가는 주소에서는 정적 파일만 받는다. 스크립트로 부르는 조회도 막는다.
            path = unquote(urlsplit(url).path).lower()
            allowed = within(name, STATIC_DOMAINS) or (
                within(name, ("naver.com",))
                and STATIC_FILE.fullmatch(os.path.splitext(path)[1]) is not None
            )
        else:
            allowed = (name in ORDER_HOSTS and (document or kind in {"xhr", "fetch"})) or (
                person and document and url == MOBILE_HISTORY
            )
        if allowed:
            return await self._serve(route, page)
        await route.abort("aborted")

    def _finish(self, page: Page, opened: bool) -> None:
        if visit := self._visits.get(page):
            visit.finish(opened)

    async def _serve(self, route: Route, page: Page | None) -> None:
        """리디렉션된 요청은 route를 다시 거치지 않는다. 한 번씩 받아 다음 주소를 검사한다."""
        document = route.request.resource_type == "document"
        response = await route.fetch(max_redirects=0, timeout=LOAD_MS)
        if response.status in REDIRECTS:
            location = response.headers.get("location", "")
            return await self._redirect(route, page, response.status, location)
        # 쿠키는 fetch가 이미 브라우저에 저장했고 본문은 압축이 풀려 있다.
        skipped = {"content-encoding", "content-length", "transfer-encoding", "set-cookie"}
        headers = {k.lower(): v for k, v in response.headers.items() if k.lower() not in skipped}
        body = await response.body()
        if document:
            self._hops.pop(page, None)
            if page is not None and page in self._own.values():
                visit = self._visits.get(page)
                if visit is None or not visit.expects(route.request.url):
                    # 받는 동안 취소되거나 시간이 지난 이동이다.
                    return await route.abort("aborted")
                policy = headers.get("content-security-policy")
                headers["content-security-policy"] = f"{policy}, {SANDBOX}" if policy else SANDBOX
                visit.finish(True)
        await route.fulfill(status=response.status, headers=headers, body=body)

    async def _redirect(self, route: Route, page: Page | None, status: int, location: str) -> None:
        request = route.request
        document = request.resource_type == "document"
        own = page if page is not None and page in self._own.values() else None
        target = urljoin(request.url, location)
        if target == CLEARTEXT_ENTRY:
            target = ENTRY
        hops = self._hops.pop(page, 0) + 1 if document else 0
        if (
            document
            and not own
            and hops <= MAX_REDIRECTS
            # 307과 308은 입력한 값을 다음 주소로 다시 보낸다.
            and (request.method == "GET" or status not in {307, 308})
            and (readable(target) or host(target) == SIGN_IN)
        ):
            self._hops[page] = hops
            return await self._forward(route, target)
        if document and own:
            # 읽는 탭은 확인한 주소만 연다. 로그인은 사용자의 탭에 맡긴다.
            if host(target) == SIGN_IN:
                self._signed_out.add(own)
            self._finish(own, False)
        if host(target) in ORDER_HOSTS and ((document and own) or not readable(target)):
            self._blocked += 1
        await route.abort("aborted")

    async def _forward(self, route: Route, target: str) -> None:
        # Playwright는 3xx 응답을 대신 돌려줄 수 없다. 새 이동으로 바꿔 위 검사를 다시 거친다.
        await route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body='<meta name="referrer" content="no-referrer">'
            f'<meta http-equiv="refresh" content="0;url={escape(target)}">',
        )

    # 화면 읽기

    async def _load(self, page: Page, url: str) -> None:
        """사용자가 고른 주문 상세를 새로 연다. 다른 화면은 _activate로만 연다."""
        if not readable(url):
            raise Stopped("조회용 주소인지 확인하지 못해 열지 않았어요.")
        # 이동에 실패했을 때 이전 화면을 새 화면으로 읽지 않는다.
        await page.goto("about:blank")
        visit = self._allow(page, url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=LOAD_MS)
        except PlaywrightError:
            # 문서를 받은 뒤의 지연은 _settled가 판단한다.
            if page.is_closed():
                raise
        finally:
            visit.finish(False)
        self._require_opened(page, visit)

    def _allow(self, page: Page, url: str) -> Visit:
        self._signed_out.discard(page)
        visit = self._visits[page] = Visit(url)
        return visit

    def _require_opened(self, page: Page, visit: Visit) -> None:
        if page in self._signed_out:
            raise SignInNeeded
        if not visit.loaded:
            raise Stopped("확인한 화면이 열리지 않아 멈췄어요.")

    async def _screen(self, page: Page) -> Screen | None:
        if page in self._signed_out:
            raise SignInNeeded
        data = await page.evaluate(SNAPSHOT, [sorted(ORDER_HOSTS), list(STATUSES)])
        return Screen(**data) if data else None

    async def _settled[T](self, page: Page, parse: Callable[[Screen], T]) -> T:
        previous, same = None, 0
        problem = Stopped(UNREAD)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_SECONDS
        async with asyncio.timeout(SETTLE_SECONDS + 5):
            while loop.time() < deadline:
                value = None
                try:
                    if screen := await self._screen(page):
                        value = parse(screen)
                except (OrderChanged, SignInNeeded):
                    raise
                except Stopped as error:
                    problem = error
                except PlaywrightError:
                    if page.is_closed():
                        raise
                if value is None:
                    same = 0
                else:
                    same = same + 1 if value == previous else 1
                    if same >= SAMPLES:
                        return value
                previous = value
                await asyncio.sleep(POLL_SECONDS)
        raise problem

    async def _session(self) -> bytes:
        """로그인이 바뀌었는지만 비교한다. 쿠키 값은 보관하거나 내보내지 않는다."""
        for cookie in await self._active().cookies(f"https://{SIGN_IN}/"):
            value = cookie.get("value")
            if cookie.get("name") == "NID_AUT" and value:
                return hashlib.blake2b(value.encode(), key=self._salt).digest()
        raise SignInNeeded

    async def _require_unchanged(self, shown: dict[str, str], selection: Selection) -> None:
        """이동하기 직전과 이동한 뒤에 사용자의 선택과 로그인이 그대로인지 확인한다."""
        current = await self._session()
        self._require_selected(selection)
        if not same_account(selection.account, selection.session, shown, current):
            raise OrderChanged("처음 확인한 네이버 계정과 같은 계정인지 확인하지 못했어요.")

    def _require_selected(self, selection: Selection) -> None:
        url = self._picked()
        if not order_numbers(url) <= selection.items | {selection.number}:
            raise OrderChanged("PC 브라우저에서 고른 주문이 처음 확인한 주문과 달라졌어요.")
        if key(url) != key(selection.url):
            raise Stopped("PC 브라우저에서 처음 확인한 주문의 상세 화면을 다시 열어 주세요.")

    def _picked(self) -> str:
        pages = [page for page in self._people if not page.is_closed()]
        details = {
            key(page.url): page.url
            for page in pages
            if host(page.url) in ORDER_HOSTS and order_numbers(page.url)
        }
        if len(details) > 1:
            raise Stopped("주문 상세 탭이 여러 개예요. 확인할 주문의 탭 하나만 남겨 주세요.")
        if details:
            return next(iter(details.values()))
        if any(host(page.url) == SIGN_IN for page in pages):
            raise SignInNeeded
        raise Stopped("PC 브라우저에서 확인할 주문의 상세 화면을 열어 주세요.")

    async def _original(self) -> Order:
        """선택한 주문을 새로 읽는다. 처음이면 로그인과 주문을 묶는다."""
        self._active()
        generation, selection = self._generation, self._selection
        try:
            if selection:
                await self._require_unchanged({}, selection)
                url, session = selection.url, selection.session
            else:
                url, session = self._picked(), await self._session()
            page = await self._tab("reader")
            try:
                await self._load(page, url)
                (number, items, order), account = await self._settled(page, _at(url, read_order))
            finally:
                with suppress(PlaywrightError):
                    await page.goto("about:blank")
            if selection:
                await self._require_unchanged(account, selection)
                if number != selection.number or items != selection.items:
                    raise OrderChanged
                return order
            current = await self._session()
            if generation != self._generation:
                raise Stopped(CLOSED)
            if current != session or key(self._picked()) != key(url):
                raise Stopped(
                    "확인하는 동안 고른 주문이나 로그인이 바뀌었어요. 다시 확인해 주세요."
                )
            self._selection = Selection(url, number, items, order, account, session)
            return order
        except SignInNeeded:
            # 주문을 묶은 뒤에는 사용자가 고른 화면을 옮기지 않는다.
            if selection is None:
                await self._offer_sign_in()
            raise

    async def _confirm(self) -> Order:
        order = await self._original()
        if self._selection is None:
            raise Stopped(CLOSED)
        if order != self._selection.order:
            raise OrderChanged
        return order

    async def _offer_sign_in(self) -> None:
        pages = [page for page in self._people if not page.is_closed()]
        if pages and not any(host(page.url) == SIGN_IN for page in pages):
            with suppress(PlaywrightError):
                await pages[-1].goto(ENTRY, wait_until="domcontentloaded", timeout=LOAD_MS)

    # 반품 화면 탐색

    async def _look[T](
        self, page: Page, selection: Selection, url: str, parse: Callable[[Screen], T]
    ) -> T:
        value, account = await self._settled(page, _at(url, parse))
        await self._require_unchanged(account, selection)
        return value

    async def _anchor(self, page: Page, url: str) -> ElementHandle:
        """그 주소로 가는 링크가 하나뿐이고 따로 붙은 동작이 없을 때만 돌려준다."""
        client = await self._active().new_cdp_session(page)
        try:
            found = await client.send(
                "Runtime.evaluate", {"expression": f"({ANCHOR})({json.dumps(url)})"}
            )
            node = found["result"].get("objectId")
            if not node:
                raise Stopped("누를 링크를 하나로 정하지 못해 이동하지 않았어요.")
            attached = await client.send("DOMDebugger.getEventListeners", {"objectId": node})
        finally:
            with suppress(PlaywrightError):
                await client.detach()
        if attached["listeners"]:
            raise Stopped("링크에 확인하지 못한 동작이 붙어 있어 누르지 않았어요.")
        link = (await page.evaluate_handle(ANCHOR, url)).as_element()
        if link is None:
            raise Stopped("누를 링크를 하나로 정하지 못해 이동하지 않았어요.")
        return link

    async def _activate(self, page: Page, selection: Selection, url: str) -> None:
        """확인한 링크를 실제로 누른다. 그사이 링크가 바뀌어도 url 말고는 전송되지 않는다."""
        link = await self._anchor(page, url)
        await self._require_unchanged({}, selection)
        visit = self._allow(page, url)
        try:
            await link.click(timeout=SETTLE_SECONDS * 1000, no_wait_after=True)
            await asyncio.wait([visit.opened], timeout=SETTLE_SECONDS)
        except PlaywrightError:
            if page.is_closed():
                raise
        finally:
            visit.finish(False)
        self._require_opened(page, visit)

    async def _explore(self, choose: Choose, selection: Selection) -> tuple[bool, int, str]:
        page = await self._tab("preview")
        url = selection.url
        visited = {key(url)}
        steps = 0

        def judge(screen: Screen) -> Assessment:
            return assess(screen, selection, visited)

        def landed(screen: Screen) -> None:
            require_same(screen, selection)

        try:
            await self._load(page, url)
            while True:
                found = await self._look(page, selection, url, judge)
                if found.kind == "final":
                    return (
                        True,
                        steps,
                        "반품 신청 화면까지 확인했지만 제출하지 않았어요. "
                        "PC 브라우저의 반품 탭에서 볼 수 있어요.",
                    )
                if found.kind == "input":
                    return (
                        False,
                        steps,
                        "사유 같은 정보를 입력해야 해서 멈췄어요. 입력하거나 제출하지 않았어요.",
                    )
                if found.kind == "unavailable":
                    return False, steps, "원본 화면에서 이 주문은 반품할 수 없다고 안내해요."
                if steps >= MAX_STEPS:
                    raise Stopped("정한 이동 횟수 안에 반품 화면을 찾지 못했어요.")

                index = await choose([name for name, _ in found.actions])
                if index is None:
                    raise Stopped("다음에 열 화면을 정하지 못해 멈췄어요.")
                if type(index) is not int or not 0 <= index < len(found.actions):
                    raise Stopped("허용한 이동이 아니어서 열지 않았어요.")
                # 고르는 동안 바뀐 화면에는 이전 선택을 적용하지 않는다.
                if await self._look(page, selection, url, judge) != found:
                    raise Stopped("고르는 동안 화면이 바뀌어 이동하지 않았어요.")
                url = found.actions[index][1]
                await self._activate(page, selection, url)
                visited.add(key(url))
                # 고른 주소에서 같은 주문을 다시 읽은 이동만 센다.
                await self._look(page, selection, url, landed)
                steps += 1
        except (OrderChanged, SignInNeeded):
            raise
        except Stopped as error:
            return False, steps, str(error)
