"""실제 API와 PostgreSQL을 사용한다. 외부 Google, 모델, 상점, 전화와 예약처만 대역이다."""

import base64
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI

from app.contracts import Memory
from app.core import gateway
from app.memory.store import MemoryStore
from app.playground import scope_for
from tools.phone_lab import appointments, fakes, journey, photos
from tools.phone_lab.fakes import Google, Kat, ScriptedModel, install_transports
from tools.phone_lab.orders import Case
from tools.phone_lab.photos import sample

from .api_helpers import issue, shared_client, wait_for_run
from .test_booking_inquiries import live as live
from .test_notice_proposals import contact, period

pytestmark = [pytest.mark.runtime_db, pytest.mark.booking_phone_db]
INBOX = "/api/runs/inbox"
MEMORY = "/api/runs/memory"
SPEECH = "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ"


def find(page, action):
    return next(
        (c for c in page["cards"] if any(a["action"] == action for a in c["actions"])), None
    )


def command(card, action):
    return {"request_id": str(uuid4()), "target_id": card["id"], "action": action}


class Trial:
    def __init__(self, client):
        name = uuid4().hex
        self.client = client
        self.owner = scope_for("api", name)
        self.headers = {"X-API-Key": issue(client, name)["api_key"]}
        self.lab = client.app.state.journey_lab
        self.outbound = []

    def get(self, url=INBOX, **options):
        return self.client.get(url, headers=self.headers, **options).raise_for_status().json()

    def request(self, body, status=200, *, path="actions"):
        response = self.client.post(f"{INBOX}/{path}", headers=self.headers, json=body)
        assert response.status_code == status, response.text
        return response.json()

    def act(self, action, *, page=None):
        if page is None:
            page = self.get()
        card = find(page, action)
        assert card, (action, page)
        return self.request(command(card, action))

    def wait(self, action):
        until = time.monotonic() + 16
        while True:
            page = self.get()
            if found := find(page, action):
                return found
            assert time.monotonic() < until, (action, page)
            time.sleep(0.01)

    def photo(self, *, broken=True):
        return {
            "request_id": str(uuid4()),
            "target_id": self.wait("shop_photo")["id"],
            "consent": True,
            "image": base64.b64encode(sample(broken=broken)).decode(),
        }

    def chat(self, message=SPEECH):
        result = (
            self.client.post(
                "/api/runs",
                headers=self.headers,
                json={"message": message, "request_id": str(uuid4())},
            )
            .raise_for_status()
            .json()
        )
        wait_for_run(
            self.client,
            "/api/runs/" + result["run_id"],
            "completed",
            headers=self.headers,
            timeout=10,
        )

    def receive(self, *, ambiguous=False):
        first = self.act("shop_ambiguous" if ambiguous else "shop_start")
        assert "배송 중" in str(self.get("/api/widgets"))
        delivery = self.act("shop_deliver", page=first)
        assert "배송 완료" in str(self.get("/api/widgets"))
        assert find(delivery, "shop_photo")
        return delivery

    def login(self):
        photo = self.photo()
        page = self.request(photo, path="photo")
        assert find(self.request(photo, path="photo"), "shop_login")
        choice = self.act("shop_login", page=page)
        assert not find(choice, "shop_submit")
        return self.act("shop_authorize", page=choice)

    def case(self):
        return self.client.portal.call(Case.load, self.lab.storage, self.owner)

    def calendar(self):
        t = datetime.now(UTC)
        return self.get(
            "/api/calendar/events",
            params={"start": t.isoformat(), "end": (t + timedelta(hours=12)).isoformat()},
        )


@pytest.fixture
def trial(monkeypatch, live, proxy):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("KAT_RESULT_URL", "https://kat.invalid/kat/result")
    monkeypatch.setattr(fakes, "RING_DELAY", 0.02)
    monkeypatch.setattr(fakes, "TALK_DELAY", 0.02)
    monkeypatch.setattr(gateway, "build", lambda *a, **kw: ScriptedModel())
    client = shared_client(proxy)
    assert isinstance(client.app, FastAPI)
    install_transports(client.app, Google(), live_model=False)
    with client:
        trial = Trial(client)
        send = Kat.__call__

        # PhoneService는 다른 실행의 통화도 복구한다. 이 시험에서 새로 보낸 발신만 센다.
        def capture(kat, request):
            if request.method == "POST" and request.url.path == "/group/1/ai-outbound/calls":
                trial.outbound.append(request)
            return send(kat, request)

        monkeypatch.setattr(Kat, "__call__", capture)
        yield trial


def test_no_trial_capabilities_on_shared_server(live, proxy):
    with shared_client(proxy) as client:
        headers = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        assert client.get(INBOX).status_code == 401
        assert client.get("/api/config", headers=headers).json()["inbox"] == {
            "lab": False,
            "live_model": False,
        }
        assert client.get(INBOX, headers=headers).json()["cards"] == []
        bad = command({"id": str(uuid4())}, "shop_start")
        assert client.post(INBOX + "/actions", headers=headers, json=bad).status_code == 404
        bad.pop("action")
        response = client.post(
            INBOX + "/photo", headers=headers, json=bad | {"image": "YWJj", "consent": True}
        )
        assert response.status_code == 403


def test_chat_photo_order_double_approval_and_independent_ledger(trial):
    t = trial
    assert t.get("/api/config")["inbox"] == {"lab": True, "live_model": False}
    t.act("lab_answer_second")
    t.chat()
    memories = [m["text"] for m in t.get(MEMORY)["items"]]
    assert any("옆집도 맛집일 거야" in m for m in memories)
    assert any("전화" in m and "대신" in m for m in memories)
    t.receive()
    review = find(t.login(), "shop_submit")
    assert "시험 도자기 상점" in str(review) and "18,900" in str(review)
    assert not t.outbound and t.case().id in t.lab.photos
    t.request(command(review, "shop_call"), 409)
    send = command(review, "shop_submit")
    with ThreadPoolExecutor(max_workers=2) as pool:
        pages = list(pool.map(t.request, [send, send]))
    offer = find(pages[0], "shop_call")
    assert offer and offer == find(pages[1], "shop_call") and "대신" in offer["title"]
    assert not t.outbound and not t.lab.photos
    t.request(command(review, "shop_submit"), 409)
    t.request(send | {"action": "shop_call"}, 409)
    approve = command(offer, "shop_call")
    pending = t.request(approve)
    assert "환불하겠다고" in str(pending) and "입금 대기" in str(pending)
    assert "환불 입금 확인" not in str(pending)
    t.request(approve)
    assert len(t.outbound) == 1
    unrelated = t.act("shop_other_order")
    assert "다른 주문의 입금은 제외" in str(unrelated) and "입금 대기" in str(unrelated)
    partial = t.act("shop_partial")
    assert "9,450원" in str(partial) and "환불 입금 확인" not in str(partial)
    credited = t.act("shop_refunded")
    assert "환불 입금 확인" in str(credited) and not find(credited, "shop_refunded")
    assert "입금 확인" in str(t.get(MEMORY))
    t.act("shop_reset")
    assert t.case() is None and not t.lab.photos
    assert sorted(m["text"] for m in t.get(MEMORY)["items"]) == sorted(memories)


def test_delivery_without_a_request_reaches_existing_outbox(trial, monkeypatch):
    monkeypatch.setattr(journey, "DELIVERY_DELAY", 0.01)
    trial.act("shop_start")
    delivery = trial.wait("shop_photo")
    until = time.monotonic() + 5
    while UUID(delivery["id"]) not in trial.lab.sent:
        assert time.monotonic() < until
        time.sleep(0.01)
    assert trial.case().delivery_id == UUID(delivery["id"])
    assert not trial.outbound


def test_isolation_image_consent_retake_and_ambiguous_orders(trial):
    t, other = trial, Trial(trial.client)
    t.receive(ambiguous=True)
    assert not find(other.get(), "shop_photo") and "세라믹" not in str(other.get(MEMORY))
    photo = t.photo(broken=False)
    other.request(photo, 409, path="photo")
    t.request(photo | {"consent": False}, 403, path="photo")
    for invalid in ("not-ajpeg", "A" * 57345, base64.b64encode(b"synthetic_secret").decode()):
        error = t.request(photo | {"image": invalid}, 422, path="photo")
        assert invalid not in str(error)
    t.request(photo | {"image": "A" * 65536}, 413, path="photo")
    result = t.request(photo, path="photo")
    assert not find(result, "shop_login") and not t.lab.photos
    t.act("shop_retake")
    t.request(photo | {"request_id": str(uuid4())}, 409, path="photo")
    page = t.login()
    assert not find(page, "shop_call") and not find(page, "shop_submit")
    picks = [
        a for card in page["cards"] for a in card["actions"] if a["action"].startswith("shop_pick_")
    ]
    assert len(picks) == 2
    selected = next(p for p in picks if "21,000" in p["label"])
    review = find(t.act(selected["action"]), "shop_submit")
    assert "21,000" in str(review)
    other.request(command(review, "shop_submit"), 409)
    t.act("shop_revoke")
    t.request(command(review, "shop_submit"), 409)
    t.act("shop_stop")
    assert not t.lab.photos and not t.outbound


def test_deleted_preference_invalidates_only_personalized_approval(trial):
    t = trial
    t.chat()
    t.receive()
    t.login()
    offer = find(t.act("shop_submit"), "shop_call")
    assert offer and "대신" in offer["title"]
    saved = next(item for item in t.get(MEMORY)["items"] if "전화" in item["text"])
    assert t.client.delete(MEMORY + "/" + saved["memory_id"], headers=t.headers).status_code == 204
    t.request(command(offer, "shop_call"), 409)
    neutral = find(t.get(), "shop_call")
    assert neutral and "부담" not in str(neutral) and neutral["id"] != offer["id"]
    t.act("shop_decline")
    t.request(command(neutral, "shop_call"), 409)
    assert "환불 거절" in str(t.act("shop_denied")) and not t.outbound


def test_lost_photo_response_requires_fresh_consent_even_after_reconnect(trial, monkeypatch):
    trial.receive()
    body = trial.photo()
    sends = 0
    original = photos.inspect

    async def lose_response(*args, **kwargs):
        nonlocal sends
        sends += 1
        raise TimeoutError

    monkeypatch.setattr(photos, "inspect", lose_response)
    trial.request(body, 503, path="photo")
    trial.request(body, 409, path="photo")
    trial.request(body | {"request_id": str(uuid4())}, 409, path="photo")
    assert sends == 1 and not trial.lab.photos
    renewed = trial.photo()
    assert renewed["target_id"] != body["target_id"]
    monkeypatch.setattr(photos, "inspect", original)
    assert find(trial.request(renewed, path="photo"), "shop_login")


def test_review_that_expires_during_claim_can_be_replaced(trial, monkeypatch):
    trial.receive()
    review = find(trial.login(), "shop_submit")
    shop = trial.lab.shop
    submit = shop.submit_return

    def expire(*args):
        at = datetime.now(UTC) + timedelta(minutes=31)
        monkeypatch.setattr(shop, "_clock", lambda: at)
        return submit(*args)

    monkeypatch.setattr(shop, "submit_return", expire)
    trial.request(command(review, "shop_submit"), 409)
    monkeypatch.setattr(shop, "submit_return", submit)
    trial.act("shop_login")
    replacement = find(trial.act("shop_authorize"), "shop_submit")
    assert replacement and replacement["id"] != review["id"]
    assert "입금 대기" in str(trial.act("shop_submit"))
    assert not trial.outbound


@pytest.mark.parametrize(
    "refusal",
    [
        "전화 금지",
        "전화 걸지 마",
        "don't call",
        "대신 걸지 마",
        "대신 전화하는 거 진짜 싫어",
        "대신 전화하면 안 돼",
        "대신 전화하는 것도 정말 싫어",
    ],
)
def test_chat_refusal_revokes_even_a_previously_displayed_offer(trial, refusal):
    trial.receive()
    trial.login()
    offer = find(trial.act("shop_submit"), "shop_call")
    assert offer
    trial.chat(refusal)
    assert not find(trial.get(), "shop_call")
    trial.request(command(offer, "shop_call"), 409)
    assert not trial.outbound


@pytest.mark.parametrize("ban", ["대신 전화하는 거 진짜 싫어", "전화하면 절대 안 돼"])
def test_a_sensitive_refusal_invalidates_a_shown_offer_without_sharing_it(trial, ban):
    trial.chat("네가 대신 해 줘. 전화하는 거 진짜 싫어")
    trial.receive()
    trial.login()
    offer = find(trial.act("shop_submit"), "shop_call")
    assert offer and "대신" in offer["title"]

    async def refuse():
        memories = MemoryStore(trial.lab.storage.store, trial.owner)
        consent = await memories.decide_consent(True, at=datetime.now(UTC))
        private = Memory(
            text=f"공황장애가 있어서 {ban}",
            source="chat:private",
            about_user=True,
        )
        await memories.remember(uuid4(), [], [private], consent)

    trial.client.portal.call(refuse)
    page = trial.get()
    assert not find(page, "shop_call") and "공황장애" not in str(page)
    trial.request(command(offer, "shop_call"), 409)
    assert not trial.outbound


def test_scripted_chat_does_not_store_private_context_without_consent(trial):
    trial.chat("임신해서 전화가 부담돼. 네가 대신 해 줘")
    assert "임신" not in str(trial.get(MEMORY))
    assert not trial.outbound


def test_scripted_notice_cannot_be_sent_to_the_live_model(trial, monkeypatch):
    start = command(find(trial.get(), "lab_notice"), "lab_notice")
    monkeypatch.setattr(trial.lab, "live_model", True)
    assert not find(trial.get(), "lab_notice")
    trial.request(start, 409)
    assert trial.calendar() == []


def test_notification_without_contact_needs_input_and_a_separate_call_decision(trial):
    t = trial
    start = command(find(t.get(), "lab_notice"), "lab_notice")
    other = Trial(t.client)
    other.request(start, 409)
    page = t.request(start)
    (card,) = [c for c in page["cards"] if c.get("inquiry_needed")]
    needed = card["inquiry_needed"]
    assert needed["subject"] == "도예 수업" and needed["ends_at"]
    assert not find(page, "booking_check") and not find(page, "lab_notice")
    assert not find(t.request(start), "booking_check") and not t.outbound
    (meeting,) = t.calendar()
    assert meeting["title"] == "발표 준비" and not meeting["inquiry"]
    at = datetime.fromisoformat(needed["starts_at"])
    url = "/api/proposals/" + needed["proposal_id"]
    ends = (at + timedelta(minutes=45)).isoformat()
    busy = contact(period(at), ends_at=ends)
    assert t.client.put(url, headers=t.headers, json=busy).status_code == 422
    assert t.calendar() == [meeting]
    good = contact(period(at + timedelta(hours=2)), ends_at=ends)
    reply = t.client.put(url, headers=t.headers, json=good).raise_for_status().json()
    assert t.client.put(url, headers=t.headers, json=good).json() == reply
    assert {e["title"] for e in t.calendar()} == {"발표 준비", "도예 수업"}
    assert not t.outbound
    t.act("booking_check")
    pending = t.wait("booking_inquire_only")
    assert "시험 공방" in str(pending) and not t.outbound
    declined = t.request(command(pending, "booking_decline"))
    assert "거절" in str(declined) and not t.outbound


def _confirm_and_save(t, action):
    initial = find(t.get(), action)
    seed = command(initial, action)
    t.request(seed)
    t.request(seed)
    t.request(command(initial, action), 409)
    before = t.calendar()
    t.act("booking_check")
    decision = t.wait("booking_inquire_only")
    assert not t.outbound
    t.request(command(decision, "booking_inquire_only"))
    booking = t.wait("clinic_book")
    assert t.calendar() == before and not find(t.get(), "clinic_calendar")
    entry = command(booking, "clinic_book")
    t.request(entry)
    t.request(entry)
    assert t.calendar() == before
    if action == "lab_checkup":
        assert not find(t.get(), "clinic_calendar")
        assert "예약이 확정됐어요" in str(t.get()) and len(t.outbound) == 1
        return before, t.calendar()
    save = command(t.wait("clinic_calendar"), "clinic_calendar")
    t.request(save)
    t.request(save)
    assert len(t.outbound) == 1
    return before, t.calendar()


@pytest.mark.parametrize("action", ["lab_dental", "lab_checkup"])
def test_inquiry_then_provider_confirmation_then_optional_calendar(trial, action):
    before, after = _confirm_and_save(trial, action)
    if action == "lab_dental":
        assert len(after) == len(before) == 2
        meeting = next(item for item in before if item["title"] == "팀 회의")
        assert meeting in after
        assert (
            next(item for item in after if item["title"] == "치과 예약")["window"]
            != meeting["window"]
        )
    else:
        assert after == before


def test_notice_keeps_pending_dental_and_accepts_the_documented_window_after_checkup(
    trial, monkeypatch
):
    class Earlier(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(minutes=50)

    with monkeypatch.context() as clock:
        clock.setattr(appointments, "datetime", Earlier)
        _confirm_and_save(trial, "lab_checkup")
        dental = find(trial.act("lab_dental"), "booking_check")
    page = trial.act("lab_notice")
    assert find(page, "booking_check") == dental
    needed = next(c["inquiry_needed"] for c in page["cards"] if c.get("inquiry_needed"))
    at = datetime.fromisoformat(needed["starts_at"])
    body = contact(
        period(at + timedelta(hours=2)), ends_at=(at + timedelta(minutes=45)).isoformat()
    )
    trial.client.put(
        "/api/proposals/" + needed["proposal_id"], headers=trial.headers, json=body
    ).raise_for_status()
    assert dental in trial.get()["cards"] and len(trial.outbound) == 1
