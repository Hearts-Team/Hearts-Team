"""네이버 주문 화면을 읽고 이동해도 되는지 판단하는 규칙. 브라우저를 직접 다루지 않는다.

화면 구조를 추측해 채우지 않는다. 근거가 없거나 둘 이상이면 멈춘다.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

ENTRY = "https://pay.naver.com/pc/history"
# 로그인 화면이 돌아갈 주소로 주는 평문 주소. 이 주소 하나만 요청하기 전에 ENTRY로 바꾼다.
CLEARTEXT_ENTRY = "http://pay.naver.com/pc/history"
# 네이버 고객센터가 안내하는 결제내역 주소. 사용자의 탭에서 이 주소 그대로만 연다.
MOBILE_HISTORY = "https://new-m.pay.naver.com/pcpay?page=1"
SIGN_IN = "nid.naver.com"
ORDER_HOSTS = frozenset({"pay.naver.com", "order.pay.naver.com", "orders.pay.naver.com"})
STATIC_DOMAINS = ("naver.net", "pstatic.net")  # naver.com의 로그인 쿠키가 가지 않는다.

# 탐색 중에 눌러도 되는 링크의 전체 주소. {order}에는 선택한 주문의 번호만 들어간다.
# 로그인한 실제 화면에서 조회용임을 확인한 주소만 넣는다. 아직 확인한 주소가 없어 비어 있으며,
# 그동안 반품 링크는 열지 않고 멈춘다.
RETURN_LINKS: tuple[str, ...] = ()

STATUSES = (
    "입금대기",
    "결제대기중",
    "결제완료",
    "주문완료",
    "주문확인",
    "상품준비중",
    "배송준비",
    "배송준비중",
    "발송완료",
    "배송시작",
    "배송중",
    "배송완료",
    "구매확정",
    "구매확정완료",
    "취소요청",
    "취소처리중",
    "취소완료",
    "반품요청",
    "반품접수",
    "반품수거중",
    "반품처리중",
    "반품완료",
    "교환요청",
    "교환처리중",
    "교환완료",
    "환불완료",
)

# 읽기만 한다. 다른 사이트로 이동한 순간에는 아무 내용도 돌려주지 않는다.
SNAPSHOT = r"""([hosts, statuses]) => {
  if (location.protocol !== "https:" || !hosts.includes(location.hostname) || !document.body)
    return null;
  const clean = s => (s || "").replace(/\s+/g, " ").trim();
  const squeeze = s => (s || "").replace(/\s+/g, "");
  const seen = el => !el.closest("[hidden],[inert],[aria-hidden=true]") &&
    el.getClientRects().length > 0 &&
    el.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const find = (root, selector) => [...root.querySelectorAll(selector)].filter(seen);
  const anchor = el => el instanceof HTMLAnchorElement;

  const NAMED = '[class*="product" i][class*="name" i],[class*="goods" i][class*="name" i]';
  const products = root => {
    const linked = find(root, "a[href]")
      .filter(a => anchor(a) && /\/(products?|goods)\/\d+/.test(a.pathname))
      .map(a => ({key: a.origin + a.pathname, text: clean(a.innerText)}));
    if (linked.some(p => p.text)) return linked;
    return find(root, NAMED).filter(el => !el.querySelector(NAMED))
      .map(el => ({key: clean(el.innerText), text: clean(el.innerText)})).filter(p => p.text);
  };

  // "구매확정" 같은 버튼 이름은 현재 상태가 아니다.
  const cards = new Map();
  for (const el of document.body.querySelectorAll("*")) {
    if (el.textContent.length > 40 || !statuses.includes(squeeze(el.textContent)) ||
        el.closest("button,input,select,label,[role=button],[role=tab]") || !seen(el)) continue;
    // 상품 카드 전체를 감싼 링크는 버튼이 아니다.
    const wrapper = el.closest("a");
    if (wrapper && squeeze(wrapper.textContent).length <= 40) continue;
    let node = el.parentElement;
    while (node && node !== document.body && !products(node).length) node = node.parentElement;
    if (!node || node === document.body) continue;
    if (!cards.has(node)) cards.set(node, []);
    cards.get(node).push({
      text: squeeze(el.textContent),
      current: !!el.closest("[aria-current]:not([aria-current=false])"),
    });
  }

  const missing = el => {
    const scope = el.form || el.closest("main,[role=main]") || document.body;
    const fields = [...scope.querySelectorAll("input,select,textarea")].filter(f => !f.disabled);
    const groups = new Map();
    for (const f of fields)
      if (f.type === "radio") groups.set(f.name, groups.get(f.name) || f.checked);
    return [...groups.values()].includes(false) || fields.some(f =>
      (f instanceof HTMLSelectElement && !f.value) || (f.willValidate && !f.validity.valid));
  };

  // 누르면 그 주소를 여는 것이 전부인 링크. 나머지는 효과를 모르는 버튼으로 다룬다.
  const plain = el => anchor(el) && el.protocol === "https:" &&
    !el.getAttribute("href").trim().startsWith("#") &&
    !el.hasAttribute("download") && !el.hasAttribute("ping") &&
    ["", "link"].includes(el.getAttribute("role") || "") &&
    ["", "_self"].includes(
      (el.target || document.querySelector("base[target]")?.target || "").toLowerCase()) &&
    !el.onclick && !el.closest("[onclick]");

  // POST로 보낼 곳을 직접 밝힌 제출 버튼만 주소를 돌려준다.
  const effect = el => {
    if (el.type !== "submit" || !el.form) return "";
    const read = name => el.getAttribute("form" + name) ?? el.form.getAttribute(name) ?? "";
    if (read("method").toLowerCase() !== "post" || !read("action").trim()) return "";
    try { return new URL(read("action"), document.baseURI).href; } catch { return ""; }
  };

  const links = [], controls = [];
  const CLICKABLE = "a,button,input[type=submit],input[type=button],[role=button]";
  for (const el of find(document.body, CLICKABLE)) {
    const text = clean(el.innerText || el.value || el.getAttribute("aria-label")).slice(0, 80);
    if (!text) continue;
    const disabled = el.matches(":disabled") || !!el.closest("[aria-disabled=true]");
    if (!disabled && plain(el)) {
      links.push({text, url: el.href});
      continue;
    }
    controls.push({text, disabled, missing: missing(el), effect: effect(el)});
  }

  const names = [...document.querySelectorAll("header *,#header *,#gnb *")]
    .map(el => clean(el.textContent)).filter(text => /^\S.{0,29}님$/.test(text));
  const name = clean(document.querySelector("#gnb_name1,.gnb_name")?.textContent) ||
    (new Set(names).size === 1 ? names[0] : "");
  return {
    url: location.href,
    text: document.body.innerText,
    cards: [...cards].map(([node, found]) => ({
      statuses: found,
      products: products(node),
      stores: find(node, "a[href]").filter(a => anchor(a) &&
        ["smartstore.naver.com", "brand.naver.com"].includes(a.hostname) &&
        /^\/[^/]+\/?$/.test(a.pathname)).map(a => clean(a.innerText)).filter(Boolean),
    })),
    account: {
      mail: clean(document.querySelector(".gnb_mail_address")?.textContent),
      name: name.replace(/\s*님$/, ""),
    },
    headings: [document.title,
      ...find(document.body, "h1,h2,h3,h4,[role=heading]").map(el => el.innerText)].map(squeeze),
    alerts: find(document.body,
      "dialog[open],[role=alert],[role=dialog],[role=alertdialog],[aria-modal=true]")
      .map(el => clean(el.innerText)),
    links, controls,
  };
}"""

# 누르기 직전에 같은 주소의 보이는 링크를 다시 찾는다. 둘 이상이면 고르지 않는다.
ANCHOR = r"""url => {
  const found = [...document.querySelectorAll("a[href]")].filter(el =>
    el.href === url && el.getClientRects().length > 0 &&
    el.checkVisibility({opacityProperty: true, visibilityProperty: true}));
  return found.length === 1 ? found[0] : null;
}"""


class Stopped(RuntimeError):
    """사용자에게 그대로 보여도 되는 중단 이유. 화면 원문을 넣지 않는다."""


class SignInNeeded(Stopped):
    def __init__(self):
        super().__init__("PC 브라우저에서 네이버 로그인을 마친 뒤 다시 확인해 주세요.")


class OrderChanged(Stopped):
    """처음 확인한 계정이나 주문이 아니다. 같은 실행에서 다시 시도하지 않는다."""

    def __init__(self, message: str = "처음 확인한 주문과 내용이나 상태가 달라졌어요."):
        super().__init__(message)


@dataclass(frozen=True)
class Order:
    product: str
    seller: str
    ordered_on: str
    status: str


@dataclass(frozen=True, repr=False)
class Screen:
    url: str
    text: str
    cards: list[dict]
    account: dict[str, str]
    headings: list[str]
    alerts: list[str]
    links: list[dict]
    controls: list[dict]


@dataclass(frozen=True, repr=False)
class Selection:
    """이번 실행에서만 메모리에 두는 선택 대상. 번호는 밖으로 내보내지 않는다."""

    url: str
    number: str
    items: frozenset[str]
    order: Order
    account: dict[str, str]
    session: bytes


@dataclass(frozen=True, repr=False)
class Assessment:
    kind: str  # navigate, final, input, unavailable
    actions: tuple[tuple[str, str], ...] = ()


# 주소


def host(url: str) -> str:
    """정상적인 HTTPS 주소의 호스트. 그 밖에는 빈 문자열이다."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443):
        return ""
    return parts.hostname or ""


def within(name: str, domains: Collection[str]) -> bool:
    return any(name == domain or name.endswith("." + domain) for domain in domains)


def key(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.hostname or "", parts.path or "/", parts.query, ""))


# GET이어도 상태를 바꿀 수 있는 이름이면 사용자의 탭에서도 보내지 않는다.
# 이 목록에 없다고 안전한 것은 아니다. 탐색할 링크는 approved_links로만 정한다.
WRITE = re.compile(
    r"submit|cancel|confirm|complete|delete|remove|withdraw|approve|execute|process|checkout"
    r"|decision|save|insert|update|logout"
)


def readable(url: str) -> bool:
    if url == MOBILE_HISTORY:
        return True
    if host(url) not in ORDER_HOSTS:
        return False
    parts = urlsplit(url)
    return not WRITE.search(unquote(parts.path).lower()) and not any(
        WRITE.fullmatch(word.lower())
        for pair in parse_qsl(parts.query, keep_blank_values=True)
        for word in pair
    )


def order_numbers(url: str) -> set[str]:
    # 13자리 밀리초 시각은 주문 번호로 보지 않는다.
    parts = urlsplit(url)
    return set(re.findall(r"(?<!\d)\d{14,20}(?!\d)", unquote(f"{parts.path}?{parts.query}")))


def approved_links(selection: Selection) -> set[str]:
    """선택한 주문에 묶인 조회용 주소. 경로, 쿼리, 조각까지 모두 같아야 한다."""
    return {
        link.format(order=number)
        for link in RETURN_LINKS
        for number in selection.items | {selection.number}
    }


# 주문 읽기

NUMBER = re.compile(r"(?<!상품)(?<!상품 )주문 ?번호\s*[:：]?\s*(\d{14,20})(?!\d)")
ITEM = re.compile(r"상품 ?주문 ?번호\s*[:：]?\s*(\d{14,20})(?!\d)")
ORDERED = re.compile(
    r"주문 ?(?:일시|일자|날짜|일)\s*[:：]?\s*"
    r"(20\d\d)\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})(?!\d)"
)
SELLER = re.compile(r"(?:판매자|판매처|스토어)(?:명)?(?:\s*[:：]\s*|\s+|$)(.*)")
NOT_SELLER = re.compile(r"정보|문의|연락|톡톡|전화|보기|바로가기")


def squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _only(values: Collection[str], name: str) -> str:
    if len(values) != 1:
        reason = "여러 개라 하나로 정하지 못했어요" if values else "찾지 못했어요"
        raise Stopped(f"주문 상세에서 {name} 항목을 {reason}.")
    return next(iter(values))


def _sellers(text: str) -> set[str]:
    lines = [line.strip() for line in re.split(r"[\n\t]+", text) if line.strip()]
    found = set()
    for index, line in enumerate(lines):
        if match := SELLER.fullmatch(line):
            value = match[1].strip() or (lines[index + 1] if index + 1 < len(lines) else "")
            if value and len(value) <= 60 and not NOT_SELLER.search(value):
                found.add(value)
    return found


def read_order(screen: Screen) -> tuple[str, frozenset[str], Order]:
    """한 건의 주문 상세에서만 값을 읽는다. 목록과 여러 상품은 거절한다."""
    numbers = set(NUMBER.findall(screen.text))
    items = frozenset(ITEM.findall(screen.text))
    linked = order_numbers(screen.url)
    if not linked or not linked <= numbers | items:
        raise Stopped("PC 브라우저에서 확인할 주문의 상세 화면을 열어 주세요.")
    number = _only(numbers, "주문 번호")
    if len(screen.cards) > 1 or len(items) > 1:
        raise Stopped("상품이 여러 건이에요. 한 상품만 있는 주문 상세를 열어 주세요.")
    if not screen.cards:
        raise Stopped("주문 상세에서 상품과 현재 상태를 함께 찾지 못했어요.")
    card = screen.cards[0]

    products: dict[str, str] = {}
    for item in card["products"]:
        products[item["key"]] = max(products.get(item["key"], ""), item["text"], key=len)
    product = products[_only(products, "상품")]
    current = {s["text"] for s in card["statuses"] if s["current"]}
    status = _only(current or {s["text"] for s in card["statuses"]}, "주문 상태")
    seller = _only(set(card["stores"]) or _sellers(screen.text), "판매자")
    days = set()
    for year, month, day in ORDERED.findall(screen.text):
        try:
            days.add(date(int(year), int(month), int(day)).isoformat())
        except ValueError:
            continue
    ordered_on = _only(days, "주문일")
    return number, items, Order(product[:200], seller[:100], ordered_on, status)


def same_account(
    expected: dict[str, str], session: bytes, shown: dict[str, str], current: bytes
) -> bool:
    """같은 로그인이어야 한다. 표시 이름은 겹칠 수 있어 다를 때 거절하는 데만 쓴다."""
    return session == current and not any(
        expected[name] and shown.get(name) and expected[name] != shown[name] for name in expected
    )


def require_same(screen: Screen, selection: Selection) -> None:
    known = selection.items | {selection.number}
    numbers = set(NUMBER.findall(screen.text))
    linked = order_numbers(screen.url)
    items = set(ITEM.findall(screen.text))
    if numbers - {selection.number} or items - selection.items or linked - known:
        raise Stopped("선택한 주문과 다른 주문 화면이라 멈췄어요.")
    if not (numbers or linked) or squeeze(selection.order.product) not in squeeze(screen.text):
        raise Stopped("선택한 주문의 화면인지 확인하지 못해 멈췄어요.")


# 반품 화면

RETURN = "반품 절차 보기"
ACTIONS = {
    RETURN: re.compile(r"반품(?:신청|요청)?(?:하기)?|반품절차(?:보기|확인)?"),
    "교환·반품 절차 보기": re.compile(r"(?:교환반품|반품교환)(?:신청|요청)?(?:하기)?"),
    "주문 상세 보기": re.compile(r"주문상세(?:정보)?(?:보기)?"),
}
SUBMIT = re.compile(r"(?:반품|교환반품|반품교환)?(?:신청|접수|요청)(?:하기|완료)?")
UNAVAILABLE = re.compile(
    r"반품[^.\n]{0,20}(?:기간|기한)[^.\n]{0,12}(?:지났|지나|경과|종료|만료|끝났)"
    r"|반품[^.\n]{0,16}(?:할 수 없|불가)"
)


def action_name(text: str) -> str | None:
    label = re.sub(r"[\s/·ㆍ,]+", "", text)
    return next((name for name, pattern in ACTIONS.items() if pattern.fullmatch(label)), None)


def _final(screen: Screen, selection: Selection) -> str | None:
    """확인한 주소에 신청 내용과 제출할 곳이 드러난 버튼이 함께 있어야 마지막으로 본다."""
    text = squeeze(screen.text)
    if (
        key(screen.url) not in approved_links(selection)
        or not any(re.search(r"반품(?:신청|접수|요청)", title) for title in screen.headings)
        or "사유" not in text
        or not re.search(r"환불|수거|회수", text)
    ):
        return None
    submits = [c for c in screen.controls if SUBMIT.fullmatch(re.sub(r"[\s/·ㆍ,]+", "", c["text"]))]
    if not submits:
        return None
    if len(submits) != 1 or host(submits[0]["effect"]) not in ORDER_HOSTS:
        raise Stopped("제출 버튼이 무엇을 보내는지 확인하지 못해 마지막 화면으로 보지 않았어요.")
    return "input" if submits[0]["disabled"] or submits[0]["missing"] else "final"


def assess(screen: Screen, selection: Selection, visited: Collection[str]) -> Assessment:
    require_same(screen, selection)
    if any(UNAVAILABLE.search(alert) for alert in screen.alerts):
        return Assessment("unavailable")
    if kind := _final(screen, selection):
        return Assessment(kind)

    targets: dict[str, set[str]] = {}
    for link in screen.links:
        name = action_name(link["text"])
        if name and key(link["url"]) not in visited:
            targets.setdefault(name, set()).add(link["url"])
    # 이름은 같은데 갈 곳이 다르면 고를 근거가 없다.
    approved = approved_links(selection)
    actions = tuple(
        (name, next(iter(urls)))
        for name, urls in targets.items()
        if len(urls) == 1 and urls <= approved
    )
    linked = [urls for name, urls in targets.items() if "반품" in name]
    returns = [c for c in screen.controls if "반품" in (action_name(c["text"]) or "")]
    if returns and not linked and all(c["disabled"] for c in returns):
        return Assessment("unavailable")
    if actions:
        return Assessment("navigate", actions)
    if any(len(urls) > 1 for urls in linked):
        raise Stopped("이름이 같은 링크가 서로 다른 곳을 가리켜 누르지 않았어요.")
    if linked:
        raise Stopped("반품 링크가 이 주문의 조회용 주소인지 확인하지 못해 누르지 않았어요.")
    if UNAVAILABLE.search(screen.text):
        return Assessment("unavailable")
    if returns:
        raise Stopped("반품 버튼이 조회인지 접수인지 확인할 수 없어 누르지 않았어요.")
    raise Stopped("안전하게 열 수 있는 반품 화면을 찾지 못했어요.")
