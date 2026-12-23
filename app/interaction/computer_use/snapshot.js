// Evaluated in Chromium. The worker keeps the handles and sends only the public view.
() => {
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
        form.elements.length > 4 || document.querySelector("base[target]")) return null;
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
      else return null;
      if (fields.has(action)) return null;
      fields.set(action, el);
    }
    if (!fields.has("fill") || !fields.has("click")) return null;
    return fields;
  }

  const root = document.body || document.documentElement;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const lines = [];
  let size = 0, scanned = 0;
  while (walker.nextNode() && size < 4800 && ++scanned < 12000) {
    const node = walker.currentNode, el = node.parentElement;
    if (!el || el.closest("script,style,noscript,textarea,select,[contenteditable]")) continue;
    const text = node.textContent.trim();
    if (text && visible(el)) {
      lines.push(text);
      size += text.length;
    }
  }

  const links = [], controls = [], forms = new Map();
  const roots = [document];
  for (const tree of roots) {
    for (const el of [...tree.querySelectorAll("*")].slice(0, 5000)) {
      if (el.shadowRoot && roots.length < 24) roots.push(el.shadowRoot);
      if (!el.matches("a[href],button,input,select,[role=button]") || !visible(el) ||
          el.matches(":disabled,[readonly]") || el.closest("[aria-disabled=true]")) continue;
      if (el.matches("a[href]")) {
        const title = clean(el.innerText || el.getAttribute("aria-label"));
        if (title && typeof el.href === "string" && !el.hasAttribute("download") && links.length < 100)
          links.push({node:el, title, url:el.href.slice(0, 2049)});
        continue;
      }
      if (el.matches("input") && !["text","search","checkbox","submit"].includes(el.type)) continue;
      if (controls.length >= 64) continue;
      const label = name(el);
      if (!label || /비밀번호|인증번호|password|one.time.code|email|이메일|전화번호/i.test(label)) continue;
      const role = el.matches("select") ? "combobox" : el.type === "checkbox" ? "checkbox"
        : el.matches("input") && ["text","search"].includes(el.type) ? "searchbox" : "button";
      const info = {role, name:label};
      if (role === "combobox") {
        info.options = [...el.options].slice(0, 32).filter(o => !o.matches(":disabled")).map(o => clean(o.label));
        info.selected = clean(el.selectedOptions[0]?.label);
      }
      if (role === "checkbox") info.checked = el.checked;
      if (role === "searchbox") info.filled = !!el.value;
      const form = el.form;
      if (form && !forms.has(form)) forms.set(form, searchForm(form));
      const fields = forms.get(form);
      const action = fields && [...fields].find(([, node]) => node === el)?.[0];
      // This state stays inside the JSHandle, never in view, logs or the model request.
      const state = fields && [...fields.values()].map(n => [n,n.value,n.checked]);
      controls.push({node:el, info, action, endpoint:action && form.action, query:fields?.get("fill"), state});
    }
  }
  return {
    links, controls,
    view: {
      text: lines.join(" ").slice(0, 4800),
      at_end: window.scrollY + innerHeight + 5 >= document.documentElement.scrollHeight,
      links: links.map(({title,url}) => ({title,url})),
      controls: controls.map(({info,action,endpoint}) => ({...info,action,endpoint}))
    }
  };
}
