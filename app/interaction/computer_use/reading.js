// Where the page has been read to. Shared by the snapshot, find and scroll.
// Runs in Chromium only: neither the searched word nor a position reaches the site.
() => {
  const CONTEXT = 60, SLICE = 120;
  const SKIP = "head,script,style,noscript,textarea,select,[contenteditable],[hidden],[inert],[aria-hidden=true]";
  const range = document.createRange();
  const pins = new Map(), shown = new Map(), blocks = new Map();
  const up = el => el.assignedSlot || el.parentElement || el.getRootNode().host || null;
  const holder = node => node.parentElement || node.getRootNode().host;

  // Text nodes and line breaks in document order, including open shadow roots.
  // The page view also takes the selects that it may show.
  const texts = (select = () => false) => {
    const out = [];
    const visit = node => {
      if (node.nodeType === Node.TEXT_NODE || node.localName === "br") out.push(node);
      else if (node.localName === "select" && select(node)) out.push(node);
      else if (node.nodeType === Node.ELEMENT_NODE && !node.matches(SKIP)) {
        node.shadowRoot?.childNodes.forEach(visit);
        // Text directly inside a closed <details> still reports a box.
        const folded = node.localName === "details" && !node.open;
        node.childNodes.forEach(child => (!folded || child.localName === "summary") && visit(child));
      }
    };
    visit(document.documentElement);
    return out;
  };

  // A bar or side menu that stays on screen while the page moves under it. An
  // app shell that fills the viewport is the page itself.
  const pinned = el => {
    if (!el) return false;
    if (!pins.has(el)) {
      const s = getComputedStyle(el), r = el.getBoundingClientRect();
      const stuck = s.position === "fixed" || (s.position === "sticky" &&
        (Math.abs(r.top - parseFloat(s.top)) <= 1 ||
         Math.abs(innerHeight - r.bottom - parseFloat(s.bottom)) <= 1));
      const shell = r.height > innerHeight * 0.9 && r.width > innerWidth * 0.5;
      pins.set(el, (stuck && !shell) || pinned(up(el)));
    }
    return pins.get(el);
  };

  // Bottom edge of the bars that cover the top of the viewport.
  const header = () => {
    pins.clear();
    let y = 0;
    for (let n = 0; n < 4; n++) {
      let next = y;
      for (const x of [0.2, 0.5, 0.8]) {
        let el = document.elementFromPoint(innerWidth * x, y + 1);
        for (let inner; (inner = el?.shadowRoot?.elementFromPoint(innerWidth * x, y + 1)) && inner !== el;) el = inner;
        for (; el && pinned(el); el = up(el)) {
          const {bottom} = el.getBoundingClientRect();
          if (bottom < innerHeight / 2) next = Math.max(next, bottom);
        }
      }
      if (next === y) break;
      y = next;
    }
    pins.clear();
    return y;
  };

  // A place is {at: Range or Element, y}. The node wins because images that load
  // later move it. y is the fallback once the site has replaced the node.
  const top = place => {
    const r = place.at?.getBoundingClientRect();
    return r && (r.width || r.height) ? r.top + scrollY : place.y;
  };
  const go = place => {
    const {height} = place.at?.getBoundingClientRect() ?? {};
    let el = height && (place.at.startContainer || place.at);
    for (el = el && (el.nodeType === Node.ELEMENT_NODE ? el : holder(el)); el; el = up(el)) {
      if (el === document.scrollingElement || el.scrollHeight <= el.clientHeight + 1 ||
          !/auto|scroll/.test(getComputedStyle(el).overflowY)) continue;
      const box = el.getBoundingClientRect(), r = place.at.getBoundingClientRect();
      if (r.top < box.top || r.bottom > box.bottom)
        el.scrollBy({top: r.top - box.top - CONTEXT, behavior: "instant"});
    }
    // A header can appear or change its height because of the scroll itself.
    for (let n = 0; n < 3; n++) {
      const off = top(place) - scrollY - header() - CONTEXT;
      if (Math.abs(off) <= 1) break;
      scrollBy({top: off, behavior: "instant"});
    }
    return place.y = top(place);
  };

  const box = (node, from = 0, to = node.length) => {
    range.setStart(node, from);
    range.setEnd(node, to);
    return range.getBoundingClientRect();
  };
  // The first character on a line that ends below y. Collapsed spaces have no box.
  const offsetAt = (node, y) => {
    let low = 0, high = node.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      let at = middle, r = box(node, at, at + 1);
      while (!r.height && ++at < high) r = box(node, at, at + 1);
      if (r.height && r.bottom <= y) low = at + 1;
      else high = middle;
    }
    return low;
  };
  // One text node can be longer than the whole character limit (a plain-text page).
  const pieces = (node, end) => {
    const text = box(node), r = text.height ? text : holder(node).getBoundingClientRect();
    if (r.bottom <= 0 || r.top >= end) return [];
    if (r.height <= SLICE || !text.height)
      return [{node, from: 0, to: node.length, top: r.top, bottom: r.bottom}];
    const out = [];
    let from = r.top < 0 ? offsetAt(node, 0) : 0;
    for (let y = Math.max(r.top, 0) + SLICE; from < node.length; y += SLICE) {
      const to = y >= r.bottom ? node.length : offsetAt(node, y);
      if (to <= from) continue;
      const {top, bottom} = box(node, from, to);
      if (top >= end) break;
      out.push({node, from, to, top, bottom});
      from = to;
    }
    return out;
  };

  const rendered = el => {
    if (!shown.has(el)) {
      const r = el.getBoundingClientRect();
      shown.set(el, r.width > 0 && r.height > 0 && r.right > 0 && r.left < innerWidth &&
        el.checkVisibility({opacityProperty: true, visibilityProperty: true}));
    }
    return shown.get(el);
  };
  // Screen-reader text and collapsed panels keep a layout box but show nothing.
  const clipped = (el, r) => {
    let {left, right, top, bottom} = r;
    while (el && el !== document.body && el !== document.documentElement) {
      const s = getComputedStyle(el), b = el.getBoundingClientRect();
      if (/hidden|clip/.test(s.overflowX)) [left, right] = [Math.max(left, b.left), Math.min(right, b.right)];
      if (/hidden|clip/.test(s.overflowY)) [top, bottom] = [Math.max(top, b.top), Math.min(bottom, b.bottom)];
      if (right - left <= 1 || bottom - top <= 1) return true;
      el = s.position === "fixed" ? null : s.position === "absolute" ? el.offsetParent : up(el);
    }
    return right <= 0 || left >= innerWidth;
  };
  const block = el => {
    if (!blocks.has(el)) {
      const parent = up(el);
      blocks.set(el, parent && getComputedStyle(el).display === "inline" ? block(parent) : el);
    }
    return blocks.get(el);
  };

  // Like Ctrl+F: matches span inline elements but not blocks, and the search wraps.
  const find = (term, last, again) => {
    const from = last ? top(last) : scrollY ? scrollY + header() : 0;
    const pattern = new RegExp(term.split(" ")
      .map(word => word.replace(/[\\^$.*+?()[\]{}|/]/g, "\\$&")).join("\\s+"), "giu");
    let hits = [], run = [], owner = null;
    const search = () => {
      for (const m of run.map(n => n.data ?? "\n").join("").matchAll(pattern)) {
        const at = offset => {
          for (const n of run) {
            const size = n.data?.length ?? 1;
            if (offset <= size && n.data) return [n, offset];
            offset -= size;
          }
        };
        // Step back one character so that a match never starts at the end of a node.
        const [first, start] = at(m.index + 1), [final, stop] = at(m.index + m[0].length);
        range.setStart(first, start - 1);
        range.setEnd(final, stop);
        const r = range.getClientRects()[0];
        if (r?.height && !clipped(holder(first), r))
          hits.push({ends: [first, start - 1, final, stop], y: r.top + scrollY, height: r.height,
            pinned: pinned(holder(first))});
      }
      run = [];
    };
    for (const node of texts()) {
      if (node.localName === "br") {
        run.push(node);
        continue;
      }
      const el = holder(node);
      if (!rendered(el)) continue;
      if (block(el) !== owner) {
        search();
        owner = block(el);
      }
      run.push(node);
    }
    search();
    // A bar shows its text on every screen, so it is a match only if nothing else is.
    if (hits.some(h => !h.pinned)) hits = hits.filter(h => !h.pinned);
    // Matches on one line are one stop: going to the next would show the same view.
    const stops = [];
    for (const hit of hits.sort((a, b) => a.y - b.y))
      if (!stops.length || hit.y > stops.at(-1).y + hit.height / 2) stops.push(hit);
    if (!stops.length) return null;
    const next = Math.max(0, stops.findIndex(h => again ? h.y > from + h.height / 2 : h.y + h.height > from + 4));
    const {ends, y} = stops[next], place = document.createRange();
    place.setStart(ends[0], ends[1]);
    place.setEnd(ends[2], ends[3]);
    return {at: place, y, match: `${next + 1}/${stops.length}`};
  };

  return {CONTEXT, SKIP, texts, holder, pieces, pinned, header, top, go, find};
}
