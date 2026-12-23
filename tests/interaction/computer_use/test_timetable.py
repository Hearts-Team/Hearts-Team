"""Anonymous SRT lookup. Chromium tests use local HTML and no real POST target."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.interaction.computer_use.actions import SRT_HOME, NextStep, step_tool
from tests.interaction.computer_use.test_widgets import act, chromium, session

TRIP = {
    "departure": "0551",
    "arrival": "0020",
    "from": "수서",
    "to": "부산",
    "day": "2026.12.25",
    "time": "000000",
}
GOAL = "SRT에서 수서 출발 부산 도착 2026-12-25 열차 조회"
LOOKUP = NextStep(action="lookup", index=0)


def test_only_requested_direction_date_and_site():
    from app.interaction.computer_use.agent import initial_action

    assert initial_action("SRT", GOAL.replace("에서", ""))["url"] == "https://etk.srail.kr/"
    view = dict(url=SRT_HOME, state="ready", links=[], controls=[dict(action="lookup", trip=TRIP)])
    assert "lookup" in step_tool(view)["parameters"]["properties"]["action"]["enum"]
    assert LOOKUP.command(view, GOAL) == {"action": "lookup", "index": 0}
    assert LOOKUP.command(view, "에스알티 12월 25일 수서에서 부산 시간표")
    for goal in (
        GOAL.replace("수서", "동탄"),
        GOAL.replace("수서 출발 부산 도착", "부산에서 수서"),
        GOAL.replace("수서 출발 부산 도착", "수서 도착 부산 출발"),
        GOAL.replace("부산", "동부산"),
        GOAL.replace("2026-12-25", "2026-12-26"),
        GOAL.replace("2026-12-25", ""),
        GOAL.replace("SRT", "코레일"),
        GOAL.replace("열차 조회", "날짜 검색"),
        GOAL + "하지 마",
        GOAL + " 후 예약해줘",
        GOAL + " 취소하고 결제",
    ):
        with pytest.raises(ValueError):
            LOOKUP.command(view, goal)
    for overrides in (
        dict(url=SRT_HOME + "?next=x"),
        dict(state="stale"),
        dict(controls=[dict(action="lookup", trip=TRIP, frame="etk.srail.kr")]),
        dict(controls=[dict(trip=TRIP)]),
    ):
        with pytest.raises(ValueError):
            LOOKUP.command({**view, **overrides}, GOAL)
    with pytest.raises(ValueError):
        NextStep(action="lookup", index=0, value="extra").command(view, GOAL)


# Synthetic pages use the observed field names, no live content, cookies or credentials.
POPUP = "https://etk.srail.kr/hpg/hra/01/selectCalendarInfo.do"
FORM = """<form method="post" id="search-form" action="/hpg/hra/01/selectScheduleList.do?pageId=TK0101010000">
<input type=hidden name=stlbTrnClsfCd value=05><input type=hidden name=trnGpCd value=109>
<input type=hidden name=psgNum><input type=hidden name=seatAttCd value=015>
<input type=hidden name=isRequest value=Y><input type=hidden name=key>
<input type=hidden name=psgInfoPerPrnb1><input type=hidden name=psgInfoPerPrnb5><input type=hidden name=srchDvNm>
<select id=dptRsStnCd name=dptRsStnCd aria-label="출발역 선택"><option value="0551">수서</option></select>
<select id=arvRsStnCd name=arvRsStnCd aria-label="도착역 선택"><option value="0020">부산</option></select>
<input readonly name=dptDt id=cal value="2026.12.25">
<select id=dptTm name=dptTm><option value="000000">00시 이후</option></select>
<button type="button" onclick="window.open('/hpg/hra/01/selectCalendarInfo.do')">달력 열기</button>
<button type="button" onclick="lookup(this.form)">조회</button>
</form>
<script>function lookup(f){
    f.action=f.action.replace("TK0101010000","TK0101011000");
    f.elements.key.value="example";
    f.psgNum.value="1";f.psgInfoPerPrnb1.value="1";f.psgInfoPerPrnb5.value="0";
    f.dptDt.value="20261225";
    f.submit();
}</script>"""
DAYS = """<table><tr><td><a href="#none" onclick="selectDateInfo('20261225'); return false;">25</a></td></tr></table>
<script>function selectDateInfo() {window.opener.document.getElementById('cal').value='2026.12.25';window.close()}</script>"""
TABLE = """<input name=dptDt readonly value="2026.12.25">
<table><tr><th>열차 종류</th><th>출발역</th><th>도착역</th></tr>
<tr><td>SRT</td><td>수서 10:10</td><td>부산 12:45</td></tr>
<tr hidden><td>SRT</td><td>수서 12:10</td><td>부산 14:45</td></tr>
</table><a href="/reserve">예약</a><button>결제</button>"""
WRAPPER = """
const transport = document.createElement('form');
transport.method='post';
transport.action='/dynaPath/'+'a'.repeat(50)+'/'+'b'.repeat(20)+'?pageId=TK0101011000';
transport.innerHTML='<input type=hidden name=jba_ value=demo>';
document.body.appendChild(transport);
transport.submit();"""


def stub_post(monkeypatch, body):
    from playwright.async_api import Route

    calls = []
    fulfill = Route.fulfill

    async def send(route, **options):
        calls.append(options)
        return SimpleNamespace(
            status=200, headers={"content-type": "text/html"}, dispose=AsyncMock()
        )

    async def deliver(route, **options):
        if "response" in options:
            options = dict(body=body, content_type="text/html; charset=utf-8")
        await fulfill(route, **options)

    monkeypatch.setattr(Route, "fetch", send)
    monkeypatch.setattr(Route, "fulfill", deliver)
    return calls


async def select_trip(browser, view):
    for name, station in [("출발역 선택", "수서"), ("도착역 선택", "부산")]:
        assert not any(c.get("action") == "lookup" for c in view["controls"])
        view = await act(browser, view, "pick", name, station)
    assert not any(c.get("action") == "lookup" for c in view["controls"])
    calendar = await act(browser, view, "view", "달력 열기")
    view = await act(browser, calendar, "date", "출발일", "2026-12-25")
    index = next(i for i, c in enumerate(view["controls"]) if c.get("action") == "lookup")
    return NextStep(action="lookup", index=index).command(view, GOAL)


@chromium
@pytest.mark.parametrize("wrapped", [False, True])
def test_one_verified_post_is_terminal(monkeypatch, wrapped):
    async def scenario():
        html = FORM.replace("f.submit();", WRAPPER) if wrapped else FORM
        async with session({SRT_HOME: html, POPUP: DAYS}, SRT_HOME) as (browser, view):
            calls = stub_post(monkeypatch, TABLE)
            command = await select_trip(browser, view)
            result = await browser.step(command)
            assert calls == [dict(max_redirects=0, max_retries=0, timeout=12000)]
            assert result["url"] == SRT_HOME and result["state"] == "ready"
            assert "10:10 → 12:45" in result["text"] and "12:10" not in result["text"]
            assert result["at_end"] and not result["controls"] and not result["links"]
            assert all(
                term not in str(result) for term in ("example", "dynaPath", "jba_", "결제", "예약")
            )
            assert await browser.step(command) == {"error": "unsupported_request"}
            assert len(calls) == 1

    asyncio.run(scenario())


@chromium
@pytest.mark.parametrize(
    ("change", "response", "error"),
    [
        ("", "예약발매시스템 접속 제한 안내. 접속이 일시적으로 제한되었습니다.", "site_blocked"),
        ("", TABLE.replace("12.25", "12.26"), "unverified"),
        ("", TABLE.replace("수서", "동탄"), "unverified"),
        ("", "해당 스케줄에 열차가 없습니다.", "unverified"),
        ('f.action="/reserve";', "", "unsupported_request"),
        ('f.psgNum.value="2";', "", "unsupported_request"),
        (
            'f.insertAdjacentHTML("beforeend","<input name=pay value=yes>");',
            "",
            "unsupported_request",
        ),
    ],
)
def test_changed_submission_or_unverified_result(monkeypatch, change, response, error):
    async def scenario():
        html = FORM.replace("f.submit();", change + "f.submit();")
        async with session({SRT_HOME: html, POPUP: DAYS}, SRT_HOME) as (browser, view):
            command = await select_trip(browser, view)
            calls = stub_post(monkeypatch, response)
            assert await browser.step(command) == {"error": error}
            assert len(calls) == (0 if change else 1)

    asyncio.run(scenario())


def test_route_is_bound_to_one_exact_request():
    pytest.importorskip("playwright.async_api")
    from app.interaction.computer_use.timetable import matches_request

    page = SimpleNamespace(url=SRT_HOME, main_frame=object())
    headers = {
        "origin": "https://etk.srail.kr",
        "referer": SRT_HOME,
        "content-type": "application/x-www-form-urlencoded",
    }
    url = "https://etk.srail.kr/dynaPath/" + "a" * 50 + "/" + "b" * 20 + "?pageId=TK0101011000"
    body = "jba_=demo"
    record = dict(
        method="POST",
        url=url,
        headers=headers,
        post_data_buffer=body.encode(),
        resource_type="document",
        frame=page.main_frame,
        redirected_from=None,
        is_navigation_request=lambda: True,
    )

    def check(**changes):
        return matches_request(SimpleNamespace(**{**record, **changes}), page, (url, body))

    assert check()
    for updates in [
        dict(url=url + "&pay=true"),
        dict(method="DELETE"),
        dict(frame=object()),
        dict(resource_type="xhr"),
        dict(redirected_from=object()),
        dict(is_navigation_request=lambda: False),
        dict(post_data_buffer=b"jba_=substituted"),
        *[
            dict(headers={**headers, key: val})
            for key, val in [
                ("referer", "https://etk.srail.kr/other"),
                ("origin", "https://other.invalid"),
                ("content-type", "application/json"),
                ("authorization", "unexpected"),
                ("x-http-method-override", "DELETE"),
            ]
        ],
    ]:
        assert not check(**updates)
    for other in [
        url.replace("TK0101011000", "TK0101010000"),
        url.replace("etk.srail.kr", "etk.srail.kr.example.invalid"),
        url.split("/dynaPath/")[0] + "/reserve",
        url.replace("https", "http"),
    ]:
        assert not matches_request(SimpleNamespace(**{**record, "url": other}), page, (other, body))
    for invalid in ["jba_=demo&extra=1", "unknown=demo", "jba_=" + "b" * 16384]:
        assert not matches_request(
            SimpleNamespace(**{**record, "post_data_buffer": invalid.encode()}),
            page,
            (url, invalid),
        )


@pytest.mark.parametrize(
    ("status", "content_type", "reason"),
    [
        (307, "text/html", "http_error"),
        (308, "text/html", "http_error"),
        (403, "text/html", "site_blocked"),
        (200, "application/json", "unsupported_request"),
    ],
)
def test_no_replay_or_redirect(status, content_type, reason):
    pytest.importorskip("playwright.async_api")
    from app.interaction.computer_use.timetable import Timetable

    async def scenario():
        gate = Timetable()
        page = SimpleNamespace(url=SRT_HOME, main_frame=object())
        url = "https://etk.srail.kr/dynaPath/" + "a" * 50 + "/" + "b" * 20 + "?pageId=TK0101011000"
        headers = {
            "origin": "https://etk.srail.kr",
            "referer": SRT_HOME,
            "content-type": "application/x-www-form-urlencoded",
        }
        req = SimpleNamespace(
            url=url,
            headers=headers,
            method="POST",
            post_data_buffer=b"jba_=demo",
            resource_type="document",
            frame=page.main_frame,
            is_navigation_request=lambda: True,
            redirected_from=None,
        )
        resp = SimpleNamespace(
            status=status,
            headers={"content-type": content_type, "location": "https://other.invalid/"},
            dispose=AsyncMock(),
        )
        route = SimpleNamespace(request=req, abort=AsyncMock(), fetch=AsyncMock(return_value=resp))
        await gate.intercept(route, page)
        route.fetch.assert_not_called()
        gate.witness = asyncio.get_running_loop().create_future()
        gate.witness.set_result((url, "jba_=demo"))
        gate.active = True
        await asyncio.gather(gate.intercept(route, page), gate.intercept(route, page))
        route.fetch.assert_awaited_once_with(max_redirects=0, max_retries=0, timeout=12000)
        assert route.abort.await_count == 3 and gate.error == reason
        resp.dispose.assert_awaited_once()

    asyncio.run(scenario())
