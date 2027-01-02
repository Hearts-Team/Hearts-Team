"""실기기에서 대조한 화면의 해석만 안내한다. 근거: docs/mobile-use-v2.md."""

import re
from collections.abc import Collection, Iterator

from app.contracts.mobile_use import Screen

from . import mobile_native
from .mobile_native_buttons import control

_ADDING = {"shopping/cart", "food/order", "shopping/review"}
_SKILLS = _ADDING | {"shopping/compare", "search/lookup"}
# 같은 서비스의 패키지명과 번들 ID만 연결한다. 명령과 화면 검증에는 원래 ID를 쓴다.
_BAEMIN = {"android": "com.sampleapp", "ios": "com.jawebs.baedal"}
_MINIMUM = re.compile(r"최소\s*주문|최소\s*금액|\bminimum order\b", re.I)
_COUNTER = re.compile(r"\d+ items? in cart", re.I)
_SEARCH = re.compile(r"검색|search\b", re.I)


def app_guide(
    screen: Screen,
    skill_id: str,
    blocked: Collection[str] = (),
    may_add: bool = True,
    *,
    platform: str = "android",
) -> dict[str, str] | None:
    """현재 화면과 업무에 해당하는 설명 한 가지만 고른다."""
    return next(candidates(screen, skill_id, blocked, may_add, platform=platform), None)


def candidates(
    screen: Screen,
    skill_id: str,
    blocked: Collection[str] = (),
    may_add: bool = True,
    *,
    platform: str = "android",
) -> Iterator[dict[str, str]]:
    """현재 화면과 업무에 맞는 설명. 앞에 있을수록 이 화면에 더 구체적이다.

    blocked는 모델이 고를 수 없는 항목의 ID, may_add는 담기를 허락받았는지다."""
    if screen.app_key != _BAEMIN.get(platform) or skill_id not in _SKILLS:
        return

    if mobile_native.is_cart(screen):
        if skill_id == "shopping/compare":
            yield {
                "id": "cart/price",
                "hint": "상품 행의 가격과 하단 금액은 다를 수 있다. 할인 종료로 하단 금액이 바뀐 사례가 있으니 "
                "같은 구성과 수량인지 살피고 지금 보이는 상품가와 할인 후 금액을 구분한다.",
            }
        if skill_id in {"food/order", "shopping/review"}:
            if any(
                _MINIMUM.search(e.label) or _MINIMUM.search(e.context or "")
                for e in screen.elements
            ):
                yield {
                    "id": "cart/minimum",
                    "hint": "최소 주문 금액과 부족액은 상품가와 구분한다. 금액이 부족해도 상품이 담겨 있을 수 있다. "
                    "부족분을 채우려고 상품이나 수량을 바꾸지 않는다. 장바구니는 결제 직전 주문서가 아니다.",
                }
            if any(e.label.casefold() == "delivery order" for e in screen.elements):
                yield {
                    "id": "cart/checkout",
                    "hint": "장바구니의 Delivery Order가 활성화돼 보여도 주문서만 여는지 주문을 확정하는지 "
                    "확인되지 않았다. 눌러서 시험하지 않는다. 상품과 수량을 봤어도 주문서를 본 것은 아니다.",
                }
        yield {
            "id": "cart/tabs",
            "hint": "Food와 Shopping 탭이 보이면 담긴 상품이 서로 다를 수 있다. 선택 표시와 방문 기록을 "
            "대조하고 한 탭만 보고 없다고 단정하지 않는다. 탭 숫자나 Cart 제목 대신 해당 상품 행의 이름과 "
            "수량을 확인한다. 기존 상품만 보고 교체가 필요하다고 추정하지 않는다.",
        }

    if mobile_native.required_options(screen):
        yield {
            "id": "product/options",
            "hint": "필수 옵션은 묶음별 선택 상태를 구분한다. 아래에 내용이 더 있다면 보이지 않는 묶음도 "
            "있을 수 있다. 담기가 거절됐을 때는 같은 번호를 반복하지 말고 새 화면의 미선택 묶음과 "
            "현재 가능한 동작을 확인한다.",
        }
    if (
        may_add
        and skill_id in _ADDING
        and any(
            e.role == "button" and e.actions and e.id not in blocked and control(e.label) == "add"
            for e in screen.elements
        )
    ):
        yield {
            "id": "product/add",
            "hint": "목록의 상품 칸에 있는 담기 버튼으로 바로 담을 수 있다. 주변 글에서 상품명과 가격을 "
            "대조해 요청한 상품의 버튼을 고른다. 편의점 상품은 이름을 눌러 상세 화면을 열면 담기 대신 "
            "누를 수 없는 Purchase만 보인 사례가 있다. 담은 뒤에는 장바구니를 열어 상품과 수량을 확인한다.",
        }
    if any(
        _COUNTER.fullmatch(e.label) or (e.role == "button" and control(e.label) == "add")
        for e in screen.elements
    ):
        yield {
            "id": "product/list",
            "hint": "같은 담기 표시가 여럿이면 각 항목의 주변 글에서 상품명과 가격을 대조한다. "
            "목록의 items in cart는 해당 상품 칸의 수량 표시다. 열린 장바구니에서 상품과 수량을 "
            "확인했다는 근거는 아니다.",
        }
    if any(
        e.role == "search" or (e.role == "button" and _SEARCH.match(e.label))
        for e in screen.elements
    ):
        yield {
            "id": "product/search",
            "hint": "검색창의 입력값은 상품명이 확인된 결과가 아니다. 음식 이름으로 검색해도 장보기 상품이 "
            "보일 수 있으니 요청한 종류와 상품 구성을 결과에서 구분한다.",
        }
