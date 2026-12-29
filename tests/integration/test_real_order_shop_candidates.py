"""가상 검색 결과만 쓴다. 모든 요청을 메모리에서 답하고 네이버에 연결하지 않는다."""

import os
from pathlib import Path
from urllib.parse import quote

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_CHROMIUM_TESTS"), reason="needs the optional Chromium install"
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "tools/real_order/shop_candidates.js").read_text(encoding="utf-8")
QUERY = "바디워시"
SEARCH = "https://search.shopping.naver.com/ns/search?query="
STORE = "https://smartstore.naver.com/main/products/"
# 실제 evaluate처럼 함수는 소스로, 인자는 JSON으로만 넘긴다. page의 다른 기능을 쓰면 실패한다.
CALL = (
    "async query => {\n"
    + SCRIPT
    + """
  const page = {evaluate: async (fn, arg) =>
    (0, eval)(`(${fn})`)(JSON.parse(JSON.stringify(arg)))};
  return candidates(page, query);
}"""
)


def title(name=f"시험 {QUERY} 은은한향", amount="1L, 1개"):
    return f"{name}, {amount}"


def link(url):
    return f'<a href="{url}">보기</a>'


def price(text):
    return f'<div><span class="priceTag_price__test">{text}</span>원</div>'


def card(
    number=1001,
    text=None,
    cost="15,900",
    *,
    badge="공식우수셀러",
    links=None,
    prices=None,
    extra="",
    style="",
):
    links = link(f"{STORE}{number}?tracking=test") if links is None else links
    return f"""<div class="basicProductCard_basic_product_card__test" style="{style}">
      {links}<div>{badge}</div>
      <strong class="basicProductCard_product_card_title__test">{text or title()}</strong>
      {price(cost) if prices is None else prices}
      <a href="https://search.shopping.naver.com/inflow/outlink/url?url=test">시험 상점</a>
      {extra}</div>"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        yield chromium
        chromium.close()


@pytest.fixture
def collect(browser):
    context = browser.new_context()

    def read(*parts, query=QUERY, url=None):
        url = url or SEARCH + quote(query)
        html = "<!doctype html><meta charset=utf-8><main>" + "".join(parts) + "</main>"
        sent = []

        def answer(route):
            # 첫 요청만 검색 화면이다. 안쪽 프레임에는 빈 화면을 준다.
            body = "" if sent else html
            sent.append(route.request.url)
            route.fulfill(content_type="text/html; charset=utf-8", body=body)

        context.route("**/*", answer)
        page = context.new_page()
        page.goto(url)
        opened = page.url
        sent.clear()
        result = page.evaluate(CALL, query)
        # 읽기만 한다. 이동, 새 탭, 추가 요청이 없어야 한다.
        assert page.url == opened and context.pages == [page] and not sent
        return result

    yield read
    context.close()


def ids(result):
    return [item["id"] for item in result]


def test_returns_six_cheapest_with_stable_ties(collect):
    costs = ["15,900", "9,900", "1,234,000", "9,900", "900", "20,000", "12,000", "30,000"]
    result = collect(*(card(1001 + i, cost=cost) for i, cost in enumerate(costs)))
    assert result[0] == {"id": "1005", "title": title(), "price": 900}
    assert ids(result) == ["1005", "1002", "1004", "1007", "1001", "1006"]
    assert [item["price"] for item in result] == [900, 9900, 9900, 12000, 15900, 20000]


@pytest.mark.parametrize(
    "good",
    [
        card(badge="공식"),
        card(text=title("시험\n   바디  워시 은은한향")),
        card(text=title(amount="500ml, 1개, 라벤더")),
        card(text=title(f"[시험] {QUERY}(대용량)")),
        card(prices=f"<del>{price('29,900')}</del>" + price("15,900")),
        card(
            prices='<div style="text-decoration:line-through">'
            + price("29,900")
            + "</div>"
            + price("15,900")
        ),
        card(prices=price("15,900") + "<div>(100ml당 " + price("1,590") + ")</div>"),
        card(extra="<div>당일발송</div>"),
    ],
)
def test_accepts_a_single_official_item_at_its_selling_price(collect, good):
    result = collect(good)
    assert ids(result) == ["1001"]
    assert result[0]["price"] == 15900


@pytest.mark.parametrize(
    "bad",
    [
        # 광고, 판매자, 화면 상태
        card(extra="<div>광고</div>"),
        card(extra="<div>슈퍼적립 광고</div>"),
        card(extra=link("https://ader.naver.com/v1/test")),
        card(links=link("https://ader.naver.com/v1/test")),
        card(badge="시험 상점"),
        card(badge="비공식"),
        card(badge='<span style="display:none">공식</span>'),
        card(style="display:none"),
        card(style="opacity:0"),
        card(extra="<div>일시품절</div>"),
        card(extra=card(1002)),
        # 상품 이름과 수량
        *(
            card(text=text)
            for text in (
                title("시험 샴푸"),
                title(f"시험 {QUERY}용 타월"),
                title(f"시험퍼퓸{QUERY}"),
                title(f"시험 {QUERY} 리필"),
                title(f"시험 {QUERY} 1+1"),
                title(f"시험 {QUERY} １＋１"),
                title(f"시험 {QUERY} 본품+파우치"),
                title(f"시험 {QUERY} 선물세트"),
                title(f"시험 {QUERY} 기획"),
                title(f"시험 {QUERY} 사은품 증정"),
                title(f"시험 {QUERY} 3종 택1"),
                title(f"시험 {QUERY} 향 선택"),
                title(f"시험 {QUERY} 거치대"),
                title(f"시험 {QUERY} 추가상품"),
                title(f"시험 {QUERY} 리\u200b필"),
                title(amount="1L, 2개"),
                title(amount="1L, 11개"),
                title(amount="1L"),
                title(amount="1L, 1개입"),
                title(amount="1L, 3팩, 1개"),
                title(amount="1L x 2, 1개"),
                title(amount="1L*2, 1개"),
                title(amount="1개, 1L, 1개"),
                title(amount="1개, 1L"),
                title(amount="1개, 1L, 은은한향, 대용량"),
            )
        ),
        card(extra=f'<strong class="product_card_title__test">{title()}</strong>'),
        # 가격
        *(card(cost=cost) for cost in ("0", "", "무료", "-900", "15,90", "9,900~", "9,900 19,900")),
        card(prices=""),
        card(prices=price("15,900") + price("14,900")),
        card(prices=f"<del>{price('15,900')}</del>"),
        card(prices="<div>월 " + price("5,900") + "</div>"),
        card(prices='<span class="priceTag_price__test">9,900</span>원~'),
        card(prices='<span class="priceTag_price__test">159</span>원/10ml'),
        # 상품 주소
        *(
            card(links=link(url))
            for url in (
                "https://smartstore.naver.com.example.invalid/main/products/1001",
                "https://example.invalid/main/products/1001",
                "https://example.invalid/?next=https://smartstore.naver.com/main/products/1001",
                "https://smartstore.naver.com@example.invalid/main/products/1001",
                "https://user@smartstore.naver.com/main/products/1001",
                "https://smartstore.naver.com:8443/main/products/1001",
                "http://smartstore.naver.com/main/products/1001",
                "https://smartstore.naver.com/other/products/1001",
                "https://smartstore.naver.com/main/products/1001/review",
                "https://smartstore.naver.com/main/products/abc",
                "/main/products/1001",
                "javascript:alert(1)",
                "https://[",
            )
        ),
        card(links=""),
        card(links=link(STORE + "1001") + link(STORE + "1002")),
        card(links=link(STORE + "1001") + link("https://brand.naver.com/test/products/1002")),
    ],
)
def test_skips_only_the_unproven_card(collect, bad):
    assert ids(collect(bad, card(2001))) == ["2001"]


def test_same_product_is_listed_once_and_never_at_two_prices(collect):
    result = collect(card(1001), card(1002), card(1001), card(1002, cost="14,900"), card(1003))
    assert ids(result) == ["1001", "1003"]


@pytest.mark.parametrize(
    "url",
    [
        SEARCH.replace("naver.com", "naver.com.example.invalid") + quote(QUERY),
        SEARCH.replace("search.shopping", "shopping") + quote(QUERY),
        SEARCH.replace("naver.com/", "naver.com:8443/") + quote(QUERY),
        SEARCH.replace("/ns/search", "/ns/search/other") + quote(QUERY),
        SEARCH + quote("샴푸"),
        SEARCH + quote(QUERY + " 리필"),
        SEARCH + quote(QUERY) + "&query=" + quote("샴푸"),
        SEARCH.removesuffix("?query="),
    ],
)
def test_other_pages_and_other_searches_give_nothing(collect, url):
    assert collect(card(), url=url) == []


@pytest.mark.parametrize(
    "challenge",
    [
        '<div class="ncaptcha">확인</div>',
        '<iframe src="https://example.invalid/captcha"></iframe>',
        "<p>쇼핑 서비스 접속이 일시적으로 제한되었습니다.</p>",
        "<p>자동 입력 방지 문자를 입력해 주세요.</p>",
    ],
)
def test_challenge_blocks_the_results_behind_it(collect, challenge):
    assert collect(challenge, card()) == []


def test_unused_challenge_container_does_not_block(collect):
    assert ids(collect('<div id="captcha" hidden>확인</div>', card())) == ["1001"]


def test_query_is_literal_text_with_flexible_spaces(collect):
    result = collect(
        card(1001, title("시험 a.c 주방 세제")),
        card(1002, title("시험 abc 주방세제")),
        card(1003, title("시험 a.c 주방")),
        query=" A.C  주방세제 ",
    )
    assert ids(result) == ["1001"]


@pytest.mark.parametrize("query", ["", "  "])
def test_empty_query_gives_nothing(collect, query):
    assert collect(card(), query=query) == []
