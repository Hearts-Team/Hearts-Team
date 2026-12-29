"""실제 주문 시험 서버를 HTTP로 확인한다. 상점, Google과 AI 통화는 이 파일의 대역이고 모두 가상 자료다."""

import argparse
import asyncio
import base64
import json
import stat
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from tools.real_order import __main__ as cli
from tools.real_order import session
from tools.real_order.decision import Decisions
from tools.real_order.google import GoogleFacts
from tools.real_order.navigation import Order, OrderChanged, Stopped
from tools.real_order.service import create_app
from tools.real_order.voice import VoiceResult

TOKEN = "test-only-pairing-code-01"
PRODUCT = "가상 머그컵 MG-100"
SUGGESTION = "가상 회의 전에 준비할 게 있는지 확인해 보세요."
PREFERENCES = "배송되면 상품 상태를 물어봐 줘. 직접 전화하기 싫어."
RETURN = "이거 반품하려면 어디까지 해야 해?"
CALL = "AI에게 대신 문의해 줘"
CART_REQUEST = "네이버쇼핑에서 바디워시 하나 사주라"
PHOTO = base64.b64encode(b"\xff\xd8synthetic").decode()
TARGETS = {
    "delivery": "delivery_id",
    "shown": "proposal_id",
    "resume": "proposal_id",
    "approve": "approval_id",
    "decline": "approval_id",
}


class Shop:
    def __init__(self):
        self.order = Order(
            product=PRODUCT, seller="가상 상점", ordered_on="2026-12-01", status="배송완료"
        )
        self.error = None
        self.changed = False
        self.gate = None
        self.calls = []

    async def start(self):
        self.calls.append("start")

    async def read(self):
        self.calls.append("read")
        if self.gate:
            await self.gate.wait()
        if self.error:
            raise self.error
        return self.order

    async def preview(self, choose):
        self.calls.append("preview")
        assert await choose(["반품 절차 보기"]) == 0
        return SimpleNamespace(
            reached=not self.changed,
            changed=self.changed,
            writes_blocked=2,
            steps=1,
            message="반품 신청 화면까지 확인했지만 제출하지 않았어요.",
        )

    async def close(self):
        self.calls.append("close")


class Cart:
    def __init__(self):
        self.calls = []
        self.attempted = False
        self.slow = False

    async def run(self, text, note):
        self.calls.append(text)
        self.attempted = True
        note("장바구니 담기 요청")
        return await self._result(note, "한 개 담았어요.")

    async def verify(self, note):
        self.calls.append("verify")
        return await self._result(note, "장바구니를 다시 확인했어요.")

    async def _result(self, note, message):
        if self.slow:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.calls.append("cancelled")
                note("늦은 확인")
                return "늦은 결과"
        return message

    async def close(self):
        self.calls.append("close")


class Google:
    def __init__(self, suggestion=SUGGESTION):
        self.suggestion = suggestion
        self.reads = 0

    async def read(self):
        self.reads += 1
        return GoogleFacts(2, 1, self.suggestion, f"가상 답변 {self.reads}")


class Line:
    def __init__(self):
        self.calls = 0
        self.gate = None
        self.cancelled = False

    async def __call__(self, on_audio):
        self.calls += 1
        await on_audio("hearts", b"\x01\x00" * 15_000)
        await on_audio("ai", b"\x02\x00" * 100)
        if self.gate:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return VoiceResult(turns=5, cost_usd=0.4, summary="가상 문의를 마쳤어요.", responsive=True)


class ByModel(Decisions):
    """실제 기억과 판단을 쓰고, 외부 모델이 같은 선택을 했을 때의 호출 수만 더한다."""

    def __init__(self):
        super().__init__(api_key=None)

    async def decide(self, text):
        intent = await super().decide(text)
        self.model_calls += intent in {"order", "preview", "call"}
        return intent

    async def choose(self, labels):
        self.model_calls += 1
        return await super().choose(labels)


class Phone:
    """앱처럼 마지막으로 받은 화면에 있는 행동만 보낸다."""

    def __init__(self, client):
        self.client = client

    async def state(self):
        response = await self.client.get("/state")
        assert response.status_code == 200
        return response.json()

    async def body(self, action, **fields):
        view = await self.state()
        if action in TARGETS:
            fields.setdefault("target_id", view[TARGETS[action]])
        return {
            "request_id": str(uuid4()),
            "run_id": view["run_id"],
            "revision": view["revision"],
            "action": action,
            **fields,
        }

    async def post(self, body):
        return await self.client.post("/act", json=body)

    async def send(self, action, **fields):
        return await self.post(await self.body(action, **fields))

    async def do(self, action, **fields):
        response = await self.send(action, **fields)
        assert response.status_code == 200, response.text
        return await self.until(lambda view: not view["pending"])

    async def until(self, ready):
        async with asyncio.timeout(3):
            while not ready(view := await self.state()):
                await asyncio.sleep(0.001)
            return view

    async def audio(self, after):
        response = await self.client.get("/audio", params={"after": after})
        assert response.status_code == 200
        return response.json()["chunks"]

    async def order_ready(self):
        for action, fields in (("remember", {"text": PREFERENCES}), ("open", {}), ("bind", {})):
            view = await self.do(action, **fields)
        return view

    async def alerted(self):
        await self.order_ready()
        for action in ("watch", "delivery", "shown"):
            view = await self.do(action)
        return view

    async def talking(self):
        await self.alerted()
        return await self.do("resume")

    async def passed(self):
        await self.talking()
        await self.do("say", text=RETURN)
        await self.do("approve")
        chunks = await self.audio(0)
        await self.audio(chunks[-1]["seq"])
        assert (await self.do("verify"))["verdict"] == "passed"


def connect(*, orders=None, google=None, decisions=None, voice=None, shopping=None):
    app = create_app(
        token=TOKEN,
        orders=orders,
        google=google,
        decisions=decisions,
        voice=voice,
        shopping=shopping,
    )
    return _paired(app, TOKEN)


@asynccontextmanager
async def _paired(app, token):
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18082",
            headers={"X-Hearts-Pair": token},
        ) as client,
    ):
        yield Phone(client)


@pytest.fixture
def later(monkeypatch):
    """서버가 보는 현재 시각을 뒤로 옮긴다."""

    def move(**amount):
        monkeypatch.setattr(session, "utcnow", lambda: datetime.now(UTC) + timedelta(**amount))

    return move


@pytest.fixture
def quick_google(monkeypatch):
    monkeypatch.setattr(session, "GOOGLE_IDLE", 0)
    monkeypatch.setattr(session, "GOOGLE_EVERY", 0.001)


def test_browser_can_check_only_a_live_cart_request():
    class WaitingCart(Cart):
        def take_permit(self, permit):
            return permit == "once"

        async def run(self, text, note):
            self.attempted = True
            await asyncio.Event().wait()

    async def check():
        app = create_app(
            token=TOKEN,
            orders=None,
            google=None,
            decisions=None,
            voice=None,
            shopping=WaitingCart(),
        )
        async with (
            _paired(app, TOKEN) as phone,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18082",
                headers={"X-Hearts-Cart": "once"},
            ) as browser,
        ):
            assert (await browser.get("/cart-ready")).status_code == 403
            assert (await phone.send("say", text=CART_REQUEST)).status_code == 200
            grant = await browser.get("/cart-ready")
            assert grant.status_code == 204 and not grant.content
            assert grant.headers["cache-control"] == "no-store"
            assert (await browser.get("/state")).status_code == 401
            assert (await browser.post("/cart-ready")).status_code == 403
            for key, value in (
                ("Host", "elsewhere"),
                ("Origin", "https://elsewhere"),
                ("X-Hearts-Cart", "stale"),
            ):
                denied = await browser.get("/cart-ready", headers={key: value})
                assert denied.status_code == 403
            await phone.do("stop")
            assert (await browser.get("/cart-ready")).status_code == 403

    asyncio.run(check())


def test_cart_accepts_one_current_request_then_only_reads():
    async def check():
        cart = Cart()
        async with connect(shopping=cart) as phone:
            first = await phone.state()
            assert first["actions"] == ["say", "stop"]
            for term in ("네이버쇼핑", "PC에서 요청을 검사", "OpenAI", "Aside", "비어", "결제"):
                assert term in first["message"]
            for action in ("open", "google", "verify"):
                assert (await phone.send(action)).status_code == 409
            body = await phone.body("say", text=CART_REQUEST)
            for change in ({"run_id": str(uuid4())}, {"revision": 0}):
                assert (await phone.post(body | change)).status_code == 409
            assert cart.calls == []
            assert (await phone.post(body)).status_code == 200
            view = await phone.until(lambda view: not view["pending"])
            assert view["actions"] == ["verify", "stop"] and view["message"] == "한 개 담았어요."
            assert view["verdict"] == "unknown" and CART_REQUEST not in str(view["evidence"])
            assert (await phone.post(body)).status_code == 200
            assert (await phone.post(body | {"text": "다른 요청"})).status_code == 409
            assert (await phone.send("say", text=CART_REQUEST)).status_code == 409
            view = await phone.do("verify")
            assert view["verdict"] == "unknown" and view["message"] == "장바구니를 다시 확인했어요."
            assert view["actions"] == ["verify", "stop"]
        assert cart.calls == [CART_REQUEST, "verify", "close"]

    asyncio.run(check())


@pytest.mark.parametrize("source", ["orders", "google", "decisions", "voice"])
def test_cart_cannot_share_a_session_with_other_tools(source):
    sources = dict.fromkeys(("orders", "google", "decisions", "voice"))
    sources[source] = object()
    with pytest.raises(ValueError, match="장바구니"):
        create_app(token=TOKEN, shopping=Cart(), **sources)


def test_cart_refusal_allows_a_new_request_but_never_replays_the_old_one(caplog):
    class Refused(Cart):
        async def run(self, text, note):
            self.calls.append(text)
            if text == "범위 밖":
                raise Stopped("허용한 제품만 요청해 주세요.")
            self.attempted = True
            raise RuntimeError("synthetic-secret")

    async def check():
        cart = Refused()
        async with connect(shopping=cart) as phone:
            body = await phone.body("say", text="범위 밖")
            assert (await phone.post(body)).status_code == 200
            view = await phone.until(lambda view: not view["pending"])
            assert view["actions"] == ["say", "stop"]
            assert view["message"] == "허용한 제품만 요청해 주세요."
            assert (await phone.post(body)).status_code == 200
            assert (await phone.post(body | {"request_id": str(uuid4())})).status_code == 409
            view = await phone.do("say", text=CART_REQUEST)
            assert view["actions"] == ["verify", "stop"] and view["verdict"] == "unknown"
            assert "synthetic-secret" not in str(view)
            assert cart.calls == ["범위 밖", CART_REQUEST]

    asyncio.run(check())
    assert "synthetic-secret" not in caplog.text


@pytest.mark.parametrize("action", ["say", "verify"])
def test_cart_timeout_discards_late_work_and_never_adds_again(action, monkeypatch):
    async def check():
        cart = Cart()
        async with connect(shopping=cart) as phone:
            if action == "verify":
                await phone.do("say", text=CART_REQUEST)
            cart.slow = True
            monkeypatch.setattr(session, "SHOPPING_SECONDS", 0)
            monkeypatch.setattr(session, "CART_VERIFY_SECONDS", 0)
            view = await phone.do(action, **({"text": CART_REQUEST} if action == "say" else {}))
            assert view["actions"] == ["verify", "stop"] and view["verdict"] == "unknown"
            assert "시간이 지나" in view["message"] and "늦은" not in str(view)
            assert (await phone.send("say", text=CART_REQUEST)).status_code == 409
            assert cart.calls.count(CART_REQUEST) == 1 and cart.calls[-1] == "cancelled"

    asyncio.run(check())


def test_stop_during_cart_request_discards_late_result_and_closes_once():
    async def check():
        cart = Cart()
        cart.slow = True
        async with connect(shopping=cart) as phone:
            stop = await phone.body("stop")
            body = await phone.body("say", text=CART_REQUEST)
            assert (await phone.post(body)).json()["pending"]
            view = await phone.until(lambda view: cart.attempted)
            assert view["actions"] == ["stop"]
            assert (await phone.post(body)).status_code == 200
            assert (await phone.send("say", text=CART_REQUEST)).status_code == 409
            assert (await phone.post(stop)).status_code == 200
            view = await phone.until(
                lambda view: "cancelled" in cart.calls and "close" in cart.calls
            )
            assert view["verdict"] == "stopped" and view["actions"] == [] and not view["pending"]
            assert "늦은" not in str(view) and "취소되지 않아요" in view["message"]
        assert cart.calls.count("close") == cart.calls.count(CART_REQUEST) == 1

    asyncio.run(check())


@pytest.mark.parametrize("call_first", [False, True])
def test_one_conversation_passes_only_after_every_step_is_observed(call_first):
    async def check():
        shop, line = Shop(), Line()
        async with connect(orders=shop, decisions=ByModel(), voice=line) as phone:
            view = await phone.order_ready()
            assert PRODUCT in view["message"]
            for action in ("watch", "delivery", "shown"):
                view = await phone.do(action)
                # 알림을 누르기 전에는 주문을 보여 주지 않는다.
                assert PRODUCT not in json.dumps(view, ensure_ascii=False)
            view = await phone.do("resume")
            assert PRODUCT in view["message"]
            assert (await phone.client.get("/audio?after=0")).status_code == 409

            if call_first:
                view = await phone.do("say", text=CALL)
                assert view["approval_id"] and "preview" not in shop.calls
                await phone.do("approve")
                view = await phone.do("say", text=RETURN)
                assert view["approval_id"] is None
            else:
                # 접수하지 않아도 앞서 밝힌 선호에 따라 통화를 제안한다.
                view = await phone.do("say", text=RETURN)
                assert view["approval_id"] and line.calls == 0
                await phone.do("approve")
            assert line.calls == 1 and shop.calls.count("preview") == 1

            view = await phone.do("verify")
            assert view["verdict"] == "unknown" and "통화 음성" in view["message"]
            chunks = await phone.audio(0)
            assert [(c["seq"], c["speaker"]) for c in chunks] == [
                (1, "hearts"),
                (2, "hearts"),
                (3, "ai"),
            ]
            assert b"".join(base64.b64decode(c["pcm"]) for c in chunks[:2]) == b"\x01\x00" * 15_000
            assert await phone.audio(3) == []
            view = await phone.do("verify")
            assert view["verdict"] == "passed"
            assert PRODUCT not in " ".join(view["evidence"])
            assert any("서버가 확인할 수 없음" in entry for entry in view["evidence"])
            assert any("모델 선택: 반품 절차 보기" in entry for entry in view["evidence"])
            assert any("확인한 화면 이동 1번" in entry for entry in view["evidence"])
        assert shop.calls[-1] == "close"

    asyncio.run(check())


def test_each_preview_distinguishes_selection_from_verified_movement():
    class Interrupted(Shop):
        async def preview(self, choose):
            if "preview" not in self.calls:
                return await super().preview(choose)
            assert await choose(["주문 상세 보기"]) == 0
            return SimpleNamespace(
                reached=False,
                changed=False,
                writes_blocked=0,
                steps=0,
                message="이동하지 않았어요.",
            )

    async def check():
        async with connect(orders=Interrupted(), decisions=ByModel(), voice=Line()) as phone:
            await phone.passed()
            await phone.do("say", text=RETURN)
            view = await phone.do("verify")
            assert view["verdict"] == "unknown" and "모델이 고른 화면 이동" in view["message"]
            evidence = " ".join(view["evidence"])
            assert "반품 탐색 1 · 확인한 화면 이동 1번" in evidence
            assert "반품 탐색 2 · 1번째 모델 선택: 주문 상세 보기" in evidence
            assert "반품 탐색 2 · 확인한 화면 이동 0번" in evidence

    asyncio.run(check())


def test_local_rules_can_help_but_never_pass():
    async def check():
        line = Line()
        decisions = Decisions(api_key=None)
        async with connect(orders=Shop(), decisions=decisions, voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=RETURN)
            await phone.do("approve")
            await phone.audio(0)
            await phone.audio(3)
            view = await phone.do("verify")
            assert view["verdict"] == "unknown"
            assert "모델이 고른 반품 화면 도구" in view["message"]

    asyncio.run(check())


def test_google_alone_reads_after_consent_and_alerts_once(quick_google):
    async def check():
        google = Google()
        async with connect(google=google) as phone:
            view = await phone.state()
            assert view["actions"] == ["google", "stop"] and google.reads == 0
            await phone.do("google")
            view = await phone.until(lambda view: view["proposal_id"])
            assert view["actions"] == ["shown", "stop"] and view["delivery_id"] is None
            assert SUGGESTION not in json.dumps(view, ensure_ascii=False)

            await phone.do("shown")
            reads = google.reads
            view = await phone.do("resume")
            # 알림을 만들 때의 결과를 다시 쓰지 않는다.
            assert SUGGESTION in view["message"] and f"가상 답변 {reads + 1}" in view["message"]
            await phone.until(lambda view: google.reads > reads + 4)
            assert (await phone.state())["proposal_id"] is None
            assert (await phone.do("verify"))["verdict"] == "unknown"

            await phone.do("stop")
            reads = google.reads
            await asyncio.sleep(0.02)
            assert google.reads == reads

    asyncio.run(check())


def test_google_only_with_decisions_has_no_order_or_voice_workflow():
    async def check():
        google = Google(suggestion=None)
        async with connect(google=google, decisions=ByModel(), voice=Line()) as phone:
            view = await phone.state()
            assert view["actions"] == ["google", "stop"]
            assert "Gmail" in view["message"] and "배송" not in view["message"]
            assert (await phone.send("remember", text=PREFERENCES)).status_code == 409
            view = await phone.do("google")
            assert "say" in view["actions"] and "remember" not in view["actions"]
            view = await phone.do("say", text="어쩌면 좋을까?")
            assert "Gmail" in view["message"] and "반품" not in view["message"]
            view = await phone.do("verify")
            assert view["verdict"] == "unknown" and view["message"] == "가상 답변 2"
            assert "통화" not in " ".join(view["evidence"])

    asyncio.run(check())


def test_google_rechecks_before_alerting_and_does_not_reuse_a_stale_suggestion(quick_google):
    class Changing(Google):
        async def read(self):
            if self.reads == 1:
                self.reads += 1
                return GoogleFacts(None, None, SUGGESTION, "일정을 확인하지 못했어요.")
            if self.reads == 2:
                self.suggestion = None
            return await super().read()

    async def check():
        google = Changing()
        async with connect(google=google, decisions=ByModel()) as phone:
            await phone.do("google")
            view = await phone.until(lambda view: google.reads >= 3 or view["proposal_id"])
            assert view["proposal_id"] is None
            google.suggestion = "다가오는 새 가상 일정이 있어요."
            await phone.until(lambda view: view["proposal_id"])
            await phone.do("shown")
            view = await phone.do("resume")
            assert google.suggestion in view["message"] and SUGGESTION not in view["message"]

    asyncio.run(check())


@pytest.mark.parametrize("action", ["verify", "stop"])
def test_cancelled_monitor_cannot_publish_even_if_google_returns_after_cancellation(
    quick_google, action
):
    class Late(Google):
        def __init__(self):
            super().__init__(suggestion=None)
            self.waiting = asyncio.Event()
            self.release = asyncio.Event()
            self.returned = asyncio.Event()

        async def read(self):
            if self.reads != 1:
                return await super().read()
            self.reads += 1
            self.waiting.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await self.release.wait()
            self.returned.set()
            return GoogleFacts(0, 1, SUGGESTION, "이전 가상 답변")

    async def check():
        google = Late()
        async with connect(google=google) as phone:
            await phone.do("google")
            async with asyncio.timeout(3):
                await google.waiting.wait()
                expected = await phone.do(action)
                google.release.set()
                await google.returned.wait()
            view = await phone.state()
            assert view["proposal_id"] is None
            assert view["message"] == expected["message"] and view["verdict"] == expected["verdict"]
            assert not any("먼저 제안함" in entry for entry in view["evidence"])

    asyncio.run(check())


def test_unreadable_google_is_not_reported_as_empty():
    class Broken(Google):
        async def read(self):
            raise ValueError("synthetic-mail-title")

    async def check():
        async with connect(google=Broken()) as phone:
            view = await phone.do("google")
            assert "확인하지 못했어요" in view["message"] and "0건" not in view["message"]
            assert "synthetic-mail-title" not in json.dumps(view)

    asyncio.run(check())


def test_question_about_google_needs_its_own_consent_and_a_fresh_read():
    async def check():
        google = Google(suggestion=None)
        async with connect(orders=Shop(), google=google, decisions=ByModel()) as phone:
            await phone.talking()
            await phone.do("say", text="Gmail이랑 일정 확인해 줘")
            assert google.reads == 0
            await phone.do("google")
            view = await phone.do("say", text="Gmail이랑 일정 확인해 줘")
            assert google.reads == 2 and "가상 답변 2" in view["message"]

    asyncio.run(check())


def test_delivery_and_google_share_one_proposal():
    async def check():
        google = Google()
        async with connect(orders=Shop(), google=google, decisions=ByModel()) as phone:
            await phone.do("google")
            view = await phone.alerted()
            assert view["proposal_id"] and SUGGESTION not in view["message"]
            view = await phone.do("resume")
            assert PRODUCT in view["message"] and SUGGESTION in view["message"]
            assert view["proposal_id"] is None and google.reads == 3

    asyncio.run(check())


@pytest.mark.parametrize("raised", [True, False])
def test_changed_order_or_account_hides_everything(raised):
    async def check():
        shop, google = Shop(), Google()
        async with connect(orders=shop, google=google, decisions=ByModel()) as phone:
            await phone.do("google")
            await phone.alerted()
            if raised:
                shop.error = OrderChanged()
            else:
                shop.order = Order("다른 가상 상품", "가상 상점", "2026-12-02", "배송완료")
            reads = google.reads
            view = await phone.do("resume")
            shown = json.dumps(view, ensure_ascii=False)
            assert view["verdict"] == "stopped" and view["actions"] == []
            assert not any(text in shown for text in (PRODUCT, "다른 가상 상품", SUGGESTION))
            assert google.reads == reads
            await phone.until(lambda view: "close" in shop.calls)

    asyncio.run(check())


def test_order_that_changes_after_navigation_fails():
    async def check():
        shop, line = Shop(), Line()
        async with connect(orders=shop, decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            shop.changed = True
            view = await phone.do("say", text=RETURN)
            assert view["verdict"] == "failed" and view["approval_id"] is None
            assert line.calls == 0

    asyncio.run(check())


def test_unreadable_original_can_be_retried_without_losing_the_proposal():
    async def check():
        shop = Shop()
        async with connect(orders=shop, decisions=ByModel()) as phone:
            await phone.alerted()
            shop.error = Stopped("로그인을 마쳐 주세요.")
            view = await phone.do("resume")
            assert view["message"] == "로그인을 마쳐 주세요." and "bind" in view["actions"]
            assert view["verdict"] == "pending" and "say" not in view["actions"]
            shop.error = None
            view = await phone.do("bind")
            assert PRODUCT in view["message"] and "say" in view["actions"]

    asyncio.run(check())


def test_changed_mind_before_delivery_stops_the_alert():
    async def check():
        async with connect(orders=Shop(), decisions=ByModel()) as phone:
            await phone.order_ready()
            await phone.do("remember", text="이번에는 배송 알림 주지 마")
            await phone.do("watch")
            view = await phone.do("delivery")
            assert view["proposal_id"] is None and "shown" not in view["actions"]

    asyncio.run(check())


@pytest.mark.parametrize("answer", ["button", "괜찮아", "주문 상태 알려 줘", "expired"])
def test_only_the_current_approval_starts_a_call(answer, later):
    async def check():
        line = Line()
        async with connect(orders=Shop(), decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=CALL)
            late = await phone.body("approve")
            if answer == "button":
                await phone.do("decline")
            elif answer == "expired":
                later(minutes=3)
            else:
                await phone.do("say", text=answer)
            view = await phone.state()
            assert view["approval_id"] is None and "approve" not in view["actions"]
            assert (await phone.post(late)).status_code == 409
            assert line.calls == 0

    asyncio.run(check())


@pytest.mark.parametrize("request_text", ["반품 접수해 줘", "판매자에게 전화해 줘", CALL])
def test_unsafe_or_unwanted_requests_start_nothing(request_text):
    async def check():
        shop, line = Shop(), Line()
        async with connect(orders=shop, decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            await phone.do("remember", text="전화 제안하지 마")
            view = await phone.do("say", text=request_text)
            assert view["approval_id"] is None
            assert "preview" not in shop.calls and line.calls == 0

    asyncio.run(check())


@pytest.mark.parametrize("decline", ["button", "괜찮아"])
def test_declining_blocks_direct_and_automatic_offers_until_a_new_phone_preference(decline):
    async def check():
        line = Line()
        async with connect(orders=Shop(), decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            first = await phone.do("say", text=CALL)
            assert first["approval_id"]
            if decline == "button":
                await phone.do("decline")
            else:
                await phone.do("say", text=decline)
            assert (await phone.do("say", text=CALL))["approval_id"] is None
            await phone.do("remember", text="배송되면 알려 줘")
            assert (await phone.do("say", text=RETURN))["approval_id"] is None
            assert (await phone.do("say", text=CALL))["approval_id"] is None
            await phone.do("remember", text="직접 전화하기 싫어.")
            new = await phone.do("say", text=CALL)
            assert new["approval_id"] and new["approval_id"] != first["approval_id"]
            assert line.calls == 0
            await phone.do("approve")
            assert line.calls == 1

    asyncio.run(check())


@pytest.mark.parametrize("change", ["expired", "purpose", "preference", "account", "unreadable"])
def test_approval_is_rechecked_after_the_order_read(change, later, monkeypatch):
    async def check():
        shop, line, decisions = Shop(), Line(), ByModel()
        async with connect(orders=shop, decisions=decisions, voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=CALL)
            shop.gate = asyncio.Event()
            reads = shop.calls.count("read")
            assert (await phone.send("approve")).json()["pending"]
            await phone.until(lambda view: shop.calls.count("read") > reads)
            assert await phone.audio(0) == []
            if change == "expired":
                later(minutes=2)
            elif change == "purpose":
                monkeypatch.setattr(session, "CALL_TERMS", "다른 가상 문의")
            elif change == "preference":
                await decisions.remember("전화 제안하지 마")
            elif change == "account":
                shop.error = OrderChanged()
            else:
                shop.error = Stopped("다시 로그인해 주세요.")
            shop.gate.set()
            view = await phone.until(lambda view: not view["pending"])
            assert view["approval_id"] is None and line.calls == 0
            assert PRODUCT not in json.dumps(view, ensure_ascii=False)
            assert (await phone.client.get("/audio?after=0")).status_code == 409
            if change == "expired":
                assert "승인 시간이 지나" in view["message"]
            elif change == "unreadable":
                assert "bind" in view["actions"] and "approve" not in view["actions"]
            else:
                assert view["actions"] == [] and view["verdict"] == "stopped"

    asyncio.run(check())


def test_stop_during_approval_check_revokes_playback_and_prevents_late_call():
    class LateShop(Shop):
        async def read(self):
            if not self.gate:
                return await super().read()
            self.calls.append("checking")
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.calls.append("cancelled")
            return self.order

    async def check():
        shop, line = LateShop(), Line()
        async with connect(orders=shop, decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=CALL)
            shop.gate = asyncio.Event()
            assert (await phone.send("approve")).json()["pending"]
            await phone.until(lambda view: "checking" in shop.calls)
            assert await phone.audio(0) == []
            await phone.do("stop")
            view = await phone.until(
                lambda view: "cancelled" in shop.calls and "close" in shop.calls
            )
            assert view["verdict"] == "stopped" and view["actions"] == [] and not view["pending"]
            assert (await phone.client.get("/audio?after=0")).status_code == 409
            assert line.calls == 0

    asyncio.run(check())


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_failed_voice_discards_partial_audio_and_never_retries(error):
    class Interrupted(Line):
        async def __call__(self, on_audio):
            await super().__call__(on_audio)
            raise error("synthetic-voice")

    async def check():
        line = Interrupted()
        line.gate = asyncio.Event()
        async with connect(orders=Shop(), decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=CALL)
            assert (await phone.send("approve")).json()["pending"]
            await phone.until(lambda view: line.calls)
            assert (await phone.audio(0))[0]["speaker"] == "hearts"
            line.gate.set()
            view = await phone.until(lambda view: not view["pending"])
            assert view["verdict"] == "unknown" and "synthetic-voice" not in json.dumps(view)
            for after in (0, 1):
                assert (await phone.client.get(f"/audio?after={after}")).status_code == 409
            assert (await phone.do("say", text=CALL))["approval_id"] is None
            assert line.calls == 1

    asyncio.run(check())


def test_repeated_approval_calls_once():
    async def check():
        line = Line()
        async with connect(orders=Shop(), decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=CALL)
            body = await phone.body("approve")
            responses = await asyncio.gather(*(phone.post(body) for _ in range(3)))
            assert [response.status_code for response in responses] == [200] * 3
            assert (await phone.post(body | {"request_id": str(uuid4())})).status_code == 409
            assert (await phone.post(body | {"action": "decline"})).status_code == 409
            await phone.until(lambda view: not view["pending"])
            assert (await phone.post(body)).status_code == 200
            await phone.do("say", text=CALL)
            assert line.calls == 1

    asyncio.run(check())


def test_stop_ends_a_call_and_clears_the_run():
    async def check():
        shop, line = Shop(), Line()
        line.gate = asyncio.Event()
        async with connect(orders=shop, decisions=ByModel(), voice=line) as phone:
            await phone.talking()
            await phone.do("say", text=CALL)
            old = await phone.body("stop")
            assert (await phone.send("approve")).json()["pending"]
            async with asyncio.timeout(3):
                while not line.calls:
                    await asyncio.sleep(0.001)
            # 통화 중에 화면이 바뀌었어도 중지는 받아들인다.
            view = (await phone.post(old)).json()
            assert view["verdict"] == "stopped" and view["actions"] == [] and not view["pending"]
            assert PRODUCT not in json.dumps(view, ensure_ascii=False)
            assert (await phone.client.get("/audio?after=0")).status_code == 409
            await phone.until(lambda view: "close" in shop.calls)
            assert line.cancelled

    asyncio.run(check())


def test_stop_does_not_wait_for_a_slow_source():
    async def check():
        shop = Shop()
        async with connect(orders=shop, decisions=ByModel()) as phone:
            await phone.do("open")
            shop.gate = asyncio.Event()
            assert (await phone.send("bind")).json()["actions"] == ["stop"]
            assert (await phone.send("stop")).json()["verdict"] == "stopped"
            shop.gate.set()
            await phone.until(lambda view: "close" in shop.calls)
            assert (await phone.state())["verdict"] == "stopped"

    asyncio.run(check())


@pytest.mark.parametrize("minutes, verdict", [(11, "pending"), (31, "stopped")])
def test_unopened_proposals_and_runs_expire(minutes, verdict, later):
    async def check():
        shop = Shop()
        async with connect(orders=shop, decisions=ByModel()) as phone:
            await phone.alerted()
            tap = await phone.body("resume")
            later(minutes=minutes)
            assert (await phone.post(tap)).status_code == 409
            view = await phone.state()
            assert view["proposal_id"] is None and view["verdict"] == verdict
            assert PRODUCT not in view["message"]

    asyncio.run(check())


@pytest.mark.parametrize("action", ["photo", "say", "verify"])
@pytest.mark.parametrize("changed", [True, False])
def test_previous_pass_is_not_shown_while_rechecking_or_after_losing_the_order(action, changed):
    class CheckPhoto(ByModel):
        compared = False

        async def match_photo(self, data, product):
            self.compared = True
            return True

    async def check():
        shop, decisions = Shop(), CheckPhoto()
        async with connect(orders=shop, decisions=decisions, voice=Line()) as phone:
            await phone.passed()
            shop.gate = asyncio.Event()
            shop.error = OrderChanged() if changed else Stopped("다시 로그인해 주세요.")
            fields = {"photo": {"image": PHOTO}, "say": {"text": "주문 상태 알려 줘"}, "verify": {}}
            pending = (await phone.send(action, **fields[action])).json()
            assert pending["pending"] and pending["verdict"] != "passed"
            shop.gate.set()
            view = await phone.until(lambda view: not view["pending"])
            assert not decisions.compared and PRODUCT not in json.dumps(view, ensure_ascii=False)
            if changed:
                assert view["verdict"] == "failed" and view["actions"] == []
            else:
                assert view["verdict"] == "unknown" and "bind" in view["actions"]
                assert "photo" not in view["actions"] and "verify" not in view["actions"]
                shop.error = None
                view = await phone.do("bind")
                assert PRODUCT in view["message"] and view["verdict"] != "passed"

    asyncio.run(check())


def test_photo_mismatch_after_pass_requires_explicit_reselection():
    class Mismatch(ByModel):
        async def match_photo(self, data, product):
            return False

    async def check():
        shop = Shop()
        async with connect(orders=shop, decisions=Mismatch(), voice=Line()) as phone:
            await phone.passed()
            reads = shop.calls.count("read")
            view = await phone.do("photo", image=PHOTO)
            assert shop.calls.count("read") == reads + 1 and view["verdict"] == "unknown"
            assert "verify" not in view["actions"] and PRODUCT not in view["message"]
            assert (await phone.send("verify")).status_code == 409
            view = await phone.do("open")
            assert view["verdict"] == "pending"
            shop.order = Order("다른 가상 상품", "가상 상점", "2026-12-02", "배송완료")
            await phone.do("bind")
            view = await phone.do("verify")
            assert view["verdict"] == "unknown" and "모델이 고른 화면 이동" in view["message"]

    asyncio.run(check())


def test_photo_of_another_product_pauses_the_order():
    class Mismatch(ByModel):
        async def match_photo(self, data, product):
            assert (data, product) == (b"\xff\xd8synthetic", PRODUCT)
            return False

    async def check():
        shop = Shop()
        async with connect(orders=shop, decisions=Mismatch()) as phone:
            await phone.talking()
            view = await phone.do("photo", image=PHOTO)
            assert {"open", "bind"} <= set(view["actions"])
            await phone.do("say", text=RETURN)
            assert "preview" not in shop.calls
            # 다른 주문을 고르려면 이전 주문에 묶인 창부터 닫는다.
            await phone.do("open")
            assert shop.calls[-2:] == ["close", "start"]

    asyncio.run(check())


def test_unexpected_error_text_stays_private(caplog):
    async def check():
        shop = Shop()
        shop.error = ValueError("synthetic-page-text")
        async with connect(orders=shop, decisions=ByModel()) as phone:
            await phone.do("open")
            view = await phone.do("bind")
            assert view["verdict"] == "unknown"
            assert "synthetic-page-text" not in json.dumps(view)

    asyncio.run(check())
    assert "type=ValueError" in caplog.text and "synthetic-page-text" not in caplog.text


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"X-Hearts-Pair": ""}, 401),
        ({"X-Hearts-Pair": TOKEN[:-1] + "2"}, 401),
        ({"Host": "hearts.example"}, 403),
        ({"Origin": "https://hearts.example"}, 403),
        ({"Origin": "null"}, 403),
    ],
)
def test_other_callers_cannot_reach_the_run(headers, status):
    async def check():
        async with connect(google=Google()) as phone:
            for path in ("/state", "/audio?after=0", "/missing"):
                assert (await phone.client.get(path, headers=headers)).status_code == status
            body = await phone.body("stop")
            response = await phone.client.post("/act", json=body, headers=headers)
            assert response.status_code == status
            assert (await phone.state())["verdict"] == "pending"

    asyncio.run(check())


@pytest.mark.parametrize(
    "action, change, status",
    [
        ("remember", {"text": " \n"}, 422),
        ("remember", {"text": "synthetic-secret" * 300}, 422),
        ("remember", {"text": "synthetic-secret" * 20_000}, 413),
        ("remember", {"text": "synthetic-secret", "url": "https://hearts.example"}, 422),
        ("remember", {}, 422),
        ("open", {"text": "synthetic-secret"}, 422),
        ("open", {"text": None}, 422),
        ("open", {"revision": "1"}, 422),
        ("open", {"revision": 10_000}, 409),
        ("open", {"run_id": str(uuid4())}, 409),
        ("approve", {"target_id": str(uuid4())}, 409),
        ("photo", {"image": "synthetic-secret"}, 422),
        ("photo", {"image": base64.b64encode(b"\xff\xd8" + bytes(131_071)).decode()}, 422),
        ("submit", {}, 422),
    ],
)
def test_bad_requests_change_nothing_and_echo_nothing(action, change, status, caplog):
    async def check():
        shop = Shop()
        async with connect(orders=shop, decisions=ByModel()) as phone:
            before = await phone.state()
            response = await phone.post(await phone.body(action) | change)
            assert response.status_code == status
            assert list(response.json()) == ["detail"] and "synthetic" not in response.text
            assert await phone.state() == before and shop.calls == []

    asyncio.run(check())
    assert "synthetic-secret" not in caplog.text


@pytest.mark.parametrize(
    "options, key",
    [
        ([], "synthetic-key"),
        (["--allow-model"], ""),
        (["--allow-model", "--naver"], "synthetic-key"),
        (["--allow-model", "--google-uid", "0"], "synthetic-key"),
        (["--allow-model", "--allow-voice"], "synthetic-key"),
    ],
)
def test_cart_cli_refuses_missing_consent_key_or_mixed_sources(options, key, tmp_path, monkeypatch):
    argv = ["qa", "--state", str(tmp_path), "--allow-naver-cart", *options]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "_take_secrets", lambda: (key, ""))
    monkeypatch.setattr(cli.os, "umask", lambda mask: pytest.fail("실행 전에 거절해야 해요."))
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


def test_cart_cli_starts_an_isolated_chat(tmp_path, monkeypatch, capsys):
    cart = Cart()

    async def chat(app, token):
        async with _paired(app, token) as phone:
            view = await phone.do("say", text=CART_REQUEST)
            assert view["actions"] == ["verify", "stop"] and "synthetic-key" not in str(view)

    def run(app, **options):
        path = Path(capsys.readouterr().out.strip())
        asyncio.run(chat(app, path.read_text()))

    argv = ["qa", "--state", str(tmp_path / "state"), "--allow-naver-cart", "--allow-model"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "_take_secrets", lambda: ("synthetic-key", ""))
    monkeypatch.setattr(cli.os, "umask", lambda mask: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *args: None)
    monkeypatch.setattr("tools.real_order.shopping.NaverShopping", lambda api_key: cart)
    monkeypatch.setattr(cli.uvicorn, "run", run)
    cli.main()
    assert cart.calls == [CART_REQUEST, "close"]


def test_pairing_code_stays_in_an_owner_only_file(tmp_path, monkeypatch, capsys):
    seen = {}

    def run(app, *, host, port, **options):
        path = Path(capsys.readouterr().out.strip())
        seen.update(path=path, token=path.read_text(), host=host, port=port)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert options["access_log"] is False

    monkeypatch.setattr(cli.uvicorn, "run", run)
    args = argparse.Namespace(
        state=tmp_path, naver=False, allow_model=False, allow_voice=False, allow_naver_cart=False
    )
    cli._serve(args, "", None)
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 18082)
    assert len(seen["token"]) == 24 and seen["token"] not in str(seen["path"])
    assert not seen["path"].exists() and capsys.readouterr().out == ""


def test_api_key_is_removed_from_the_environment(monkeypatch):
    # 같은 프로세스의 다른 시험이 쓰는 환경 변수를 지우지 않도록 통째로 바꿔 둔다.
    environ = {
        "PATH": "/usr/bin",
        "OPENAI_API_KEY": "synthetic-key",
        "OPENAI_BASE_URL": "https://hearts.example",
        "LANGSMITH_TRACING": "true",
        "SSLKEYLOGFILE": "/tmp/keys",
        "HEARTS_REAL_GOOGLE_EMAIL": "person@example.com",
    }
    monkeypatch.setattr(cli.os, "environ", environ)
    assert cli._take_secrets() == ("synthetic-key", "person@example.com")
    assert environ == {"PATH": "/usr/bin"}
