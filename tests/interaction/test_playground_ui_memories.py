"""실제 Chromium에서 Playground 기억 동의·수정·삭제, 키 사용량, 지표 대화상자와 메일 목록을 검증한다."""

from urllib.parse import urlsplit

import pytest

from .test_playground_ui import WEB, reload_playground
from .test_playground_ui import browser as browser
from .test_playground_ui import playground as playground

pytestmark = pytest.mark.chromium


@pytest.fixture
def memories(playground):
    """기억이 켜진 가상 서버.

    failing은 처리하지 않고, lost는 처리한 뒤 503을 돌려준다. holding은 held를 부를 때까지 답하지 않는다.
    """
    page, _, _ = playground
    server = {
        "consent": {"agreed": False, "decided_at": None},
        "items": [],
        "sent": [],
        "failing": set(),
        "lost": set(),
        "holding": set(),
        "held": [],
        "refused": None,
    }
    unavailable = {"status": 503, "json": {"detail": "확인하지 못했습니다."}}

    def process(method, path, data):
        if path == "/runs/memory/sensitive-consent":
            if method == "PUT":
                agreed = data["agreed"]
                server["consent"] = {"agreed": agreed, "decided_at": "2026-12-29T01:00:00Z"}
                if not agreed:
                    server["items"] = [i for i in server["items"] if not i["sensitive"]]
            return {"json": server["consent"]}
        if method == "DELETE":
            left = [i for i in server["items"] if not path.endswith(i["memory_id"])]
            found = len(left) < len(server["items"])
            server["items"] = left
            return {"status": 204} if found else {"status": 404, "json": {}}
        if method == "PUT":
            for item in server["items"]:
                if path.endswith(item["memory_id"]):
                    if refused := server["refused"]:
                        return {"status": refused[0], "json": {"detail": refused[1]}}
                    day = item["text"].removeprefix(item["content"])
                    text = data["text"].strip()
                    item |= {
                        "memory_id": item["memory_id"] + "-edited",
                        "text": text + day,
                        "content": text,
                    }
                    return {"json": item}
            return {"status": 404, "json": {}}
        return {"json": {"items": server["items"]}}

    def handle(route):
        method = route.request.method
        path = urlsplit(route.request.url).path
        data = route.request.post_data_json
        if method != "GET":
            server["sent"].append((method, path, data))
        if (method, path) in server["failing"]:
            return route.fulfill(**unavailable)
        if (method, path) in server["holding"]:
            # 조회는 요청한 때의 값을 늦게 돌려주고, 변경은 답할 때 처리한다.
            reply = process(method, path, data) if method == "GET" else None
            server["held"].append(lambda: route.fulfill(**(reply or process(method, path, data))))
            return
        reply = process(method, path, data)
        route.fulfill(**(unavailable if (method, path) in server["lost"] else reply))

    page.route(
        "**/config",
        lambda route: route.fulfill(json={"default_mode": "mock", "memory_enabled": True}),
    )
    page.route("**/runs/memory**", handle)
    reload_playground(page)
    return page, server


def saved(memory_id, text, *, sensitive=False, expires_at=None):
    return {
        "memory_id": memory_id,
        "text": text,
        "content": text.split(" (2026")[0],
        "about_user": True,
        "sensitive": sensitive,
        "expires_at": expires_at,
    }


def test_sensitive_consent_is_informed_and_withdrawal_clears_the_list(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [
        saved("m1", "가상 알레르기", sensitive=True),
        saved("m2", "가상 취향"),
    ]
    consent = "/runs/memory/sensitive-consent"
    prompt = page.locator("#consentPrompt")
    prompt.click()
    panel = page.get_by_role("dialog")
    agree = panel.get_by_role("button", name="동의", exact=True)
    expect(agree).to_be_visible()
    for fact in ("목적", "항목", "보관 기간", "거부할 권리와 불이익"):
        expect(panel.get_by_text(fact, exact=True)).to_be_visible()
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    assert not server["sent"]

    server["failing"].add(("PUT", consent))
    agree.click()
    expect(panel).to_contain_text("선택을 저장했는지 확인하지 못했습니다")
    server["failing"].clear()
    agree.click()
    expect(panel).to_contain_text("동의함")
    expect(prompt).to_be_hidden()
    assert server["sent"] == [("PUT", consent, {"agreed": True})] * 2

    withdraw = panel.get_by_role("button", name="동의 철회")
    page.once("dialog", lambda dialog: dialog.dismiss())
    withdraw.click()
    assert len(server["sent"]) == 2
    page.once("dialog", lambda dialog: dialog.accept())
    withdraw.click()
    expect(panel).to_contain_text("동의하지 않음")
    expect(panel.locator("li")).to_have_count(1)
    expect(panel.locator("li")).to_contain_text("가상 취향")
    assert server["sent"][-1] == ("PUT", consent, {"agreed": False})
    # 거절도 선택이다. 다시 열 때마다 권하지 않는다.
    reload_playground(page)
    page.get_by_role("button", name="기억", exact=True).click()
    expect(panel).to_contain_text("동의하지 않음")
    expect(prompt).to_be_hidden()


def test_lost_consent_response_shows_what_the_server_stored(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["lost"].add(("PUT", "/runs/memory/sensitive-consent"))
    page.on("dialog", lambda dialog: dialog.accept())
    page.locator("#consentPrompt").click()
    panel = page.get_by_role("dialog")
    panel.get_by_role("button", name="동의", exact=True).click()
    expect(panel).to_contain_text("선택을 저장했는지 확인하지 못했습니다")
    expect(panel).to_contain_text("동의함")
    expect(page.locator("#consentPrompt")).to_be_hidden()
    panel.get_by_role("button", name="동의 철회").click()
    expect(panel).to_contain_text("동의하지 않음 ·")
    expect(panel.get_by_role("button", name="동의 철회")).to_have_count(0)


def test_withdrawn_memories_never_reappear_while_requests_are_pending(memories):
    from playwright.sync_api import expect

    page, server = memories
    consent = ("PUT", "/runs/memory/sensitive-consent")
    listing = ("GET", "/runs/memory")
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True), saved("m2", "가상 취향")]
    page.on("dialog", lambda dialog: dialog.accept())
    opener = page.get_by_role("button", name="기억", exact=True)
    opener.click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    expect(rows).to_have_count(2)

    # 철회를 보낸 뒤 창을 닫았다가 응답 전에 다시 연다.
    server["holding"].add(consent)
    with page.expect_request("**/sensitive-consent"):
        panel.get_by_role("button", name="동의 철회").click()
    # 응답을 기다리는 동안에도 지우는 중인 글과 예전 선택을 보여 주지 않는다.
    expect(rows).to_have_count(0)
    expect(panel).not_to_contain_text("동의함")
    page.keyboard.press("Escape")
    opener.click()
    expect(panel).to_contain_text("동의 여부를 불러오는 중입니다")
    page.wait_for_timeout(200)
    expect(panel).not_to_contain_text("동의함")
    expect(rows).to_have_count(0)
    server["held"].pop()()
    expect(panel).to_contain_text("동의하지 않음 ·")
    expect(rows).to_have_count(1)

    # 새 목록이 늦게 와도 지운 글을 남겨 두지 않는다.
    server["holding"].clear()
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True)]
    page.keyboard.press("Escape")
    opener.click()
    expect(rows).to_have_count(1)
    server["holding"].add(listing)
    with page.expect_request("**/runs/memory"):
        panel.get_by_role("button", name="동의 철회").click()
    expect(panel).to_contain_text("민감정보는 남아 있지 않습니다")
    expect(panel).not_to_contain_text("가상 알레르기")
    server["held"].pop()()
    expect(panel).to_contain_text("저장된 기억이 없습니다")


def test_list_requested_before_withdrawal_is_ignored_when_it_arrives_late(memories):
    from playwright.sync_api import expect

    page, server = memories
    listing = ("GET", "/runs/memory")
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True), saved("m2", "가상 취향")]
    page.on("dialog", lambda dialog: dialog.accept())
    server["holding"].add(listing)
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    withdraw = panel.get_by_role("button", name="동의 철회")
    expect(withdraw).to_be_visible()
    page.wait_for_timeout(100)
    server["holding"].clear()
    withdraw.click()
    expect(panel.locator("li")).to_have_count(1)
    with page.expect_response("**/runs/memory"):
        server["held"].pop()()
    page.wait_for_timeout(100)
    expect(panel.locator("li")).to_have_count(1)
    expect(panel).not_to_contain_text("가상 알레르기")


def test_unanswered_delete_does_not_block_the_screen_forever(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 취향")]
    page.on("dialog", lambda dialog: dialog.accept())
    opener = page.get_by_role("button", name="기억", exact=True)
    opener.click()
    panel = page.get_by_role("dialog")
    expect(panel.locator("li")).to_have_count(1)
    # 제한 시간을 기다리지 않고 시험이 정한 때에 끝낸다.
    page.evaluate("""() => {
      window.limits = [];
      AbortSignal.timeout = ms => {
        const limit = new AbortController();
        window.limits.push([ms, limit]);
        return limit.signal;
      };
    }""")
    server["holding"].add(("DELETE", "/runs/memory/m1"))
    with page.expect_request("**/runs/memory/m1"):
        panel.locator("li").get_by_role("button", name="삭제").click()
    page.keyboard.press("Escape")
    opener.click()
    expect(panel).to_contain_text("동의 여부를 불러오는 중입니다")
    # 서버가 변경을 끝낼 수 있는 시간(약 55초)보다 먼저 포기하면 다시 읽은 목록이 틀릴 수 있다.
    assert page.evaluate("limits.length === 1 && limits[0][0] > 60000")
    page.evaluate("limits[0][1].abort()")
    expect(panel.get_by_role("button", name="동의", exact=True)).to_be_visible()
    expect(panel.locator("li")).to_have_count(1)


def test_unknown_consent_is_not_described_as_shown(memories):
    from playwright.sync_api import expect

    page, server = memories
    consent = "/runs/memory/sensitive-consent"
    page.locator("#consentPrompt").click()
    panel = page.get_by_role("dialog")
    agree = panel.get_by_role("button", name="동의", exact=True)
    expect(agree).to_be_visible()
    server["lost"].update({("PUT", consent), ("GET", consent)})
    agree.click()
    expect(panel).to_contain_text("'다시 시도'를 눌러 현재 상태를 확인해 주세요")
    expect(panel).not_to_contain_text("위에 표시된")
    server["lost"].clear()
    panel.get_by_role("button", name="다시 시도").click()
    expect(panel).to_contain_text("동의함")


def test_stale_answer_does_not_ask_again_after_a_choice_in_another_tab(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["holding"].add(("GET", "/runs/memory/sensitive-consent"))
    with page.expect_request("**/sensitive-consent"):
        reload_playground(page)
    page.wait_for_timeout(100)
    server["holding"].clear()
    server["consent"] = {"agreed": True, "decided_at": "2026-12-29T01:00:00Z"}
    page.get_by_role("button", name="기억", exact=True).click()
    expect(page.get_by_role("dialog")).to_contain_text("동의함")
    with page.expect_response("**/sensitive-consent"):
        server["held"].pop()()
    page.wait_for_timeout(100)
    expect(page.locator("#consentPrompt")).to_be_hidden()


def test_failed_delete_is_not_reported_after_withdrawal_removed_the_memory(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True)]
    page.on("dialog", lambda dialog: dialog.accept())
    deletes = []
    page.route("**/runs/memory/m1", deletes.append)
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    with page.expect_request("**/runs/memory/m1"):
        panel.locator("li").get_by_role("button", name="삭제").click()
    panel.get_by_role("button", name="동의 철회").click()
    expect(panel).to_contain_text("민감정보는 남아 있지 않습니다")
    deletes.pop().fulfill(status=503, json={})
    expect(panel).to_contain_text("저장된 기억이 없습니다")
    expect(panel).not_to_contain_text("지웠는지 확인하지 못했습니다")


def test_refusal_does_not_erase_memories_agreed_to_in_another_tab(memories):
    from playwright.sync_api import expect

    page, server = memories
    page.locator("#consentPrompt").click()
    panel = page.get_by_role("dialog")
    refuse = panel.get_by_role("button", name="동의하지 않음")
    expect(refuse).to_be_visible()
    server["consent"] = {"agreed": True, "decided_at": "2026-12-29T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True)]
    refuse.click()
    expect(panel).to_contain_text("다른 화면에서 이미 동의했습니다")
    expect(panel.locator("li")).to_have_count(1)
    assert not server["sent"]


def test_late_startup_answer_does_not_ask_for_consent_again(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["holding"].add(("GET", "/runs/memory/sensitive-consent"))
    with page.expect_request("**/sensitive-consent"):
        reload_playground(page)
    page.wait_for_timeout(100)
    server["holding"].clear()
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    panel.get_by_role("button", name="동의", exact=True).click()
    expect(panel).to_contain_text("동의함")
    with page.expect_response("**/sensitive-consent"):
        server["held"].pop()()
    page.wait_for_timeout(100)
    expect(page.locator("#consentPrompt")).to_be_hidden()


@pytest.mark.parametrize("timezone", ["Asia/Seoul", "Pacific/Auckland"])
def test_expiry_shows_the_last_day_in_seoul(memories, timezone):
    from playwright.sync_api import expect

    page, server = memories
    page.context.new_cdp_session(page).send(
        "Emulation.setTimezoneOverride", {"timezoneId": timezone}
    )
    # 서울 시간 1월 4일 0시에 끝나므로 마지막 날은 3일이다.
    server["items"] = [saved("m1", "가상 일정", expires_at="2027-01-03T15:00:00Z")]
    page.get_by_role("button", name="기억", exact=True).click()
    expect(page.get_by_role("dialog").locator("li")).to_contain_text("2027. 1. 3.까지")


def test_memories_show_plain_text_and_delete_only_after_confirmation(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [
        saved("m1", "<b>가상</b> 일정"),
        saved("m2", "가" * 300),
        saved("m3", "이미 지운 기억"),
    ]
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    expect(rows).to_have_count(3)
    expect(rows.first).to_contain_text("<b>가상</b> 일정")
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")

    remove = rows.first.get_by_role("button", name="삭제")
    page.once("dialog", lambda dialog: dialog.dismiss())
    remove.click()
    assert not server["sent"]
    page.on("dialog", lambda dialog: dialog.accept())
    server["failing"].add(("DELETE", "/runs/memory/m1"))
    remove.click()
    expect(panel).to_contain_text("지웠는지 확인하지 못했습니다")
    expect(rows).to_have_count(3)
    server["failing"].clear()
    remove.click()
    expect(rows).to_have_count(2)
    expect(rows.first.get_by_role("button", name="삭제")).to_be_focused()
    # 다른 탭에서 먼저 지웠으면 404가 온다.
    server["items"] = server["items"][:1]
    rows.last.get_by_role("button", name="삭제").click()
    expect(rows).to_have_count(1)
    rows.last.get_by_role("button", name="삭제").click()
    expect(panel).to_contain_text("저장된 기억이 없습니다")
    assert not server["items"]


def test_memory_is_edited_in_place(memories):
    from playwright.sync_api import expect

    page, server = memories
    day = " (2026-12-24 목요일에 한 말)"
    server["items"] = [saved("m1", "<b>가상</b> 일정" + day), saved("m2", "가상 취향")]
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    rows.first.get_by_role("button", name="고치기").click()
    text = panel.get_by_label("고칠 글")
    # 날짜는 서버가 다시 붙이므로 입력란에 넣지 않는다.
    expect(text).to_have_value("<b>가상</b> 일정")
    expect(text).to_be_focused()
    expect(rows.first).to_contain_text("되돌릴 수 없습니다")
    save = panel.get_by_role("button", name="저장", exact=True)
    expect(save).to_be_disabled()
    text.fill("   ")
    expect(save).to_be_disabled()
    panel.get_by_role("button", name="취소").click()
    expect(rows.first.get_by_role("button", name="고치기")).to_be_focused()
    assert not server["sent"]

    rows.first.get_by_role("button", name="고치기").click()
    text.fill("<i>바꾼</i> 일정")
    # 저장하지 못한 이유를 보여 주고 쓰던 글을 남긴다.
    server["refused"] = (409, "민감정보 기억에 동의한 뒤 다시 저장해 주세요.")
    save.click()
    expect(rows.first).to_contain_text("동의한 뒤 다시 저장해 주세요")
    expect(text).to_have_value("<i>바꾼</i> 일정")
    expect(text).to_be_focused()
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    server["refused"] = None
    save.click()
    expect(rows.first).to_contain_text("<i>바꾼</i> 일정" + day)
    expect(rows).to_have_count(2)
    expect(panel).to_contain_text("기억을 고쳤습니다")
    expect(rows.first.get_by_role("button", name="고치기")).to_be_focused()
    # 고친 뒤 바뀐 ID로 다시 고친다.
    rows.first.get_by_role("button", name="고치기").click()
    text.fill("또 바꾼 일정")
    save.click()
    expect(rows.first).to_contain_text("또 바꾼 일정")


def test_unconfirmed_edit_is_not_reported_as_saved_or_refused(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 일정"), saved("m2", "가상 취향")]
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    rows.first.get_by_role("button", name="고치기").click()
    panel.get_by_label("고칠 글").fill("바꾼 일정")
    save = panel.get_by_role("button", name="저장", exact=True)

    def lose(route):
        # 서버에는 저장됐지만 응답을 받지 못했다.
        server["items"][0] = saved("m9", "바꾼 일정")
        route.abort()

    page.route("**/runs/memory/m1", lose)
    save.click()
    expect(rows.first).to_contain_text("고쳤는지 확인하지 못했습니다")
    page.unroute("**/runs/memory/m1", lose)
    # 다시 저장하면 서버에 실제로 남은 목록을 보여 준다.
    save.click()
    expect(panel).to_contain_text("이미 고쳤거나 지웠거나")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("바꾼 일정")
    expect(panel.get_by_label("고칠 글")).to_have_count(0)


def test_memories_are_read_only_while_the_server_does_not_remember(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 일정")]
    page.route(
        "**/config",
        lambda route: route.fulfill(json={"default_mode": "mock", "memory_enabled": False}),
    )
    reload_playground(page)
    page.get_by_role("button", name="기억", exact=True).click()
    row = page.get_by_role("dialog").locator("li")
    expect(row.get_by_role("button", name="삭제")).to_be_visible()
    expect(row.get_by_role("button", name="고치기")).to_have_count(0)


def test_failed_memory_list_is_not_shown_as_empty(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 취향")]
    server["failing"].add(("GET", "/runs/memory"))
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    expect(panel).to_contain_text("기억을 불러오지 못했습니다")
    expect(panel).not_to_contain_text("저장된 기억이 없습니다")
    server["failing"].clear()
    panel.get_by_role("button", name="다시 시도").click()
    expect(panel.locator("li")).to_have_count(1)


@pytest.mark.parametrize(
    ("viewer", "team", "path"),
    [
        ("member", False, "/runs/usage?days="),
        ("reader", False, "/runs/usage?days="),
        ("reader", True, "/runs/usage/team?days="),
        ("admin", True, "/admin/developer/keys?usage_days="),
    ],
)
def test_key_usage_dialog(playground, viewer, team, path):
    from playwright.sync_api import expect

    page, _, _ = playground
    origin = "https://playground.example.invalid"
    admin = viewer == "admin"
    base = "/admin" if admin else ""
    config = dict(
        default_mode="mock",
        shared=True,
        web_session=not admin,
        developer_keys=admin,
        team_usage=viewer == "reader",
        tools=[],
        system_prompt="테스트",
        max_model_calls=2,
        max_tool_calls=1,
    )
    total = dict(
        requests=2,
        retries=1,
        input_tokens=1000,
        output_tokens=400,
        total_tokens=1400,
        cache_read_tokens=500,
        cache_write_tokens=0,
        estimated_cost_usd=0.002525,
        cache_savings_usd=0.000475,
        missing_usage_requests=0,
        unpriced_requests=0,
    )
    report = dict(
        start_date="2026-01-01",
        end_date="2026-01-30",
        persistent=True,
        total=total,
        models=[dict(model_id="gpt-6.1-terra", **total)],
        daily_budget=dict(
            limit_usd=0.0025,
            spent_usd=0.002,
            reserved_usd=0.0001,
            remaining_usd=0.0004,
            status="warning",
        ),
        # 응답에 실려 오더라도 관리자 화면에만 표시한다.
        background_daily_budget=dict(
            limit_usd=0.0012,
            spent_usd=0.0004,
            reserved_usd=0.0001,
            remaining_usd=0.0007,
            status="ok",
        ),
    )
    if team:
        key_id = "12345678-test" if admin else "12345678"
        report["keys"] = [dict(developer="개발자", id=key_id, usage=total)]
        if not admin:
            report.pop("daily_budget")
    if admin:
        report["keys"][0]["daily_budget"] = dict(
            limit_usd=0, spent_usd=0, reserved_usd=0, remaining_usd=0, status="exhausted"
        )
        page.route("**/admin/", lambda route: route.fulfill(path=WEB / "index.html"))
    page.route("**" + base + "/config", lambda route: route.fulfill(json=config))
    page.route(origin + path + "30", lambda route: route.fulfill(json=report))
    page.route(
        origin + path + "7",
        lambda route: route.fulfill(
            json=report
            | {
                "total": dict(
                    total,
                    estimated_cost_usd=None,
                    unpriced_requests=1,
                    known_cost_usd=0.001,
                    missing_usage_requests=1,
                )
            }
        ),
    )
    page.route(
        origin + path + "1", lambda route: route.fulfill(status=503, json={"detail": "조회 실패"})
    )
    page.goto(origin + base + "/")
    page.locator("#connection.ready").wait_for()
    page.locator("#settings").click()
    personal = page.get_by_role("button", name="내 API 키 사용량")
    shared = page.get_by_role("button", name="팀 API 키 사용량")
    expect(personal).to_have_count(int(not admin))
    expect(page.get_by_role("button", name="개선용 사용 기록")).to_have_count(int(not admin))
    expect(shared).to_have_count(int(viewer != "member"))
    expect(page.get_by_role("button", name="팀 API 키 관리")).to_have_count(int(admin))
    with page.expect_request(origin + path + "30") as request:
        (shared if team else personal).click()
    assert request.value.method == "GET"
    panel = page.locator(".usage-report")
    expect(panel).to_contain_text("1,400")
    expect(panel).to_contain_text("gpt-6.1-terra")
    expect(panel).to_contain_text("캐시 절감 $0.000475")
    expect(panel.get_by_text("개발자 · 12345678", exact=True)).to_have_count(int(team))
    budget = panel.locator(".daily-budget").first
    if team and not admin:
        expect(budget).to_have_count(0)
    else:
        expect(budget).to_contain_text(("서버 전체" if admin else "내 API 키") + " · 오늘 예산")
        expect(budget).to_contain_text("한도 $0.0025 · 사용 $0.002 · 예약 $0.0001 · 잔액 $0.0004")
        expect(budget).to_contain_text("80% 이상")
    background = panel.locator(".daily-budget").filter(has_text="백그라운드 · 오늘 예산")
    if admin:
        expect(panel.locator(".usage-summary")).to_contain_text("개인 키 합산 예상 비용")
        expect(panel.locator(".daily-budget").nth(1)).to_contain_text("백그라운드 · 오늘 예산")
        expect(background).to_contain_text(
            "한도 $0.0012 · 사용 $0.0004 · 예약 $0.0001 · 잔액 $0.0007"
        )
        expect(background).to_contain_text("서버 전체 예산에 포함")
        expect(background).to_contain_text("최대 $0.0004")
        expect(panel.locator(".usage-item .daily-budget")).to_contain_text("오늘 한도 도달")
    else:
        expect(background).to_have_count(0)
        expect(panel).not_to_contain_text("서버 전체")
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    panel.get_by_role("button", name="최근 7일").click()
    expect(panel).to_contain_text("비용 미확인 1건")
    if admin or not team:
        expect(budget).to_contain_text("잔액 $0.0004")
    if admin:
        expect(background).to_contain_text("잔액 $0.0007")
    panel.get_by_role("button", name="오늘").click()
    expect(panel).to_contain_text("조회 실패")
    expect(panel.locator(".usage-summary, .usage-item, .daily-budget")).to_have_count(0)

    if admin:
        report.pop("daily_budget")
        report["background_daily_budget"].update(
            spent_usd=0.0012, reserved_usd=0, remaining_usd=0, status="exhausted"
        )
        panel.get_by_role("button", name="최근 30일").click()
        expect(background).to_contain_text("추가 백그라운드 모델 호출이 차단됩니다.")
        expect(background).not_to_contain_text("서버 전체")
        report["background_daily_budget"].update(limit_usd=0, spent_usd=0)
        panel.get_by_role("button", name="최근 7일").click()
        expect(background).to_contain_text("백그라운드 모델 호출이 꺼져 있습니다.")
        expect(background).not_to_contain_text("오늘 한도 도달")
        report.pop("background_daily_budget")
        panel.get_by_role("button", name="최근 30일").click()
        expect(panel).to_contain_text("1,400")
        expect(background).to_have_count(0)


METRICS = "https://playground.example.invalid/runs/metrics?days="


def metric_step(step, label, area, **values):
    return (
        dict(
            step=step,
            label=label,
            area=area,
            calls=40,
            failed=0,
            cancelled=0,
            unfinished=0,
            untimed=0,
            statuses={"completed": 40},
            errors={},
            outcomes={},
            p50_ms=900.0,
            p95_ms=2300.0,
            self_p50_ms=900.0,
            self_p95_ms=2300.0,
            self_total_ms=40000.0,
            share=0.2,
            usage=None,
            daily=[],
        )
        | values
    )


def metrics_report():
    usage = dict(
        sent=121,
        retries=2,
        held=1,
        input_tokens=512000,
        output_tokens=18000,
        input_p50=4100.0,
        known_cost_usd=0.41,
        missing_usage=1,
        missing_cost=1,
        wait_ms=1200.0,
        sdk_ms=98000.0,
        models={"gpt-6.1-terra": 110, "gpt-6-luna": 11},
    )
    return dict(
        start_date="2026-01-01",
        end_date="2026-01-07",
        first_date="2026-01-03",
        persistent=False,
        release="pr-305",
        priorities=[
            dict(
                step="tool.browser_use",
                label="웹 탐색",
                area="Interaction",
                text="실패율 3% → 28%, 1월 6일부터",
                suspects=["pr-301", "pr-300", "pr-299", "pr-298"],
                outside=True,
                alongside=None,
            )
        ],
        changes=[
            dict(
                step="tool.browser_use",
                label="웹 탐색",
                area="Interaction",
                metric="failed",
                worse=True,
                ongoing=True,
                before=0.03,
                after=0.28,
                before_count=61,
                after_count=34,
                text="실패율 3% → 28%",
                since="2026-01-06",
                alongside="대화 판단 모델 요청당 입력 5,200토큰 → 3,900토큰",
                suspects=[
                    dict(release="pr-301", previous="pr-299"),
                    dict(release="sha-0123456789ab", previous="pr-301"),
                    dict(release="<b>custom</b>", previous=None),
                    dict(release="pr-304", previous="pr-303"),
                    dict(release="pr-305", previous="pr-304"),
                ],
                outside=False,
            ),
            dict(
                step="llm.agent",
                label="대화 판단 모델",
                area="Runtime",
                metric="time",
                worse=False,
                ongoing=False,
                before=1700.0,
                after=800.0,
                before_count=50,
                after_count=40,
                text="걸린 시간 1.7초 → 0.8초",
                since="2026-01-04",
                alongside=None,
                suspects=[],
                outside=True,
            ),
        ],
        steps=[
            metric_step(
                "llm.agent",
                "대화 판단 모델",
                "Runtime",
                calls=120,
                failed=3,
                cancelled=1,
                unfinished=4,
                untimed=2,
                statuses={"completed": 116, "failed": 3, "cancelled": 1, "new_status": 1},
                errors={"TIMEOUT": 2, "NEW_CODE": 1},
                p50_ms=812.0,
                self_total_ms=104210.0,
                share=0.6,
                usage=usage,
                daily=[
                    dict(day="2026-01-05", calls=20, failed=1, p50_ms=790.0),
                    dict(day="2026-01-06", calls=100, failed=2, p50_ms=None),
                ],
            ),
            metric_step(
                "tool.browser_use",
                "웹 탐색",
                "Interaction",
                failed=11,
                statuses={"completed": 29, "failed": 11},
                errors={"unknown": 11},
                outcomes={"succeeded": 25, "partial": 4},
                p50_ms=95000.0,
                p95_ms=120000.0,
                self_p50_ms=None,
                self_p95_ms=None,
                self_total_ms=60000.0,
                share=0.35,
                daily=[dict(day="2026-01-06", calls=40, failed=11, p50_ms=95000.0)],
            ),
            metric_step(
                "llm.memory_extract",
                "기억 추출 모델",
                "Memory",
                self_total_ms=5000.0,
                share=0.05,
                usage=usage
                | dict(
                    sent=3,
                    input_tokens=0,
                    output_tokens=0,
                    input_p50=None,
                    known_cost_usd=0,
                    missing_usage=3,
                    missing_cost=3,
                    models={"gpt-6-luna": 3},
                ),
            ),
            metric_step("approval", "사용자 승인", "Interaction", self_total_ms=None, share=None),
            metric_step(
                "checkpoint",
                "실행 상태 저장",
                "Runtime",
                calls=None,
                failed=5,
                statuses={"failed": 5},
                errors={"SAVE_FAILED": 5},
                p50_ms=None,
                p95_ms=None,
                self_p50_ms=None,
                self_p95_ms=None,
                self_total_ms=None,
                share=None,
            ),
        ],
    )


def open_metrics(page):
    page.route(
        "**/config",
        lambda route: route.fulfill(
            json=dict(
                default_mode="mock",
                shared=True,
                web_session=True,
                tools=[],
                system_prompt="테스트",
                max_model_calls=2,
                max_tool_calls=1,
            )
        ),
    )
    reload_playground(page)
    page.locator("#settings").click()
    page.get_by_role("button", name="기능별 병목").click()
    return page.locator(".metrics-report")


def test_metrics_shows_changes_and_unknowns_with_release_links(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.route(METRICS + "7", lambda route: route.fulfill(json=metrics_report()))
    panel = open_metrics(page)
    status = panel.locator(".metrics-status")
    expect(status).to_contain_text("1월 1일 – 1월 7일 · 지금 켜진 배포 #305")
    expect(status).to_contain_text("1월 3일부터 모은 기록")
    expect(status).to_contain_text("서버를 다시 시작하면 사라져요")
    first = panel.locator(".metrics-priorities li")
    expect(first).to_contain_text("실패율 3% → 28%, 1월 6일부터")
    expect(first).to_contain_text("원인 후보 #301, #300, #299 · 외부 서비스나 사용 방식")
    fourth = first.get_by_text("#298")
    expect(fourth).to_be_hidden()
    first.get_by_text("나머지 후보 1개").press("Enter")
    expect(fourth).to_be_visible()
    pulls = "https://github.com/Hearts-Team/Iris-Server/pull/"
    link = first.get_by_role("link", name="#301")
    expect(link).to_have_attribute("href", pulls + "301")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noreferrer")

    worse, better = panel.locator(".metrics-changes li").all()
    expect(worse).to_contain_text("나빠짐")
    expect(worse).to_contain_text("1월 6일부터")
    expect(worse).to_contain_text("원인 후보 #301 (직전 배포 #299 다음)")
    expect(worse.get_by_role("link", name="0123456789ab")).to_have_attribute(
        "href", "https://github.com/Hearts-Team/Iris-Server/commit/0123456789ab"
    )
    # 형식이 다른 배포 이름은 링크나 태그로 만들지 않는다.
    expect(worse).to_contain_text("<b>custom</b>나머지 후보 2개")
    expect(worse.locator("a:visible")).to_have_count(4)
    expect(worse.locator("details a")).to_have_count(4)
    expect(worse).to_contain_text("같은 배포에서 좋아진 점: 대화 판단 모델 요청당 입력")
    expect(worse).not_to_contain_text("외부 서비스")
    expect(better).to_contain_text("좋아짐")
    expect(better).to_contain_text("지난 변화")
    expect(better).to_contain_text("이때 바뀐 배포가 없어요")
    expect(better).not_to_contain_text("원인 후보")

    browsing = panel.locator(".metrics-steps details[open]")
    expect(browsing).to_have_count(0)
    first.get_by_role("button", name="웹 탐색 근거 보기").press("Enter")
    expect(browsing).to_have_count(1)
    expect(browsing.locator("summary")).to_be_focused()
    expect(browsing).to_contain_text("전체 시간중앙값 1.6분 · p95 2분")
    expect(browsing).to_contain_text("자체 시간중앙값 미확인 · p95 미확인")
    expect(browsing).to_contain_text("실패 11회 (27.5%)")
    expect(browsing).to_contain_text("원인 미확인 (unknown) 11회")
    expect(browsing).to_contain_text("성공 25회 · 부분 성공 4회")
    expect(browsing.locator(".metrics-days")).to_have_count(0)
    expect(panel.locator(".metrics-help")).to_contain_text("Mock 실행은 뺀 수치")
    expect(panel.get_by_role("link", name="사용법 문서")).to_have_attribute(
        "href", "https://github.com/Hearts-Team/Iris-Server/blob/dev/docs/team-metrics.md"
    )


def test_metrics_sorts_steps_and_keeps_opened_details(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.route(METRICS + "7", lambda route: route.fulfill(json=metrics_report()))
    panel = open_metrics(page)
    names = panel.locator(".metrics-steps summary strong")
    expect(names).to_have_text(
        ["대화 판단 모델", "웹 탐색", "기억 추출 모델", "사용자 승인", "실행 상태 저장"]
    )

    def step(label):
        return panel.locator("details").filter(has=page.get_by_text(label, exact=True))

    agent = step("대화 판단 모델")
    expect(agent.locator(".metrics-value")).to_have_text("1.7분 · 60%")
    # 시간을 모르는 단계는 0으로 적거나 막대를 그리지 않는다.
    expect(step("사용자 승인").locator(".metrics-value")).to_have_text("미확인")
    expect(step("사용자 승인").locator("summary .metrics-bar")).to_have_count(0)
    agent.locator("summary").press("Enter")
    for text in (
        "호출120회 · 실패 3회 (2.5%) · 취소 1회",
        "new_status 1회",
        "시간 초과 (TIMEOUT) 2회 · NEW_CODE 1회",
        "121회 · 재시도 2회 · 보내기 전에 멈춤 1회",
        "gpt-6.1-terra 110회 · gpt-6-luna 11회",
        "입력 512,000 이상 · 출력 18,000 이상 · 전송당 입력 중앙값 4,100",
        "$0.41 이상",
        "합계 1.2초 · 모델 응답 시간 합계 1.6분",
        "끝을 확인하지 못한 호출 4회 · 시간을 모르는 호출 2회 · 토큰 1회 · 비용 1회",
    ):
        expect(agent).to_contain_text(text)
    days = agent.locator(".metrics-days tbody tr")
    expect(days).to_have_count(2)
    expect(days.nth(1)).to_contain_text("1월 6일100회 · 실패 2회미확인")

    panel.get_by_role("button", name="실패", exact=True).click()
    expect(names).to_have_text(
        ["웹 탐색", "실행 상태 저장", "대화 판단 모델", "기억 추출 모델", "사용자 승인"]
    )
    expect(step("웹 탐색").locator(".metrics-value")).to_have_text("40회 중 11회")
    saving = step("실행 상태 저장")
    expect(saving.locator(".metrics-value")).to_have_text("실패 5회")
    expect(agent).to_have_attribute("open", "")
    saving.locator("summary").click()
    expect(saving).to_contain_text("전체 횟수와 시간은 알 수 없어요")
    expect(saving).not_to_contain_text("중앙값")

    panel.get_by_role("button", name="비용", exact=True).click()
    expect(names.first).to_have_text("대화 판단 모델")
    memory = step("기억 추출 모델")
    expect(memory.locator(".metrics-value")).to_have_text("미확인")
    expect(memory.locator("summary .metrics-bar")).to_have_count(0)
    memory.locator("summary").click()
    expect(memory).to_contain_text("입력 미확인 · 출력 미확인 · 전송당 입력 중앙값 미확인")
    expect(step("웹 탐색").locator(".metrics-value")).to_have_text("해당 없음")


def test_metrics_explains_empty_and_failed_responses(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    empty = dict(
        start_date="2026-01-01",
        end_date="2026-01-07",
        first_date=None,
        persistent=True,
        release=None,
        priorities=[],
        changes=[],
        steps=[],
    )
    page.route(METRICS + "7", lambda route: route.fulfill(json=empty))
    page.route(
        METRICS + "1",
        lambda route: route.fulfill(status=503, json={"detail": "기능별 수치를 읽지 못했습니다."}),
    )
    quiet = metrics_report() | dict(priorities=[], changes=[])
    page.route(METRICS + "30", lambda route: route.fulfill(json=quiet))
    panel = open_metrics(page)
    expect(panel).to_contain_text("Mock이 아닌 모델로 메시지를 한 번 보내 보면 여기에 나타나요")
    expect(panel).to_contain_text("지금 켜진 배포 미확인")
    expect(panel).not_to_contain_text("부터 모은 기록")
    expect(panel.locator("section")).to_have_count(0)
    panel.get_by_role("button", name="오늘").click()
    expect(panel).to_contain_text("기능별 수치를 읽지 못했습니다.")
    expect(panel).not_to_contain_text("Mock")
    panel.get_by_role("button", name="최근 30일").click()
    expect(panel).to_contain_text("지금 먼저 고칠 곳은 찾지 못했어요. 기록이 적으면")
    expect(panel).to_contain_text("뚜렷한 변화가 없어요")
    expect(panel.locator("details")).to_have_count(5)


def test_metrics_ignores_an_earlier_response_that_arrives_late(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    held = []
    page.route(METRICS + "7", held.append)
    latest = metrics_report() | dict(release="pr-400")
    page.route(METRICS + "30", lambda route: route.fulfill(json=latest))
    with page.expect_request(METRICS + "7"):
        panel = open_metrics(page)
    expect(panel).to_contain_text("불러오는 중")
    panel.get_by_role("button", name="최근 30일").click()
    expect(panel.locator(".metrics-status")).to_contain_text("#400")
    with page.expect_response(METRICS + "7") as response:
        held[0].fulfill(json=metrics_report())
    response.value.finished()
    page.evaluate("() => new Promise(resolve => setTimeout(resolve))")
    expect(panel.locator(".metrics-status")).to_contain_text("#400")
    expect(panel.locator(".metrics-status")).not_to_contain_text("#305")
    expect(panel.get_by_role("button", name="최근 30일")).to_have_attribute("aria-pressed", "true")


def test_metrics_fits_a_phone_without_widening_other_dialogs(playground):
    page, _, _ = playground
    report = metrics_report()
    report["steps"][0]["errors"]["A_VERY_LONG_ERROR_CODE_" * 4] = 1
    page.route(METRICS + "7", lambda route: route.fulfill(json=report))
    panel = open_metrics(page)
    panel.locator("details").first.wait_for()
    panel.locator("details").evaluate_all("rows => rows.forEach(row => { row.open = true; })")
    fits = "element => element.scrollWidth <= element.clientWidth"
    assert page.viewport_size["width"] == 390
    assert page.locator("dialog").evaluate(fits)
    assert page.locator("html").evaluate(fits)
    assert panel.locator("td, th").evaluate_all(
        "cells => cells.every(cell => cell.scrollWidth <= cell.clientWidth)"
    )
    page.set_viewport_size({"width": 1280, "height": 900})
    assert page.locator("dialog").bounding_box()["width"] == 760
    page.locator("#close").click()
    page.locator("#settings").click()
    assert page.locator("dialog").bounding_box()["width"] == 580


@pytest.fixture
def web_record_consent(playground):
    page, _, _ = playground
    calls, replies = [], []
    config = dict(
        default_mode="mock", shared=True, web_session=True, tools=[], memory_enabled=False
    )

    def respond(route):
        request = route.request
        calls.append((request.method, request.post_data_json if request.post_data else None))
        route.fulfill(**replies.pop(0))

    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("https://playground.example.invalid/runs/record-consent", respond)
    page.reload()
    page.locator("#connection.ready").wait_for()
    page.locator("#settings").click()
    assert calls == []
    return page, calls, replies


def test_web_record_consent_requires_choice_and_confirmed_withdrawal(web_record_consent):
    from playwright.sync_api import expect

    page, calls, replies = web_record_consent
    off = dict(json={"agreed": False, "decided_at": None})
    on = dict(json={"agreed": True, "decided_at": "2026-12-28T01:00:00Z"})
    replies.extend(
        [off, off, on, dict(json={"agreed": False, "decided_at": "2026-12-29T01:00:00Z"})]
    )
    opener = page.get_by_role("button", name="개선용 사용 기록")
    opener.click()
    panel = page.get_by_role("dialog", name="개선용 사용 기록")
    expect(panel).to_contain_text("미선택")
    for text in ("웹 Playground", "Mock", "앱·API", "운영자", "민감정보", "30일", "불이익 없이"):
        expect(panel).to_contain_text(text)
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    panel.get_by_role("button", name="선택하지 않고 닫기").click()
    expect(panel).to_be_hidden()
    assert calls == [("GET", None)]

    page.locator("#settings").click()
    opener.click()
    panel.get_by_role("button", name="동의하기").click()
    expect(panel).to_contain_text("동의함")
    withdraw = panel.get_by_role("button", name="동의 철회")
    confirmations = []

    def confirm(dialog):
        confirmations.append(dialog.message)
        if len(confirmations) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on("dialog", confirm)
    withdraw.click()
    assert "즉시 삭제" in confirmations[0] and "되돌릴 수 없습니다" in confirmations[0]
    assert calls == [("GET", None), ("GET", None), ("PUT", {"agreed": True})]
    withdraw.click()
    expect(panel).to_contain_text("삭제했습니다")
    expect(withdraw).to_have_count(0)
    assert calls[3:] == [("PUT", {"agreed": False})]


def test_web_record_consent_rechecks_uncertain_save_without_resubmitting(web_record_consent):
    from playwright.sync_api import expect

    page, calls, replies = web_record_consent
    replies.extend(
        [
            dict(status=404, json={"detail": "unavailable"}),
            dict(json={"agreed": False, "decided_at": None}),
            dict(status=503, json={"detail": "private-error"}),
            dict(json={"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}),
        ]
    )
    page.get_by_role("button", name="개선용 사용 기록").click()
    panel = page.get_by_role("dialog")
    expect(panel).to_contain_text("지원하지 않습니다")
    expect(panel.get_by_role("button", name="동의하기")).to_have_count(0)
    retry = panel.get_by_role("button", name="다시 조회")
    retry.click()
    panel.get_by_role("button", name="동의하기").click()
    expect(panel).to_contain_text("저장 결과를 확인하지 못했습니다")
    expect(panel).not_to_contain_text("private-error")
    retry.click()
    expect(panel).to_contain_text("동의함")
    assert calls == [("GET", None), ("GET", None), ("PUT", {"agreed": True}), ("GET", None)]


def test_new_gmail_is_listed_as_plain_text(playground):
    from playwright.sync_api import expect

    page, _, errors = playground
    config = dict(
        default_mode="mock",
        shared=True,
        web_session=True,
        tools=[],
        system_prompt="테스트",
        max_model_calls=2,
        max_tool_calls=1,
    )
    mail = dict(
        subject="<img src=x> 회의 시간 변경",
        sender="friend@example.com",
        received_at="2026-12-30T05:30:00Z",
        judgment=dict(
            status="notify",
            message="<img src=y> 일정을 확인하세요.",
            steps=[
                dict(
                    stage="model_input", total=1, added=[dict(type="tool", text="<img src=z> 본문")]
                ),
                dict(stage="model_choice", calls=[dict(tool="get_schedule", args={"day": "내일"})]),
                dict(
                    stage="tool",
                    name="get_schedule",
                    event="tool_completed",
                    outcome="succeeded",
                    ms=12,
                ),
                dict(stage="result", run_id="r1", message="일정을 확인하세요."),
            ],
        ),
    )
    replies = [
        dict(json=dict(status="watching", mails=[mail])),
        dict(json=dict(status="not_connected", mails=[])),
        dict(status=503, json={"detail": "조회 실패"}),
    ]
    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("**/runs/gmail", lambda route: route.fulfill(**replies.pop(0)))
    page.goto("https://playground.example.invalid/")
    page.locator("#connection.ready").wait_for()
    page.locator("#settings").click()
    page.get_by_role("button", name="Gmail 새 메일").click()
    panel = page.locator(".usage-report")
    expect(panel).to_contain_text("새 메일을 기다리는 중")
    expect(panel.locator(".usage-item")).to_contain_text("<img src=x> 회의 시간 변경")
    expect(panel.locator(".usage-item")).to_contain_text("friend@example.com")
    expect(panel).to_contain_text("알림 필요")
    expect(panel).to_contain_text("<img src=y> 일정을 확인하세요.")
    steps = panel.locator("details ol")
    expect(steps).to_be_hidden()
    panel.get_by_text("판단 과정 (4단계)").click()
    expect(steps).to_be_visible()
    expect(steps).to_contain_text("<img src=z> 본문")
    expect(steps).to_contain_text('get_schedule {"day":"내일"}')
    expect(steps).to_contain_text("succeeded · 12ms")
    expect(steps).to_contain_text("실행 ID: r1")
    expect(panel.locator("img")).to_have_count(0)
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    refresh = panel.get_by_role("button", name="새로 고침")
    refresh.click()
    expect(panel).to_contain_text("연결한 Gmail이 없습니다")
    expect(panel.locator(".usage-item")).to_have_count(0)
    refresh.click()
    expect(panel).to_contain_text("조회 실패")
    assert errors == []
