"""Short-lived element references bound to one page revision and one frame."""

import asyncio
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, JSHandle, Page

from .actions import SEARCH_PATHS
from .transport import https
from .verification import source

_DOM = Path(__file__).with_name("snapshot.js").read_text(encoding="utf-8")
_WIDGETS = Path(__file__).with_name("widgets.js").read_text(encoding="utf-8")
SNAPSHOT = f"enhance => ({_DOM})(enhance, {_WIDGETS})"


class StaleTarget(Exception):
    """Re-observe instead of resolving an old number against a new node."""


@dataclass
class Target:
    frame: Frame
    url: str
    handle: JSHandle
    position: int
    info: dict
    mode: str | None = None
    endpoint: str | None = None

    async def query_matches(self, query):
        return await self.handle.evaluate(
            "(s,[i,q]) => s.controls[i].query?.value === q", [self.position, query]
        )


# The frame tree and the host element can both change during an action. Playwright
# enters the frame's own context, including out-of-process frames (no CDP session IDs).
async def visible_frame(frame: Frame) -> bool:
    while frame.parent_frame:
        if not https(frame.url):
            return False
        node = await frame.frame_element()
        try:
            if not await node.evaluate("""el => {
                const r = el.getBoundingClientRect();
                const x = (Math.max(r.left,0)+Math.min(r.right,innerWidth))/2;
                const y = (Math.max(r.top,0)+Math.min(r.bottom,innerHeight))/2;
                return el.isConnected && r.width>1 && r.height>1 &&
                  !el.closest('[hidden],[inert],[aria-hidden=true]') &&
                  el.checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
                  el.getRootNode().elementFromPoint(x,y)===el;
            }"""):
                return False
        finally:
            await node.dispose()
        frame = frame.parent_frame
    return True


class Observation:
    def __init__(self, url: str):
        self.url = url
        self.handles = []
        self.controls: list[Target] = []
        self.links: list[Target] = []
        self.view = {"links": [], "controls": [], "frames": []}
        self.forms = []
        self.blocked = False

    async def dispose(self):
        for handle in self.handles:
            with suppress(PlaywrightError):
                await handle.dispose()

    @classmethod
    async def read(cls, page: Page, origin: str | None, *, quick=False):
        # History.replaceState can normalize a route while the frame tree is
        # being collected. Discard the torn snapshot, never replay the action.
        try:
            return await cls._capture(page, origin, quick)
        except StaleTarget:
            await asyncio.sleep(0.1)
            return await cls._capture(page, origin, quick)

    @classmethod
    async def _capture(cls, page, origin, quick):
        snapshot = cls(page.url)
        try:
            await snapshot._read_frame(page.main_frame, origin, quick, main=True)
            if origin:
                # Keep child frames isolated. Never inherit a parent's input permissions.
                for frame in page.frames[1:17]:
                    if len(snapshot.view["frames"]) >= 6:
                        break
                    with suppress(PlaywrightError):
                        if await visible_frame(frame):
                            await snapshot._read_frame(frame, origin, quick, main=False)
            if page.url != snapshot.url:
                raise StaleTarget
            snapshot._finish()
            return snapshot
        except BaseException:
            await snapshot.dispose()
            raise

    async def _read_frame(self, frame: Frame, origin: str | None, quick: bool, *, main: bool):
        url = frame.url
        writable = bool(origin and urlsplit(self.url).netloc == urlsplit(url).netloc == origin)
        handle = await frame.evaluate_handle(SNAPSHOT, writable)
        self.handles.append(handle)
        view = await handle.evaluate("s => s.view")
        if frame.url != url:
            if main:
                raise StaleTarget
            return
        host = urlsplit(url).hostname
        if main:
            self.view.update(text=view["text"], at_end=view["at_end"])
        elif host == "pcmap.place.naver.com" and "서비스 이용이 제한" in view["text"]:
            # The restriction panel can include a client address. Do not export it.
            self.blocked = urlsplit(self.url).hostname == "map.naver.com"
            return
        elif view["text"]:
            self.view["frames"].append({"url": source(url), "text": view["text"][:900]})

        for i, link in enumerate(view["links"]):
            if https(link["url"]) and link["url"] != url:
                self.links.append(Target(frame, url, handle, i, link))
        if writable and view.get("form"):
            self.forms.append((handle, view["form"]))
        for i, info in enumerate(view["controls"]):
            endpoint = info.pop("endpoint", None)
            mode = info.pop("mode", None)
            if not writable or not (mode or self._search_endpoint(endpoint, origin)):
                info.pop("action", None)
            if mode == "quick" and quick and info.get("action"):
                info["action"] = "enter"
            if not main:
                info["frame"] = host
            self.controls.append(Target(frame, url, handle, i, info, mode, endpoint))

    @staticmethod
    def _search_endpoint(endpoint, origin):
        if not endpoint or not https(endpoint):
            return False
        parts = urlsplit(endpoint)
        return (
            parts.netloc == origin
            and parts.path in SEARCH_PATHS
            and not parts.query
            and not parts.fragment
        )

    def _finish(self):
        # Keep space for child results on pages with dozens of navigation links.
        links = {}
        for ref in self.links:
            links.setdefault((ref.info["url"], ref.info["title"]), ref)
        ordered = list(links.values())
        if len(ordered) > 32:
            main, children = [], []
            for ref in ordered:
                (children if ref.frame.parent_frame else main).append(ref)
            split = min(len(main), max(16, 32 - len(children)))
            ordered = main[:split] + children + main[split:]
        self.links = ordered[:32]
        self.view["links"] = [
            (f"[{urlsplit(ref.url).hostname}] " if ref.frame.parent_frame else "")
            + ref.info["title"]
            for ref in self.links
        ]
        counts = Counter((t.info["role"], t.info["name"]) for t in self.controls)
        for t in self.controls:
            if counts[t.info["role"], t.info["name"]] != 1:
                t.info.pop("action", None)
        if len(self.controls) > 32:
            self.controls.sort(key=lambda t: not t.info.get("action"))
        self.controls = self.controls[:32]
        # Remap after deduplication, frame merging and truncation. A missing or
        # disabled field disqualifies the whole form from automatic execution.
        if len(self.forms) == 1:
            handle, fields = self.forms[0]
            positions = {
                t.position: i
                for i, t in enumerate(self.controls)
                if t.handle is handle and t.info.get("action") and not t.mode
            }
            if all(pos in positions for _, pos in fields):
                self.view["form"] = {key: positions[pos] for key, pos in fields}
        # The planner may narrow its copy of the controls. Retain the original fingerprint.
        self.view["controls"] = [t.info.copy() for t in self.controls]

    async def continues_form(self, current: "Observation", action: dict) -> bool:
        """Verify the edit itself and every other field across the two real DOM snapshots."""
        form, updated = self.view["form"], current.view.get("form")
        index = action["index"]
        if self.url != current.url or not updated or form.keys() != updated.keys():
            return False
        # An autocomplete list can shift indices. Match by field, then prove node
        # identity below. A queued plan additionally requires unchanged indices.
        field = next((key for key, pos in form.items() if pos == index), None)
        if field is None:
            return False
        before, after = self.controls[index], current.controls[updated[field]]
        if before.frame is not after.frame or before.url != after.url:
            return False
        try:
            return await before.handle.evaluate(
                """(s,[t,i,j,kind,value])=>{
                  const a=s.controls[i], b=t.controls[j];
                  if (a.node!==b.node || a.endpoint!==b.endpoint || a.state.length!==b.state.length)
                    return false;
                  return a.state.every(([node,old,checked],k)=>{
                    const [next,actual,on]=b.state[k];
                    if (node!==next || !node.isConnected) return false;
                    if (node!==a.node) return actual===old && on===checked;
                    if (kind==="check") return on===(value==="on") && actual===old;
                    if (kind==="select") return next.selectedOptions[0]?.label===value;
                    return actual===value;
                  });
                }""",
                [after.handle, before.position, after.position, action["action"], action["value"]],
            )
        except PlaywrightError:
            return False

    async def resolve(self, current: "Observation", action: dict):
        """Reject replaced frames, moved options and targets covered by other elements."""
        i = action["index"]
        follow = action["action"] == "follow"
        old, new = (self.links, current.links) if follow else (self.controls, current.controls)
        if self.url != current.url or i >= len(old):
            raise StaleTarget
        if not follow and i in self.view.get("form", {}).values() and not current.view.get("form"):
            # A modal, second form or hidden field appeared since approval.
            raise StaleTarget
        a = old[i]
        # Inserting a sibling can move an otherwise identical node. Match the
        # descriptor first, then prove DOM identity across the two snapshots.
        matches = [
            ref
            for ref in new
            if ref.frame is a.frame
            and ref.url == a.url
            and ref.info == a.info
            and ref.endpoint == a.endpoint
            and ref.mode == a.mode
        ]
        if len(matches) != 1:
            raise StaleTarget
        b = matches[0]
        try:
            if follow:
                if not await a.handle.evaluate(
                    "(s,[t,i,j]) => s.links[i].node===t.links[j].node && s.links[i].node.isConnected",
                    [b.handle, a.position, b.position],
                ):
                    raise StaleTarget
                return b, b.info
            choice = -1
            if a.mode in {"option", "day", "popup-day"}:
                choice = a.info["options"].index(action["value"])
            node = await a.handle.evaluate_handle(
                """(s,[t,i,j,k])=>{
              const a=s.controls[i], b=t.controls[j];
              if (!a.node.isConnected || a.node!==b.node || a.endpoint!==b.endpoint ||
                  a.state.length!==b.state.length ||
                  a.state.some((v,j)=>v.some((x,p)=>x!==b.state[j][p]))) return null;
              const el=k<0?a.node:a.choices[k];
              if (!el.isConnected || el.matches(":disabled,[readonly]") ||
                  el.closest("[inert],[aria-disabled=true]")) return null;
              const r=el.getBoundingClientRect();
              if (r.top>=innerHeight || r.bottom<=0) el.scrollIntoView({block:"center",behavior:"instant"});
              const box=el.getBoundingClientRect();
              const hit=el.getRootNode().elementFromPoint(box.x+box.width/2,box.y+box.height/2);
              return el.contains(hit) ? el : null;
            }""",
                [b.handle, a.position, b.position, choice],
            )
            if not node.as_element():
                await node.dispose()
                raise StaleTarget
            return b, node.as_element()
        except PlaywrightError:
            raise StaleTarget from None
