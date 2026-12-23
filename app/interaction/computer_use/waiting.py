"""Wait for the displayed results, independent of network-idle and background traffic."""

import asyncio
import time

from playwright.async_api import Frame, Page

SAMPLE = r"""() => {
  const visible = el => el && el.getClientRects().length && el.checkVisibility({visibilityProperty:true});
  const find = (selector, root=document) => [...root.querySelectorAll(selector)].find(visible);
  const primary = find('[data-results],#results,#search-results,#main_pack');
  const results = primary || find('[role=list],output');
  const text = (results || document.body || document.documentElement).innerText.trim().slice(0, 12000);
  // A sidebar can keep loading after the answer is ready. A generic list alone
  // isn't enough to scope loading indicators (it could be the page navigation).
  const scope = primary || document;
  const empty = !!find('[data-empty=true],.no-results,#no-results',scope) ||
    /^(검색\s*)?결과(가|를)?\s*(없|찾을 수 없)|^no (matching )?results\b/im.test(text);
  const loading = '[aria-busy=true],[role=progressbar],[data-loading=true],.loading,#loading';
  const busy = !!primary?.closest(loading) || !!find(loading,scope) ||
    /^(loading[.… ]*|로딩 중[.… ]*|검색 중[.… ]*)$/i.test(text);
  return {text, empty, busy, present:!!results};
}"""


async def settle(page: Page | Frame, previous: dict | None = None, *, timeout: float = 4.0) -> str:
    """A changed title, URL, spinner or updated input alone cannot confirm a search."""
    deadline = time.monotonic() + timeout
    last = None
    stable_since = time.monotonic()
    while True:
        sample = await page.evaluate(SAMPLE)
        now = time.monotonic()
        if sample != last:
            last, stable_since = sample, now
        changed = previous is None or (
            sample["text"] != previous["text"] and (sample["present"] or not previous["present"])
        )
        if sample["empty"] and (not previous or not previous["empty"]):
            changed = True
        if not sample["busy"] and changed and now - stable_since >= 0.25:
            if sample["empty"]:
                return "empty"
            if sample["text"] or (previous is None and await page.locator("form,iframe").count()):
                return "ready"
        if now >= deadline:
            return "loading"
        await asyncio.sleep(0.1)
