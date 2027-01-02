"""Check pixels in the actual JPEG returned by the worker. Synthetic pages only."""

import asyncio

from .test_widgets import HOME, OTHER, act, chromium, session

pytestmark = chromium


async def sample_mask(page, view, points, tolerance=18):
    assert view["jpeg"]
    # Decode in Chromium to avoid a separate image library. Allow JPEG color loss.
    return await page.evaluate(
        """async ([jpeg, points, tolerance]) => {
        const image = new Image();
        image.src = "data:image/jpeg;base64," + jpeg;
        await image.decode();
        const canvas = document.createElement("canvas");
        canvas.width = image.width;
        canvas.height = image.height;
        const ctx = canvas.getContext("2d");
        ctx.drawImage(image, 0, 0);
        return points.map(([x, y]) => {
            const [r,g,b] = ctx.getImageData(x, y, 1, 1).data;
            return Math.max(Math.abs(r-205), Math.abs(g-210), Math.abs(b-218)) < tolerance;
        });
    }""",
        [view["jpeg"], points, tolerance],
    )


async def check_masks(page, view, *, visible=(), masked=()):
    points = []
    for field in (*visible, *masked):
        node = page.locator(field) if isinstance(field, str) else field
        rect = await node.bounding_box()
        points.append([rect["x"] + 8, rect["y"] + rect["height"] / 2])
    actual = await sample_mask(page, view, points)
    assert actual == [False] * len(visible) + [True] * len(masked)


def test_gray_mask_rounds_outside_the_field_and_cleans_up(monkeypatch):
    async def scenario():
        from playwright.async_api import Error

        html = """<style>
          body {background:black}
          input {position:fixed; left:60px; top:60px; width:200px; height:44px;
                 margin:0; padding:0; border:none; background:white}
        </style><h1>테스트</h1><input type="password">"""
        async with session({HOME: html}) as (browser, view):
            page = browser.page
            corners = [(60, 60), (259, 60), (60, 103), (259, 103)]
            # JPEG ringing is strongest around corners on a black background.
            assert all(await sample_mask(page, view, corners, tolerance=30))
            await page.locator("input").evaluate("el => el.style.background = 'red'")
            changed = await browser.step({"action": "wait"})
            assert changed["jpeg"] == view["jpeg"]
            # The middle of the outer border is gray but the rounded corner is not.
            assert await sample_mask(page, view, [(58, 82), (58, 58)]) == [True, False]
            assert await page.evaluate("document.getAnimations().length") == 0

            async def interrupt(**kwargs):
                raise Error("interrupted")

            monkeypatch.setattr(page, "screenshot", interrupt)
            failed = await browser.step({"action": "wait"})
            assert not failed["jpeg"]
            assert await page.evaluate("document.getAnimations().length") == 0

    asyncio.run(scenario())


def test_public_query_and_filters_visible_before_and_after_typing():
    async def scenario():
        # Keep the sample 8px from the left on white padding, away from antialiased glyphs.
        html = """
        <style>
          input, select { background: white; padding-left: 24px; }
          select { appearance: none; border: 1px solid black; }
        </style>
        <form action="/search">
          <input name="q" type="search" aria-label="상품 검색">
          <input name="date" type="date" aria-label="날짜">
          <select name="sort" aria-label="정렬"><option>가격순</option></select>
          <button>검색</button>
        </form>
        <input type="number" name="min_price" aria-label="최소 가격">
        <span id="label">검색어</span><input id="by-label" aria-labelledby="label">
        <input type="password" id="secret"><input id="unknown">
        <textarea></textarea><div contenteditable>메모</div>"""
        async with session({HOME: html}) as (browser, view):
            public = ("[name=q]", "[name=date]", "select", "[name=min_price]", "#by-label")
            private = ("#secret", "#unknown", "textarea", "[contenteditable]")
            await check_masks(browser.page, view, visible=public, masked=private)
            filled = await act(browser, view, "fill", "상품 검색", "연필")
            await check_masks(browser.page, filled, visible=public, masked=private)
            assert await browser.page.locator("[name=q]").input_value() == "연필"
            assert "연필" not in str(filled["controls"])

    asyncio.run(scenario())


def test_sensitive_hints_override_search_and_filter_labels():
    async def scenario():
        html = """
        <h1>검색</h1>
        <input type="search" id="a" autocomplete="cc-number">
        <input type="search" id="b" autocomplete="one-time-code">
        <label>카드 번호 검색<input name="query" id="c"></label>
        <span id="hint">인증번호</span><input type="search" id="d" aria-labelledby="hint">
        <input type="password" name="q" id="e" aria-label="검색">
        <input type="text" name="otp" id="f" placeholder="검색">
        <input type="date" name="date" id="g" aria-label="생년월일">
        <input type="search" id="h" value="0000-0000-0000-0000">
        <input type="search" id="i" value="000000">
        <input type="text" id="j" aria-label="검색" autocomplete="username">
        <input type="text" id="k" aria-label="검색" placeholder="비밀번호">
        <input type="text" id="l" aria-label="검색" name="cardNumber">
        <form><input type="search" id="m"><input type="password"></form>
        <input type="text" name="order" id="n" value="internal">
        <input type="search" id="o" aria-describedby="hint">
        <input id="query" type="text" name="query" placeholder="검색어를 입력하세요">"""
        async with session({HOME: html}) as (browser, view):
            masked = tuple("#" + key for key in "abcdefghijklmno")
            await check_masks(browser.page, view, visible=("#query",), masked=masked)
            await browser.page.locator("#query").evaluate("el => el.type = 'password'")
            fresh = await browser.step({"action": "wait"})
            await check_masks(browser.page, fresh, masked=("#query",))

    asyncio.run(scenario())


def test_naver_query_visible_only_in_the_public_session():
    async def scenario():
        home = "https://www.naver.com/"
        html = '<h1>통합검색</h1><input id="query" name="query" autocomplete="off">'
        async with session({home: html}, home) as (browser, view):
            filled = await act(browser, view, "fill", "네이버 통합검색", "부산 여행")
            assert await browser.page.locator("#query").input_value() == "부산 여행"
            await check_masks(browser.page, filled, visible=("#query",))
        async with session({home: html}, home, public=False) as (browser, view):
            await check_masks(browser.page, view, masked=("#query",))

    asyncio.run(scenario())


def test_masking_covers_frames_and_open_shadow_roots():
    async def scenario():
        html = f"""<h1>검색</h1>
        <iframe src="/same"></iframe><iframe src="{OTHER}"></iframe>
        <div id="host"></div><script>
          document.getElementById("host").attachShadow({{mode:"open"}}).innerHTML =
            '<input name="shadow" type="search"><input name="unknown">';
        </script>"""
        frame = '<input type="search"><input type="password">'
        async with session({HOME: html, HOME + "same": frame, OTHER: frame}) as (browser, view):
            page = browser.page
            same = page.frame_locator('iframe[src="/same"]')
            other = page.frame_locator(f'iframe[src="{OTHER}"]')
            await check_masks(
                page,
                view,
                visible=("[name=shadow]", same.locator("[type=search]")),
                masked=(
                    "[name=unknown]",
                    same.locator("[type=password]"),
                    other.locator("[type=search]"),
                    other.locator("[type=password]"),
                ),
            )

    asyncio.run(scenario())
