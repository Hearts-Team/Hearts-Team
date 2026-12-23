// Evaluated in Chromium. The worker keeps the handles and sends only the public view.
(enhance, widgets) => {
  const clean = s => (s || "").replace(/\s+/g, " ").trim().slice(0, 100);
  const visible = el => {
    if (!el || el.closest("[hidden],[inert],[aria-hidden=true]")) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight * 4 &&
      r.right > 0 && r.left < innerWidth && el.checkVisibility({opacityProperty: true, visibilityProperty: true});
  };
  const name = el => {
    const ids = el.getAttribute("aria-labelledby");
    const byId = ids && ids.split(/\s+/).map(id => el.getRootNode().getElementById(id)?.innerText).join(" ");
    const label = el.labels && [...el.labels].map(l => l.innerText).join(" ");
    return clean(byId || el.getAttribute("aria-label") || label ||
      (el.matches("button,[role=button]") && el.innerText) || el.placeholder || el.title);
  };

  // Accept only a public search form with one query and optional sort/stock controls.
  // Never treat the page's button name alone as permission to submit a form.
  function searchForm(form) {
    if (!form || form.method !== "get" || (form.target && form.target !== "_self") ||
        form.elements.length > 7 || document.querySelector("base[target]")) return null;
    const fields = new Map();
    for (const el of form.elements) {
      if (!visible(el) || el.matches(":disabled, [readonly], [aria-disabled=true]") ||
          el.closest("[aria-disabled=true]") || el.hasAttribute("formaction") ||
          el.hasAttribute("formmethod") || el.hasAttribute("formtarget") || !form.contains(el)) return null;
      const label = name(el);
      let action;
      if (el.matches("input") && ["search", "text"].includes(el.type) &&
          /^(q|query|keyword|search|search_query)$/i.test(el.name) && /검색|search|찾기/i.test(label))
        action = "fill";
      else if (el.matches("button, input") && el.type === "submit" && !el.name &&
               /^(검색|검색하기|조회|찾기|상품 검색|search|find)$/i.test(label))
        action = "click";
      else if (el.matches("select") && !el.multiple && el.options.length <= 32 &&
               /^(sort|sortby|sort_by|order)$/i.test(el.name) && /정렬|sort|order/i.test(label))
        action = "select";
      else if (el.matches("input[type=checkbox]") && /^(stock|in_stock|instock|available)$/i.test(el.name)
               && /재고|품절 제외|in stock|available/i.test(label))
        action = "check";
      else if (el.matches("input") && /^(date|time|month|week|datetime-local)$/.test(el.type) &&
               /^(date|start_date|end_date|time|month|week|datetime)$/i.test(el.name) &&
               /날짜|시작일|종료일|출발일|시간|주차|date|time|week|month/i.test(label) &&
               !/생년|birth/i.test(label)) action = "date:"+el.name;
      else return null;
      if (fields.has(action)) return null;
      fields.set(action, el);
    }
    if (!fields.has("fill") || !fields.has("click")) return null;
    return fields;
  }

  const root = document.body || document.documentElement;
  // A long navigation menu must not consume the entire text and link budgets.
  const results = [...root.querySelectorAll('[data-results],#results,#search-results,#main_pack')]
    .find(visible);
  const lines = [];
  let size = 0, scanned = 0;
  for (const section of results ? [results, root] : [root]) {
    const walker = document.createTreeWalker(section, NodeFilter.SHOW_TEXT);
    while (size < 4800 && ++scanned < 12000 && walker.nextNode()) {
      const node = walker.currentNode, el = node.parentElement;
      if (section === root && results?.contains(node)) continue;
      if (!el || el.closest("script,style,noscript,textarea,select,[contenteditable]")) continue;
      const text = node.textContent.trim().replace(/\s+/g, " ");
      if (text && visible(el)) {
        lines.push(text);
        size += text.length;
      }
    }
  }

  const links = [], controls = [], forms = new Map();
  const roots = [document];
  for (const tree of roots) {
    const nodes = tree.querySelectorAll("*");
    for (let n=0; n<Math.min(nodes.length,5000); n++) {
      const el = nodes[n];
      if (el.shadowRoot && roots.length < 24) roots.push(el.shadowRoot);
      if (!el.matches("a[href],button,input,select,[role=button]") || !visible(el) ||
          el.matches(":disabled,[readonly]") || el.closest("[aria-disabled=true]")) continue;
      if (el.matches("a[href]")) {
        const title = clean(el.innerText || el.getAttribute("aria-label"));
        if (title && typeof el.href === "string" && !el.hasAttribute("download") &&
            (links.length < 100 || (results?.contains(el) && links.length < 200)))
          links.push({node:el, title, url:el.href.slice(0, 2049),tab:el.target==="_blank"});
        continue;
      }
      const date = el.matches("input") && /^(date|time|month|week|datetime-local)$/.test(el.type);
      if (el.matches("input") && !date && !["text","search","checkbox","submit"].includes(el.type)) continue;
      if (controls.length >= 64) continue;
      const label = name(el);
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
      const fields = forms.get(form);
      const key = fields && [...fields].find(([, node]) => node === el)?.[0];
      const action = date && key ? "date" : key;
      // This state stays inside the JSHandle, never in view, logs or the model request.
      const state = fields && [...fields.values()].map(n => [n,n.value,n.checked]);
      controls.push({node:el, info, action, endpoint:action && form.action, query:fields?.get("fill"), state});
    }
  }
  if (results) {
    links.sort((a,b) => Number(results.contains(b.node)) - Number(results.contains(a.node)));
    links.length = Math.min(links.length,100);
  }
  if (enhance) {
    const extra = [];
    widgets({visible, clean, name, controls:extra, roots, forms, searchForm});
    for (const item of extra) {
      const i = controls.findIndex(c => c.node===item.node && !c.action);
      if (i>=0) controls.splice(i,1);
    }
    controls.unshift(...extra);
  }
  // Expose only the field kind and its position, never the input value.
  const approved = [...forms.values()].filter(Boolean);
  const overlay = roots.some(tree => [...tree.querySelectorAll(
    'dialog[open],[aria-modal=true],[role=dialog],[role=alertdialog],:popover-open'
  )].some(visible));
  const form = !overlay && approved.length === 1 && [...approved[0]].map(([key, node]) =>
    [key, controls.findIndex(c => c.node === node && c.action && !c.mode)]);
  return {
    links, controls,
    view: {
      form,
      text: lines.join(" ").slice(0, 4800),
      at_end: window.scrollY + innerHeight + 5 >= document.documentElement.scrollHeight,
      links: links.map(({title,url,tab}) => ({title,url,tab})),
      controls: controls.map(({info,action,endpoint,mode}) => ({...info,action,endpoint,mode}))
    }
  };
}
