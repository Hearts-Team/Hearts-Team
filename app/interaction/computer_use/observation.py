"""Short-lived element references bound to one page revision and one frame."""

import asyncio
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, JSHandle, Page

from .actions import ACTION_WORD
from .sites import same_site
from .transport import https, source

_DOM = Path(__file__).with_name("snapshot.js").read_text(encoding="utf-8")
_WIDGETS = Path(__file__).with_name("widgets.js").read_text(encoding="utf-8")
_READING = Path(__file__).with_name("reading.js").read_text(encoding="utf-8")
SNAPSHOT = f"([enhance, line, open]) => ({_DOM})(enhance, {_WIDGETS}, ({_READING})(), line, open)"
FIND = f"([term, last, again]) => ({_READING})().find(term, last, again)"
PLACE = f"(place, move) => (r => move ? r.go(place) : r.top(place))(({_READING})())"


class StaleTarget(Exception):
    """Re-observe instead of resolving an old number against a new node."""


@dataclass(frozen=True)
class Reading:
    """What the page view starts from, instead of the top of the DOM."""

    line: float | None = None  # Document position. None is the top of the viewport.
    offered: frozenset = frozenset()  # Links that earlier views already contained.
    term: str | None = None  # The text that find has just reached.


@dataclass
class Target:
    frame: Frame
    url: str
    handle: JSHandle
    position: int
    info: dict
    mode: str | None = None
    endpoint: str | None = None
    group: int | None = None
    # Links only: 0 in the results, 1 from the reading line on, 2 in a fixed bar, 3 above.
    rank: int = 1
    top: float = 0
    context: str = ""  # Text around a link whose title other links share.

    @property
    def link(self) -> tuple[str, str]:
        return self.info["url"], self.info["title"]

    async def query_matches(self, query, typed=None):
        """Another box can hold the same words. A combobox can take them through the input
        in its own list. A page may also draw the typed box again: then only a single box
        with these words that was not there before typing can be the one."""
        try:
            return await self.handle.evaluate(
                """(s,[i,q,typed]) => {
                  const box = s.controls[i].query;
                  if (box?.value !== q) return false;
                  if (!typed || box === typed.box) return true;
                  const list = box.getRootNode().getElementById(box.getAttribute("aria-controls"));
                  if (list?.contains(typed.box)) return true;
                  const same = s.controls.map(c => c.query).filter(b => b?.value === q);
                  return !typed.box.isConnected && !typed.others.has(box) && new Set(same).size === 1;
                }""",
                [self.position, query, typed],
            )
        except PlaywrightError:
            return False  # The typed box belongs to another or a replaced document.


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
    def __init__(self, url: str, reading: Reading = Reading()):
        self.url = url
        self.reading = reading
        self.next_link: Target | None = None
        self.next_y = 0
        self.candidates: list[Target] = []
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
    async def read(
        cls, page: Page, origin: str | None, *, quick=False, reading: Reading = Reading()
    ):
        # History.replaceState can normalize a route while the frame tree is
        # being collected. Discard the torn snapshot, never replay the action.
        try:
            return await cls._capture(page, origin, quick, reading)
        except (StaleTarget, PlaywrightError) as exc:
            # A slow results document can also replace the page during the reading.
            if isinstance(exc, PlaywrightError) and "context was destroyed" not in exc.message:
                raise
            await asyncio.sleep(0.1)
            return await cls._capture(page, origin, quick, reading)

    @classmethod
    async def _capture(cls, page, origin, quick, reading):
        snapshot = cls(page.url, reading)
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
            snapshot._finish(quick)
            return snapshot
        except BaseException:
            await snapshot.dispose()
            raise

    async def _read_frame(self, frame: Frame, origin: str | None, quick: bool, *, main: bool):
        url = frame.url
        writable = bool(origin and urlsplit(self.url).netloc == urlsplit(url).netloc == origin)
        line = self.reading.line if main else None
        # Only a public visit has an origin. An account page keeps its choices to itself.
        handle = await frame.evaluate_handle(SNAPSHOT, [writable, line, bool(origin)])
        self.handles.append(handle)
        view = await handle.evaluate("s => s.view")
        if frame.url != url:
            if main:
                raise StaleTarget
            return
        host = urlsplit(url).hostname
        if main:
            self.view.update(text=view["text"], at_end=view["at_end"] and not view["more"])
            self.next_y = view["next"]
        elif host == "pcmap.place.naver.com" and "서비스 이용이 제한" in view["text"]:
            # The restriction panel can include a client address. Do not export it.
            self.blocked = urlsplit(self.url).hostname == "map.naver.com"
            return
        elif view["text"]:
            self.view["frames"].append({"url": source(url), "text": view["text"][:900]})

        for i, link in enumerate(view["links"]):
            place = link.pop("place")
            if https(link["url"]) and link["url"] != url:
                self.links.append(Target(frame, url, handle, i, link, **place))
        if writable and view.get("form"):
            self.forms.append((handle, view["form"]))
        for i, info in enumerate(view["controls"]):
            endpoint = info.pop("endpoint", None)
            mode = info.pop("mode", None)
            group = info.pop("group", None)
            if not writable or not (mode or await self._search_endpoint(frame, endpoint, host)):
                info.pop("action", None)
            if not main:
                info["frame"] = host
            self.controls.append(Target(frame, url, handle, i, info, mode, endpoint, group))

    @staticmethod
    async def _search_endpoint(frame, endpoint, host):
        if endpoint == "site":
            return True
        if not endpoint or not https(endpoint):
            return False
        parts = urlsplit(endpoint)
        return not ACTION_WORD.search(unquote(parts.path)) and await same_site(
            frame.page.context.browser, host, parts.hostname
        )

    def _offer_searches(self, quick: bool):
        """Every offered search box can be sent: with its button, or else with Enter."""
        offered = [t for t in self.controls if t.info.get("action") and t.endpoint]
        clickable = {(t.handle, t.group) for t in offered if t.info["action"] == "click"}
        for t in offered:
            if (t.handle, t.group) not in clickable:
                if t.info["action"] == "fill":
                    t.mode = "quick"
                else:
                    t.info.pop("action")
        if quick:
            for t in self.controls:
                if t.info.get("action") == "fill" and t.info["filled"]:
                    t.mode, t.info["action"] = "quick", "enter"

    def _finish(self, quick: bool):
        self.candidates = self.links
        self._choose_links()
        self.view["links"] = [
            (f"[{urlsplit(ref.url).hostname}] " if ref.frame.parent_frame else "")
            + ref.info["title"]
            + (f" · {ref.context}" if ref.context else "")
            for ref in self.links
        ]
        counts = Counter((t.info["role"], t.info["name"]) for t in self.controls)
        boxes = set()
        for t in self.controls:
            key = t.info["role"], t.info["name"]
            if t.endpoint and t.info.get("action") == "fill":
                # A page can repeat its search box. The first one is as good as the others.
                if key in boxes:
                    t.info.pop("action")
                boxes.add(key)
            elif counts[key] != 1:
                t.info.pop("action", None)
        self._offer_searches(quick)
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

    def _choose_links(self):
        links = {}
        for ref in self.links:
            same = links.setdefault(ref.link, ref)
            # A menu can repeat a link of the text. Keep the one at the reading line.
            if ref.frame is same.frame and ref.rank < same.rank:
                links[ref.link] = ref
        main, children = [], []
        for ref in links.values():
            (children if ref.frame.parent_frame else main).append(ref)

        term = self.reading.term
        found = [r for r in main if term and term in " ".join(r.info["title"].split()).casefold()]
        # A bar repeats on every screen, so its match leads only if the text has none.
        found = {id(r) for r in found if r.rank < 2 or all(m.rank >= 2 for m in found)}

        def order(ref):
            if id(ref) in found:
                return 0
            return 5 if ref.link in self.reading.offered else 1 + ref.rank

        main.sort(key=lambda r: (order(r), r.top))
        children.sort(key=order)
        # Keep space for child results on pages with dozens of navigation links.
        split = max(16, 32 - len(children))
        main, rest = main[:split], main[split:]
        children, unread = children[: 32 - len(main)], children[32 - len(main) :]
        self.links = sorted(main, key=lambda r: (order(r), r.position)) + children

        # Links that did not fit hold the page end back, and the next scroll starts at the
        # first of them. Those beside a results area do not slow down reading the results.
        cut = [r for r in rest if order(r) < 5 and r.rank < 2]
        if first := min(cut, key=lambda r: (r.rank, r.top), default=None):
            if first.top < self.next_y:
                self.next_link = first
        if cut or any(order(r) < 5 and r.rank < 3 for r in rest + unread):
            self.view["at_end"] = False

    async def next_place(self) -> JSHandle:
        """The first content of this page that the view does not contain."""
        handle, i = self.handles[0], None
        if self.next_link:
            handle, i = self.next_link.handle, self.next_link.position
        return await handle.evaluate_handle(
            "(s,i) => i===null ? s.next : {at:s.links[i].node, y:s.links[i].place.top}", i
        )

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
        # Images that load later can change which links fit into the limit. Compare with all.
        old, new = (self.links, current.candidates) if follow else (self.controls, current.controls)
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
        if not matches or (len(matches) != 1 and not follow):
            raise StaleTarget
        b = matches[0]
        try:
            if follow:
                # The same address and label can appear twice. One of them is the chosen node.
                if not await a.handle.evaluate(
                    "(s,[t,i,all]) => s.links[i].node.isConnected && "
                    "all.some(j => s.links[i].node===t.links[j].node)",
                    [b.handle, a.position, [ref.position for ref in matches]],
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
