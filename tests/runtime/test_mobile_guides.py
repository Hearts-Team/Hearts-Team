"""합성 화면으로 앱 안내의 범위와 재관찰에 따른 전환을 확인한다."""

import pytest

from app.contracts.mobile_use import Element, Screen
from app.interaction.mobile_guides import app_guide


def screen(*items, app="com.sampleapp", revision=1):
    return Screen(
        app_key=app,
        screen_rev=revision,
        elements=[
            Element(id=str(i), role=role, label=label, context=context, actions=[])
            for i, (role, label, context) in enumerate(items, 1)
        ],
    )


CART = ("text", "Cart", "")
TAB = ("button", "Shopping 1", "같은 그룹에서 선택됨: Food 1")
ORDER = ("button", "Delivery Order", "")


@pytest.mark.parametrize("app", ["com.sampleapp.other", "COM.SAMPLEAPP", "web:com.sampleapp"])
def test_only_the_observed_package_matches(app):
    assert app_guide(screen(CART, TAB, app=app), "shopping/cart") is None


@pytest.mark.parametrize(
    "platform, app",
    [
        ("ios", "com.sampleapp"),
        ("android", "com.jawebs.baedal"),
        ("ios", "com.jawebs.baedal.other"),
        ("ios", "web:com.jawebs.baedal"),
    ],
)
def test_guides_require_the_platform_and_exact_app_id(platform, app):
    assert app_guide(screen(CART, TAB, app=app), "shopping/cart", platform=platform) is None


@pytest.mark.parametrize("skill", ["", "maps/route", "shopping/unknown"])
def test_cart_does_not_supply_a_task(skill):
    assert app_guide(screen(CART, TAB), skill) is None


def test_counter_is_not_an_open_cart_and_guidance_does_not_persist():
    search = ("search", "가상 메뉴", "")
    counter = ("text", "1 items in cart", "가상 메뉴 · 3,000원")
    icon = ("button", "Cart", "")
    skill = "search/lookup"
    assert app_guide(screen(search), skill)["id"] == "product/search"
    results = screen(icon, counter, search, revision=2)
    guide = app_guide(results, skill)
    assert guide["id"] == "product/list"
    assert "근거는 아니다" in guide["hint"]
    assert app_guide(screen(search, counter, icon), skill) == guide
    cart = app_guide(screen(CART, TAB, revision=3), skill)
    assert cart["id"] == "cart/tabs"
    assert "Food" in cart["hint"] and "Shopping" in cart["hint"]
    assert app_guide(screen(icon, ("text", "계정 설정", ""), revision=4), skill) is None


def test_required_group_takes_precedence_over_add_without_copying_screen_data():
    add = ("button", "Add to cart", "가상 메뉴")
    option = ("button", "가상 크기", "선택 안 됨 · 필수 · 임의 문구")
    shown = screen(add, option)
    guide = app_guide(shown, "food/order")
    assert set(guide) == {"id", "hint"}
    assert guide["id"] == "product/options"
    assert "필수" in guide["hint"]
    assert "com.sampleapp" not in str(guide)
    assert "가상" not in str(guide) and "임의 문구" not in str(guide)
    assert all(not e.actions for e in shown.elements)
    assert app_guide(screen(add), "food/order")["id"] == "product/list"


def test_cart_section_depends_on_goal_and_current_order_constraints():
    shown = screen(CART, TAB, ORDER)
    assert app_guide(shown, "shopping/cart")["id"] == "cart/tabs"
    assert app_guide(shown, "shopping/compare")["id"] == "cart/price"
    checkout = app_guide(shown, "shopping/review")
    assert checkout["id"] == "cart/checkout"
    assert "확인되지 않았다" in checkout["hint"]
    minimum = ("text", "최소 주문 금액까지 2,000원 부족", "")
    guide = app_guide(screen(CART, ORDER, minimum), "food/order")
    assert guide["id"] == "cart/minimum"
    assert "수량을 바꾸지 않는다" in guide["hint"]
    assert "2,000" not in guide["hint"]
    assert app_guide(screen(("text", "주문 내역", ""), minimum), "food/order") is None


def test_adding_from_a_list_needs_a_usable_button_and_a_matching_task():
    def shown(actions):
        add = Element(
            id="a", role="button", label="Add to cart", context="가상 메뉴", actions=actions
        )
        return Screen(app_key="com.sampleapp", screen_rev=1, elements=[add])

    assert app_guide(shown(["tap"]), "shopping/cart")["id"] == "product/add"
    # 누를 수 없거나 조회만 부탁했으면 담으라고 안내하지 않는다.
    assert app_guide(shown([]), "shopping/cart")["id"] == "product/list"
    for skill in ("shopping/compare", "search/lookup"):
        assert app_guide(shown(["tap"]), skill)["id"] == "product/list"
