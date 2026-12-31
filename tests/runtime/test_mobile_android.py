"""네이티브 앱에서 가게와 상품을 고르고 한 번 담은 뒤 장바구니에서 확인하는 흐름. 화면은 모두 가상이다."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.contracts.mobile_use import Element, MobileOffer, Observe, Screen
from app.core.budget import BudgetExceeded
from app.interaction import mobile_native, mobile_native_buttons, mobile_use
from app.runtime import mobile

APP = "demo.delivery"


def text(label, context=""):
    return ("text", label, context)


def button(label, context=""):
    return ("button", label, context)


def screen(*items, revision=1, app=APP):
    return Screen(
        app_key=app,
        screen_rev=revision,
        elements=[
            Element(
                id=str(i),
                role=role,
                label=label,
                context=context,
                actions=[{"button": "tap", "search": "type"}[role]]
                if role in ("button", "search")
                else [],
            )
            for i, (role, label, context) in enumerate(items, start=1)
        ],
    )


class Phone:
    """화면을 차례로 보내고 모델이 고른 항목을 이름으로 정한다. 실제 세션의 검사를 모두 거친다."""

    def __init__(self, monkeypatch, *, platform, quantity=1, app=APP):
        self.session = uuid4()
        self.app = app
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
        self.records = []
        self.causes = []

        def publish(status, message):
            self.causes.append(self.run.trace.termination)
            self.ended.append((status.value, message))

        self.run.publish = publish
        self.run.trace = SimpleNamespace(
            usage=SimpleNamespace(routes=object()),
            invoke_model=lambda call: call,
            keep=lambda kind, **data: self.records.append((kind, data)),
        )

        async def structured(*, messages, **_):
            shown = json.loads(messages[1].content)
            self.asked.append((messages[0].content, shown))
            op, label, message = self.answers.pop(0)
            found = [e["id"] for e in shown["screen"]["elements"] if e["label"] == label]
            direction = "down" if op == "scroll" else ""
            return mobile_use.Choice(
                goal_status="met" if op == "done" else "pending",
                op=op,
                # 숫자와 쉼표뿐인 답은 모델이 번호를 잘못 적은 경우다.
                target=found[0] if found else label if set(label) <= set("0123456789,") else "",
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
            "screen": screen(*items, revision=self.revision, app=self.app),
        }
        if self.previous:
            turn["previous"] = {"command_id": self.previous, "status": status}
        reply = asyncio.run_coroutine_threadsafe(
            self.run.turn(Observe.model_validate(turn)), self.loop
        ).result(5)
        self.previous = getattr(reply, "command_id", None)
        return reply


@pytest.fixture(params=["android", "ios"])
def platform(request):
    return request.param


@pytest.fixture
def phone(monkeypatch, platform):
    import threading

    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()

    def make(**options):
        made = Phone(monkeypatch, platform=platform, **options)
        made.loop = loop
        return made

    yield make
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


@pytest.mark.parametrize("context", ["결제", "주문 확정", "계정 삭제", "Confirm payment"])
def test_iphone_row_cannot_turn_confirmation_into_an_allowed_tap(context):
    original = screen(button("확인", context), button("가게", "최소주문 12,000원"))
    shown = mobile_native.Notes("ios").normalize(original)
    assert original.elements[0].actions == ["tap"]
    assert shown.elements[0].actions == []
    assert shown.elements[1].actions == ["tap"]


@pytest.mark.parametrize(
    "status,items,cause",
    [
        ("unknown", [text("기기 결과 미확인")], ("device", "receipt_unknown")),
        ("applied", [], ("device", "empty_screen")),
        ("discarded", [button("비밀항목", "인증번호 123456")], ("server", "sensitive_screen")),
    ],
)
def test_receipt_survives_a_stop_before_the_next_model_call(phone, status, items, cause):
    device = phone(quantity=None)
    issued = device.sees(text("보기"), button("선택", "설명"), choose=["선택"])
    reply = device.sees(*items, choose=[], status=status)
    assert reply.kind == "handoff" and device.causes == [cause] and len(device.asked) == 1
    assert [kind for kind, _ in device.records] == [
        "observation",
        "command",
        "receipt",
        "observation",
    ]
    first, command, receipt, last = [row for _, row in device.records]
    assert command["command_id"] == receipt["command_id"] == str(issued.command_id)
    assert first["screen_rev"] == command["screen_rev"] == issued.screen_rev
    assert command["target_index"] == 2
    assert command["args"]["item"] == {"label": "선택", "context": "설명"}
    assert receipt["status"] == status and receipt["by"] == "device"
    assert receipt["screen_rev"] == last["screen_rev"] == 2
    assert (last["by"], last["reason"]) == cause and last["items"] == len(items)
    assert "비밀항목" not in str(device.records) and "123456" not in str(device.records)


def test_filtered_actions_are_distinct_from_an_empty_screen(phone, platform):
    device = phone(quantity=None)
    page = [button("가상목록"), button("확인", "결제")]
    device.sees(*page, choose=["가상목록"])
    device.sees(*page, choose=[("handoff", "", "직접 확인해 주세요.")])
    seen = [data for kind, data in device.records if kind == "observation"]
    assert [row["status"] for row in seen] == ["received", "received", "filtered"]
    assert seen[0]["items"] == seen[0]["actions"] == 2
    assert seen[0]["actions_removed"] == (1 if platform == "ios" else 0)
    assert seen[-1]["actions_removed"] == 1 and seen[-1]["by"] == "server"
    assert not device.asked[-1][1]["screen"]["elements"][0]["actions"]
    assert "결제" not in str(seen) and device.causes == [("model", "handoff")]


def test_last_refusal_is_counted_once_per_choice(phone):
    device = phone(quantity=None)
    answer = device.sees(text("읽기전용"), choose=["읽기전용"] * mobile.NATIVE_CHOICES)
    refused = [data for kind, data in device.records if kind == "refused"]
    assert answer.kind == "handoff" and device.causes == [("server", "wrong_action")]
    assert [r["reason"] for r in refused] == ["wrong_action"] * len(device.asked)
    assert "읽기전용" not in str(device.records)


def test_mobile_expiration_and_cancel_keep_the_first_cause(phone):
    expired = phone(quantity=None)
    expired.run.deadline = 0
    asyncio.run_coroutine_threadsafe(expired.run.serve(), expired.loop).result(5)
    expired.run.end(mobile.TaskStatus.CANCELLED, "중지")
    assert expired.causes == [("system", "time_limit")]
    assert expired.run.trace.termination == expired.causes[0]
    cancelled = phone(quantity=None)
    cancelled.run.end(mobile.TaskStatus.CANCELLED, "중지")
    assert cancelled.causes == [("user", "cancelled")]


def test_a_malformed_number_is_asked_again(phone):
    device = phone(quantity=None)
    names = (text("치즈버거"), text("6,900원"))
    reply = device.sees(
        *names, choose=[("done", "1,2", "찾았어요."), ("done", "치즈버거", "찾았어요.")]
    )
    assert reply.kind == "done"
    assert device.causes == [("model", "done")]
    assert "하나만" in device.asked[1][0] and "하나만" not in device.asked[0][0]
    wrong = [("done", "99", "찾았어요.")] * mobile.NATIVE_CHOICES
    assert phone(quantity=None).sees(*names, choose=wrong).kind == "handoff"


def test_a_wrong_action_names_the_right_one_and_keeps_the_item(phone):
    """검색 버튼에 바로 입력하려 하면 버튼을 막지 않고 먼저 누르게 한다."""
    device = phone(quantity=None)
    page = (text("지도 안내"), button("검색"))
    reply = device.sees(*page, choose=[("type", "검색", ""), "검색"])
    assert reply.op == "tap"
    rules, shown = device.asked[1]
    assert "tap만 할 수 있습니다" in rules
    assert [e["actions"] for e in shown["screen"]["elements"]] == [[], ["tap"]]
    device = phone(quantity=None)
    device.sees(*page, choose=["지도 안내", "검색"])
    assert "읽기 전용" in device.asked[1][0]


def test_a_number_beside_a_scroll_does_not_waste_the_choice(phone):
    """스크롤은 화면 전체를 움직이므로 함께 적힌 번호를 쓰지 않는다."""
    for number in ("치즈버거", "1,2"):
        device = phone(quantity=None)
        reply = device.sees(text("치즈버거"), text("6,900원"), choose=[("scroll", number, "")])
        assert (reply.op, reply.direction) == ("scroll", "down")
        assert len(device.asked) == 1


def test_the_add_guide_follows_what_the_model_may_tap(phone, platform):
    app = "com.sampleapp" if platform == "android" else "com.jawebs.baedal"
    page = (text("치즈버거 · 6,900원"), button("담기", "치즈버거 · 6,900원"), button("닫기"))

    def guides(quantity, *choose):
        device = phone(quantity=quantity, app=app)
        device.sees(*page, choose=choose)
        return [shown["app_guide"]["id"] for _, shown in device.asked]

    assert guides(1, "담기") == ["product/add"]
    # 담기를 허락받지 않았거나 서버가 방금 거절했으면 담으라고 안내하지 않는다.
    assert guides(None, "담기", "닫기") == ["product/list", "product/list"]
    assert guides(2, "담기", "닫기") == ["product/add", "product/list"]


def test_a_spent_model_budget_is_not_reported_as_an_unclear_screen(phone, monkeypatch):
    device = phone(quantity=None)

    async def refuse(**_):
        raise BudgetExceeded("화면 비밀")

    monkeypatch.setattr(mobile_use.gateway, "structured", refuse)
    reply = device.sees(button("가게"), choose=[])
    assert reply.kind == "handoff" and "예산" in reply.message and "비밀" not in reply.message
    assert device.causes == [("system", "budget_exceeded")]
    assert "비밀" not in str(device.records)


def test_native_session_respects_the_device_command_limit(phone):
    device = phone(quantity=None)
    limit = 90 if device.run.offer.platform == "android" else 30
    for i in range(limit):
        assert device.sees(button(f"가게 {i}"), choose=[f"가게 {i}"]).kind == "command"
    assert device.sees(button("마지막 가게"), choose=["마지막 가게"]).kind == "handoff"
    assert device.causes == [("system", "command_limit")]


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
    device.sees(*options("보통 · +0원"), text(mobile_native.MORE), choose=[("scroll", "", "")])
    below = (text("맵기 · 필수"), button("순한맛", "선택됨 · 맵기 · 필수"), button(add))
    assert device.sees(*below, choose=[add]).target == "3"
    assert device.sees(*CART, choose=[("done", "치즈버거", "담았어요.")]).kind == "done"
    assert device.run.native == mobile_native.Notes(device.run.offer.platform)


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


@pytest.mark.parametrize("label", ["담기", "확인", "계속", "새 가게로 바꾸기", "Add"])
@pytest.mark.parametrize(
    "question",
    [
        "담을 경우 이전에 담은 메뉴가 삭제됩니다.",
        "기존 장바구니를 비울까요?",
        "비우고 담을까요?",
        "장바구니에 다른 가게의 메뉴가 있어요. 계속하면 모두 삭제됩니다.",
        "다른 메뉴가 있어요. 진행 시 모두 삭제됩니다.",
        "Your basket has other food. Continuing will remove it.",
        "장바구니에는 같은 가게의 메뉴만 담을 수 있습니다.",
        "Start a new cart?",
        "Previously added menus in your cart will be deleted.",
    ],
)
def test_never_empties_a_cart_that_holds_something_else(phone, question, label):
    ask = ("handoff", "", "다른 가게의 메뉴가 담겨 있어요. 비우고 담을까요?")
    reply = phone().sees(text(question), button("취소"), button(label), choose=[label, ask])
    assert reply.kind == "handoff" and reply.message == ask[2]
    way_out = phone().sees(text(question), button("취소"), button(label), choose=["취소"])
    assert way_out.kind == "command"


def test_buttons_that_empty_the_cart_are_never_sent(phone):
    for label in (
        "비우고 담기",
        "장바구니 비우고 담기",
        "지우고 담기",
        "새로 담기",
        "장바구니 교체",
        "가상버거 · 새우버거 · 비우고 담기",
        "가상버거 · 기존 메뉴 · 장바구니 교체",
    ):
        page = (text("다른 가게 상품이에요"), button("취소"), button(label))
        reply = phone().sees(*page, choose=[label] * mobile.NATIVE_CHOICES)
        assert reply.kind == "handoff", label
    # 이름이 길면 기기가 100자에서 자르고 나머지를 context에 적는다.
    for size in (88, 90, 95):
        whole = f"가상버거 · {'가' * size} · 비우고 담기"
        page = (button("취소"), button(whole[:100], whole[100:]))
        reply = phone().sees(*page, choose=[whole[:100]] * mobile.NATIVE_CHOICES)
        assert reply.kind == "handoff", size


@pytest.mark.parametrize(
    "note",
    [
        "양파 제거 가능",
        "먼저 담은 순서대로 보여요",
        "비타민을 담은 주스",
        "You can add menus from multiple restaurants.",
        "다른 가게의 메뉴도 볼 수 있어요.",
        "Add or remove toppings",
    ],
)
def test_other_notes_do_not_stop_an_add(phone, note):
    assert phone().sees(text(note), button("담기"), choose=["담기"]).kind == "command"


@pytest.mark.parametrize("label", ["담기", "장바구니 담기", "Add to cart"])
@pytest.mark.parametrize("name", ["뼈 제거 순살치킨", "Clear broth", "다른 가게 메뉴 모음"])
def test_the_name_beside_an_add_button_does_not_stop_it(phone, label, name):
    page = (button(f"{name} · 18,000원"), button(label, f"{name} · 18,000원"))
    assert phone().sees(*page, choose=[label]).kind == "command"


@pytest.mark.parametrize(
    "label,quantity,sent",
    [
        ("담기 · 2개", 1, False),
        ("담기 · 2개", 2, True),
        ("담기 · 100개", 1, False),
        ("담기 13,800", 1, True),
        ("2개 담기", 1, False),
        ("2개 · 13,800원 · 담기", 2, True),
        ("₩6,900 · Add to Cart", 1, True),
        ("담기 13,800원", 1, True),
        ("6,900원 (2) 담기", 1, False),
    ],
)
def test_the_count_on_the_add_button_counts(phone, label, quantity, sent):
    device = phone(quantity=quantity)
    reply = device.sees(button(label), choose=[label] * mobile.NATIVE_CHOICES)
    assert reply.kind == ("command" if sent else "handoff")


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
    assert device.run.native == mobile_native.Notes(device.run.offer.platform)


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


MENU = button("치즈버거 · 두툼한 패티 · 6,900원 · 무료배달")


def bought(phone, *page):
    """메뉴 칸을 눌러 상품을 열고 담기까지 보낸 실행."""
    device = phone()
    assert device.sees(MENU, choose=[MENU[1]]).kind == "command"
    page = page or (text("치즈버거"), text("6,900원"), text("무료배달"), button("담기"))
    assert device.sees(*page, choose=["담기"]).kind == "command"
    return device


@pytest.mark.parametrize(
    "target,context,items,expected",
    [
        ("치즈버거", "", CART, True),
        ("치즈버거 · 6,900원", "", CART, True),
        ("치즈버거 6,900원", "", CART, True),
        ("6,900원", "치즈버거", CART[:3], True),
        ("수량 1개", "", CART, False),
        ("6,900원", "", CART, False),
        ("무료배달", "", CART, False),
        ("새우버거 1개", "", CART, False),
        ("치즈버거", "", CART[1:], False),
        ("치즈버거", "", (*CART[:-1], text("수량 2개")), False),
        ("치즈버거를 장바구니에 담았어요", "", (), True),
        ("장바구니에 담지 못했어요", "", (), False),
        ("장바구니에 메뉴를 추가했어요. 장바구니로 이동할까요?", "", (), True),
        ("Added to cart", "", (), True),
        ("Not added to cart", "", (), False),
        ("Couldn't be added to your basket", "", (), False),
        ("장바구니에 담았나요?", "", (), False),
        ("장바구니에 2개 담았어요", "", (), False),
        ("장바구니에 담았던 메뉴", "", (), False),
        ("장바구니에 담았으면 주문해 보세요", "", (), False),
        ("Items added to your cart will be kept for 30 days", "", (), False),
        # 상품 이름 옆의 '담았어요'는 장바구니에 담았다는 안내가 아니다.
        ("정성을 담았어요", "", (), False),
    ],
)
def test_cart_evidence(phone, target, context, items, expected):
    device = bought(phone)
    claims = [("done", target, "담았어요.")] * mobile.NATIVE_CHOICES
    reply = device.sees(*items, text(target, context), choose=claims)
    assert reply.kind == ("done" if expected else "handoff")


def shelf(*names):
    """상품마다 담기 버튼이 있는 목록. 위에는 지금 열려 있는 탭이 있고 아래로 이어진다."""
    for name in names:
        yield button(f"CU · {name} · 3,600원 · 1개 남음")
        yield button("담기", f"CU · {name} · 3,600원 · 1개 남음")
    yield text("전체 탭", "선택됨")
    yield text(mobile_native.MORE)


@pytest.mark.parametrize("quantity,sent", [(1, True), (2, False)])
def test_adds_from_a_list_without_opening_the_product(phone, quantity, sent):
    device = phone(quantity=quantity)
    page = tuple(shelf("새우버거", "치즈버거"))
    # 모델은 이름이 같은 첫 버튼을 고르므로 새우버거를 담는다.
    reply = device.sees(*page, choose=["담기"] * mobile.NATIVE_CHOICES)
    assert reply.kind == ("command" if sent else "handoff")
    if sent:
        assert reply.target == "2"
        cart = (text("장바구니"), text("CU"), text("새우버거"), text("치즈버거"), text("수량 1개"))
        claims = [("done", label, "담았어요.") for label in ("CU", "치즈버거", "새우버거")]
        assert device.sees(*cart, choose=claims).kind == "done"
        assert len(device.asked) == 4


def test_read_only_cart_lookup_can_open_but_not_change_the_cart(phone):
    device = phone(quantity=None)
    for label in ("장바구니", "View Cart 1 ₩9,900"):
        reply = device.sees(button(label), choose=[label])
        assert reply.kind == "command" and reply.op == "tap"
    controls = ("담기", "수량 증가", "수량 감소")
    reply = device.sees(*(button(label) for label in controls), choose=controls)
    assert reply.kind == "handoff"


def test_list_counter_does_not_prove_the_open_cart_contains_the_item(phone):
    device = phone()
    card = "사과 · 3,600원"
    assert device.sees(button(card), button("담기", card), choose=["담기"]).kind == "command"
    counter = text("1 item in cart", card)
    choices = [("done", counter[1], "담았어요."), "Cart"]
    assert device.sees(button(card), counter, button("Cart"), choose=choices).target == "3"
    claims = [("done", "자두", "담았어요.")] * mobile.NATIVE_CHOICES
    cart = (text("Cart"), text("자두"), text("수량 1개"))
    assert device.sees(*cart, choose=claims).kind == "handoff"


def test_the_count_on_a_list_button_counts(phone):
    card = "새우버거 · 3,600원 · 1개 남음"
    page = (button(card), button("2개 담기", card))
    refused = phone().sees(*page, choose=["2개 담기"] * mobile.NATIVE_CHOICES)
    assert refused.kind == "handoff"
    assert phone(quantity=2).sees(*page, choose=["2개 담기"]).kind == "command"


def test_a_long_name_on_a_list_is_still_found_in_the_cart(phone):
    """기기는 상품 칸의 글이 길면 100자에서 자르고 나머지를 context에 적는다."""
    whole = f"새우버거 · {'가' * 86} · 3,600원"
    page = (
        button(whole[:100], whole[100:]),
        button("담기", "새우버거 · 3,600원"),
        button("치즈버거 · 4,000원 · 수량 2개"),
        text("전체 탭"),
    )
    device = phone()
    assert device.sees(*page, choose=["담기"]).kind == "command"
    cart = (text("장바구니"), text("전체 탭"), text("새우버거"), text("수량 1개"))
    claims = [("done", label, "담았어요.") for label in ("전체 탭", "새우버거")]
    assert device.sees(*cart, choose=claims).kind == "done"


def test_a_card_read_as_one_sentence_is_still_a_list(phone):
    """이름, 가격, 별점, 재고를 한 문장으로 읽어 주고 이름을 다시 적는 상품 칸이 있다."""
    cards = [
        f"{name} ₩1,800 별점 4.9점 리뷰 7,561개 재고 15개 남음 · {name}"
        for name in ("바나나우유 240ml", "딸기우유 240ml")
    ]
    page = [e for card in cards for e in (button(card), button("담기", card))]
    device = phone()
    assert device.sees(text("인기 상품"), *page, choose=["담기"]).target == "3"
    cart = (text("장바구니"), text("인기 상품"), text("딸기우유 240ml"), text("바나나우유 240ml"))
    claims = [("done", e[1], "담았어요.") for e in cart[1:]]
    assert device.sees(*cart, text("수량 1개"), choose=claims).kind == "done"
    assert len(device.asked) == 4


@pytest.mark.parametrize(
    "beside",
    [
        "가상버거 시험점",
        "가상버거 시험점 · 배달 최소주문 12,000원",
        "가상버거 시험점 · 1개",
        "가상버거 시험점 · 2,000원",
        "가상버거 시험점 · 배달 · 배달 3,000원",
        "가상버거 시험점 · 최소주문 · 최소주문 12,000원",
        "가상버거 시험점 · 배달 · 배달 12,000원 이상",
        "가상버거 시험점 · 가상버거 시험점 12,000원 이상 배달",
    ],
)
@pytest.mark.parametrize("extra", [(), (text("수량 2개"),)])
def test_a_product_page_is_not_a_list(phone, extra, beside):
    """담기 버튼 옆에 가게 이름이 있고 아래에 추천 상품이 있어도 필수 옵션과 수량을 확인한다."""
    size = "크기 · 필수"
    main = button("13,800원 · 담기", beside)
    page = (
        button(beside.replace("· 2,000원", "· 배달 최소주문 12,000원")),
        text("치즈버거"),
        text(size),
        button("보통", f"{'선택됨' if extra else '선택 안 됨'} · {size}"),
        *extra,
        main,
        *shelf("감자튀김"),
    )[:-2]
    reply = phone().sees(*page, choose=[main[1]] * mobile.NATIVE_CHOICES)
    assert reply.kind == "handoff"


@pytest.mark.parametrize(
    "name, quantity, expected",
    [("치즈버거", 1, "done"), ("새우버거", 1, "handoff"), ("치즈버거", 2, "handoff")],
)
def test_next_observation_needs_matching_product_and_quantity(phone, name, quantity, expected):
    device = bought(phone)
    device.run.instructions = ["치즈버거 하나 담고 상세 내역까지 확인해줘"]
    assert device.sees(*CART, button("상세 내역"), choose=["상세 내역"]).kind == "command"
    claims = [("done", name, "상세 내역을 확인했어요.")] * mobile.NATIVE_CHOICES
    result = device.sees(text("상세 내역"), text(name), text(f"수량 {quantity}개"), choose=claims)
    assert device.asked[-1][1]["cart_verified"] is True
    assert result.kind == expected


def test_a_cart_with_another_product_at_the_same_price_is_no_evidence(phone):
    device = bought(phone)
    other = (("heading", "장바구니", ""), text("새우버거 1개"), text("6,900원"), text("수량 1개"))
    claims = [("done", label, "담았어요.") for label in ("새우버거 1개", "6,900원", "수량 1개")]
    assert device.sees(*other, choose=claims).kind == "handoff"


def test_words_on_several_cards_are_not_the_name_of_the_product(phone):
    shared = button("새우버거 · 국내산 · 오늘의 메뉴")
    tapped = button("치즈버거 · 국내산 · 오늘의 메뉴")
    device = phone()
    device.sees(tapped, shared, choose=[tapped[1]])
    device.sees(
        text("치즈버거"), text("국내산"), text("오늘의 메뉴"), button("담기"), choose=["담기"]
    )
    other = (text("장바구니"), text("새우버거"), text("국내산"), text("오늘의 메뉴"))
    claims = [("done", label, "담았어요.") for label in ("국내산", "오늘의 메뉴", "새우버거")]
    assert device.sees(*other, choose=claims).kind == "handoff"


@pytest.mark.parametrize(
    "before,after,grew",
    [
        ("장바구니", "장바구니 · 1", True),
        ("장바구니 1", "장바구니 2", True),
        ("장바구니 1", "장바구니 1", False),
        ("장바구니 1", "장바구니 · 9,900원", False),
    ],
)
def test_a_growing_cart_is_evidence_in_any_language(phone, before, after, grew):
    """메뉴 화면은 영어이고 장바구니 화면은 한국어일 수 있다."""
    device = phone()
    card = button("Cheese Burger · ₩6,900")
    device.sees(card, button(before), choose=[card[1]])
    device.sees(text("Cheese Burger"), button("담기"), choose=["담기"])
    device.sees(card, button(after), choose=[after])
    claim = [("done", "치즈버거", "담았어요.")] * mobile.NATIVE_CHOICES
    reply = device.sees(*CART, choose=claim)
    assert reply.kind == ("done" if grew else "handoff")


def test_a_count_on_another_page_is_no_growth(phone):
    """가게 화면에는 개수가 없고 다른 화면에만 있으면 전부터 담겨 있던 것일 수 있다."""
    device = phone()
    card = button("Cheese Burger · ₩6,900")
    device.sees(card, choose=[card[1]])
    device.sees(text("Cheese Burger"), button("담기"), choose=["담기"])
    device.sees(text("Home"), button("장바구니 1"), choose=["장바구니 1"])
    claim = [("done", "치즈버거", "담았어요.")] * mobile.NATIVE_CHOICES
    assert device.sees(*CART, choose=claim).kind == "handoff"


def test_a_suggestion_in_an_empty_cart_is_no_evidence(phone):
    device = bought(phone)
    empty = (text("장바구니"), text("장바구니가 비어 있어요"), button("치즈버거 · 6,900원"))
    claim = [("done", "치즈버거 · 6,900원", "담았어요.")] * mobile.NATIVE_CHOICES
    assert device.sees(*empty, choose=claim).kind == "handoff"


@pytest.mark.parametrize(
    "items,again",
    [
        ((text("장바구니 · 장바구니가 비어 있어요"),), True),
        ((text("Cart"), text("No items in the cart")), True),
        ((text("장바구니"), text("담긴 상품이 없어요")), True),
        ((text("장바구니"), text("장바구니에 상품이 없습니다")), True),
        ((*CART, text("담은 상품은 취소할 수 없습니다")), False),
        ((*CART, text("쿠폰함이 비어 있어요")), False),
        ((text("장바구니"), button("치즈버거"), text("쿠폰함이 비어 있어요")), False),
        ((text("장바구니"), button("치즈버거"), text("장바구니가 비어 있어요")), False),
        ((text("담긴 상품이 없어요"),), False),
    ],
)
def test_only_an_empty_cart_allows_another_add(phone, items, again):
    device = bought(phone)
    device.sees(*items, button("둘러보기"), choose=["둘러보기"])
    page = (text("새우버거"), text("다른 화면"), button("담기"))
    reply = device.sees(*page, choose=["담기"] * mobile.NATIVE_CHOICES)
    assert reply.kind == ("command" if again else "handoff")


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
    reply = reopened.sees(*options("보통 · +0원"), choose=[add] * mobile.NATIVE_CHOICES)
    assert reply.kind == "handoff" and "장바구니를 확인해 주세요" in reply.message

    # 담은 뒤 앱이 선택을 지운 화면은 처음 보는 묶음이 아니다. 두 번 담지 않는다.
    cleared = phone()
    cleared.sees(*options("보통 · +0원"), choose=[add])
    assert cleared.sees(*options(), choose=["보통 · +0원"]).kind == "command"
    reply = cleared.sees(*options("보통 · +0원"), choose=[add] * mobile.NATIVE_CHOICES)
    assert reply.kind == "handoff" and "장바구니를 확인해 주세요" in reply.message


def test_looks_for_more_required_options_before_adding(phone):
    add = "6,900원 · 담기"
    down = ("scroll", "", "")
    device = phone()
    more = (*options("보통 · +0원"), text(mobile_native.MORE))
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
    assert device.sees(*page, choose=[add] * mobile.NATIVE_CHOICES).kind == "handoff"


@pytest.mark.parametrize(
    "quantity,count,sent",
    [
        (1, (text("치즈버거 · 수량 2개"),), False),
        (2, (text("치즈버거 · 수량 · 2"),), True),
        (1, (text("최대 구매 수량 5개"),), True),
        (1, (), True),
        (2, (), False),
        (2, (text("수량 2개"),), True),
        (1, (text("수량 2개"),), False),
    ],
)
def test_a_hidden_count_means_one(phone, quantity, count, sent):
    device = phone(quantity=quantity)
    page = options("보통 · +0원", count=count)
    reply = device.sees(*page, choose=["6,900원 · 담기"] * mobile.NATIVE_CHOICES)
    assert reply.kind == ("command" if sent else "handoff")


CARD = "치즈버거 · 단품 · "


# 기기의 MobileAccessibilityPolicyTest.kt에도 같은 문구가 있다.
@pytest.mark.parametrize(
    "label",
    (
        "주문하기|12,900원 · 배달 주문하기|주문하기 버튼|주문하기 (총 1개)|주문합니다|지금 주문하고 할인받기|결제하기|"
        "결제수단|바로구매|예약하기|가입하기|로그인|전체 삭제|장바구니 비우기|보내기|전화 걸기|공유|찜하기|약관 동의|"
        "알림 받기|리뷰 작성|Order now|Place order|Checkout|Pay ₩12,900|Buy now|Add to favorites|Add to favorite|Favorite|Favourite button|"
        "Sign in|Delete|"
        "Clear cart|예약주문|선물"
    ).split("|")
    + [
        CARD + act
        for act in (
            "주문하기|주문 확정|결제|결제 진행하기|배민페이로 결제|바로 구매|삭제|전체 삭제|상품 제거|구독하기|"
            "배민클럽 가입하고 할인받기|본인인증|시키기|Order now|Confirm order|Delete|Remove item|Remove burger|"
            "Empty cart|Replace|Replace them"
        ).split("|")
    ],
)
def test_controls_with_an_outside_effect_are_never_sent(phone, label):
    assert mobile_native_buttons.commits(screen(button(label)).elements[0])
    reply = phone().sees(button(label), choose=[label] * mobile.NATIVE_CHOICES)
    assert reply.kind == "handoff"


@pytest.mark.parametrize(
    "label",
    [SHOP]
    + (
        "상세 보기|주문 많은 순|구매 후기|저장한 가게|최소주문 금액|닫기|취소|뒤로 가기|Order history|"
        "Minimum order ₩10,000|Gifting|Customer favorite"
    ).split("|")
    + [
        CARD + note
        for note in (
            "최근 주문 1,000+|1만 회 이상 주문|지금 주문하면 천 원 할인|포장주문|당일예약|선물|HACCP인증|"
            "Reservation|Pre-order|Group Order"
        ).split("|")
    ],
)
def test_controls_that_only_look_something_up_are_sent(phone, label):
    assert not mobile_native_buttons.commits(screen(button(label)).elements[0])
    assert phone(quantity=None).sees(button(label), choose=[label]).kind == "command"


@pytest.mark.parametrize(
    "label,allowed",
    [
        ("양파 제거 · +0원", True),
        ("선물 포장 · +1,000원", True),
        ("Remove onion · +₩0", True),
        ("Papaya · +₩500", True),
        ("10개", True),
        # 배민 상품 화면의 찜 버튼은 이름 없이 찜한 사람 수만 읽힌다.
        ("6", False),
        ("1,024", False),
        ("삭제", False),
        ("허용", False),
        ("정기배송", False),
        ("약관에 동의합니다", False),
        ("I agree to the terms", False),
    ],
)
def test_an_option_is_never_a_consent(label, allowed):
    chosen = screen(button(label, "선택 안 됨 · 재료 · 선택")).elements[0]
    assert mobile_native_buttons.commits(chosen) is not allowed


@pytest.mark.parametrize(
    "label,context,blocked",
    [
        ("가" * 92 + " · 나 · 주", "문하기", True),
        ("가" * 96 + " 가입", "하면 배달팁 0원", False),
        ("치즈버거 · 두툼한 패티 · 6,900원 · 인기 메뉴", "후기 327 · 주문하기", True),
        ("치즈버거 · 두툼한 패티 · 6,900원 · 인기 메뉴", "후기 327 · 최소주문 12,000원", False),
        # 짧은 이름의 context는 버튼 옆의 글이다.
        ("상세 보기", "주문 확정", False),
    ],
)
def test_the_rest_of_a_long_name_counts(label, context, blocked):
    target = screen(button(label, context)).elements[0]
    assert mobile_native_buttons.commits(target) is blocked


@pytest.mark.parametrize("label", ["₩6,900 · Add to Cart", "6,900원 · 담기", "장바구니 1"])
def test_web_does_not_learn_new_cart_buttons(phone, label):
    device = phone(app="web:shop.example")
    reply = device.sees(text("수량 1개"), button(label), choose=[label])
    assert reply.kind == "handoff" and reply.message == mobile.STOP


def test_web_keeps_its_rules(phone):
    device = phone(app="web:shop.example")
    reply = device.sees(button(SHOP), choose=[SHOP])
    assert reply.kind == "handoff" and reply.message == mobile.STOP
    assert mobile_native.RULES not in device.asked[0][0] and len(device.asked) == 1
