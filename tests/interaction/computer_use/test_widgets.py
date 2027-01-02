"""Synthetic public pages. Exercise the real Chromium worker without any network access."""

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import quote

import pytest

from app.interaction.computer_use.actions import NextStep, requested_search, valid_date
from app.interaction.computer_use.verification import Evidence

chromium = pytest.mark.chromium
HOME = "https://shop.example.invalid/"
OTHER = "https://embed.example.invalid/"
QUERY = '<input type="search" name="q" aria-label="검색">'
SEARCH = '<form action="/search" method="get">' + QUERY + "<button>검색</button></form>"


@chromium
def test_large_navigation_does_not_crowd_out_results():
    async def scenario():
        nav = "".join(f'<a href="/n/{i}">메뉴{i}</a> ' for i in range(130))
        html = (
            f'<nav>{nav}{"메뉴 " * 2200}</nav><main id="results"><a href="/answer">정답</a></main>'
        )
        async with session({HOME: html}) as (b, view):
            assert view["text"].startswith("정답") and view["text"].count("정답") == 1
            assert view["links"][0] == "정답" and len(view["links"]) <= 32

    asyncio.run(scenario())


@chromium
def test_ignore_unrelated_spinner_but_wait_for_busy_result_and_handle_internal_links():
    from app.interaction.computer_use import worker

    async def scenario():
        async with session({HOME: "<main>start</main>"}) as (b, _):
            page = b.page
            await page.set_content("""
                <aside class="loading">배너</aside>
                <section id="main_pack"><a href="https://blog.naver.com/item">행사 안내</a></section>
            """)
            assert await worker.settle(page, timeout=0.9) == "ready"
            assert await page.evaluate(worker.FIRST_RESULT)
            await page.locator("#main_pack").evaluate("e => e.setAttribute('aria-busy','true')")
            assert await worker.settle(page, timeout=0.45) == "loading"
            await page.evaluate("""() => {
              document.querySelector('section').removeAttribute('aria-busy');
              document.body.setAttribute('aria-busy', 'true');
            }""")
            assert await worker.settle(page, timeout=0.45) == "loading"
            # A new document whose body has not arrived yet.
            await page.evaluate("document.documentElement.remove()")
            assert await worker.settle(page, timeout=0.45) == "loading"

    asyncio.run(scenario())


@chromium
def test_idle_progress_bar_does_not_hold_back_changed_results():
    from app.interaction.computer_use import worker

    async def scenario():
        async with session({HOME: "<main>start</main>"}) as (b, _):
            page = b.page
            before = await page.evaluate(worker.SAMPLE)
            await page.set_content("""
                <div role="progressbar" style="width:0;height:4px"></div>
                <div role="progressbar" style="width:90px;height:4px;opacity:0"></div>
                <main>새 결과</main>
            """)
            assert await worker.settle(page, before, timeout=0.9) == "ready"
            for style in ("width:90px;height:4px", "width:90px;height:4px;opacity:.5"):
                await page.locator("div").first.evaluate("(e, s) => e.style = s", style)
                assert await worker.settle(page, before, timeout=0.45) == "loading"

    asyncio.run(scenario())


@chromium
def test_page_part_that_never_loads_holds_back_only_a_submitted_search():
    from app.interaction.computer_use import worker

    async def scenario():
        async with session({HOME: "<main>start</main>"}) as (b, _):
            page = b.page
            await page.set_content("""
                <main>책장 89,900원</main><ul role="list" aria-busy="true"><li>로딩 중...</li></ul>
            """)
            assert await worker.settle(page, timeout=0.6) == "ready"
            before = {"text": "이전 목록", "empty": False, "busy": False, "present": True}
            assert await worker.settle(page, before, timeout=0.6) == "loading"
            await page.evaluate("document.querySelector('main').textContent = 'Loading...'")
            assert await worker.settle(page, timeout=0.6) == "loading"
            await page.evaluate("""() => { let n = 0;
                setInterval(() => document.querySelector('main').textContent = '책장 ' + n++, 40);
            }""")
            assert await worker.settle(page, timeout=0.6) == "loading"

    asyncio.run(scenario())


@chromium
def test_reordered_live_node_keeps_identity_and_replacement_is_not_clicked():
    async def scenario():
        async with session({HOME: SEARCH}) as (b, v):
            await b.page.evaluate("""document.body.insertAdjacentHTML('afterbegin',
                '<button type="button">도움말</button>')""")
            edited = await act(b, v, "fill", "검색", "연필")
            assert edited["state"] == "editing"
            assert await b.page.locator("input").input_value() == "연필"
            await b.page.evaluate("""document.querySelector('form').outerHTML =
                document.querySelector('form').outerHTML""")
            result = await act(b, edited, "click", "검색")
            assert result["state"] == "stale"
            assert b.page.url == HOME

    asyncio.run(scenario())


@asynccontextmanager
async def session(routes, home=HOME, *, public=True):
    from app.interaction.computer_use import worker

    async with worker.browser_driver() as pw:
        browser = await pw.chromium.launch()
        try:
            async with worker.session_context(browser, {}, None) as ctx:

                async def serve(route):
                    if route.request.url not in routes:
                        return await route.abort()
                    await route.fulfill(
                        body=routes[route.request.url], content_type="text/html; charset=utf-8"
                    )

                await ctx.route("**/*", serve)
                await ctx.route("**/*", worker.guard)
                p = await ctx.new_page()
                p.set_default_timeout(3500)
                s = worker.Browser(p, public=public)
                ctx.on("page", s.tabs.guard)
                result = await s.step(dict(action="open", url=home))
                assert result.get("state") == "ready", result.get("error")
                yield s, result
        finally:
            await browser.close()


async def act(browser, view, action, name, value=None):
    if action == "follow":
        index = view["links"].index(name)
    else:
        found = [
            i
            for i, c in enumerate(view["controls"])
            if c.get("action") == action and c["name"] == name
        ]
        assert len(found) == 1, view["controls"]
        index = found[0]
    return await browser.step(NextStep(action=action, index=index, value=value).command(view))


def test_date_and_site_scope():
    from app.interaction.computer_use.actions import requested_date
    from app.interaction.computer_use.agent import initial_action

    assert initial_action("서울역 카페", "네이버 지도에서 서울역 카페 찾아줘") == {
        "action": "open",
        "url": "https://map.naver.com/",
    }
    assert initial_action("코레일", "네이버에서 코레일 검색")["action"] == "search"
    assert requested_date("2025-02-03", "2025년 2월 3일", [])
    assert requested_date("2025-02-03", "2월 3일", ["2025-02-03"])
    assert not requested_date("2025-02-03", "12월 3일", ["2025-02-03"])
    assert not requested_date("2025-02-03", "2월 3일", ["2025-02-03", "2026-02-03"])
    assert not requested_date("2025-02-03", "2026년 2월 3일", ["2025-02-03"])
    assert requested_search("https://map.naver.com/p", "네이버 지도에서 서울역 길찾기")
    assert not requested_search("https://other.example/", "네이버 지도에서 서울역 길찾기")
    assert not requested_search("https://map.kakao.com/", "카카오맵 검색하지 마")
    assert not valid_date("2025-02-29", "date")
    assert not valid_date("2024-01-01T11:00Z", "datetime-local")
    assert not valid_date("2024-01-01", "unknown")
    for value, kind in [
        ("2024-02-29", "date"),
        ("2025-04", "month"),
        ("2024-W12", "week"),
        ("12:31", "time"),
        ("2025-09-02T19:02", "datetime-local"),
    ]:
        assert valid_date(value, kind)
    for action, value in [("date", "2025-01-01"), ("pick", "홍대")]:
        view = dict(url=HOME, controls=[dict(action=action, options=[value])])
        choice = NextStep(action=action, index=0, value=value)
        with pytest.raises(ValueError):
            choice.command(view, HOME + " 검색")
        assert choice.command(view, HOME + " " + value + " 검색")["value"] == value


def test_google_maps_is_named_apart_from_google_search():
    from app.interaction.computer_use.agent import initial_action

    maps, asked = "https://www.google.com/maps", "구글 지도에서 서울역에서 강남역까지 얼마나 걸려?"
    for target in (maps, maps + "/dir/서울역/강남역/", "https://maps.google.com/?q=memo", "강남역"):
        assert initial_action(target, asked) == {"action": "open", "url": maps}
    given = maps + "/dir/서울역/강남역/"
    assert initial_action(given, given + " 소요시간 알려줘") == {"action": "open", "url": given}
    assert requested_search(maps, asked)
    assert requested_search(maps + "/search/?api=1", asked)
    assert not requested_search("https://www.google.com/", asked)
    assert not requested_search("https://www.google.com/mapsfake", asked)
    assert not requested_search(maps, "네이버 지도에서 강남역까지 얼마나 걸려?")
    assert not requested_search(maps, "구글 지도 검색하지 마")
    # An address of the map does not allow typing into web search on the same host.
    for goal in (given + " 소요시간 알려줘", "https://maps.google.com/ 에서 서울역 찾아줘"):
        assert requested_search(maps + "/@37.5,126.9,15z", goal)
        assert not requested_search("https://www.google.com/", goal)
        assert not requested_search("https://www.google.com/search?q=a", goal)
    web = "https://www.google.com/ 에서 연필 검색"
    assert requested_search("https://www.google.com/", web) and not requested_search(maps, web)


@chromium
def test_google_maps_search_waits_until_the_map_has_its_address_and_panel():
    async def scenario():
        maps = "https://www.google.com/maps"
        term = "서울역에서 강남역"
        found = maps + "/search/?api=1&query=" + quote(term, safe="")
        box = '<form action="/other"><input name="q" type="text" role="combobox"></form>저장됨'
        place = maps + "/place/station"

        def later(address, panel=""):
            return f"""{box}<script>setTimeout(() => {{
                history.replaceState(null, "", "{address}?entry=ttu");
                document.body.insertAdjacentHTML("beforeend", `{panel}`);
            }}, 1200)</script>"""

        routes = {
            maps: later("/maps/@37.5,126.9,15z"),
            place: later(
                "/maps/place/station/", f'<div role="main">{"서울역 지하철역 " * 4}</div>'
            ),
            found: later(
                "/maps/dir/a/b/",
                f'<div role="main">38분 오후 4:16~오후 4:54 4호선 2호선 <a href="{place}">서울역</a></div>',
            ),
        }
        async with session(routes, home=maps) as (b, view):
            view = await act(b, view, "fill", "구글 지도 장소와 경로 검색", term)
            assert view["state"] == "editing"
            view = await act(b, view, "enter", "구글 지도 장소와 경로 검색")
            assert view["state"] == "ready" and "/maps/dir/" in view["url"]
            assert "38분" in view["text"]
            view = await act(b, view, "follow", "서울역")
            assert "지하철역" in view["text"]
            view = await act(b, view, "fill", "구글 지도 장소와 경로 검색", term)
            view = await act(b, view, "enter", "구글 지도 장소와 경로 검색")
            assert "38분" in view["text"]

    asyncio.run(scenario())


@chromium
def test_child_frames_and_back():
    async def scenario():
        routes = {
            HOME: '<h1>부모</h1><iframe src="/inner"></iframe><iframe src="' + OTHER + '"></iframe>'
            '<iframe hidden src="/hidden"></iframe>',
            HOME + "hidden": "숨긴 프레임",
            HOME + "inner": SEARCH + '<div id="results">목록</div>',
            HOME + "search?q=ink": '<div id="results">검색 결과 123</div>',
            OTHER: SEARCH + '<a href="/info" target="_blank">게시물</a>',
            OTHER + "info": "새 탭의 글",
        }
        async with session(routes) as (b, v):
            assert len(v["frames"]) == 2 and "숨긴" not in str(v["frames"])
            assert all(
                "action" not in c
                for c in v["controls"]
                if c.get("frame") == "embed.example.invalid"
            )
            tab = await act(b, v, "follow", "[embed.example.invalid] 게시물")
            assert tab["can_return_to_tab"] and tab["text"] == "새 탭의 글"
            returned = await b.step({"action": "back"})
            assert returned["url"] == HOME and len(b.page.context.pages) == 1
            assert any("목록" in f["text"] for f in returned["frames"])
            evidence = Evidence()
            evidence.observe(returned, "back")
            assert any(p["url"] == OTHER for p in evidence.pages)
            evidence.before("fill", HOME)
            assert not evidence.pages

    asyncio.run(scenario())


@chromium
def test_frame_input_result_and_replacement():
    async def scenario():
        routes = {
            HOME: '<iframe src="/inner"></iframe>',
            HOME + "inner": SEARCH + '<div id="results">목록</div>',
            HOME + "search?q=ink": '<div id="results">검색 결과 123</div>',
        }
        async with session(routes) as (b, v):
            await b.page.evaluate("""() => new Promise(resolve=>{
              const frame=document.querySelector("iframe"), other=frame.cloneNode(true);
              other.onload=()=>resolve(true); frame.replaceWith(other)
            })""")
            fresh = await act(b, v, "fill", "검색", "ink")
            assert fresh["state"] == "stale"
            edited = await act(b, fresh, "fill", "검색", "ink")
            assert edited["state"] == "editing" and not edited["frames"]
            done = await act(b, edited, "click", "검색")
            assert done["state"] == "ready" and done["frames"][0]["text"] == "검색 결과 123"

    asyncio.run(scenario())


@chromium
def test_dates_and_dynamic_options():
    async def scenario():
        html = """<form action='/search' method='get'>
        <input type='search' role='combobox' name='q' aria-label='검색' aria-controls='predictions'>
        <input type='date' name='date' aria-label='날짜' min='2025-01-01'>
        <button>검색</button></form>
        <div role='listbox' id='predictions' hidden><div role='option'>ink</div></div>
        <div id='results'>이전 목록</div>
        <script>
        const f=document.forms[0].elements, p=document.getElementById("predictions");
        f.q.onkeyup=()=>setTimeout(()=>p.hidden=false,80);
        p.firstChild.onclick=()=>{p.hidden=true; f.q.setAttribute('data-picked','yes')};
        f.date.onchange=()=>f.date.setAttribute('data-change','yes');
        </script>"""
        async with session(
            {
                HOME: html,
                HOME + "search?q=ink&date=2025-04-23": '<div id="results">new result</div>',
            }
        ) as (b, v):
            v = await act(b, v, "fill", "검색", "ink")
            if not any(c.get("action") == "pick" for c in v["controls"]):
                await b.page.locator("#predictions").wait_for()
                v = await b.step({"action": "wait"})
            v = await act(b, v, "pick", "검색", "ink")
            assert await b.page.locator("[name=q]").get_attribute("data-picked") == "yes"
            v = await act(b, v, "date", "날짜", "2025-04-23")
            assert await b.page.locator("[name=date]").get_attribute("data-change") == "yes"
            assert "2025-04-23" not in str(v["controls"])
            v = await act(b, v, "click", "검색")
            assert v["text"] == "new result"

    asyncio.run(scenario())


@chromium
def test_custom_calendar_and_dropdown():
    async def scenario():
        html = """<button role="combobox" aria-controls="cities" aria-label="도시" onclick="cities.hidden=false">도시</button>
        <div role="listbox" id="cities" hidden><div role="option" onclick="cities.hidden=true;city.innerText='서울'">서울</div></div>
        <p id="city"></p>
        <button aria-label="달력" aria-controls="dates" onclick="dates.hidden=false">달력</button>
        <div role="grid" id="dates" hidden>
          <button data-date="2025-01-23" disabled>23</button>
          <button data-date="2025-02-23" onclick="dates.hidden=true; chosen.innerText='2월 선택'">23</button></div>
        <p id="chosen"></p>
        <button>예약 결제</button>"""
        async with session({HOME: html}) as (b, v):
            assert not any(c.get("action") for c in v["controls"] if "예약" in c["name"])
            v = await act(b, v, "view", "도시")
            v = await act(b, v, "pick", "도시", "서울")
            assert "서울" in v["text"]
            v = await act(b, v, "view", "달력")
            assert not any("2025-01-23" in c.get("options", []) for c in v["controls"])
            v = await act(b, v, "date", "달력", "2025-02-23")
            assert "2월 선택" in v["text"]

    asyncio.run(scenario())


@chromium
def test_the_current_choice_is_read_only_on_a_public_visit():
    async def scenario():
        html = "<h1>기록</h1><select><option>2025</option><option selected>2026</option></select>"
        async with session({HOME: html}) as (_, view):
            assert view["text"] == "기록 [선택: 2026]"
        async with session({HOME: html}, public=False) as (_, view):
            assert view["text"] == "기록"

    asyncio.run(scenario())


@chromium
def test_overlay_focus_is_bound_to_query():
    async def scenario():
        html = (
            SEARCH.replace('name="q"', 'name="q" aria-controls="cities" role="combobox"')
            + """
        <div id="cities" role="listbox" hidden>
          <input type="search" id="overlay">
          <div role="option" hidden>서울</div>
        </div>
        <script>
        const q=document.forms[0].elements.q, choice=cities.lastElementChild;
        q.onclick=()=>{cities.hidden=false;overlay.focus()};
        overlay.oninput=()=>choice.hidden=overlay.value!=='서울';
        choice.onclick=()=>{q.value='서울';cities.hidden=true};
        </script>"""
        )
        async with session({HOME: html, HOME + "search?q=%EC%84%9C%EC%9A%B8": "결과 확인"}) as (
            b,
            v,
        ):
            v = await act(b, v, "fill", "검색", "서울")
            v = await act(b, v, "pick", "검색", "서울")
            v = await act(b, v, "click", "검색")
            assert v["state"] == "ready" and "결과 확인" in v["text"]
        html = (
            SEARCH.replace('name="q"', 'name="q" onclick="other.focus()"')
            + '<input id="other" type="password">'
        )
        async with session({HOME: html}) as (b, v):
            stale = await act(b, v, "fill", "검색", "서울")
            assert stale["state"] == "stale"
            assert not await b.page.locator("#other").input_value()

    asyncio.run(scenario())


@chromium
def test_reject_unsafe_overlay_and_unapproved_dates():
    async def scenario():
        html = """<h1>검색</h1><button role="combobox" aria-label="도시" aria-controls="opts">도시</button>
          <div role="listbox" id="opts"><a role="option" href="/reserve">서울</a></div>
          <input type="date" aria-label="생년월일"><input type="date" aria-label="날짜" disabled>
          <form method="post"><input type="date" aria-label="시작일"></form>"""
        async with session({HOME: html}) as (_, v):
            assert not any(c.get("action") for c in v["controls"])
        form = SEARCH.replace("</form>", '<input type="date" name="date" aria-label="날짜"></form>')
        async with session({HOME: form}) as (b, v):
            v = await act(b, v, "fill", "검색", "q")
            v = await act(b, v, "date", "날짜", "2025-02-24")
            await b.page.locator("input[type=date]").fill("2025-02-26")
            v = await act(b, v, "click", "검색")
            assert v["state"] == "stale" and b.page.url == HOME

    asyncio.run(scenario())


@chromium
def test_sr_calendar_popup_returns_to_parent_with_verified_day():
    async def scenario():
        base = "https://etk.srail.kr/main.do"
        popup = "https://etk.srail.kr/hpg/hra/01/selectCalendarInfo.do"
        landing = """<select id="dptRsStnCd" aria-label="출발역 선택"><option>수서</option></select>
          <select id="arvRsStnCd" aria-label="도착역 선택"><option>부산</option></select>
          <input id="cal" readonly>
          <button type="button" onclick="window.open('/hpg/hra/01/selectCalendarInfo.do')">달력 열기</button>
          <form method="post"><button>조회</button></form>"""
        days = """<table><tr><td><a href="#none" onclick="selectDateInfo('20260423'); return false;">23</a></td>
          <td><a href="#none" onclick="selectDateInfo('20260523'); return false;">23</a></td></tr></table>
          <script>function selectDateInfo(d) {window.opener.document.querySelector('#cal').value=d; window.close()}</script>"""
        async with session({base: landing, popup: days}, base) as (b, v):
            v = await act(b, v, "view", "달력 열기")
            assert v["can_return_to_tab"] and v["url"] == popup
            v = await act(b, v, "date", "출발일", "2026-05-23")
            assert v["url"] == base and len(b.page.context.pages) == 1
            assert "수서 → 부산 20260523" in v["text"] and v["conditions_only"]
            assert all(c.get("action") != "click" for c in v["controls"])
            evidence = Evidence()
            evidence.observe(v, "date")
            content, outcome = evidence.result(None, lambda *_: None)
            assert "conditions_only" in content and outcome == "partial"

    asyncio.run(scenario())


@chromium
def test_lazy_custom_list_rejects_stale_options():
    async def scenario():
        html = """<button role="combobox" aria-label="도시" aria-haspopup="listbox"
        aria-expanded="false" aria-controls="cities">도시</button>
        <script>
        document.querySelector("button").onclick=()=>setTimeout(()=>{
          document.body.insertAdjacentHTML("beforeend",
            '<div id="cities" role="listbox"><span role="option">서울</span></div>');
        },420)
        </script>"""
        async with session({HOME: html}) as (b, v):
            v = await act(b, v, "view", "도시")
            await b.page.locator("[role=option]").evaluate("el=>el.replaceWith(el.cloneNode(true))")
            stale = await act(b, v, "pick", "도시", "서울")
            assert stale["state"] == "stale"

    asyncio.run(scenario())
