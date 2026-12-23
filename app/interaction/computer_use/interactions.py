"""Playwright ports of Browser Use AxHelpers.type and browser-harness widgets.

Upstream revisions, MIT notices and differences are listed in docs/browser-guides.md.
No daemon, page-supplied code or model-supplied selectors are run.
"""

import asyncio
from contextlib import suppress
from urllib.parse import quote, quote_plus, urlsplit

from playwright.async_api import ElementHandle, Page
from playwright.async_api import Error as PlaywrightError

from .observation import StaleTarget
from .transport import https

# Port of browser_use/ax.py DATE_JS. Keep the native setter and events, and
# reject min/max/step mismatches before notifying framework listeners.
NATIVE_DATE = """(el, value) => {
  if (!el.isConnected || el.matches(':disabled,[readonly]') ||
      el.closest('[inert],[aria-disabled=true]')) return false;
  const set=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;
  const previous=el.value;
  set.call(el,value);
  if (el.value!==value || !el.validity.valid) {set.call(el,previous); return false;}
  el.dispatchEvent(new Event('input',{bubbles:true}));
  el.dispatchEvent(new Event('change',{bubbles:true}));
  return el.isConnected && el.value===value;
}"""

SRT_CALENDAR = "https://etk.srail.kr/hpg/hra/01/selectCalendarInfo.do"


async def type_query(node: ElementHandle, text: str):
    """Honor dynamic inputs' focus and key listeners. Never type into an unrelated overlay."""
    await node.click(timeout=2200)
    # Some comboboxes move focus to a separate, temporary search input.
    # Follow that transition only inside the explicitly linked listbox.
    field = await node.evaluate_handle("""el => {
        const root=el.getRootNode(), active=root.activeElement;
        if(!el.isConnected || active===el) return el.isConnected?el:null;
        const list=root.getElementById(el.getAttribute("aria-controls"));
        if(!list?.matches('[role=listbox]') || !list.contains(active) ||
           !active.matches('input[type=search]') || active.form || active.closest('[inert],[hidden],[aria-hidden=true]') ||
           /비밀번호|인증|전화|이메일|password|one.time.code|email|phone/i.test(
             [active.name, active.placeholder, active.autocomplete,active.getAttribute('aria-label')].join(' ')) ||
           !active.checkVisibility({opacityProperty:true,visibilityProperty:true})) return null;
        return active;
    }""")
    try:
        if not field.as_element():
            raise StaleTarget
        await _replace(field.as_element(), text)
    finally:
        await field.dispose()


async def _replace(node, text):
    # Use a real final key for completion listeners. Korean characters are inserted
    # as Unicode by Playwright. A framework which remounts the input needs a new view.
    if text[-1].isascii() and text[-1].isalnum():
        await node.fill(text[:-1], timeout=1800)
        await node.press(text[-1], timeout=1800)
    else:
        await node.fill(text, timeout=1800)
        if await node.evaluate(
            "n=>n.hasAttribute('aria-controls') || n.closest('[role=listbox]')!==null"
        ):
            await node.press("End", timeout=1800)
    if await node.input_value() != text:
        raise StaleTarget
    if await node.evaluate(
        "n=>n.hasAttribute('aria-controls') || n.closest('[role=listbox]')!==null"
    ):
        with suppress(asyncio.TimeoutError):
            async with asyncio.timeout(0.55):
                while not await node.evaluate("""n=>{
                    const list=n.closest('[role=listbox]') || n.getRootNode().getElementById(n.getAttribute('aria-controls'));
                    return !!list?.querySelector('[role=option]') && list.checkVisibility({visibilityProperty:true});
                }"""):
                    await asyncio.sleep(0.06)


def search_url(host: str, text: str) -> str:
    """Fixed public result pages observed on the supported Korean search screens."""
    if host == "www.naver.com":
        return "https://search.naver.com/search.naver?query=" + quote_plus(text)
    term = quote(text, safe="")
    if term in {".", ".."}:
        raise ValueError("expected search term")
    if host == "www.dcinside.com":
        return "https://search.dcinside.com/combine/q/" + term.replace("%", ".")
    if host == "map.naver.com":
        return "https://map.naver.com/p/search/" + term
    raise ValueError("unregistered search")


class Tabs:
    """A bounded, per-session stack. New tabs come from visible links or the SR calendar."""

    def __init__(self, page: Page):
        self.stack = []
        self.page = page
        self.opening = False

    def guard(self, tab):
        if not self.opening and tab is not self.page:
            asyncio.create_task(tab.close())

    async def open(self, calendar=None):
        parent = self.page
        self.opening = True
        try:
            if calendar is None:
                child = await parent.context.new_page()
            else:
                async with parent.expect_popup(timeout=3500) as popup:
                    await calendar.click(timeout=2200)
                child = await popup.value
                await child.wait_for_load_state("domcontentloaded", timeout=6500)
                if child.url.split("?")[0] != SRT_CALENDAR or await child.opener() != parent:
                    await child.close()
                    raise StaleTarget
            self.stack.append(parent)
            self.page = child
            return child
        finally:
            self.opening = False
            for tab in parent.context.pages:
                if tab is not self.page and tab not in self.stack:
                    with suppress(PlaywrightError):
                        await tab.close()

    async def back(self):
        child = self.page
        self.page = self.stack.pop()
        if not child.is_closed():
            await child.close()
        if self.page.is_closed() or not https(self.page.url):
            raise ValueError("invalid parent page")
        return self.page

    async def select_day(self, node, value):
        if not self.stack or self.page.url.split("?")[0] != SRT_CALENDAR:
            raise StaleTarget
        parent = self.stack[-1]
        if urlsplit(parent.url).hostname != "etk.srail.kr":
            raise StaleTarget
        try:
            await node.click(timeout=2500)
        except PlaywrightError:
            # A synchronous window.close() can beat Playwright's click reply.
            # Never click twice. Only the original page's readback can confirm it.
            if not self.page.is_closed():
                raise
        await parent.wait_for_function(
            """v => document.getElementById('cal')?.value.replace(/\\D/g,'').startsWith(v)""",
            arg=value.replace("-", ""),
            timeout=2500,
        )
        return await self.back()
