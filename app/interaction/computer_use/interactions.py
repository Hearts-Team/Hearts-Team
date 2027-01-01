"""Playwright ports of Browser Use AxHelpers.type and browser-harness widgets.

Upstream revisions, MIT notices and differences are listed in docs/browser-guides.md.
No daemon, page-supplied code or model-supplied selectors are run.
"""

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

from playwright.async_api import ElementHandle, JSHandle, Page
from playwright.async_api import Error as PlaywrightError

from .actions import ACTION_WORD
from .observation import StaleTarget, Target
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


async def type_query(node: ElementHandle, text: str) -> JSHandle:
    """Honor dynamic inputs' focus and key listeners. Never type into an unrelated overlay.
    Return the box that received the text and the other boxes that were already there."""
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
        typed = await field.evaluate_handle("""box => {
            const others = new WeakSet(), roots = [document];
            for (const root of roots) for (const el of root.querySelectorAll("*")) {
              if (el.shadowRoot) roots.push(el.shadowRoot);
              if (el !== box && el.matches("input")) others.add(el);
            }
            return {box, others};
        }""")
        await _replace(field.as_element(), text)
        return typed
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


QUERY_NAMES = {"q", "query", "keyword", "search", "search_query"}

# What the form would send now. FormData would run the page's own listeners.
FORM_FIELDS = """el => {
  const form = el.form, sent = [], buttons = [];
  for (const n of form ? Reflect.get(HTMLFormElement.prototype, "elements", form) : []) {
    if (n.type === "image") for (const at of "xy") buttons.push([n.name ? n.name + "." + at : at, "0"]);
    else if (n.type === "submit" && n.name) buttons.push([n.name, n.value]);
    if (!n.name || n.matches(":disabled,button,fieldset,output,object") ||
        /^(submit|image|reset|button|file)$/.test(n.type) ||
        (/^(checkbox|radio)$/.test(n.type) && !n.checked)) continue;
    if (n.matches("select")) for (const o of n.selectedOptions) sent.push([n.name, o.value]);
    else sent.push([n.name, n.value]);
  }
  return {sent, buttons, charset: document.characterSet, name: el.name || ""};
}"""


@dataclass
class SearchFields:
    """The page's own form values from before Hearts typed. They never leave the worker."""

    name: str = ""
    charset: str = "utf-8"
    own: list[tuple[str, str]] = field(default_factory=list)
    buttons: list[tuple[str, str]] = field(default_factory=list)
    address: str = ""  # The address of the page just before Hearts typed.

    @classmethod
    async def read(cls, ref: Target):
        data = await ref.handle.evaluate(
            f"(s,i) => ({FORM_FIELDS})(s.controls[i].query)", ref.position
        )
        own, buttons = ([tuple(pair) for pair in data[key]] for key in ("sent", "buttons"))
        return cls(data["name"], data["charset"], own, buttons, ref.frame.url)

    async def edited(self, node: ElementHandle):
        """Hearts changed this one field, so its new value is expected in the request."""
        data = await node.evaluate(FORM_FIELDS)
        name = data["name"]
        self.own = [pair for pair in self.own if pair[0] != name]
        self.own += [tuple(pair) for pair in data["sent"] if pair[0] == name]

    def _read(self, query: str):
        for charset in ("utf-8", self.charset):
            with suppress(ValueError, LookupError):
                yield parse_qsl(
                    query,
                    keep_blank_values=True,
                    encoding=charset,
                    errors="strict",
                    max_num_fields=64,
                )

    def _asks_more(self, sent: list[tuple[str, str]]) -> bool:
        """A second search word makes the results answer another question. A search within
        results repeats the word that is already in the address of the page."""
        known = list(self.buttons)
        for pairs in self._read(urlsplit(self.address).query):
            known += pairs
        return any(
            value and unquote(name).casefold() in QUERY_NAMES
            for name, value in sent
            if (name, value) not in known
        )

    def declared(self, url: str, term: str, dates: dict, *, submit: bool) -> bool:
        """A request to the address that the form names: the term and the form's own values.

        A site's script may add a few fields of its own, but only when the form is submitted.
        """
        known = {name for name, _ in self.own + self.buttons}
        for sent in self._read(urlsplit(url).query):
            typed = [value for name, value in sent if name == self.name]
            if len(typed) != 1 or not _is(typed[0], term):
                continue
            if any(sent.count(day) != 1 for day in dates.items()):
                continue
            others = [pair for pair in sent if pair[0] != self.name]
            added = [pair for pair in others if pair not in self.own + self.buttons]
            if self._asks_more(others):
                continue
            if not added:
                return True
            if (
                submit
                and not any(name in known for name, _ in added)
                and all(pair in others for pair in self.own if pair[0] != self.name)
                and not any(_is(value, term) for _, value in others)
                and _harmless(added, term)
            ):
                return True
        return False

    def idle(self, url: str, term: str) -> bool:
        """The request passes nothing on: no term, and only values that the form had."""
        query = urlsplit(url).query
        return not contains_typing(query, term, self.charset) and any(
            all(pair in self.own + self.buttons for pair in sent) for sent in self._read(query)
        )

    def undeclared(self, url: str, term: str, dates: dict) -> bool:
        """The page's script chose the address, so nothing says which other fields are normal."""
        parts = urlsplit(url)
        if ACTION_WORD.search(unquote(parts.path)):
            return False
        page = self.own + self.buttons
        known = {name for name, _ in page if name}
        for sent in self._read(parts.query):
            typed = [name for name, value in sent if _is(value, term)]
            if len(typed) != 1 or (typed[0] in known and typed[0] != self.name):
                continue
            if ACTION_WORD.search(unquote(typed[0])):
                continue
            others = [pair for pair in sent if not _is(pair[1], term)]
            if (
                not any(name in known and (name, value) not in page for name, value in others)
                and not (self.name and any(name == self.name for name, _ in others))
                and set(dates.values()) <= {value for _, value in others}
                and not self._asks_more(others)
                and _harmless(others, term)
            ):
                return True
        return False


def _harmless(added: list[tuple[str, str]], term: str) -> bool:
    """Fields such as page=1. They cannot pass the term on or name an action."""
    return len(added) <= 3 and all(
        len(value) <= 64
        and term.casefold() not in unquote(name).casefold()
        and not contains_typing(value, term)
        and not ACTION_WORD.search(unquote(name))
        and not ACTION_WORD.search(unquote(value))
        for name, value in added
    )


def _is(value: str, term: str) -> bool:
    # Some sites encode the term once more in their own script.
    return value == term or unquote(value) == term


def contains_typing(text: str, term: str, charset: str = "utf-8") -> bool:
    """Whether a text contains the term or its beginning, as a request for suggestions does."""
    start = term.casefold()[:2]
    forms = [text, unquote(text), unquote(unquote(text))]
    with suppress(LookupError):
        forms.append(unquote(text, encoding=charset))
    forms += [form.replace("+", " ") for form in forms]
    return any(start in form.casefold() for form in forms)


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
    if host == "www.google.com":
        return "https://www.google.com/maps/search/?api=1&query=" + term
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
