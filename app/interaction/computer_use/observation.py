"""Short-lived element references bound to one page revision in the worker."""

from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import JSHandle, Page

from .actions import SEARCH_PATHS
from .transport import https

SNAPSHOT = Path(__file__).with_name("snapshot.js").read_text(encoding="utf-8")


class StaleTarget(Exception):
    """Re-observe instead of resolving an old number against a new node."""


class Observation:
    def __init__(self, handle: JSHandle, url: str, view: dict, origin: str | None):
        self.handle = handle
        self.url = url
        self.view = view
        self.links = []
        seen = set()
        for index, link in enumerate(view["links"]):
            pair = (link["url"], link["title"])
            if https(link["url"]) and link["url"] != url and pair not in seen:
                self.links.append((index, link))
                seen.add(pair)
                if len(self.links) == 32:
                    break
        view["links"] = [link["title"] for _, link in self.links]
        controls = view["controls"]
        self.endpoints = [c.get("endpoint") for c in controls]
        counts = Counter((c["role"], c["name"]) for c in controls)
        for control in controls:
            endpoint = control.pop("endpoint", None)
            if (
                not origin
                or not endpoint
                or not https(endpoint)
                or urlsplit(endpoint).netloc != origin
                or urlsplit(url).netloc != origin
                or urlsplit(endpoint).path not in SEARCH_PATHS
                or urlsplit(endpoint).query
                or urlsplit(endpoint).fragment
                or counts[control["role"], control["name"]] != 1
            ):
                control.pop("action", None)
        view["controls"] = controls[:32]

    @classmethod
    async def read(cls, page: Page, origin: str | None):
        handle = await page.evaluate_handle(SNAPSHOT)
        view = await handle.evaluate("s => s.view")
        return cls(handle, page.url, view, origin)

    async def resolve(self, current: "Observation", action: dict):
        """Re-check identity, semantics and visibility immediately before using a handle."""
        index = action["index"]
        if self.url != current.url:
            raise StaleTarget
        if action["action"] == "follow":
            if index >= len(current.links) or self.links[index] != current.links[index]:
                raise StaleTarget
            position, link = self.links[index]
            if not await self.handle.evaluate(
                "(s, [t,i]) => s.links[i].node === t.links[i].node && s.links[i].node.isConnected",
                [current.handle, position],
            ):
                raise StaleTarget
            return link["url"]

        controls = current.view["controls"]
        if index >= len(controls) or controls[index] != self.view["controls"][index]:
            raise StaleTarget
        node = await self.handle.evaluate_handle(
            """(s, [t,i]) => {
              const a = s.controls[i], b = t.controls[i], el = a.node;
              if (!el.isConnected || el !== b.node || a.endpoint !== b.endpoint ||
                  a.state.length !== b.state.length ||
                  a.state.some((v,j) => v.some((x,k) => x !== b.state[j][k]))) return null;
              const r = el.getBoundingClientRect();
              const hit = el.getRootNode().elementFromPoint(r.x + r.width/2, r.y + r.height/2);
              return el.contains(hit) ? el : null;
            }""",
            [current.handle, index],
        )
        if not node.as_element():
            await node.dispose()
            raise StaleTarget
        return node.as_element()
