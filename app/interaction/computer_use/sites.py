"""Whether two hosts belong to one site, decided by Chromium's own public suffix list."""

from playwright.async_api import Browser
from playwright.async_api import Error as PlaywrightError

_KNOWN: dict[frozenset, bool] = {}


async def same_site(browser: Browser | None, host: str, other: str) -> bool:
    """www.example.co.kr and search.example.co.kr match. Two hosts under co.kr or github.io do not."""
    if host == other:
        return True
    shared = []
    for a, b in zip(reversed(host.split(".")), reversed(other.split(".")), strict=False):
        if a != b:
            break
        shared.insert(0, a)
    if len(shared) < 2 or browser is None:
        return False
    pair = frozenset((host, other))
    if pair not in _KNOWN:
        try:
            _KNOWN[pair] = await _accepts_cookie(browser, ".".join(shared))
        except PlaywrightError:
            return False
        while len(_KNOWN) > 256:
            _KNOWN.pop(next(iter(_KNOWN)))
    return _KNOWN[pair]


async def _accepts_cookie(browser: Browser, domain: str) -> bool:
    # Chromium refuses a script's cookie for a public suffix. The page is a local,
    # empty answer in a context of its own, so nothing is sent or kept.
    context = await browser.new_context()
    try:
        await context.route("**/*", lambda route: route.fulfill(body="", content_type="text/html"))
        page = await context.new_page()
        await page.goto(f"https://site-test.{domain}/")
        return bool(
            await page.evaluate(
                "d => {document.cookie = `t=1; Secure; Domain=${d}`; return document.cookie}",
                domain,
            )
        )
    finally:
        await context.close()
