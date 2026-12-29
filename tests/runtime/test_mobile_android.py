"""Android 앱에서 가게와 상품을 고르고 한 번 담은 뒤 장바구니에서 확인하는 흐름. 화면은 모두 가상이다."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.contracts.mobile_use import Element, MobileOffer, Observe, Screen
from app.interaction import mobile_android, mobile_use
from app.runtime import mobile

APP = "demo.delivery"


def text(label, context=""):
    return ("text", label, context)


def button(label, context=""):
    return ("button", label, context)


def screen(*items, revision=1):
    return Screen(
        app_key=APP,
        screen_rev=revision,
        elements=[
            Element(
                id=str(i),
                role=role,
                label=label,
                context=context,
                actions=[{"button": "tap", "search": "type"}[role]] if role != "text" else [],
            )
            for i, (role, label, context) in enumerate(items, start=1)
        ],
    )


class Phone:
    """화면을 차례로 보내고 모델이 고른 항목을 이름으로 정한다. 실제 세션의 검사를 모두 거친다."""

    def __init__(self, monkeypatch, *, quantity=1, app=APP, platform="android"):
        self.session = uuid4()
        self.run = mobile.MobileSession(
            MobileOffer(
                version=1,
                platform=platform,
                session_id=self.session,
                capabilities=["elements", "tap", "scroll", "type"],
                allowed_apps=[app],
                cart_quantity=quantity,
            ),
            b"",
            "가상 배달에서 햄버거 하나 담아줘",
        )
        self.ended = []
        self.asked = []
        self.answers = []
        self.revision = 0
        self.previous = None
        self.run.publish = lambda status, message: self.ended.append((status.value, message))
        self.run.trace = SimpleNamespace(
            usage=SimpleNamespace(routes=object()), invoke_model=lambda call: call
        )

        async def structured(*, messages, **_):
            shown = json.loads(messages[1].content)
            self.asked.append((messages[0].content, shown))
            op, label, message = self.answers.pop(0)
            found = [e["id"] for e in shown["screen"]["elements"] if e["label"] == label]
            direction = "down" if op == "scroll" else ""
            return mobile_use.Choice(
                op=op,
                target=found[0] if found else "",
                text="",
                direction=direction,
                message=message,
            )

        monkeypatch.setattr(mobile_use.gateway, "structured", structured)

    def sees(self, *items, choose, status="applied"):
        """choose의 답을 차례로 준 뒤 서버의 응답을 돌려준다. 이름만 쓰면 누르기다."""
        self.answers = [a if isinstance(a, tuple) else ("tap", a, "") for a in choose]
        self.revision += 1
        turn = {
            "kind": "observe",
            "session_id": self.session,
            "intent_rev": 1,
            "turn_id": self.revision,
            "screen": screen(*items, revision=self.revision),
        }
        if self.previous:
            turn["previous"] = {"command_id": self.previous, "status": status}
        reply = asyncio.run_coroutine_threadsafe(
            self.run.turn(Observe.model_validate(turn)), self.loop
        ).result(5)
        self.previous = getattr(reply, "command_id", None)
        return reply


@pytest.fixture
def phone(monkeypatch):
    import threading

    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()

    def make(**options):
        made = Phone(monkeypatch, **options)
        made.loop = loop
        return made

    yield make
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


SHOP = "가상버거 시험점 · 치즈버거, 새우버거 · 평점 4.8 · 최소주문 12,000원 · 예약주문"
SIZE = "크기 · 필수"


def options(*chosen, count=()):
    """메뉴 화면. chosen에 있는 옵션만 선택된 상태다."""

    def option(label, group):
        return button(label, f"{'선택됨' if label in chosen else '선택 안 됨'} · {group}")

    return (
        text("인기 1위 · 치즈버거"),
        *count,
        text(SIZE),
        option("보통 · +0원", SIZE),
        option("크게 · +2,000원", SIZE),
        text("음료 추가 · 선택"),
        option("콜라 · +1,500원", "음료 추가 · 선택"),
        button("6,900원 · 담기", "배달 최소주문 · 12,000원"),
        button("장바구니"),
    )


CART = (
    text("장바구니"),
    text("가상버거 시험점"),
    text("치즈버거"),
    text("6,900원"),
    text("수량 1개"),
)


def test_picks_a_shop_fills_the_required_option_and_checks_the_cart(phone):
    device = phone()
    shop = device.sees(text("검색 결과 3개"), button(SHOP), choose=[SHOP])
    assert shop.kind == "command" and shop.target == "2"

    # 필수 옵션이 비어 있으면 담기를 보내지 않고, 이유를 알려 준 뒤 다시 고르게 한다.
    option = device.sees(*options(), choose=["6,900원 · 담기", "보통 · +0원"])
    assert option.target == "3"
    rules, shown = device.asked[-1]
    assert "필수 옵션을 먼저 골라야 합니다." in rules and "필수 옵션을 먼저" not in str(shown)
    assert [e["actions"] for e in shown["screen"]["elements"] if "담기" in e["label"]] == [[]]

    added = device.sees(*options("보통 · +0원"), choose=["6,900원 · 담기"])
    assert added.kind == "command" and added.target == "7"
    opened = device.sees(button(SHOP), button("장바구니 1"), choose=["장바구니 1"])
    assert opened.target == "2"
    done = device.sees(*CART, choose=[("done", "치즈버거", "치즈버거를 담았어요.")])
    assert done.kind == "done" and device.ended == [("completed", "치즈버거를 담았어요.")]
    assert "치즈버거" not in repr(device.run.navigation)


def test_the_name_may_scroll_away_before_adding(phone):
    add = "6,900원 · 담기"
    device = phone()
    device.sees(*options("보통 · +0원"), text(mobile_android.MORE), choose=[("scroll", "", "")])
    below = (text("맵기 · 필수"), button("순한맛", "선택됨 · 맵기 · 필수"), button(add))
    assert device.sees(*below, choose=[add]).target == "3"
    assert device.sees(*CART, choose=[("done", "치즈버거", "담았어요.")]).kind == "done"
    assert device.run.android == mobile_android.Notes()


def test_the_count_may_scroll_away_before_adding(phone):
    add = "6,900원 · 담기"
    device = phone(quantity=2)
    group = "맵기 · 필수"
    for count, press in ((1, "수량 더하기"), (2, ("scroll", "", ""))):
        page = options("보통 · +0원", count=(text(f"수량 {count}개"), button("수량 더하기")))
        assert device.sees(*page, choose=[press]).kind == "command"
    below = (text(group), button("순한맛", f"선택됨 · {group}"), button(add))
    assert device.sees(*below, choose=[add]).target == "3"
    seen = {"quantity": 2, "required": {SIZE: "선택됨", group: "선택됨"}}
    assert device.asked[-1][1]["seen"] == seen


def test_never_empties_a_cart_that_holds_something_else(phone):
    asks = text("담을 경우 이전에 담은 메뉴가 삭제됩니다.")
    ask = ("handoff", "", "다른 가게의 메뉴가 담겨 있어요. 비우고 담을까요?")
    device = phone()
    reply = device.sees(asks, button("취소"), button("담기"), choose=["담기", ask])
    assert reply.kind == "handoff" and reply.message == ask[2]
    assert phone().sees(text("양파 제거 가능"), button("담기"), choose=["담기"]).kind == "command"


def test_the_model_sees_what_it_has_done(phone):
    device = phone(quantity=None)
    device.sees(button("닫기"), button(SHOP), choose=["닫기"])
    assert "steps" not in device.asked[-1][1]
    device.sees(button(SHOP), choose=[SHOP], status="discarded")
    assert "steps" not in device.asked[-1][1]
    device.sees(button("새우버거"), choose=[("scroll", "", "")])
    device.sees(button("치즈버거"), choose=["치즈버거"])
    assert device.asked[-1][1]["steps"] == [f"tap {SHOP[:60]}", "scroll down"]
    device.sees(text("치즈버거"), choose=[("handoff", "", "확인해 주세요.")])
    assert device.run.android == mobile_android.Notes()


def test_another_product_starts_with_its_own_options(phone):
    """가게 화면의 메뉴 탭도 선택 상태가 있다. 먼저 열어 본 상품의 빈 옵션이 다음 상품을 막으면 안 된다."""
    add = "6,900원 · 담기"
    device = phone()
    device.sees(*options(), button("뒤로 가기"), choose=["뒤로 가기"])
    device.sees(button("인기 메뉴", "선택됨"), button("새우버거"), choose=["새우버거"])
    group = "가격 · 필수"
    other = (text("새우버거"), text(group), button("단품", f"선택됨 · {group}"), button(add))
    assert device.sees(*other, choose=[add]).target == "4"


def test_the_cart_must_hold_the_product_that_was_added(phone):
    device = phone()
    device.sees(*options("보통 · +0원"), choose=["6,900원 · 담기"])
    other = (text("장바구니"), text("새우버거"), text("5,900원"), text("수량 1개"))
    claims = [("done", label, "담았어요.") for label in ("새우버거", "수량 1개", "장바구니")]
    reply = device.sees(*other, choose=claims)
    assert reply.kind == "handoff" and "장바구니를 확인해 주세요" in reply.message
    assert device.ended == [("failed", reply.message)]


@pytest.mark.parametrize(
    "target,context,items,expected",
    [
        ("치즈버거", "", CART, True),
        ("치즈버거 · 6,900원", "", CART, True),
        ("6,900원", "치즈버거", CART, True),
        ("수량 1개", "", CART, False),
        ("치즈버거", "", CART[1:], False),
        ("치즈버거", "", (*CART[:-1], text("수량 2개")), False),
        ("치즈버거를 장바구니에 담았어요", "", (), True),
        ("장바구니에 담지 못했어요", "", (), False),
    ],
)
def test_cart_evidence(target, context, items, expected):
    product = mobile_android.product_names(screen(*options("보통 · +0원")))
    assert "치즈버거" in product and not product & {"장바구니", "보통", "보통0원", "수량1개"}
    seen = screen(*items, text(target, context))
    assert mobile_android.confirmed(seen.elements[-1], seen, 1, product) is expected


def test_add_is_sent_again_only_when_the_app_points_at_an_unseen_option(phone):
    add = "6,900원 · 담기"
    hidden = (text("맵기 · 필수"), button("순한맛", "선택 안 됨 · 맵기 · 필수"), button(add))
    refused = phone()
    refused.sees(*options("보통 · +0원"), choose=[add])
    assert refused.sees(*hidden, choose=["순한맛"]).kind == "command"
    mild = (text("맵기 · 필수"), button("순한맛", "선택됨 · 맵기 · 필수"), button(add))
    assert refused.sees(*mild, choose=[add]).target == "3"

    # 가게 화면을 거쳐 같은 상품을 다시 열면 옵션이 비어 있다. 담기가 거절된 것이 아니다.
    reopened = phone()
    reopened.sees(*options("보통 · +0원"), choose=[add])
    assert "담기는 이미 눌렀다" not in reopened.asked[-1][0]
    assert reopened.sees(button(SHOP), button("닫기"), choose=["닫기"]).kind == "command"
    assert "담기는 이미 눌렀다" in reopened.asked[-1][0]
    assert reopened.sees(*options(), choose=["보통 · +0원"]).kind == "command"
    reply = reopened.sees(*options("보통 · +0원"), choose=[add] * mobile.ANDROID_CHOICES)
    assert reply.kind == "handoff" and "장바구니를 확인해 주세요" in reply.message

    # 담은 뒤 앱이 선택을 지운 화면은 처음 보는 묶음이 아니다. 두 번 담지 않는다.
    cleared = phone()
    cleared.sees(*options("보통 · +0원"), choose=[add])
    assert cleared.sees(*options(), choose=["보통 · +0원"]).kind == "command"
    reply = cleared.sees(*options("보통 · +0원"), choose=[add] * mobile.ANDROID_CHOICES)
    assert reply.kind == "handoff" and "장바구니를 확인해 주세요" in reply.message


def test_looks_for_more_required_options_before_adding(phone):
    add = "6,900원 · 담기"
    down = ("scroll", "", "")
    device = phone()
    more = (*options("보통 · +0원"), text(mobile_android.MORE))
    reply = device.sees(*more, choose=[add, down])
    assert reply.op == "scroll" and "아래로 내려" in device.asked[-1][0]
    mild = "맵기 · 필수"
    below = (text(mild), button("순한맛", f"선택 안 됨 · {mild}"), button(add))
    assert device.sees(*below, choose=[add, down]).op == "scroll"
    # 고르지 않은 묶음이 화면에서 사라져도 기억한다.
    upper = options("보통 · +0원")
    assert device.sees(*upper, choose=[add, down]).op == "scroll"
    assert "필수 옵션을 먼저 골라야 합니다." in device.asked[-1][0]
    chosen = (text(mild), button("순한맛", f"선택됨 · {mild}"), button(add))
    assert device.sees(*chosen, choose=[add]).target == "3"


def test_an_empty_cart_allows_one_more_add(phone):
    add = "6,900원 · 담기"
    device = phone()
    device.sees(*options("보통 · +0원"), choose=[add])
    device.sees(button("장바구니"), choose=["장바구니"])
    empty = (text("장바구니 · 장바구니가 비어 있어요"), button("뒤로 가기"))
    assert device.sees(*empty, choose=["뒤로 가기"]).kind == "command"
    # 거절된 화면 그대로 다시 누르지는 않는다. 옵션을 바꾼 뒤에만 다시 담는다.
    again = device.sees(*options("보통 · +0원"), choose=[add, "크게 · +2,000원"])
    assert again.target == "4"
    assert device.sees(*options("크게 · +2,000원"), choose=[add]).target == "7"
    # 다시 담는 것도 한 번뿐이다.
    device.sees(button("장바구니"), text("가상버거"), choose=["장바구니"])
    device.sees(*empty, button("둘러보기"), choose=["둘러보기"])
    page = options("보통 · +0원", count=(text("수량 1개"),))
    assert device.sees(*page, choose=[add] * mobile.ANDROID_CHOICES).kind == "handoff"


@pytest.mark.parametrize(
    "quantity,count,sent",
    [
        (1, (), True),
        (2, (), False),
        (2, (text("수량 2개"),), True),
        (1, (text("수량 2개"),), False),
    ],
)
def test_a_hidden_count_means_one(phone, quantity, count, sent):
    device = phone(quantity=quantity)
    page = options("보통 · +0원", count=count)
    reply = device.sees(*page, choose=["6,900원 · 담기"] * mobile.ANDROID_CHOICES)
    assert reply.kind == ("command" if sent else "handoff")


@pytest.mark.parametrize(
    "label",
    "주문하기|12,900원 · 배달 주문하기|주문하기 버튼|결제하기|결제수단|바로구매|예약하기|가입하기|로그인|전체 삭제|"
    "장바구니 비우기|보내기|전화 걸기|공유|찜하기|약관 동의|알림 받기|리뷰 작성|Order now|Place order|Checkout|"
    "Pay ₩12,900|Buy now|Add to favorites|Sign in|Delete|치즈버거 · 두툼한 패티 · 인기 메뉴 · 주문하기|"
    "치즈버거 · 두툼한 패티 · 인기 메뉴 · Order now".split("|"),
)
def test_controls_with_an_outside_effect_are_never_sent(phone, label):
    assert mobile_android.commits(screen(button(label)).elements[0])
    reply = phone().sees(button(label), choose=[label] * mobile.ANDROID_CHOICES)
    assert reply.kind == "handoff"


@pytest.mark.parametrize(
    "label",
    f"{SHOP}|상세 보기|주문 많은 순|구매 후기|저장한 가게|최소주문 금액|닫기|취소|뒤로 가기|Order history|"
    "Minimum order ₩10,000|Gifting|가상버거 · 치즈버거 · 지금 주문하면 천 원 할인 · Reservation".split(
        "|"
    ),
)
def test_controls_that_only_look_something_up_are_sent(phone, label):
    assert not mobile_android.commits(screen(button(label)).elements[0])
    assert phone(quantity=None).sees(button(label), choose=[label]).kind == "command"


@pytest.mark.parametrize("options", [dict(platform="ios"), dict(app="web:shop.example")])
def test_other_screens_keep_their_rules(phone, options):
    device = phone(**options)
    device.run.offer.allowed_apps[0] = APP
    reply = device.sees(button(SHOP), choose=[SHOP])
    assert reply.kind == "handoff" and reply.message == mobile.STOP
    assert mobile_android.RULES not in device.asked[0][0] and len(device.asked) == 1
