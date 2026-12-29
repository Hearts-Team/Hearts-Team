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
    await tab.waitForFunction(() => {
      const root = document.querySelector('div[class*="cart--"] [class*="container--"]');
      return !!document.querySelector('a.gnb_mail_address')?.textContent.trim() &&
        !!root?.querySelector('[class*="no_result"] h2, [class*="product_item--"] input[type=number]');
    }, null, {timeout:5000}).catch(() => {});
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
      const rows = root.querySelectorAll('div[class*="store_card--"] div[class*="product--"]');
      if (!item) {
        const occupied = rows.length || root.querySelector('input[type=number], button[class*="link_product--"]') ||
          [...root.querySelectorAll('a[href]')].some(a => visible(a) && /\/products\/\d+\/?$/.test(a.pathname));
        return empty && !occupied ? "empty" : "occupied";
      }
      // The product link is a button. Its channel product number identifies the item, not the
      // button for favorites, the cart badge, a recommendation or a count in the order summary.
      if (empty || rows.length !== 1) return "unknown";
      const row = rows[0];
      if (!visible(row) || row.closest('[class*="recommend"], [class*="suggest"]')) return "unknown";
      const only = selector => {
        const nodes = row.querySelectorAll(selector);
        return nodes.length === 1 && visible(nodes[0]) ? nodes[0] : null;
      };
      const product = only('button[class*="link_product--"][data-shp-contents-type="chnl_prod_no"]');
      const title = only('div[class*="title--"]');
      const line = only('div[class*="product_item--"]');
      const quantity = only('input[type=number]');
      const price = only('em[class*="price--"]');
      if (product?.getAttribute('data-shp-contents-id') !== item.id || !title || !line ||
          !quantity || !line.contains(quantity) || quantity.value !== "1" ||
          !price || !line.contains(price) || price.innerText.replace(/\s/g, "") !== `${item.price.toLocaleString("ko-KR")}원`) return "unknown";
      // Exclude the Npay membership badge nested beside the name.
      const name = [...title.childNodes].filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join("");
      return name.replace(/\s+/g, " ").trim() === item.title ? "verified" : "unknown";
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
