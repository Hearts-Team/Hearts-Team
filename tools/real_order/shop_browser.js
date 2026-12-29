// The browser is a local tool. Product choice uses the current search cards, not a recorded SKU.
async function detail(tab, offer) {
  const info = await tab.evaluate(({id, query, price}) => {
    if (!["https://brand.naver.com", "https://smartstore.naver.com"].includes(location.origin) ||
        !/^\/[\w.-]+\/products\/\d+$/.test(location.pathname) || !location.pathname.endsWith(`/products/${id}`)) return null;
    const visible = e => e.getClientRects().length && e.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
    const headings = [...document.querySelectorAll("h3")].filter(visible);
    if (headings.length !== 1) return null;
    const header = headings[0];
    const title = header.innerText.replace(/\s+/g, " ").trim();
    const compact = title.normalize("NFKC").replace(/\s/g, "");
    if (!compact.includes(query) || title.length > 200 || /[\p{Cc}\p{Cf}@]|https?:|\d{9}/u.test(title) ||
        /[+×*]|[xX]\d|\d{2,}개|[02-9]개|\d+(종|팩|입|세트|병|통)|세트|기획|묶음|택\d|모음|옵션|선택|리필|증정|추가|사은품|정기|구독|대여|렌탈|샘플|중고/.test(compact)) return null;
    const selector = `button[data-shp-area-id="cart"][data-shp-contents-id="${id}"]`;
    // Bind the main product block; the floating duplicate lacks its own product heading.
    const button = document.querySelector(selector);
    if (!button || !visible(button) || button.disabled || button.form || button.closest('a,form,[inert]') ||
        button.hasAttribute('formaction') || button.hasAttribute('onclick') || button.getAttribute('aria-disabled') === 'true' ||
        button.querySelector('a,button,[role=button]') || button.innerText.trim() !== '장바구니' ||
        (button.getAttribute('aria-label') || '장바구니') !== '장바구니') return null;
    let controls = button.parentElement;
    while (controls && !controls.querySelector('input[type=number]')) controls = controls.parentElement;
    if (!controls || controls === document.body || !/총\s*1개/.test(controls.innerText)) return null;
    let block = controls;
    while (block && !block.contains(header)) block = block.parentElement;
    if (!block || block === document.body || block.querySelectorAll('button[data-shp-area-id=cart]').length !== 1 ||
        block.querySelector('select,[role=combobox],[aria-haspopup=listbox],input[type=checkbox]:checked') ||
        /정기\s*(배송|구독)|옵션\s*선택|필수\s*선택|원하는 상품을 선택|추가\s*상품|품절|판매\s*종료/.test(block.innerText)) return null;
    const inputs = block.querySelectorAll('input[type=number]');
    if (inputs.length !== 1 || !visible(inputs[0]) || inputs[0].value !== '1') return null;
    const amounts = [...controls.innerText.matchAll(/([\d,]+)\s*원/g)].map(m => Number(m[1].replaceAll(',', '')));
    if (!amounts.length || amounts.some(p => p !== price)) return null;
    return {id, title, price};
  }, {id: offer.id, query: request.query, price: offer.price});
  if (!info) return null;
  const account = await accountOf(tab);
  return account ? {...info, account} : null;
}

async function productTab(id) {
  if (!/^[1-9]\d{0,19}$/.test(id)) throw new Error("invalid product");
  const tab = await openTab(`https://smartstore.naver.com/main/products/${id}`);
  // Naver may insert a hidden cart button before the controls finish rendering.
  await tab.waitForFunction(id => {
    const button = document.querySelector(`button[data-shp-area-id="cart"][data-shp-contents-id="${id}"]`);
    return !!button && button.getClientRects().length > 0 &&
      button.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
      !!document.querySelector('a.gnb_mail_address')?.textContent.trim() &&
      !!document.querySelector('input[type=number]');
  }, id, {timeout:7000}).catch(() => {});
  return tab;
}

async function selectItem() {
  const before = await readCart(null);
  if (before.status !== "empty") return {status:before.status};
  const results = await openTab("https://search.shopping.naver.com/ns/search?query=" + encodeURIComponent(request.query));
  let offers;
  try {
    await results.waitForFunction(() => !!document.querySelector('strong[class*="product_card_title"]'),
      null, {timeout:5000}).catch(() => {});
    offers = await candidates(results, request.query);
  } finally {
    await closeTab(results);
  }
  if (!offers.length) return {status:"search"};
  for (const offer of offers.slice(0, 3)) {
    const tab = await productTab(offer.id);
    try {
      const item = await detail(tab, offer);
      if (!item) continue;
      if (before.account !== item.account) return {status:"changed"};
      return {status:"ready", item, count:offers.length};
    } finally {
      await closeTab(tab);
    }
  }
  return {status:"detail"};
}

async function addOnce() {
  const item = request.item;
  const tab = await productTab(item.id);
  try {
    const before = await readCart(null);
    if (before.status !== "empty" || before.account !== item.account) return {status:"changed"};
    const selector = `button[data-shp-area-id="cart"][data-shp-contents-id="${item.id}"]:not([disabled]):not([form]):not([formaction]):not([onclick])`;
    const target = tab.locator(selector).filter({hasText:/^\s*장바구니\s*$/}).first();
    if (!await target.isVisible()) return {status:"changed"};
    const current = await detail(tab, item);
    if (!current || current.account !== item.account || current.title !== item.title) return {status:"changed"};
    // A killed WSL process may leave a Windows REPL running. It cannot proceed on its own.
    const ready = await fetch("http://127.0.0.1:18082/cart-ready", {
      headers:{"X-Hearts-Cart":request.permit}, redirect:"error", cache:"no-store"
    });
    if (ready.status !== 204) return {status:"stopped"};
    const final = await detail(tab, item);
    if (!final || final.account !== item.account || final.title !== item.title) return {status:"changed"};
    if (!await target.evaluate((b, id) => ["https://smartstore.naver.com", "https://brand.naver.com"].includes(location.origin) &&
        location.pathname.endsWith(`/products/${id}`) && b === document.querySelector('button[data-shp-area-id=cart]') &&
        b.form === null && !b.disabled && b.innerText.trim() === "장바구니", item.id)) return {status:"changed"};
    await target.click({moveBeforeClick:false, delay:0, timeout:1500});
    // The originating tab may need to finish its request before it closes. A toast is not proof.
    await tab.waitForFunction(() => /장바구니.{0,22}(?:담겼|담았|추가되|추가됐|이동|넣었|보시겠)/.test(
      document.body.innerText.replace(/\s+/g, ' ')), null, {timeout:5000}).catch(() => {});
    return {status:"sent"};
  } finally {
    await closeTab(tab);
  }
}

async function shop() {
  if (request.stage === "select") return selectItem();
  if (request.stage === "add" && /^[\w-]{43}$/.test(request.permit)) return addOnce();
  return {status:"stopped"};
}
