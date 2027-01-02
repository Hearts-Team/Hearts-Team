// Evaluated in Chromium. The worker keeps the handles and sends only the public view.
(enhance, widgets, reading, line, open) => {
  const clean = s => (s || "").replace(/\s+/g, " ").trim().slice(0, 100);
  const visible = el => {
    if (!el) return false;
    // The box rules out most of a long page before the ancestors are searched.
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight * 4 &&
      r.right > 0 && r.left < innerWidth && !el.closest("[hidden],[inert],[aria-hidden=true]") &&
      el.checkVisibility({opacityProperty: true, visibilityProperty: true});
  };
  const name = el => {
    const ids = el.getAttribute("aria-labelledby");
    const byId = ids && ids.split(/\s+/).map(id => el.getRootNode().getElementById(id)?.innerText).join(" ");
    const label = el.labels && [...el.labels].map(l => l.innerText).join(" ");
    return clean(byId || el.getAttribute("aria-label") || label ||
      (el.matches("button,[role=button]") && el.innerText) ||
      (el.matches("input[type=submit]") && el.value) || el.placeholder || el.title);
  };

  // A box that asks for one of these is never a site search, whatever else it says.
  const PRIVATE = new RegExp("비밀번호|비번|암호(?!화)|인증|로그인|아이디(?!어)|메일|전화|휴대폰|연락처|주소|우편번호|" +
    "쿠폰|주문\\s*번호|운송장|생년|생일|주민\\s*(?:등록|번호)|카드\\s*번호|계좌|passw|passcode|one.time.code|login|" +
    "\\b(?:log|sign)[ _-]?in\\b|user.?(?:name|id)|e-?mail|phone|address|postal|coupon|voucher|" +
    "order.?(?:no|num|id)|birth|card.?num|(?:^|[^a-z])(?:tel|otp|zip|cc)(?:$|[^a-z])", "i");
  const hints = el => [name(el), el.placeholder, el.title, el.getAttribute("name"), el.id,
    el.getAttribute("autocomplete")].join(" ");
  const SEARCH = /검색|찾기|(?<!re)search/i;
  const searchBox = el => el.matches("input") && ["text","search"].includes(el.type) &&
    !PRIVATE.test(hints(el)) && (el.type === "search" || el.matches("[role=searchbox],[role=combobox]") ||
      el.enterKeyHint === "search" || !!el.closest("[role=search],search") ||
      SEARCH.test(hints(el)));
  const submits = label => !PRIVATE.test(label) &&
    /검색|조회|찾기|\b(?:search|find)\b|^(?:go|submit|확인|이동)$/i.test(label);
  // A field named "action" or "method" hides the form's own property.
  const own = (form, key) => Reflect.get(HTMLFormElement.prototype, key, form);

  // Accept a GET form with one search box. Fields that Hearts does not know keep the
  // page's own values, and the worker compares them with the actual request.
  // Never treat the page's button name alone as permission to submit a form.
  function searchForm(form) {
    if (!form || own(form, "method") !== "get" || !/^(?:_self)?$/i.test(own(form, "target")) ||
        document.querySelector("base[target]")) return null;
    const nodes = [...own(form, "elements")];
    if (nodes.some(el => el.matches("textarea,input:is([type=password],[type=email],[type=tel],[type=file])") ||
        (el.matches("input:not([type=hidden]),select") && visible(el) && PRIVATE.test(hints(el))))) return null;
    const usable = nodes.filter(el => visible(el) && !el.matches(":disabled,[readonly]") &&
      !el.closest("[aria-disabled=true]") && form.contains(el));
    const boxes = usable.filter(searchBox);
    if (boxes.length !== 1) return null;
    const fields = new Map([["fill", boxes[0]]]), repeated = new Set();
    const direct = el => !el.matches("[formaction],[formmethod],[formtarget]");
    const labelled = usable.filter(el => el.type === "submit" && direct(el) && submits(name(el)));
    if (labelled.length === 1) fields.set("click", labelled[0]);
    else {
      // Enter presses the first submit button, even a hidden one.
      const first = nodes.find(el => /^(?:submit|image)$/.test(el.type) && !el.matches(":disabled"));
      if (first && (!direct(first) || (name(first) && !submits(name(first))))) return null;
    }
    for (const el of usable) {
      const label = name(el);
      let action;
      if (el.matches("select") && !el.multiple && el.options.length <= 32 &&
               /^(sort|sortby|sort_by|order)$/i.test(el.name) && /정렬|sort|order/i.test(label))
        action = "select";
      else if (el.matches("input[type=checkbox]") && /^(stock|in_stock|instock|available)$/i.test(el.name)
               && /재고|품절 제외|in stock|available/i.test(label))
        action = "check";
      else if (el.matches("input") && /^(date|time|month|week|datetime-local)$/.test(el.type) &&
               /^(date|start_date|end_date|time|month|week|datetime)$/i.test(el.name) &&
               /날짜|시작일|종료일|출발일|시간|주차|date|time|week|month/i.test(label) &&
               !/생년|birth/i.test(label)) action = "date:"+el.name;
      else continue;
      if (fields.has(action)) repeated.add(action);
      fields.set(action, el);
    }
    // Two sort lists or two equal dates are ambiguous. They keep the page's values.
    for (const action of repeated) fields.delete(action);
    return fields;
  }
  // "site": the page's own script decides where this search goes.
  function destination(form, box) {
    if (!form?.getAttribute("action") || !box.name) return "site";
    const action = own(form, "action");
    return action.split("#")[0] === location.href.split("#")[0] ? "site" : action;
  }

  const root = document.body || document.documentElement;
  // A long navigation menu must not consume the entire text and link budgets.
  const results = [...root.querySelectorAll('[data-results],#results,#search-results,#main_pack')]
    .find(visible);
  // Limits are spent in this order: results, the page from the reading line on, bars
  // that stay on screen, and last what was above the line but is still displayed.
  line ??= scrollY ? scrollY + reading.header() : 0;
  const end = innerHeight * 4, moved = line > 0;
  const RESULT = 0, FLOW = 1, PINNED = 2, ABOVE = 3;
  const rank = (el, bottom, from) => moved && reading.pinned(el) ? PINNED
    : moved && bottom <= from ? ABOVE : results?.contains(el) ? RESULT : FLOW;
  const parts = [], shown = new Map();
  // A table often names its season only in a select. Show the current choice, never the
  // other options, and nothing from a form that asks for personal data.
  const publicChoice = el => open && !el.multiple && visible(el) && !el.closest(reading.SKIP.replace("select,", "")) &&
    // A site names a personal field in autocomplete, such as bday-year.
    /^(?:|on|off)$/i.test(el.getAttribute("autocomplete") || "") && !PRIVATE.test(hints(el)) && !(el.form && [...own(el.form, "elements")].some(n =>
      n.matches("input:is([type=password],[type=email],[type=tel])")));
  for (const node of reading.texts(publicChoice)) {
    if (node.localName === "select") {
      const data = clean(node.selectedOptions[0]?.label), {top, bottom} = node.getBoundingClientRect();
      if (!data) continue;
      const part = {node, data:`[선택: ${data}]`, top, bottom, rank:rank(node, bottom, line - scrollY - reading.CONTEXT)};
      part.order = parts.push(part);
      continue;
    }
    if (!/\S/.test(node.data ?? "")) continue;
    const el = reading.holder(node);
    if (!shown.has(el)) shown.set(el, visible(el));
    if (shown.get(el))
      for (const part of reading.pieces(node, end)) {
        part.rank = rank(el, part.bottom, line - scrollY - reading.CONTEXT);
        part.order = parts.push(part);
      }
  }
  const taken = [];
  let size = 0, unread = null;
  for (const part of [...parts].sort((a,b) => a.rank-b.rank || a.top-b.top || a.order-b.order)) {
    const text = (part.data ?? part.node.data.slice(part.from, part.to)).replace(/\s+/g, " ");
    if (size + text.length + 1 > 4800 && size) {
      if (part.rank < PINNED) unread = part;
      break;
    }
    taken.push({...part, text});
    size += text.length + 1;
  }
  taken.sort((a,b) => (b.rank === RESULT) - (a.rank === RESULT) || a.order-b.order);
  const text = taken.map((part, i) => {
    const before = taken[i-1];
    return before?.node === part.node && before.to === part.from ? part.text : " " + part.text;
  }).join("").replace(/\s+/g, " ").trim().slice(0, 4800);

  const links = [], controls = [], forms = new Map();
  const roots = [document];
  for (const tree of roots) {
    for (const el of tree.querySelectorAll("*"))
      if (el.shadowRoot && roots.length < 24) roots.push(el.shadowRoot);
    for (const el of tree.querySelectorAll("a[href],button,input,select,[role=button]")) {
      if (!visible(el) ||
          el.matches(":disabled,[readonly]") || el.closest("[aria-disabled=true]")) continue;
      if (el.matches("a[href]")) {
        const title = clean(el.innerText || el.getAttribute("aria-label"));
        if (title && typeof el.href === "string" && !el.hasAttribute("download")) {
          const {top, bottom} = el.getBoundingClientRect();
          links.push({node:el, title, url:el.href.slice(0, 2049),tab:el.target==="_blank",
            place:{rank:rank(el, bottom, line - scrollY), top:top + scrollY}});
        }
        continue;
      }
      const date = el.matches("input") && /^(date|time|month|week|datetime-local)$/.test(el.type);
      if (el.matches("input") && !date && !["text","search","checkbox","submit"].includes(el.type)) continue;
      if (controls.length >= 64) continue;
      const label = name(el) || (searchBox(el) ? clean(el.getAttribute("name") || el.id) : "");
      if (!label || /비밀번호|인증번호|password|one.time.code|email|이메일|전화번호|생년|birth/i.test(label)) continue;
      const role = date ? "date" : el.matches("select") ? "combobox" : el.type === "checkbox" ? "checkbox"
        : el.matches("input") && ["text","search"].includes(el.type) ? "searchbox" : "button";
      const info = {role, name:label};
      if (date) {info.format=el.type;info.filled=!!el.value;}
      if (role === "searchbox" && el.hasAttribute("aria-controls")) info.dynamic = true;
      if (role === "combobox") {
        info.options = [...el.options].slice(0, 32).filter(o => !o.matches(":disabled")).map(o => clean(o.label));
        info.selected = clean(el.selectedOptions[0]?.label);
      }
      if (role === "checkbox") info.checked = el.checked;
      if (role === "searchbox") info.filled = !!el.value;
      const form = el.form;
      if (form && !forms.has(form)) forms.set(form, searchForm(form));
      const fields = form ? forms.get(form) : searchBox(el) ? new Map([["fill", el]]) : null;
      const key = fields && [...fields].find(([, node]) => node === el)?.[0];
      const action = date && key ? "date" : key;
      // This state stays inside the JSHandle, never in view, logs or the model request.
      const state = fields && [...fields.values()].map(n => [n,n.value,n.checked]);
      controls.push({node:el, info, action, endpoint:action && destination(form, fields.get("fill")), query:fields?.get("fill"),
        group:form ? [...forms.keys()].indexOf(form) : -1, state});
    }
  }
  // Links such as "Read more" differ only by the text around them. Take it from the
  // same text nodes as the page view, so nothing that the view leaves out gets in.
  const targets = new Map();
  for (const l of links) targets.set(l.title, (targets.get(l.title) || new Set()).add(l.url));
  const nearby = box => {
    const walk = document.createTreeWalker(box, NodeFilter.SHOW_TEXT), out = [];
    for (let node; (node = walk.nextNode());) {
      const el = node.parentElement;
      if (el && !el.closest(reading.SKIP) && visible(el)) out.push(node.textContent);
    }
    return clean(out.join(" "));
  };
  for (const l of links) {
    if (targets.get(l.title).size < 2) continue;
    let box = l.node.parentElement, text = "";
    while (box && box !== document.body && (text = nearby(box)) === nearby(l.node)) box = box.parentElement;
    // A menu or a list of tags says nothing about one of its links.
    if (box && box !== document.body && box.querySelectorAll("a[href]").length <= 2)
      l.place.context = text;
  }
  // The worker keeps 32. This only bounds the message for an extreme page.
  if (links.length > 500) {
    links.sort((a,b) => a.place.rank - b.place.rank || a.place.top - b.place.top);
    links.length = 500;
  }

  // The next scroll starts at the first text that did not fit. Otherwise it starts at
  // the end of this view, or at the first blank screen below the viewport: a page
  // often renders a section only when it comes near.
  const next = {at:null, y:Math.min(end + scrollY, document.documentElement.scrollHeight)};
  if (unread) {
    next.y = unread.top + scrollY;
    // Text stacked on one line must not hold the page here forever.
    if (next.y <= line) next.y = line + innerHeight / 2;
    else {
      next.at = document.createRange();
      if (unread.data) next.at.selectNode(unread.node);
      else {
        next.at.setStart(unread.node, unread.from);
        next.at.setEnd(unread.node, unread.to);
      }
    }
  } else {
    const boxes = [...parts.filter(p => p.rank !== PINNED),
      ...links.filter(l => l.place.rank !== PINNED).map(l => l.node.getBoundingClientRect()),
      ...[...document.images].filter(i => i.complete && i.naturalWidth > 1 && visible(i))
        .map(i => i.getBoundingClientRect()),
      {top:Math.min(end, document.documentElement.scrollHeight - scrollY), bottom:end}];
    let covered = innerHeight;
    for (const {top, bottom} of boxes.sort((a,b) => a.top-b.top)) {
      if (top - covered > innerHeight) {
        next.y = covered + scrollY;
        break;
      }
      covered = Math.max(covered, bottom);
    }
  }
  if (enhance) {
    const extra = [];
    widgets({visible, clean, name, controls:extra, roots, forms, searchForm});
    for (const item of extra) {
      const i = controls.findIndex(c => c.node===item.node && (!c.action || item.mode==="quick"));
      if (i>=0) controls.splice(i,1);
    }
    controls.unshift(...extra);
  }
  // Expose only the field kind and its position, never the input value.
  const approved = [...forms.values()].filter(fields => fields?.has("click"));
  const overlay = roots.some(tree => [...tree.querySelectorAll(
    'dialog[open],[aria-modal=true],[role=dialog],[role=alertdialog],:popover-open'
  )].some(visible));
  const form = !overlay && approved.length === 1 && [...approved[0]].map(([key, node]) =>
    [key, controls.findIndex(c => c.node === node && c.action && !c.mode)]);
  return {
    links, controls, next,
    view: {
      form,
      text,
      more: !!unread,
      next: next.y,
      at_end: window.scrollY + innerHeight + 5 >= document.documentElement.scrollHeight,
      links: links.map(({title,url,tab,place}) => ({title,url,tab,place})),
      controls: controls.map(({info,action,endpoint,mode,group}) => ({...info,action,endpoint,mode,group}))
    }
  };
}
