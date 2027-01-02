"""Reach content far below the first view: find a word, and scroll without skipping."""

import asyncio

import pytest

from app.interaction.computer_use.actions import NextStep, step_tool
from app.interaction.computer_use.verification import Evidence, StopBrowsing

from .test_recovery import exercise, page
from .test_widgets import HOME, act, chromium, session


def filler(name, count=60):
    return "".join(f"<p>{name} 문단 {i}</p>" for i in range(count))


async def find(browser, view, word):
    return await browser.step(NextStep(action="find", value=word).command(view))


async def scroll(browser, view):
    return await browser.step(NextStep(action="scroll").command(view))


@chromium
def test_one_find_reaches_a_distant_link_that_can_be_followed():
    async def scenario():
        menu = "".join(f'<a href="/m/{i}">메뉴{i}</a> ' for i in range(40))
        near = "".join(f'<a href="/d/{i}">다른 구 {i}</a> ' for i in range(60))
        html = (
            f'<header style="position:sticky;top:0;height:70px;background:#fff">{menu}</header>'
            + filler("앞")
            + f'<p>{near}<a href="/jongno">종<b>로</b>구</a> 다음 설명</p>'
            + filler("뒤")
        )
        async with session({HOME: html, HOME + "jongno": "<h1>종로구 문서</h1>"}) as (b, v):
            assert "종로구" not in v["links"] and "종로구" not in v["text"]
            v = await find(b, v, " 종로구 ")
            assert v["found"] is True and v["match"] == "1/1"
            assert v["links"][0] == "종로구" and "다음 설명" in v["text"]
            # Below the header, not under it.
            y = await b.page.locator("a[href='/jongno']").evaluate(
                "e => e.getBoundingClientRect().top"
            )
            assert 70 <= y <= 200
            v = await act(b, v, "follow", "종로구")
            assert v["title"] == "" and v["text"] == "종로구 문서" and "found" not in v

    asyncio.run(scenario())


@chromium
def test_find_moves_to_the_next_match_wraps_and_ignores_case():
    async def scenario():
        html = "".join(
            f"{filler(name)}<h2>Total <i>Area</i> {name}</h2>" for name in ("가", "나", "다")
        )
        async with session({HOME: html + filler("끝")}) as (b, v):
            seen, places = [], []
            for _ in range(4):
                v = await find(b, v, "total  AREA")
                seen.append(v["match"])
                places.append(await b.page.evaluate("scrollY"))
            assert seen == ["1/3", "2/3", "3/3", "1/3"]
            assert places[0] < places[1] < places[2] and places[3] == places[0]
            # That view already contained the second match. A search after a scroll
            # continues below what was read.
            assert "Total Area 나" in v["text"]
            v = await scroll(b, v)
            v = await find(b, v, "total area")
            assert v["match"] == "3/3"

    asyncio.run(scenario())


@chromium
def test_missing_or_hidden_text_leaves_the_page_in_place():
    async def scenario():
        html = (
            filler("앞")
            + """<p>보이는 단어</p>
            <p hidden>비밀 숨김</p><p style="display:none">비밀 없음</p>
            <p style="visibility:hidden">비밀 투명</p><p aria-hidden="true">비밀 장식</p>
            <div style="height:0;overflow:hidden"><p>비밀 접힘</p></div>
            <details><summary>더 보기</summary>비밀 상세</details>
            <script>const x = "비밀 코드"</script>
            <input value="비밀 입력"><textarea>비밀 메모</textarea>"""
            + filler("뒤")
        )
        async with session({HOME: html}) as (b, v):
            v = await find(b, v, "보이는 단어")
            y = await b.page.evaluate("scrollY")
            assert v["found"] and y > 0
            missing = await find(b, v, "비밀")
            assert missing["found"] is False and "match" not in missing
            assert await b.page.evaluate("scrollY") == y
            assert (missing["text"], missing["links"]) == (v["text"], v["links"])

    asyncio.run(scenario())


@chromium
@pytest.mark.parametrize("sticky", ["", "position:sticky;top:0"])
def test_scrolling_loses_no_link_and_no_text(sticky):
    async def scenario():
        def row(n):
            links = "".join(f'<a href="/{n}/{i}">L{n}-{i}</a> ' for i in range(50))
            return f"<div>{links}<p>본문 {n} {'가나다라 ' * 90}끝{n}.</p></div>"

        # The last screen alone holds more links than one view.
        menu = "".join(f'<a href="/m/{i}">M{i}</a> ' for i in range(50))
        footer = "".join(f'<a href="/f/{i}">F{i}</a> ' for i in range(100))
        # One text node longer than the whole character limit.
        log = "<pre>" + "\n".join(f"기록 {i} {'x' * 60} 줄{i}." for i in range(150)) + "</pre>"
        html = f'<nav style="{sticky}">{menu}</nav>' + "".join(map(row, range(8))) + log + footer
        async with session({HOME: html}) as (b, v):
            links, text = set(v["links"]), v["text"]
            for steps in range(1, 40):
                if v["at_end"]:
                    break
                v = await scroll(b, v)
                assert len(v["links"]) <= 32 and len(v["text"]) <= 4800
                links.update(v["links"])
                text += v["text"]
            assert v["at_end"], steps
            expected = {f"L{n}-{i}" for n in range(8) for i in range(50)}
            expected |= {f"M{i}" for i in range(50)} | {f"F{i}" for i in range(100)}
            assert expected <= links
            assert all(f"끝{n}." in text for n in range(8))
            assert all(f"줄{i}." in text for i in range(150))

    asyncio.run(scenario())


@chromium
def test_scroll_passes_what_was_read_but_not_a_section_that_renders_late():
    async def scenario():
        html = (
            filler("앞", 90)
            + """<div id="late" style="height:1500px"></div>
            <script>new IntersectionObserver(([e]) => {
              if (e.isIntersecting) late.textContent = "늦게 나온 본문";
            }).observe(late)</script>"""
            + filler("뒤", 90)
        )
        async with session({HOME: html}) as (b, v):
            text, steps = v["text"], 0
            height = await b.page.evaluate("document.documentElement.scrollHeight")
            while not v["at_end"]:
                v = await scroll(b, v)
                text += v["text"]
                steps += 1
            assert "늦게 나온 본문" in text
            assert all(f"{name} 문단 {i}" in text for name in "앞뒤" for i in range(90))
            assert steps * 1000 < height

    asyncio.run(scenario())


@chromium
def test_find_works_inside_a_scrolling_panel_and_beside_a_long_result_list():
    async def scenario():
        results = "".join(f'<a href="/r/{i}">결과{i}</a><br>' for i in range(90))
        html = (
            f'<div style="height:560px;overflow:auto">{filler("앞")}<a href="/x">안쪽 링크</a>'
            f'{filler("뒤")}</div><div style="float:right;width:300px">{"<br>" * 30}'
            f'<a href="/side">옆 링크</a></div><div id="results">{results}</div>'
        )
        async with session({HOME: html}) as (b, v):
            assert v["links"][0] == "결과0"
            v = await find(b, v, "안쪽 링크")
            assert v["found"] and "안쪽 링크" in v["links"]
            y = await b.page.locator("a[href='/x']").evaluate("e => e.getBoundingClientRect().top")
            assert 0 <= y < 600
            v = await find(b, v, "옆 링크")
            assert v["links"][0] == "옆 링크" and len(v["links"]) == 32
            # The limit applies to the results first, and scrolling continues through them.
            seen = set(v["links"])
            while not v["at_end"]:
                v = await scroll(b, v)
                seen.update(v["links"])
            assert {f"결과{i}" for i in range(40, 90)} <= seen

    asyncio.run(scenario())


def test_find_is_an_ordinary_move_with_a_word():
    view = page(controls=[])
    assert NextStep(action="find", value="면적").command(view) == {
        "action": "find",
        "value": "면적",
    }
    for args in ({}, {"value": " "}, {"value": "면적", "index": 0}, {"value": "가" * 101}):
        with pytest.raises(ValueError):
            NextStep(action="find", **args).command(view)
    with pytest.raises(ValueError):
        NextStep(action="find", value="면적").command(page("editing"))
    for state in ("ready", "editing"):
        offered = step_tool(page(state))["parameters"]["properties"]["action"]["enum"]
        assert ("find" in offered) == ("done" in offered) == (state == "ready")


def test_repeated_find_continues_only_while_the_match_changes():
    move = {"action": "find", "value": "면적"}
    evidence = Evidence()
    evidence.observe(page(controls=[]), "open")
    # The matches share one view. The match itself still changes.
    for match in ("1/3", "2/3", "3/3", "1/3"):
        evidence.remember(move)
        evidence.observe(dict(page(controls=[]), found=True, match=match), "find")
    with pytest.raises(StopBrowsing, match="repeated"):
        evidence.remember(move)
    assert len(evidence.pages) == 1


def test_model_sees_which_word_was_not_found():
    import json

    from app.interaction.computer_use import agent

    from .test_preview import Script, tool

    move = {"action": "find", "value": "면적"}
    screen = dict(page(controls=[]), links=["다음"])
    model = Script(tool("NextStep", **move), tool("NextStep", action="done"))
    result, actions, _ = exercise([screen, dict(screen, found=False)], model=model)
    assert actions[-1] == move and result["status"] == "observed"
    sent = json.loads(model.calls[-1][-1].text.split("조회 자료\n")[1].splitlines()[0])
    assert sent["page"]["found"] is False and sent["tried"] == [move]
    assert "find" in agent.INSTRUCTIONS

    spare = tool("NextStep", action="done")
    repeated = Script(tool("NextStep", **move), tool("NextStep", **move), spare)
    failed, actions, _ = exercise([screen, dict(screen, found=False), screen], model=repeated)
    assert failed["reason"] == "invalid_action" and actions[1:] == [move]
    assert repeated.replies == [spare]
