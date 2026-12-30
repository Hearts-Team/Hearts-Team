"""같은 요청은 앱이나 사이트와 관계없이 같은 업무 기준을 받는다."""

import pytest

from app.interaction.task_skills import task_skill


@pytest.mark.parametrize(
    "goal, expected",
    [
        ("가상 상점에서 우산 검색하고 가격 비교", "shopping/compare"),
        ("Compare PRICES on https://shop.example/checkout", "shopping/compare"),
        ("가상 버거 하나 장바구니에 담아줘", "shopping/cart"),
        ("가상 버거를 담고 결제 직전 주문서까지만 확인해", "shopping/review"),
        ("최소 주문 금액 확인해줘", "food/order"),
        ("공식 홈페이지 찾아줘", "research/source"),
        ("가상역에서 가상시청까지 가는 법 검색", "maps/route"),
        ("토요일 시간표 찾아줘", "travel/timetable"),
        ("계산기로 7 더하기 4", "calculator/evaluate"),
        ("가상 메뉴 검색", "search/lookup"),
    ],
)
def test_task_comes_from_the_request(goal, expected):
    skill = task_skill(goal)
    assert skill is not None
    assert skill["id"] == expected
    assert set(skill) == {"id", "hint"}
    assert "가상" not in skill["hint"] and "shop.example" not in skill["hint"]


@pytest.mark.parametrize(
    "goal",
    [
        "이 화면 좀 봐줘",
        "https://shop.example/cart?검색=가격",
        "가격 비교하고 길찾기도 검색해줘",
        "cartoon, routed, research",
    ],
)
def test_no_guess_on_tie_or_unknown_goal(goal):
    assert task_skill(goal) is None
