"""허용한 말만 모델에 보내고, 모델의 판단이 원래 요청과 같을 때만 검색어를 준다."""

import asyncio
import json

import httpx
import pytest
from openai import APITimeoutError

from app.core.config import ModelRoutes
from app.core.usage import UsageTracker
from tools.real_order.shopping_intent import shopping_query

REQUEST = "네이버쇼핑에서 바디워시 하나 사주라"


class Model:
    """공통 gateway가 호출하는 모델. 받은 말을 그대로 옮긴 판단을 기본으로 답한다."""

    def __init__(self, error=None, **changes):
        self.error = error
        self.changes = changes
        self.sent = []

    def with_structured_output(self, schema):
        self.schema = schema
        return self

    async def ainvoke(self, messages):
        body = json.loads(messages[-1].content)
        self.sent.append(body)
        if self.error:
            raise self.error
        choice = {
            "device_basis": "current",
            "kind": "device",
            "app": "네이버 쇼핑",
            "goal": body["message"],
            "cart_quantity": 1,
            "message": "",
        }
        return self.schema(**choice | self.changes)


def ask(text, model):
    tracker = UsageTracker(routes=ModelRoutes.load("mock"))
    return asyncio.run(shopping_query(text, model=model, tracker=tracker))


@pytest.mark.parametrize(
    "text,query",
    [
        (REQUEST, "바디워시"),
        ("네이버 쇼핑에서 바디 워시 하나만 사 줘", "바디워시"),
        ("네이버 플러스 스토어에서 샴푸 한 통 구매해 주세요.", "샴푸"),
        ("플러스스토어 앱에서 핸드워시 1개 장바구니에 담아줘", "핸드워시"),
        ("보디워시 하나 네이버쇼핑에서 사다 줄래?", "바디워시"),
        ("치약을 네이버 쇼핑에서 한 개만 담아 주세요", "치약"),
    ],
)
def test_one_everyday_item_becomes_a_query(text, query):
    model = Model()
    assert ask(text, model) == query
    assert model.sent == [{"message": text}]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "바디워시",
        "바디워시 하나 사줘",
        "네이버쇼핑에서 바디워시 사줘",
        "네이버쇼핑에서 바디워시 몇 개 사줘",
        "네이버쇼핑에서 바디워시 한두 개 사줘",
        "네이버쇼핑에서 바디워시 두 개 사줘",
        "네이버쇼핑에서 바디워시 11개 사줘",
        "네이버쇼핑에서 바디워시 하나 샴푸 하나 사줘",
        "네이버쇼핑에서 바디워시 하나 주문해줘",
        "네이버쇼핑에서 바디워시 하나 사서 결제해줘",
        "네이버쇼핑에서 바디워시 하나 사지 마",
        "네이버쇼핑에서 바디워시 하나 사주지 마",
        "네이버쇼핑에서 바디워시 하나 사주라고 했어",
        "'네이버쇼핑에서 바디워시 하나 사주라'",
        "네이버쇼핑에서 산 바디워시 하나 반품해줘",
        "네이버쇼핑에서 친구 선물로 바디워시 하나 사줘",
        "네이버쇼핑에 전화해서 바디워시 하나 사줘",
        "네이버쇼핑에서 바디워시 하나 신청해줘",
        "쿠팡에서 바디워시 하나 사줘",
        "네이버쇼핑에서 가상브랜드 바디워시 하나 사줘",
        "네이버쇼핑에서 노트북 하나 사줘",
        "네이버쇼핑에서 https://example.com 바디워시 하나 사줘",
        "네이버쇼핑에서 바디워시 하나 사줘 내 주소는 가상동 1번지야",
    ],
)
def test_other_text_never_reaches_the_model(text):
    model = Model()
    assert ask(text, model) is None
    assert model.sent == []


@pytest.mark.parametrize(
    "changes",
    [
        {"device_basis": "none"},
        {"device_basis": "previous"},
        {"kind": "chat"},
        {"kind": "clarify", "message": "어떤 상품인가요?"},
        {"app": "다른 상점"},
        {"app": ""},
        {"cart_quantity": 2},
        {"cart_quantity": 0},
        {"cart_quantity": None},
        {"cart_quantity": "1"},
        {"goal": "네이버쇼핑에서 샴푸 하나 사주라"},
        {"goal": ""},
    ],
)
def test_a_decision_that_differs_from_the_request_gives_no_query(changes):
    model = Model(**changes)
    assert ask(REQUEST, model) is None
    assert len(model.sent) == 1


def test_a_failed_call_is_not_repeated():
    model = Model(error=APITimeoutError(httpx.Request("POST", "https://example.com")))
    with pytest.raises(APITimeoutError):
        ask(REQUEST, model)
    assert len(model.sent) == 1
