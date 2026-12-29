// Included verbatim in an Aside script. Reads the open Naver Shopping results once and never
// navigates, clicks or returns links. Anything unproven is skipped; an unusable page gives [].
async function candidates(page, query) {
  // The callback is serialized into the page, so everything it needs lives inside it.
  return page.evaluate(requested => {
    const clean = text => text.replace(/\s+/g, " ").trim();
    const normal = text => clean(text.normalize("NFKC")).toLowerCase();
    const visible = element => {
      const {width, height} = element.getBoundingClientRect();
      return width > 0 && height > 0 &&
        element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    };

    const wanted = typeof requested === "string" ? normal(requested) : "";
    const searched = new URLSearchParams(location.search).getAll("query");
    if (!wanted || location.origin !== "https://search.shopping.naver.com" ||
        location.pathname !== "/ns/search" ||
        searched.length !== 1 || normal(searched[0]) !== wanted) return [];

    const captcha = '[id*="captcha" i], [class*="captcha" i], iframe[src*="captcha" i]';
    const refusal = /자동 ?입력 ?방지|로봇이 ?아닙니다|비정상적인 ?접근|(?:접속|이용)이 ?일시적으로 ?제한|보안 ?확인을 ?완료/;
    if ([...document.querySelectorAll(captcha)].some(visible) ||
        refusal.test(clean(document.body.innerText))) return [];

    // A whole word only: "바디워시" also matches "바디 워시", but not "바디워시용".
    const letters = [...wanted.replace(/ /g, "")]
      .map(letter => letter.replace(/[\\^$.*+?()[\]{}|/]/, "\\$&"));
    const category = new RegExp(
      `(?<![\\p{L}\\p{N}])${letters.join(" ?")}(?![\\p{L}\\p{N}])`, "gu");
    const bundle = /\+|[x×*] ?\d|\d ?(?:개(?!월)|입|팩|병|통|봉|박스|종|가지|(?:set|pack|ea|pcs?|p)(?![a-z]))|세트|셋트|묶음|기획|원플러스원|증정|사은품|리필|선택|골라|택 ?\d|옵션|랜덤|모음/u;
    const accessory = /추가|공병|거치대|디스펜서|홀더|케이스|부품|호환|교체|스티커|샘플|체험|중고|리퍼|대여|렌탈/;

    function singleItem(title) {
      if (title.length > 200 || /[\p{Cc}\p{Cf}]/u.test(title)) return false;
      // "1개" ends the title, or only one short label without digits follows it.
      const match = normal(title).match(/^(.*[ ,(])1 ?개\)?((?: ?, ?[^,\d]{1,20})?)$/u);
      if (!match) return false;
      const rest = match[1] + match[2];
      const other = rest.replace(category, " ");
      return other !== rest && !bundle.test(rest) && !accessory.test(other);
    }

    function productId(card) {
      const products = [];
      for (const link of card.querySelectorAll("a[href]")) {
        let url;
        try {
          url = new URL(link.getAttribute("href"), document.baseURI);
        } catch {
          return null;
        }
        if (url.hostname === "ader.naver.com") return null;
        if (/\/products\/\d+\/?$/.test(url.pathname)) products.push(url);
      }
      // A second product link, even on another store, leaves the item ambiguous.
      if (products.length !== 1) return null;
      const [url] = products;
      if (url.origin !== "https://smartstore.naver.com" || url.username || url.password) return null;
      return url.pathname.match(/^\/main\/products\/([1-9]\d{0,19})$/)?.[1] ?? null;
    }

    function sellingPrice(card) {
      const prices = [...card.querySelectorAll('span[class*="priceTag_price__"]')].filter(span => {
        if (!visible(span)) return false;
        // A line-through on an ancestor is drawn here too, but computed style does not inherit it.
        for (let node = span; node !== card; node = node.parentElement) {
          if (getComputedStyle(node).textDecorationLine.includes("line-through")) return false;
        }
        const before = document.createRange(), after = document.createRange();
        before.setStart(card, 0);
        before.setEndBefore(span);
        after.setStartAfter(span);
        after.setEnd(card, card.childNodes.length);
        // "100ml당 1,590원", "월 9,900원", "1,590원/100ml" and "9,900원~" are not one item's price.
        return !/[당월]\s*$/.test(before.toString()) && !/^\s*원?\s*[/~]/.test(after.toString());
      });
      if (prices.length !== 1) return null;
      const text = clean(prices[0].innerText);
      if (!/^[1-9]\d{0,2}(?:,\d{3})* ?원?$/.test(text)) return null;
      const price = Number(text.replace(/\D/g, ""));
      return Number.isSafeInteger(price) ? price : null;
    }

    const selector = 'div[class*="basicProductCard_basic_product_card__"]';
    const found = new Map();
    for (const card of document.querySelectorAll(selector)) {
      if (!visible(card) || card.querySelector(selector) ||
          card.parentElement.closest(selector)) continue;
      const lines = card.innerText.split("\n").map(clean);
      if (!lines.some(line => line === "공식우수셀러" || line === "공식") ||
          lines.some(line => /광고|스폰서|sponsored|^ad$|품절|판매 ?(?:종료|중지)/i.test(line))) continue;
      const titles = [...card.querySelectorAll('strong[class*="product_card_title"]')].filter(visible);
      if (titles.length !== 1) continue;
      const title = clean(titles[0].innerText);
      if (!singleItem(title)) continue;
      const id = productId(card), price = sellingPrice(card);
      if (!id || !price) continue;
      // The same product shown at two prices has no verified price.
      if (!found.has(id)) found.set(id, {id, title, price});
      else if (found.get(id)?.price !== price) found.set(id, null);
    }
    return [...found.values()].filter(Boolean).sort((a, b) => a.price - b.price).slice(0, 6);
  }, query);
}
