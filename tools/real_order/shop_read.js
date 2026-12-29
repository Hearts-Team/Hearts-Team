// Aside, a new background tab on every read. No raw account, unrelated item or page text leaves it.
const cartUrl = "https://shopping.naver.com/cart";

async function accountOf(tab) {
  return tab.evaluate(async salt => {
    if (!["https://shopping.naver.com", "https://smartstore.naver.com", "https://brand.naver.com"].includes(location.origin)) return null;
    const addresses = document.querySelectorAll("a.gnb_mail_address");
    const name = document.querySelector("#gnb_name1");
    if (addresses.length !== 1 || !name?.getClientRects().length || !name.textContent.trim()) return null;
    const address = addresses[0].textContent.trim().toLowerCase();
    if (!/^[^\s*@]+@[^\s*@]+$/.test(address)) return null;
    const bytes = new TextEncoder().encode(`${salt}:${address}`);
    const hash = await crypto.subtle.digest("SHA-256", bytes);
    return [...new Uint8Array(hash)].map(n => n.toString(16).padStart(2, "0")).join("");
  }, request.salt);
}

async function readCart(expected) {
  const tab = await openTab(cartUrl);
  try {
    if (tab.url() !== cartUrl) return {status: "login"};
    await tab.waitForFunction(() => document.querySelector('a.gnb_mail_address')?.textContent.trim() &&
      !!document.querySelector('div[class*="cart--"] [class*="container--"]'), null, {timeout:5000}).catch(() => {});
    const account = await accountOf(tab);
    if (!account) return {status: "login"};
    if (expected && expected.account !== account) return {status: "changed"};
    const status = await tab.evaluate(item => {
      if (location.href !== "https://shopping.naver.com/cart") return "changed";
      const visible = e => e.getClientRects().length && e.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
      const root = document.querySelector('div[class*="cart--"] [class*="container--"]');
      if (!root || !visible(root) || document.querySelector('input[type="password"]')) return "unknown";
      const empty = [...root.querySelectorAll('[class*="no_result"] h2')].some(h =>
        visible(h) && h.innerText.trim() === "장바구니에 담긴 상품이 없습니다.");
      const links = [...root.querySelectorAll('a[href]')].filter(a => visible(a) && /\/products\/\d+\/?$/.test(a.pathname));
      if (!item) return empty && !links.length ? "empty" : "occupied";
      if (empty) return "unknown";
      // Require the product link and a single quantity inside the same cart row, not a badge,
      // a recommendation, a summary or the confirmation toast from the preceding page.
      const matches = new Set();
      for (const a of links) {
        if (!["https://brand.naver.com", "https://smartstore.naver.com"].includes(a.origin) ||
            !a.pathname.endsWith(`/products/${item.id}`)) continue;
        const row = a.closest('li, tr, [class*="product_item"], [class*="cart_item"]');
        if (!row || row.closest('[class*="recommend"], [class*="suggest"]') || !root.contains(row)) continue;
        const text = row.innerText.replace(/\s+/g, "");
        if (!text.includes(item.title.replace(/\s+/g, "")) || !/삭제/.test(text)) continue;
        const counts = [...row.querySelectorAll('input[type=number],button,span')].filter(visible)
          .map(e => (e.value || e.innerText).trim().match(/^(?:수량\s*)?(\d+)개$/)?.[1]).filter(Boolean);
        if (counts.length && counts.every(c => c === "1")) matches.add(row);
      }
      return matches.size === 1 ? "verified" : "unknown";
    }, expected);
    if (tab.url() !== cartUrl || await accountOf(tab) !== account) return {status:"changed"};
    return {status, account};
  } finally {
    await closeTab(tab);
  }
}

async function readBack() {
  const {status} = await readCart(request.item);
  return status === "verified" ? {status, item:request.item} : {status};
}
