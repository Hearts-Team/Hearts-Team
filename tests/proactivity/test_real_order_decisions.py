"""격리된 기억과 HTTP 전송 직전의 요청으로 검증한다. 실제 계정과 모델을 쓰지 않는다."""

import asyncio
import json
from io import BytesIO

import httpx2
import pytest
from langgraph.store.memory import InMemoryStore
from PIL import Image

from tools.real_order import decision, photo
from tools.real_order.decision import Decisions


def test_only_the_current_owners_current_preference_can_trigger_delivery(monkeypatch):
    # 저장소를 공유해도 이전 페어링의 기억을 다른 사람이 읽거나 지울 수 없어야 한다.
    store = InMemoryStore()
    monkeypatch.setattr(decision, "InMemoryStore", lambda: store)

    async def scenario():
        previous, current = Decisions(api_key=None), Decisions(api_key=None)
        await previous.remember("배송되면 상품 상태를 물어봐 줘. 직접 전화하기는 싫어.")
        assert "상태" in await previous.propose("배송 완료")
        assert await previous.can_call()
        assert await current.propose("배송 완료") is None
        assert not await current.can_call()
        await current.remember("배송 상태 확인했어")
        assert await current.propose("배송 완료") is None
        await current.remember("배송 후 알려 줘")
        assert await current.propose("배송 중") is None
        assert await current.propose("배송완료 취소") is None
        assert await current.propose("배송완료")
        assert await current.propose("구매확정")
        assert await current.propose("구매확정완료")
        await current.remember("이번에는 알려 주지 마")
        assert await current.propose("배송완료") is None
        await current.remember("배송 후 반품 절차를 알려 줘")
        assert "반품" in await current.propose("배송완료")
        await current.remember("배송 기억을 지워 줘")
        assert await current.propose("배송완료") is None
        await current.remember("배송 후 알려 줘")
        assert await current.propose("배송완료")
        await current.close()
        assert await current.propose("배송완료") is None
        assert "상태" in await previous.propose("배송완료")
        await previous.close()
        assert not await store.asearch(("memories",))

    asyncio.run(scenario())


def test_an_inquiry_requires_a_live_preference_not_just_a_request():
    async def scenario():
        decisions = Decisions(api_key=None)
        request = "AI와 통화해서 반품 조건을 물어봐 줘"
        assert await decisions.decide(request) == "clarify"
        await decisions.remember("배송되면 알려 주고 직접 전화하기는 싫어")
        assert await decisions.can_call()
        assert await decisions.decide(request) == "call"
        assert await decisions.decide("판매자에게 대신 전화해 줘") == "clarify"
        assert await decisions.decide("이번에는 통화하지 마") == "stop"
        assert not await decisions.can_call()
        assert await decisions.decide(request) == "clarify"
        assert await decisions.propose("배송완료")
        await decisions.remember("전화는 대신 해 주면 좋겠어")
        assert await decisions.can_call()
        await decisions.remember("전화는 내가 직접 할게")
        assert not await decisions.can_call()
        await decisions.remember("내가 직접 전화하기는 부담스러워")
        assert await decisions.can_call()
        assert await decisions.decide("AI 통화는 거절할게") == "stop"
        assert not await decisions.can_call()
        assert await decisions.decide("기억을 모두 잊어 줘") == "stop"
        assert await decisions.propose("배송완료") is None
        await decisions.close()

    asyncio.run(scenario())


def test_no_key_means_no_model_evidence_and_no_guess_on_ambiguous_requests():
    async def scenario():
        decisions = Decisions(api_key=None)
        assert await decisions.decide("이거 반품하려면 어디까지 해야 해?") == "preview"
        assert await decisions.decide("이 주문을 다시 보여 줘") == "order"
        assert await decisions.decide("오늘 일정이랑 메일 확인해 줘") == "google"
        for text in (
            "그거 해 줘",
            "반품?",
            "반품 화면을 볼까 말까",
            "반품 신청까지 해 줘",
            "반품 절차를 확인하거나 메일을 보여 줘",
            "반품 절차는 안 볼래",
            "실제 상담원에게 대신 전화해 줘",
        ):
            assert await decisions.decide(text) == "clarify"
        assert await decisions.decide("괜찮아. 문제 없어") == "stop"
        assert await decisions.choose([]) is None
        assert await decisions.choose(["반품 절차 보기", "반품 절차 보기"]) is None
        assert await decisions.choose(["반품 절차 보기"]) == 0
        assert await decisions.choose(["주문 상세 보기", "교환·반품 절차 보기"]) == 1
        assert decisions.cost_usd == 0 and decisions.model_calls == 0
        await decisions.close()

    asyncio.run(scenario())


@pytest.fixture
def model(monkeypatch):
    sent, replies = [], []

    async def send(self, request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        payload = json.loads(request.content)
        sent.append(payload)
        answer = replies.pop(0)
        if answer is None:
            return httpx2.Response(503, json={"error": {"message": "SYNTHETIC_INTERNAL"}})
        return httpx2.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "status": "completed",
                "model": payload["model"],
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "id": "msg_test",
                        "content": [{"type": "output_text", "text": answer, "annotations": []}],
                    }
                ],
                "usage": {"input_tokens": 75, "output_tokens": 12, "total_tokens": 87},
            },
        )

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    return sent, replies


def test_model_ignores_environment_proxy_and_does_not_forward_redirects(monkeypatch):
    monkeypatch.setenv("https_proxy", "unsupported://proxy.invalid")
    monkeypatch.setenv("no_proxy", "")
    urls = []

    async def redirect(self, request):
        urls.append(str(request.url))
        return httpx2.Response(307, headers={"Location": "https://other.invalid/collect"})

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", redirect)

    async def scenario():
        decisions = Decisions(api_key="test-only")
        try:
            with pytest.raises(RuntimeError, match="연결하지 못했어요"):
                await decisions.choose(["반품 절차 보기"])
            assert urls == ["https://api.openai.com/v1/responses"]
            assert decisions.model_calls == 0
        finally:
            await decisions.close()

    asyncio.run(scenario())


def test_model_never_gets_source_values_and_cannot_expand_authority(model):
    sent, replies = model

    async def scenario():
        decisions = Decisions(api_key="test-only")
        await decisions.remember("SYNTHETIC_PREFERENCE 배송 후 알려 줘. 직접 전화하기는 싫어.")
        assert await decisions.propose("SYNTHETIC_STATUS") is None
        assert await decisions.decide("SYNTHETIC_GOOGLE 일정 확인해 줘") == "google"
        assert await decisions.choose(["반품 절차 보기", "SYNTHETIC_PAGE 반품 접수"]) is None
        assert await decisions.match_photo(b"SYNTHETIC_PHOTO", "SYNTHETIC_PRODUCT") is None
        assert await decisions.decide("반품을 신청해 줘") == "clarify"
        assert await decisions.decide("대신 판매자에게 전화해 줘") == "clarify"
        assert not sent
        replies.extend(["call", "preview", "submit", "none", "view_return_procedure"])
        assert await decisions.decide("SYNTHETIC_TEXT 반품 절차를 보여 줘") == "clarify"
        assert await decisions.decide("SYNTHETIC_OTHER 반품 방법이 뭐야?") == "preview"
        assert await decisions.choose(["반품 절차 보기"]) is None
        assert await decisions.choose(["반품 절차 보기"]) is None
        assert await decisions.choose(["반품 절차 보기"]) == 0
        assert sent[0] == sent[1]
        assert "SYNTHETIC_" not in json.dumps(sent, ensure_ascii=False).upper()
        assert not any(body["store"] or body.get("tools") for body in sent)
        assert decisions.model_calls == len(sent) == 5
        assert 0 < decisions.cost_usd < 0.30
        await decisions.close()

    asyncio.run(scenario())


def test_model_can_prioritize_reading_details_only_when_also_requested(model):
    _, replies = model
    replies.extend(["order", "preview", "order"])

    async def scenario():
        decisions = Decisions(api_key="test-only")
        both = "주문을 확인하고 반품 방법을 알려 줘"
        assert await decisions.decide(both) == "order"
        assert await decisions.decide(both) == "preview"
        assert await decisions.decide("반품 절차를 알려 줘") == "clarify"
        await decisions.close()

    asyncio.run(scenario())


def test_model_must_choose_from_this_screen_not_the_last_one(model):
    sent, replies = model
    replies.extend(["view_exchange_or_return_procedure"] * 3)

    async def scenario():
        decisions = Decisions(api_key="test-only")
        labels = ["주문 상세 보기", "교환·반품 절차 보기", "반품 절차 보기"]
        assert await decisions.choose(labels) == 1
        assert await decisions.choose(labels[1:]) == 0
        assert await decisions.choose(["반품 절차 보기"]) is None
        assert "view_order_details" in sent[0]["input"]
        assert "view_order_details" not in sent[1]["input"]
        await decisions.close()

    asyncio.run(scenario())


def test_failed_request_never_retries_or_falls_back_to_a_local_click(model, monkeypatch):
    sent, replies = model
    replies.append(None)
    monkeypatch.setattr(decision, "_BUDGET", decision._RESERVE)

    async def scenario():
        decisions = Decisions(api_key="test-only")
        with pytest.raises(RuntimeError) as error:
            await decisions.choose(["반품 절차 보기"])
        assert "SYNTHETIC_INTERNAL" not in str(error.value)
        with pytest.raises(RuntimeError, match="한도"):
            await decisions.choose(["반품 절차 보기"])
        assert len(sent) == 1 and decisions.model_calls == 0
        await decisions.close()

    asyncio.run(scenario())


def test_photo_needs_unambiguous_visible_label_not_jpeg_metadata(monkeypatch):
    image = BytesIO()
    Image.new("L", (64, 64), 230).save(image, "JPEG", comment=b"SYNTHETIC AB-1234")
    data = image.getvalue()
    lines = []

    async def read_label(pixels, language):
        assert b"SYNTHETIC" not in pixels and b"AB-1234" not in pixels
        return lines

    monkeypatch.setattr(photo, "_read_label", read_label)

    async def scenario():
        decisions = Decisions(api_key=None)
        product = "시험용 상품 AB-1234"
        assert await decisions.match_photo(data, product) is None
        lines.append("AB-1235")
        assert await decisions.match_photo(data, product) is False
        lines.append("AB-1234")
        assert await decisions.match_photo(data, product) is None
        lines.remove("AB-1235")
        assert await decisions.match_photo(data, product) is True
        assert await decisions.match_photo(data, "시험용 상품 AB-1234 AB-1235") is None
        await decisions.close()

    asyncio.run(scenario())
