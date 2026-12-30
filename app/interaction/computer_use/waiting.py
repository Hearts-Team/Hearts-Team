"""Wait for the displayed results, independent of network-idle and background traffic."""

import asyncio
import time

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Page

SAMPLE = r"""whole => {
  const visible = el => el && el.getClientRects().length && el.checkVisibility({visibilityProperty:true});
  // Themes keep an idle progress bar in the page, transparent or without any area.
  const shown = el => el.checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
    [...el.getClientRects()].some(r => r.width > 0 && r.height > 0);
  const find = (selector, root=document) => [...root.querySelectorAll(selector)].find(visible);
  const primary = find('[data-results],#results,#search-results,#main_pack');
  const results = primary || find('[role=list],output');
  // A document that has just replaced another one has no root element yet.
  const read = el => (el?.innerText || '').trim().slice(0, 12000);
  const root = document.body || document.documentElement;
  const text = read(results || root);
  // A sidebar can keep loading after the answer is ready. A generic list alone
  // isn't enough to scope loading indicators (it could be the page navigation).
  const scope = primary || document;
  const empty = !!find('[data-empty=true],.no-results,#no-results',scope) ||
    /^(검색\s*)?결과(가|를)?\s*(없|찾을 수 없)|^no (matching )?results\b/im.test(text);
  const loading = '[aria-busy=true],[role=progressbar],[data-loading=true],.loading,#loading';
  const message = /^(loading[.… ]*|로딩 중[.… ]*|검색 중[.… ]*)$/i;
  const held = !!primary?.closest(loading);
  const busy = held || [...scope.querySelectorAll(loading)].some(shown) || message.test(text);
  // The page text for a plain navigation, unless its results are still loading
  // or it only says that it is loading.
  const body = whole && !held ? read(root) : '';
  const readable = body.split('\n').some(line => line.trim() && !message.test(line.trim()));
  return {text, empty, busy, present:!!results, body:readable ? body : ''};
}"""


async def settle(page: Page | Frame, previous: dict | None = None, *, timeout: float = 4.0) -> str:
    """A changed title, URL, spinner or updated input alone cannot confirm a search."""
    deadline = time.monotonic() + timeout
    last = body = None
    stable_since = body_since = time.monotonic()
    while True:
        try:
            sample = await page.evaluate(SAMPLE, previous is None)
        except PlaywrightError as exc:
            # A submitted form replaced the document during this reading. The reading
            # is void. The next one comes from the new document. Nothing is sent again.
            if "Execution context was destroyed" not in exc.message:
                raise
            last = body = None
            if time.monotonic() >= deadline:
                return "loading"
            await asyncio.sleep(0.1)
            continue
        now = time.monotonic()
        if (current := sample.pop("body")) != body:
            body, body_since = current, now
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
            # One part of a page can load forever. A plain navigation has no older
            # results that could be mistaken for its answer.
            return "ready" if body and now - body_since >= 0.25 else "loading"
        await asyncio.sleep(0.1)
