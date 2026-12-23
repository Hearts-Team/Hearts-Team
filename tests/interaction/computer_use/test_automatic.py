"""Pure decisions over worker-approved fields. No selectors or arbitrary text from the page."""

import asyncio

import pytest

from app.interaction.computer_use.actions import explicit_filter

from .test_recovery import GOAL, URL, page
from .test_widgets import SEARCH, chromium, session


def shop(**changes):
    controls = [
        dict(role="searchbox", name="상품 검색", filled=True),
        dict(action="click", role="button", name="검색"),
        dict(
            action="select",
            role="combobox",
            name="정렬",
            options=["기본", "낮은 가격순", "높은 가격순"],
            selected="기본",
        ),
        dict(action="check", role="checkbox", name="재고 있음", checked=False),
    ]
    return {
        **page("editing", controls=controls),
        "form": dict(fill=0, click=1, select=2, check=3),
        "revision": 3,
        **changes,
    }


@pytest.mark.parametrize(
    "order",
    ["낮은 가격순으로", "가격 낮은 순", "제일 싼 순", "저렴한 순으로", "최저가순", "가격 오름차순"],
)
def test_equivalent_filters_and_already_applied(order):
    view = shop()
    goal = GOAL + ", " + order + ", 품절 제외"
    assert explicit_filter(view, goal) == dict(
        action="select", index=2, value="낮은 가격순", revision=3
    )
    view["controls"][2]["selected"] = "낮은 가격순"
    assert explicit_filter(view, goal) == dict(action="check", index=3, value="on", revision=3)
    view["controls"][3]["checked"] = True
    assert explicit_filter(view, goal) == dict(action="click", index=1, revision=3)


def test_public_search_term_must_be_unambiguous_and_explicit():
    def first(view, goal):
        return explicit_filter(view, goal, {"action": "open"})

    view = shop(state="ready", revision=1)
    view["controls"][0].update(action="fill", filled=False)
    view["controls"][1].pop("action")
    assert first(view, GOAL + ", 재고 있는 것만, 최저가순") == dict(
        action="fill", index=0, value="연필", revision=1
    )
    assert first(view, URL + ' 에서 "색 연필"을 검색해줘')["value"] == "색 연필"
    for goal in (
        "연필 검색",
        URL + " 에서 토큰 111222333444 검색",
        GOAL + "하지 마",
        GOAL + " 또는 지우개 검색",
        URL + " 에서 제일 싼 연필 검색",
        URL + " 에서 비밀번호 검색",
        URL + " 에서 연필이랑 지우개 검색",
    ):
        assert first(view, goal) is None
    view["controls"][0]["filled"] = True
    assert first(view, GOAL) is None


@pytest.mark.parametrize(
    "phrase",
    [
        "재고 있음 말고",
        "품절 제외하지 말고 낮은 가격순",
        "재고 없음",
        "낮은 가격순 또는 높은 가격순",
        "최저가순, 높은 가격순",
        "배송비 포함 낮은 가격순",
        "재고 있음 해제",
        "품절 제외 안 해도 돼",
        "싼 순 말고",
    ],
)
def test_no_guess_on_ambiguous_or_negative_requests(phrase):
    assert explicit_filter(shop(), GOAL + ", " + phrase) is None


def test_equivalent_options_are_ambiguous_and_other_sites_are_not_authorized():
    view = shop()
    view["controls"][2]["options"].append("최저가순")
    assert explicit_filter(view, GOAL + " 최저가순") is None
    assert explicit_filter(shop(), "연필 검색, 낮은 가격순, 재고 있음") is None
    assert explicit_filter(shop(state="stale"), GOAL + " 최저가순") is None
    assert explicit_filter(shop(form={}), GOAL + " 낮은 가격순") is None


def test_calendar_only_uses_unique_requested_days():
    calendar = page(
        controls=[dict(role="grid", name="달력", action="date", options=["2027-03-10"])]
    )
    assert explicit_filter(calendar, URL + " 3월 10일 날짜 선택") == dict(
        action="date", index=0, value="2027-03-10"
    )
    calendar["controls"][0]["options"].append("2028-03-10")
    assert explicit_filter(calendar, URL + " 3월 10일 날짜 선택") is None
    assert explicit_filter(calendar, URL + " 2027-03-10 또는 2028-03-10 날짜 선택") is None


@chromium
def test_known_public_search_requires_requested_site_and_exact_input():
    async def scenario():
        home = "https://www.naver.com/"
        routes = {
            home: '<h1>네이버</h1><input type="search" id="query">',
            "https://search.naver.com/search.naver?query=ink": "<main>ink result</main>",
        }
        async with session(routes, home) as (browser, view):
            goal = "네이버에서 ink 검색해줘"
            start = {"action": "open"}
            assert explicit_filter(view, "카카오맵에서 ink 검색해줘", start) is None
            fill = explicit_filter(view, goal, start)
            assert fill["value"] == "ink"
            edited = await browser.step(fill)
            assert explicit_filter(edited, goal, {**fill, "value": "other"}) is None
            enter = explicit_filter(edited, goal, fill)
            assert enter["action"] == "enter"
            assert (await browser.step(enter))["text"] == "ink result"

    asyncio.run(scenario())


@chromium
def test_dynamic_autocomplete_and_date_are_verified_without_exporting_values():
    html = (
        SEARCH.replace('name="q"', 'name="q" aria-controls="predictions"').replace(
            "</form>", '<input name="date" type="date" aria-label="날짜"></form>'
        )
        + """
    <div role="listbox" id="predictions" hidden><div role="option">ink</div>
    <div role="option">ink blue</div></div>
    <script>
    const list = document.querySelector("#predictions");
    document.querySelector("input").oninput=()=>list.hidden=false;
    list.firstChild.onclick=()=>list.hidden=true;
    </script>"""
    )

    async def scenario():
        async with session(
            {URL: html, URL + "search?q=ink&date=2027-04-03": "<main>ok</main>"}
        ) as (browser, view):
            goal = URL + " 에서 ink 검색, 2027년 4월 3일"
            action = {"action": "open"}
            for kind in ["fill", "pick", "date", "click"]:
                action = explicit_filter(view, goal, action)
                assert action and action["action"] == kind, view["controls"]
                view = await browser.step(action)
                if kind == "fill":
                    assert view["form_continues"] and view["form"]["fill"] != action["index"]
                assert "2027-04-03" not in str(view["controls"])
            assert view["text"] == "ok"

    asyncio.run(scenario())


@chromium
def test_date_range_one_form_and_no_cross_form_actions():
    html = SEARCH.replace(
        "</form>",
        """
        <input name="start_date" type="date" aria-label="시작일">
        <input name="end_date" type="date" aria-label="종료일"></form>""",
    )

    async def scenario():
        async with session({URL: html}) as (browser, view):
            goal = GOAL + ", 2027-03-10부터 2027-03-12까지"
            action = {"action": "open"}
            for kind in ["fill", "date", "date"]:
                action = explicit_filter(view, goal, action)
                assert action["action"] == kind
                view = await browser.step(action)
            assert await browser.page.locator("[name=start_date]").input_value() == "2027-03-10"
            assert await browser.page.locator("[name=end_date]").input_value() == "2027-03-12"
            assert explicit_filter(view, goal, action)["action"] == "click"
        async with session({URL: html + SEARCH.replace("검색", "찾기")}) as (_, view):
            assert "form" not in view
            assert explicit_filter(view, GOAL, {"action": "open"}) is None

    asyncio.run(scenario())
