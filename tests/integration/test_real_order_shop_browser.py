"""격리한 Chromium에서 상품 상세, 담기, 새 장바구니의 경계를 확인한다."""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_CHROMIUM_TESTS"), reason="needs the optional Chromium install"
)
ROOT = Path(__file__).resolve().parents[2] / "tools/real_order"
SCRIPT = "\n".join((ROOT / name).read_text() for name in ("shop_read.js", "shop_browser.js"))
STORE = "https://brand.naver.com/synthetic/products/1001"
CART = "https://shopping.naver.com/cart"
TITLE = "가상 바디워시 500ml"
USER = '<a class="gnb_mail_address">test@example.invalid</a><b id="gnb_name1">시험</b>'
PRODUCT = f"""<main><h3>{TITLE}</h3><section><input type=number value=1>
총 1개 총 금액 9,900원
<button>구매하기</button><button>선물하기</button><button>톡톡문의</button>
<button data-shp-area-id="cart" data-shp-contents-id="1001">장바구니</button>
</section></main>"""


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        context = chromium.new_context()
        context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body>"))
        yield context.new_page()
        chromium.close()


# Only the browser adapter is replaced. Inspect every click, including any attempt to buy or contact.
ACTION = (
    """async ({permitted,cart,price,title}) => {
  const request = {stage:'add',salt:'test',query:'바디워시',permit:'k'.repeat(43)};
  const clicks = [];
  document.addEventListener('click', e => {e.preventDefault(); clicks.push(e.target.innerText)});
  const tab = {
    evaluate:(fn,arg) => fn(arg),
    locator(selector){
      return {filter:({hasText}) => ({first: () => {
        const target = [...document.querySelectorAll(selector)].find(b => hasText.test(b.innerText));
        return {isVisible:()=>!!target, evaluate:(fn,arg)=>fn(target,arg), click:()=>target.click()};
      }})};
    },
    waitForFunction:async()=>true
  };
  const openTab = async () => tab, closeTab = async () => {};
  const fetch = async () => ({status:permitted?204:403});
"""
    + SCRIPT
    + """
  const account = await accountOf(tab);
  request.item = {account,id:'1001',title,price};
  readCart = async () => ({status:cart,account});
  const result = await shop();
  return [result.status,clicks];
}"""
)


def act(page, html=PRODUCT, *, url=STORE, permitted=True, cart="empty", price=9900, title=TITLE):
    page.goto(url)
    page.set_content(USER + html)
    return page.evaluate(ACTION, dict(permitted=permitted, cart=cart, price=price, title=title))


def test_only_one_action_even_next_to_order_and_contact(page):
    assert act(page) == ["sent", ["장바구니"]]
    assert act(page, permitted=False) == ["stopped", []]
    assert act(page, cart="occupied") == ["changed", []]
    assert act(page, price=8900) == ["changed", []]
    assert act(page, title="가상 바디워시 새 상품") == ["changed", []]
    assert act(page, url=STORE.replace("1001", "1002")) == ["changed", []]
    assert act(page, url=STORE.replace("naver.com", "naver.com.example.invalid")) == ["changed", []]


@pytest.mark.parametrize(
    "html",
    [
        PRODUCT.replace("value=1", "value=2"),
        PRODUCT.replace("총 1개", "총 11개"),
        PRODUCT.replace("장바구니", "장바구니 구매하기"),
        PRODUCT.replace('"cart"', '"order"'),
        PRODUCT.replace('"1001"', '"1002"'),
        PRODUCT.replace("장바구니", "<a href='/order'>장바구니</a>"),
        PRODUCT.replace("data-shp-area", "disabled data-shp-area"),
        PRODUCT.replace("data-shp-area", "formaction='/pay' data-shp-area"),
        PRODUCT.replace("data-shp-area", "aria-label='바로 결제' data-shp-area"),
        PRODUCT.replace("<section>", "<section><select><option>선택</option></select>"),
        PRODUCT.replace(TITLE, TITLE + " 1+1"),
        PRODUCT.replace(TITLE, "가상 샴푸"),
        "<form action='/pay'>" + PRODUCT + "</form>",
        PRODUCT + PRODUCT,
    ],
)
def test_a_different_or_ambiguous_product_never_sends_a_click(page, html):
    assert act(page, html) == ["changed", []]


def test_cart_login_is_not_inferred_from_an_empty_badge(page):
    page.goto(CART)

    def read(html):
        page.set_content(html)
        return page.evaluate(
            "async () => {const request={salt:'test'};const openTab=async()=>({url:()=>location.href,evaluate:(fn,arg)=>fn(arg),waitForFunction:async()=>true}),closeTab=async()=>{};"
            + SCRIPT
            + "\nreturn (await readCart(null)).status;}"
        )

    empty = '<div class="cart--test"><div class="container--test"><div class="no_result"><h2>장바구니에 담긴 상품이 없습니다.</h2></div></div></div>'
    assert read(empty) == "login"
    assert read(USER + empty) == "empty"
    assert read(USER + empty.replace("장바구니에 담긴 상품이 없습니다.", "0")) != "empty"
    assert read(USER + empty.replace("<h2>", f'<a href="{STORE}">상품</a><h2>')) != "empty"
