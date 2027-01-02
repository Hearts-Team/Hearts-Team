"""Ordinary site searches in real Chromium. Every page and every request stays local."""

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlsplit

import pytest

from app.interaction.computer_use.actions import NextStep, step_tool

pytestmark = pytest.mark.chromium

HOME = "https://www.example.invalid/"
SEARCH_HOST = "https://search.example.invalid/"
BOX = '<input type="search" name="q" aria-label="검색">'


@asynccontextmanager
async def site(html, answers=None):
    """Yield the worker, its first view and each request that left the browser."""
    from app.interaction.computer_use import worker

    sent = []

    async def serve(route):
        request = route.request
        sent.append((request.method, request.url))
        body = html if request.url == HOME else (answers or {}).get(request.url.split("?")[0])
        await route.fulfill(
            status=200 if body else 404,
            body=body or "없는 페이지",
            content_type="text/html; charset=utf-8",
            headers={"access-control-allow-origin": "*"},
        )

    async with worker.browser_driver() as pw:
        browser = await pw.chromium.launch()
        try:
            async with worker.session_context(browser, {}, None) as context:
                await context.route("**/*", serve)
                await context.route("**/*", worker.guard)
                page = await context.new_page()
                page.set_default_timeout(3500)
                session = worker.Browser(page)
                context.on("page", session.tabs.guard)
                view = await session.step({"action": "open", "url": HOME})
                assert view.get("state") == "ready", view.get("error")
                sent.clear()
                yield session, view, sent
        finally:
            await browser.close()


def offered(view, action):
    return [i for i, c in enumerate(view["controls"]) if c.get("action") == action]


async def search(session, view, term="ink"):
    """Fill the only offered box and send it the way the worker offers."""
    (index,) = offered(view, "fill")
    view = await session.step(
        {"action": "fill", "index": index, "value": term, "revision": view["revision"]}
    )
    assert view["state"] == "editing", view
    (action,) = [a for a in ("click", "enter") if offered(view, a)]
    (index,) = offered(view, action)
    return action, await session.step(
        {"action": action, "index": index, "revision": view["revision"]}
    )


def fields(url):
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


@pytest.mark.parametrize(
    "form, path, how, expected",
    [
        pytest.param(
            f"""<form action="/search">{BOX}<input type="hidden" name="scope" value="ALL">
            <button type="button" hidden>지우기</button><button>검색</button></form>""",
            "search",
            "click",
            {"q": "ink", "scope": "ALL"},
            id="hidden-input-and-button",
        ),
        pytest.param(
            f"""<form action="/search"><button type="button">통합검색</button>{BOX}
            {"".join(f'<button type="button" role="option" hidden>분류 {i}</button>' for i in range(9))}
            <label><input type="radio" name="kind" value="book" checked>도서</label>
            <label><input type="radio" name="kind" value="music">음반</label>
            <button>검색</button></form>""",
            "search",
            "click",
            {"q": "ink", "kind": "book"},
            id="many-elements",
        ),
        pytest.param(
            f'<form action="/search">{BOX}<input type="submit" value="Go"></form>',
            "search",
            "click",
            {"q": "ink"},
            id="button-labelled-by-value",
        ),
        pytest.param(
            """<form action="/w/index.php"><input type="hidden" name="title" value="특수:검색">
            <input type="text" name="SearchWord" title="위키 검색"><button>검색</button></form>""",
            "w/index.php",
            "click",
            {"title": "특수:검색", "SearchWord": "ink"},
            id="unusual-path-and-field-name",
        ),
        pytest.param(
            f'<form action="/find/all">{BOX}</form>',
            "find/all",
            "enter",
            {"q": "ink"},
            id="no-button",
        ),
    ],
)
def test_get_form_is_searched_with_the_values_of_the_page(form, path, how, expected):
    async def scenario():
        page = form + "<p>오늘의 상품</p>"
        async with site(page, {HOME + path: "<main>잉크 결과 3건</main>"}) as (s, view, sent):
            action, result = await search(s, view)
            assert action == how
            assert result["state"] == "ready" and result["text"] == "잉크 결과 3건"
            assert len(sent) == 1 and sent[0][0] == "GET" and fields(sent[0][1]) == expected

    asyncio.run(scenario())


LOOSE = """<input type="search" aria-label="검색" placeholder="검색어를 입력해 주세요"><p>추천 상품</p>
<script>
const box = document.querySelector("input");
box.onkeydown = e => { if (e.key === "Enter") go(encodeURIComponent(box.value)) };
function go(term) { %s }
</script>"""


@pytest.mark.parametrize("target", [HOME + "search", SEARCH_HOST + "search"])
def test_box_without_a_form_navigates_on_enter(target):
    async def scenario():
        html = LOOSE % f"location.href = '{target}?sword=' + term"
        async with site(html, {target: "<main>잉크 결과</main>"}) as (s, view, sent):
            action, result = await search(s, view, "blue ink")
            assert action == "enter"
            assert result["state"] == "ready" and result["text"] == "잉크 결과"
            assert [url for _, url in sent] == [target + "?sword=blue%20ink"]

    asyncio.run(scenario())


def test_results_loaded_in_place_are_confirmed_only_after_the_answer():
    async def scenario():
        html = (
            LOOSE
            % """document.querySelector("p").textContent = "최근 검색어";
            setTimeout(() => fetch("/api/items?keyword=" + term + "&page=1&sortType=4&isFirst=true").then(r => r.text())
              .then(t => document.querySelector("p").textContent = t), 400)"""
        )
        async with site(html, {HOME + "api/items": "잉크 결과 7건"}) as (s, view, sent):
            _, result = await search(s, view)
            assert result["state"] == "ready" and "잉크 결과 7건" in result["text"]
            assert len(sent) == 1

    asyncio.run(scenario())


def test_page_that_ignores_enter_is_not_a_result_and_is_not_sent_again():
    async def scenario():
        async with site(LOOSE % "") as (s, view, sent):
            _, result = await search(s, view)
            assert result["state"] == "loading" and not result["text"]
            assert not offered(result, "enter") and not offered(result, "click")
            assert not sent

    asyncio.run(scenario())


def test_typing_is_not_passed_on_before_the_search_is_sent():
    async def scenario():
        html = (
            LOOSE % "location.href = '/search?q=' + term"
            + """<script>box.oninput = () => {
              fetch("https://ads.invalid/suggest?q=" + box.value);
              fetch("/suggest?q=" + box.value);
              fetch("/search?q=" + box.value + "&page=1");
              new Image().src = "https://ads.invalid/p.gif?q=" + box.value;
              const jsonp = document.createElement("script");
              jsonp.src = "/suggest.js?q=" + box.value;
              document.head.append(jsonp);
            }</script>"""
        )
        async with site(html, {HOME + "search": "결과"}) as (s, view, sent):
            _, result = await search(s, view)
            assert result["text"] == "결과"
            assert [url for _, url in sent] == [HOME + "search?q=ink"]

    asyncio.run(scenario())


def test_form_whose_script_navigates_late():
    async def scenario():
        html = """<form><input type="search" aria-label="검색"></form><p>추천</p><script>
        document.forms[0].onsubmit = e => {
          e.preventDefault();
          const term = document.querySelector("input").value;
          setTimeout(() => location.href =
            "https://search.example.invalid/search?keyword=" + term, 3000);
        };
        </script>"""
        async with site(html, {SEARCH_HOST + "search": "<main>잉크 결과</main>"}) as (
            s,
            view,
            sent,
        ):
            _, result = await search(s, view)
            assert result["state"] == "ready" and result["text"] == "잉크 결과"
            assert [url for _, url in sent] == [SEARCH_HOST + "search?keyword=ink"]

    asyncio.run(scenario())


def test_visible_search_button_wins_over_a_hidden_first_button():
    async def scenario():
        html = FORM.replace(BOX, BOX + '<div hidden><button class="close">닫기</button></div>')
        async with site(html, {HOME + "search": "<main>잉크 결과</main>"}) as (s, view, _):
            action, result = await search(s, view)
            assert action == "click" and result["text"] == "잉크 결과"

    asyncio.run(scenario())


def test_slow_results_page_is_waited_for_and_not_requested_again():
    async def scenario():
        async with site(FORM, {HOME + "search": "<main>잉크 결과</main>"}) as (s, view, sent):

            async def slow(route):
                await asyncio.sleep(7)
                await route.fallback()

            await s.page.context.route("**/search?*", slow)
            _, result = await search(s, view)
            assert result["state"] == "loading" and not offered(result, "click")
            result = await s.step({"action": "wait"})
            assert result["state"] == "ready" and result["text"] == "잉크 결과"
            assert len(sent) == 1

    asyncio.run(scenario())


def test_refused_results_page_is_an_error():
    async def scenario():
        async with site(FORM) as (s, view, _):
            _, result = await search(s, view)
            assert result == {"error": "http_error"}

    asyncio.run(scenario())


def test_form_may_add_its_own_field_when_it_is_submitted():
    async def scenario():
        html = on_submit(ADD % ("from", "home_1"))
        async with site(html, {HOME + "search": "<main>잉크 결과</main>"}) as (s, view, sent):
            _, result = await search(s, view)
            assert result["state"] == "ready" and result["text"] == "잉크 결과"
            assert [fields(url) for _, url in sent] == [
                {"q": "ink", "scope": "ALL", "from": "home_1"}
            ]

    asyncio.run(scenario())


def test_only_search_code_of_the_same_site_loads_while_typing():
    async def scenario():
        html = """<form><input type="search" aria-label="검색"></form><p>추천</p><script>
        const box = document.querySelector("input");
        const load = url => {
          const code = document.createElement("script");
          code.src = url;
          document.head.append(code);
        };
        box.onfocus = () => { load("/popup.js?t=1"); load("https://other.invalid/popup.js") };
        box.oninput = () => {
          load("/s.js?q=" + box.value);
          load("/s.js?q=" + box.value.slice(0, 2));
          load("/s.js?q=%2577%256F");
        };
        document.forms[0].onsubmit = e => { e.preventDefault(); window.find_items?.(box.value) };
        </script>"""
        code = "window.find_items = q => location.href = 'https://search.example.invalid/s?w=' + q"
        answers = {HOME + "popup.js": code, SEARCH_HOST + "s": "<main>잉크 결과</main>"}
        async with site(html, answers) as (s, view, sent):
            _, result = await search(s, view, "wool")
            assert result["state"] == "ready" and result["text"] == "잉크 결과"
            assert [url for _, url in sent] == [HOME + "popup.js?t=1", SEARCH_HOST + "s?w=wool"]

    asyncio.run(scenario())


def test_page_that_searches_while_typing_does_not_open_the_guard():
    async def scenario():
        # The page answers itself first. The changed term afterwards is still refused.
        html = (
            FORM.replace(
                "<form", """<form onsubmit="this.q.value = 'ink refill'" oninput="load(this)" """
            )
            + """<script>const load = f => fetch(f.action + "?q=" + f.q.value)</script>"""
        )
        async with site(html, {HOME + "search": "결과"}) as (s, view, sent):
            _, result = await search(s, view)
            assert result == {"error": "invalid_action"}
            assert not any("refill" in url for _, url in sent)

    asyncio.run(scenario())


def test_results_page_does_not_need_the_list_of_the_home_page():
    async def scenario():
        html = '<div role="list">추천 상품</div>' + FORM
        async with site(html, {HOME + "search": "<main>잉크 결과</main>"}) as (s, view, _):
            _, result = await search(s, view)
            assert result["state"] == "ready" and result["text"] == "잉크 결과"

    asyncio.run(scenario())


FORM = f'<form action="/search">{BOX}<button>검색</button></form>'


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(FORM.replace("<form", '<form method="post"'), id="post"),
        pytest.param(
            FORM.replace("</form>", '<input type="password" name="pw" hidden></form>'),
            id="password",
        ),
        pytest.param(
            """<form action="/news"><input type="text" name="q" placeholder="이메일 주소">
            <button>확인</button></form>""",
            id="newsletter",
        ),
        pytest.param('<input type="search" placeholder="Search by email">', id="email-search"),
        pytest.param(
            '<input type="search" name="order_no" aria-label="주문번호 조회">', id="order"
        ),
        pytest.param('<input type="text" aria-label="별명">', id="unknown-box"),
        pytest.param(FORM.replace("/search", "https://other.invalid/search"), id="other-site"),
        pytest.param(FORM.replace("/search", "/cart/add"), id="action-path"),
        pytest.param(FORM.replace("검색</button>", "구독하기</button>"), id="other-button"),
    ],
)
def test_box_that_is_not_a_plain_site_search_is_not_offered(html):
    async def scenario():
        async with site(html + "<p>소개</p>") as (_, view, _sent):
            assert not any(c.get("action") for c in view["controls"]), view["controls"]

    asyncio.run(scenario())


ADD = "f.insertAdjacentHTML('beforeend', '<input type=hidden name=%s value=&quot;%s&quot;>');"


@pytest.mark.parametrize(
    "call",
    [
        "fetch('/api/items?keyword=ink&page=1', {method: 'POST'})",
        "fetch('https://other.invalid/api/items?keyword=ink&page=1')",
        "fetch('/api/items?keyword=ink&a=1&b=2&c=3&d=4')",
        "fetch('/api/items?keyword=ink&subscribe=1')",
        "fetch('/api/visit?page=1')",
        "new Image().src = '/api/items?keyword=ink&page=1'",
    ],
)
def test_background_request_outside_the_rule_does_not_leave(call):
    async def scenario():
        async with site(LOOSE % call) as (s, view, sent):
            _, result = await search(s, view)
            assert result["state"] == "loading" and not sent

    asyncio.run(scenario())


def on_submit(script):
    return FORM.replace(
        '<form action="/search"',
        f'<form action="/search" onsubmit="const f = this; {script}"',
    ).replace(BOX, BOX + '<input type="hidden" name="scope" value="ALL">')


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(on_submit("f.action = 'https://other.invalid/search'"), id="host"),
        pytest.param(on_submit("f.q.value = 'ink refill'"), id="term"),
        pytest.param(on_submit("f.scope.value = 'ADMIN'"), id="hidden-value"),
        pytest.param(on_submit("f.method = 'post'"), id="method"),
        pytest.param(on_submit("f.action = '/delete'"), id="path"),
        pytest.param(
            on_submit("window.open('https://other.invalid/?q=' + f.q.value); return false"),
            id="new-window",
        ),
        pytest.param(on_submit("f.scope.name = 'extra'; f.scope.value = 'ink'"), id="added-term"),
        pytest.param(on_submit("f.scope.name = 'extra'"), id="renamed-field"),
        pytest.param(on_submit("f.action = '/search/all'"), id="other-path"),
        pytest.param(on_submit(ADD % ("extra", "about ink")), id="added-field-repeats-term"),
        pytest.param(on_submit(ADD % ("extra", "in")), id="added-field-has-beginning"),
        pytest.param(on_submit(ADD % ("extra", "x" * 65)), id="added-field-too-long"),
        pytest.param(on_submit((ADD % ("e", "1")) * 4), id="too-many-added-fields"),
        pytest.param(on_submit(ADD % ("query", "paper")), id="added-second-query"),
        pytest.param(
            FORM.replace(BOX, BOX + '<input type="hidden" name="query" value="paper">'),
            id="own-second-query",
        ),
        pytest.param(LOOSE % "location.href = '/search?delete=' + term", id="term-in-action"),
        pytest.param(
            LOOSE % "location.href = '/search?q=' + term + '&keyword=paper'", id="loose-second"
        ),
        pytest.param(on_submit((ADD % ("e", "1")) + "f.scope.value = 'X'"), id="added-and-changed"),
        pytest.param(LOOSE % "location.href = 'https://other.invalid/?q=' + term", id="loose-host"),
        pytest.param(
            LOOSE % "location.href = '/search?q=' + term + '&a=1&b=2&c=3&d=4'", id="fourth"
        ),
        pytest.param(
            LOOSE % "location.href = '/search?q=' + term + '&confirm=1'", id="action-name"
        ),
        pytest.param(LOOSE % "location.href = '/search?q=' + term + '&do=cart'", id="action-value"),
        pytest.param(LOOSE % "location.href = '/search?q=' + term + '&w=' + term", id="term-twice"),
        pytest.param(LOOSE % "location.href = '/find/' + term", id="term-in-path"),
        pytest.param(
            LOOSE
            % """document.body.insertAdjacentHTML('beforeend',
              '<form method=post action=/search><input name=q value=ink></form>');
            document.forms[0].submit()""",
            id="loose-post",
        ),
        pytest.param(LOOSE % "location.href = '/search?q=' + term + '%20refill'", id="loose-term"),
    ],
)
def test_changed_search_is_refused_and_nothing_leaves(html):
    async def scenario():
        async with site(html, {HOME + "search": "결과"}) as (s, view, sent):
            _, result = await search(s, view)
            assert result == {"error": "invalid_action"}
            assert not sent

    asyncio.run(scenario())


@pytest.mark.parametrize("first, sent", [("ink", True), ("paper", False)])
@pytest.mark.parametrize("form", [True, False])
def test_a_search_within_results_keeps_only_the_word_of_the_page(first, sent, form):
    refine = '<input type="search" name="again" aria-label="결과 내 재검색">'
    # A real results page names the search that it answers.
    shown = "<p id='shown'></p><script>shown.textContent = '결과 ' + location.search;</script>"
    results = shown + (
        f'<form action="/search"><input type="hidden" name="q" value="{first}">{refine}</form>'
        if form
        else refine
        + """<script>const box = document.querySelector("input"); box.onkeydown = e => {
          if (e.key === "Enter") location.href = "/search?q=%s&again=" + box.value; };</script>"""
        % first
    )

    async def scenario():
        async with site(FORM, {HOME + "search": results}) as (session, view, requests):
            _, view = await search(session, view)
            requests.clear()
            _, view = await search(session, view, "blue")
            if sent:
                assert view["state"] == "ready"
                assert fields(requests[0][1]) == {"q": "ink", "again": "blue"}
            else:
                assert view == {"error": "invalid_action"} and not requests

    asyncio.run(scenario())


@pytest.mark.parametrize("now, allowed", [("ink", True), ("paper", False)])
def test_a_filter_that_changes_the_address_changes_the_word_of_the_page(now, allowed):
    results = f"""<p id="shown"></p><form action="/search"><input type="hidden" name="q" value="ink">
      <select name="sort" aria-label="정렬"><option>정확도순</option><option>가격순</option></select>
      <input type="search" name="again" aria-label="결과 내 재검색"><button>검색</button></form>
      <script>shown.textContent = "결과 " + location.search;
      document.querySelector("select").onchange = () =>
        history.replaceState(null, "", "/search?q={now}");</script>"""

    async def scenario():
        async with site(FORM, {HOME + "search": results}) as (session, view, requests):
            _, view = await search(session, view)
            requests.clear()
            (index,) = offered(view, "select")
            view = await session.step(
                {
                    "action": "select",
                    "index": index,
                    "value": "가격순",
                    "revision": view["revision"],
                }
            )
            assert view["state"] == "editing", view
            assert session.page.url == HOME + f"search?q={now}"
            _, view = await search(session, view, "blue")
            if allowed:
                assert view["state"] == "ready"
                assert fields(requests[0][1]) == {"q": "ink", "sort": "가격순", "again": "blue"}
            else:
                assert view == {"error": "invalid_action"} and not requests

    asyncio.run(scenario())


def test_hosts_that_share_only_a_public_suffix_are_two_sites():
    from playwright.async_api import async_playwright

    from app.interaction.computer_use.sites import same_site

    async def scenario():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                for host, other, expected in [
                    ("www.shop.co.kr", "search.shop.co.kr", True),
                    ("shop.com", "www.shop.com", True),
                    ("one.co.kr", "two.co.kr", False),
                    ("one.github.io", "two.github.io", False),
                    ("shop.com", "shop.net", False),
                ]:
                    assert await same_site(browser, host, other) is expected, (host, other)
                assert not browser.contexts
            finally:
                await browser.close()

    asyncio.run(scenario())


# The empty results area belongs to another search of the same page.
FILTER = """<div id="search-results" style="height:9px"></div>
<form><input type="search" placeholder="Search commands"></form><main></main><script>
const all = ["GET", "GETDEL", "SET"], box = document.querySelector("input");
const show = () => document.querySelector("main").textContent =
  all.filter(name => %s).join(" ");
box.addEventListener("input", show); show();
</script>"""


@pytest.mark.parametrize(
    "shown, state, text",
    [("name.includes(box.value)", "ready", "GETDEL"), ("true", "loading", "")],
    ids=["filters-while-typing", "does-nothing"],
)
def test_enter_that_only_reopens_the_page_is_judged_by_the_typed_results(shown, state, text):
    async def scenario():
        async with site(FILTER % shown) as (session, view, sent):
            action, after = await search(session, view, "GETDEL")
            assert action == "enter" and after.get("state") == state, after
            assert after["text"] == text and sent == []

    asyncio.run(scenario())


def test_enter_that_opens_another_page_without_the_term_is_still_refused():
    async def scenario():
        html = f"""<form>{BOX}</form><script>document.querySelector("form").addEventListener(
          "submit", e => {{e.preventDefault(); location.href = "/other"}})</script>"""
        async with site(html) as (session, view, sent):
            _, after = await search(session, view)
            assert after == {"error": "invalid_action"} and sent == []

    asyncio.run(scenario())


def test_links_with_the_same_title_are_told_apart_by_the_text_around_them():
    async def scenario():
        html = "".join(
            f'<p><span>by <b>{name}</b> <a href="/{name}">(about)</a></span></p>'
            for name in ("Austen", "Einstein")
        )
        async with site(html + '<a href="/home">Home</a>') as (_, view, _):
            assert view["links"] == [
                "(about) · by Austen (about)",
                "(about) · by Einstein (about)",
                "Home",
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("term", ["example", "https"])
def test_a_term_that_is_part_of_the_address_can_be_filtered_in_place(term):
    async def scenario():
        html = (FILTER % "name.includes(box.value)").replace('"SET"', f'"SET", "{term} result"')
        async with site(html) as (session, view, sent):
            _, after = await search(session, view, term)
            assert after.get("state") == "ready", after
            assert after["text"] == f"{term} result" and sent == []

    asyncio.run(scenario())


def test_a_late_reload_after_enter_still_reads_the_typed_results():
    async def scenario():
        late = """<script>document.querySelector("form").addEventListener("submit", e => {
          e.preventDefault(); setTimeout(() => {location.href = location.pathname + "?"}, 700)})
          </script>"""
        html = FILTER % "name.includes(box.value)" + late
        async with site(html) as (session, view, sent):
            _, after = await search(session, view, "GETDEL")
            assert after.get("state") == "ready", after
            assert after["text"] == "GETDEL" and sent == []

    asyncio.run(scenario())


def test_a_search_button_that_only_reopens_the_page_is_refused():
    async def scenario():
        html = f"""<form action="/search">{BOX}<button>검색</button></form><script>
          document.querySelector("form").addEventListener("submit", e => {{
            e.preventDefault(); location.href = location.pathname + "?"}})</script>"""
        async with site(html) as (session, view, sent):
            action, after = await search(session, view)
            assert action == "click"
            assert after == {"error": "invalid_action"} and sent == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "extra",
    [
        "<div contenteditable>개인 메모</div>",
        "<select><option>개인 메모</option></select>",
        "<span aria-hidden=true>개인 메모</span>",
    ],
)
def test_text_around_a_link_leaves_out_what_the_page_view_leaves_out(extra):
    async def scenario():
        html = "".join(f'<div>{n} <a href="/{n}">(about)</a>{extra}</div>' for n in ("A", "B"))
        async with site(html) as (_, view, _):
            assert len(view["links"]) == 2 and "개인 메모" not in str(view["links"])

    asyncio.run(scenario())


def test_the_current_choice_of_a_public_select_is_part_of_the_page():
    choice = "<select{}><option>{}</option><option selected>{}</option></select>"
    html = (
        "<h1>선수 기록</h1>"
        + choice.format("", "2025", "2026")
        + "<table><tr><td>구자욱 0.371</td></tr></table>"
        + choice.format(" hidden", "숨김1", "숨김2")
        + choice.format(' aria-label="생년"', "1990", "1991")
        + choice.format(' autocomplete="bday-year"', "1992", "1993")
        + f"<form>{choice.format('', '서울', '부산')}<input type='password'></form>"
    )

    async def scenario():
        async with site(html) as (_, view, _):
            assert view["text"] == "선수 기록 [선택: 2026] 구자욱 0.371"

    asyncio.run(scenario())


def test_back_returns_from_an_anchor_and_is_not_offered_on_the_first_page():
    html = '<title>목록</title><a href="#part">절</a><h2 id="part">내용</h2>'

    async def scenario():
        async with site(html) as (session, view, _):
            assert view["can_go_back"] is False
            assert "back" not in step_tool(view)["parameters"]["properties"]["action"]["enum"]
            with pytest.raises(ValueError, match="no previous page"):
                NextStep(action="back").command(view)
            view = await session.step(
                {"action": "follow", "index": 0, "revision": view["revision"]}
            )
            assert view["url"] == HOME + "#part" and view["can_go_back"] is True
            view = await session.step({"action": "back"})
            assert (view["url"], view["state"]) == (HOME, "ready")
            assert view["can_go_back"] is False

    asyncio.run(scenario())


@pytest.mark.parametrize("held", ["paper", "ink"])
def test_only_the_box_that_was_typed_into_can_be_sent(held):
    old = f'<input type="search" name="keyword" aria-label="검색" value="{held}">'
    refine = '<input type="search" name="again" aria-label="결과 내 재검색">'

    async def scenario():
        async with site("<p>검색 결과</p>" + old + refine) as (session, view, _):
            view = await session.step(
                {"action": "fill", "index": 1, "value": "ink", "revision": view["revision"]}
            )
            assert view["state"] == "editing" and offered(view, "enter") == [1]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "again, sent", [(BOX, [0]), ("", []), (f'<form action="/other">{BOX}</form>', [])]
)
def test_a_box_that_the_page_draws_again_is_sent_but_not_another_one(again, sent):
    twin = BOX.replace(">", ' value="%s">')
    html = f"""<p>검색</p><div id="typed">{BOX}</div><form action="/other">{twin}</form>
      <script>const area = document.querySelector("#typed");
      area.oninput = e => {{ const text = e.target.value; if (text !== "ink") return;
        area.innerHTML = {again!r}; const box = area.querySelector("input");
        if (box) box.value = text; }};
      </script>"""

    async def scenario():
        async with site(html % ("paper" if again else "ink")) as (session, view, _):
            view = await session.step(
                {"action": "fill", "index": 0, "value": "ink", "revision": view["revision"]}
            )
            assert offered(view, "enter") == sent

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "heading",
    [
        "사이트 메뉴",
        "ink 검색 결과",
        'ink 검색 결과<a href="/" hidden>홈</a>',
        'ink 검색 결과<a href="/"><svg width="20" height="20"></svg></a>',
    ],
)
def test_results_that_are_drawn_after_the_new_document_opens_are_read(heading):
    late = f"""<title>검색 결과</title><p>{heading}</p><div id="list"></div><script>
      setTimeout(() => {{ document.querySelector("#list").innerHTML =
        '<a href="/ink">ink 상품</a>'; }}, 1200);</script>"""
    form = f'<form action="/find">{BOX}<button>검색</button></form>'

    async def scenario():
        async with site(form, {HOME + "find": late}) as (session, view, _):
            _, view = await search(session, view)
            assert view["state"] == "ready" and view["links"] == ["ink 상품"]

    asyncio.run(scenario())
