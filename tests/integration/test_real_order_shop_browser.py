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
  const delayed = document.querySelector('[data-deferred]');
  if (delayed) requestAnimationFrame(() => {delayed.hidden = false});
  document.addEventListener('click', e => {e.preventDefault(); clicks.push(e.target.innerText)});
  const tab = {
    evaluate:(fn,arg) => fn(arg),
    locator(selector){
      return {filter:({hasText}) => ({first: () => {
        const target = [...document.querySelectorAll(selector)].find(b => hasText.test(b.innerText));
        return {isVisible:()=>!!target, evaluate:(fn,arg)=>fn(target,arg), click:()=>target.click()};
      }})};
    },
    async waitForFunction(fn,arg) {
      if (!fn(arg)) await new Promise(resolve => requestAnimationFrame(resolve));
      if (!fn(arg)) throw new Error('not visible');
    }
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


def test_wait_for_cart_control_rendered_after_product_info(page):
    delayed = PRODUCT.replace("data-shp-area", "hidden data-deferred data-shp-area")
    assert act(page, delayed) == ["sent", ["장바구니"]]


@pytest.mark.parametrize(
    "html",
    [
        PRODUCT.replace("data-shp-area", "hidden data-shp-area"),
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


ROW = f"""<div class="store_card--test"><div class="product--test">
<div class="title--test"><span>Npay</span>{TITLE}</div>
<button class="btn_zzim--test" data-shp-contents-id="1001">찜</button>
<button class="link_product--test" data-shp-contents-type="chnl_prod_no"
        data-shp-contents-id="1001">상품 보기</button>
<div class="product_item--test">
<input type=number value=1><em class="price--test">9,900원</em>
</div></div></div>"""
EMPTY = '<div class="no_result"><h2>장바구니에 담긴 상품이 없습니다.</h2></div>'


def read_cart(page, content, *, user=USER, verify=False):
    page.goto(CART)
    page.set_content(
        user + f'<div class="cart--test"><div class="container--test">{content}</div></div>'
    )
    return page.evaluate(
        """async ({title,verify}) => {
          const request = {salt:'test'};
          const tab = {url:()=>location.href, evaluate:(fn,arg)=>fn(arg), waitForFunction:async()=>true};
          const openTab = async()=>tab, closeTab = async()=>{};
        """
        + SCRIPT
        + """
          const expected = {account:await accountOf(tab),id:'1001',price:9900,title};
          return (await readCart(verify ? expected : null)).status;
        }""",
        dict(title=TITLE, verify=verify),
    )


def test_cart_login_is_not_inferred_from_an_empty_badge(page):
    assert read_cart(page, EMPTY, user="") == "login"
    assert read_cart(page, EMPTY) == "empty"
    assert read_cart(page, EMPTY.replace("장바구니에 담긴 상품이 없습니다.", "0")) != "empty"
    assert read_cart(page, EMPTY + f'<a href="{STORE}">상품</a>') != "empty"
    assert read_cart(page, EMPTY + ROW) == "occupied"


def test_new_cart_has_exactly_the_selected_product_and_price(page):
    assert read_cart(page, ROW) == "occupied"
    assert read_cart(page, ROW, verify=True) == "verified"


@pytest.mark.parametrize(
    "content",
    [
        EMPTY,
        EMPTY + ROW,
        ROW + ROW,
        ROW.replace("chnl_prod_no", "mylist"),
        ROW.replace('id="1001">상품 보기', 'id="1002">상품 보기'),
        ROW.replace(TITLE, TITLE + " 리필"),
        ROW.replace("9,900원", "19,900원"),
        ROW.replace("value=1", "value=11") + "<span>1개</span>",
        ROW.replace("value=1", "value=1 hidden"),
        ROW.replace("value=1", "value=1><input type=number value=1"),
        ROW.replace("product_item--test", "summary--test"),
        '<div class="recommend">' + ROW + "</div>",
    ],
)
def test_badges_and_partial_or_ambiguous_cart_rows_are_not_proof(page, content):
    assert read_cart(page, content, verify=True) == "unknown"
