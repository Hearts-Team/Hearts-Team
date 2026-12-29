"""휴대폰 실험실에서만 연결하는 구매·택배·결제·예약 시험 환경."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4, uuid5

from fastapi import HTTPException, Request
from psycopg import Error as DatabaseError
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import DeviceRegistration, PreferenceAnswer, PushNotification, Scope
from app.contracts.inbox import Card, Command, Photo
from app.contracts.widget import WidgetCandidate
from app.integration.widget_store import owner_key
from app.interaction.booking import Booking
from app.interaction.inbox import owner_lock
from app.memory.personalization import QUESTIONS
from app.memory.router import save_answer
from app.memory.store import MemoryStore

from . import appointments, photos, returns
from .clinic import Clinic
from .orders import Case, local, now, primary, secondary, stale
from .shop import Outcome, Shop, ShopError

QUESTION = UUID("cb5a02e3-6513-5387-8855-3ef4e0ed107d")
DELIVERY_DELAY = 30
_OUTCOMES: dict[str, Outcome] = {
    "shop_refunded": "refunded",
    "shop_partial": "partial",
    "shop_other_order": "other_order",
    "shop_denied": "denied",
}
logger = logging.getLogger(__name__)


class Journey:
    def __init__(self, *, live_model: bool):
        self.live_model = live_model
        self.shop = Shop()
        self.clinic = Clinic()
        self.photos: dict[UUID, bytes] = {}
        self.timers: dict[UUID, asyncio.TimerHandle] = {}
        self.deliveries: dict[UUID, asyncio.Task] = {}
        self.sent: set[UUID] = set()
        self.session = uuid4()

    def connect(self, booking: Booking) -> None:
        self.booking = booking
        self.storage = booking.storage
        # 실제 FCM과 APNs는 사용하지 않는다. 기존 기기·알림·실행권·재시도는 그대로 통과한다.
        booking.outbox.senders.clear()
        booking.outbox.senders["android"] = self
        booking.outbox.current = self._current

    async def close(self) -> None:
        for handle in self.timers.values():
            handle.cancel()
        tasks = list(self.deliveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.photos.clear()
        self.shop.clear()
        self.sent.clear()

    async def _device(self, owner: Scope) -> UUID:
        device = uuid5(self.session, owner_key(owner))
        registration = DeviceRegistration(platform="android", push_token=f"lab_{device.hex}")
        await asyncio.to_thread(self.booking.store.register_device, owner, device, registration)
        return device

    async def send(self, token: str, push: PushNotification) -> bool:
        if token.startswith("lab_") and push.expires_at > now():
            self.sent.add(push.reference_id)
        return True

    async def _current(self, owner: Scope, reference_id: UUID) -> bool:
        case = await Case.load(self.storage, owner)
        if case and case.delivery_id == reference_id:
            return case.arrived and not case.closed and case.observation is None
        return await self.booking.current(owner, reference_id)

    def _expire(self, owner: Scope, case: Case) -> None:
        if handle := self.timers.pop(case.id, None):
            handle.cancel()
        if task := self.deliveries.pop(case.id, None):
            task.cancel()
        self.sent.discard(case.delivery_id)
        self.photos.pop(case.id, None)
        self.shop.discard(owner, case.id)
        self.storage.refresh_widgets(owner)

    async def _deliver(self, owner: Scope, case: Case) -> None:
        parcel = self.shop.advance_delivery(owner, case.id, case.parcel_id)
        await case.remember(
            MemoryStore(self.storage.store, owner),
            "delivery",
            f"시험 택배: {parcel.item} 배송 완료 · 주문 {parcel.order_id.hex[:8]}.",
        )
        case.arrived = True
        await case.save(self.storage, owner)
        push = PushNotification(
            kind="proposal", reference_id=case.delivery_id, expires_at=case.expires
        )
        await asyncio.to_thread(self.booking.store.add_push, owner, push)
        self.booking.outbox.changed.set()

    async def _courier(self, owner: Scope, expected: UUID) -> None:
        try:
            await asyncio.sleep(DELIVERY_DELAY)
            async with owner_lock(owner):
                case = await Case.load(self.storage, owner)
                if case and case.id == expected and not case.closed and not case.arrived:
                    await self._deliver(owner, case)
        except (
            DatabaseError,
            SQLAlchemyError,
            ShopError,
            HTTPException,
            TimeoutError,
            ConnectionError,
        ):
            logger.warning("시험 배송 처리를 마치지 못했습니다. 제안함에서 다시 확인하세요.")
        finally:
            self.deliveries.pop(expected, None)

    async def _start(self, owner: Scope, command: Command) -> None:
        await self._device(owner)
        attempt = uuid5(self.session, f"{owner_key(owner)}:{command.request_id}")
        view = self.shop.open(owner, attempt, ambiguous=command.action == "shop_ambiguous")
        watched = next(p for p in view.parcels if p.kind == "mug" and p.status == "in_transit")
        case = Case(id=attempt, parcel_id=watched.id, expires=view.expires_at)
        await case.save(self.storage, owner)
        self.timers[case.id] = asyncio.get_running_loop().call_later(
            (case.expires - now()).total_seconds(), self._expire, owner, case
        )
        self.deliveries[case.id] = asyncio.create_task(self._courier(owner, case.id))

    async def widget(self, owner: Scope) -> WidgetCandidate | None:
        case = await Case.load(self.storage, owner)
        if case and not case.closed:
            try:
                return case.widget(self.shop.view(owner, case.id))
            except ShopError as exc:
                if exc.code != "not_found":
                    raise
        return None

    async def _intro(self, owner: Scope) -> list[Card]:
        scope_id = uuid5(self.session, owner_key(owner))
        result = []
        memories = await MemoryStore(self.storage.store, owner).load_active(at=now())
        if not any(
            m.source.startswith(f"balance_game_preference:{QUESTION}@") for m in memories.values()
        ):
            title, options = QUESTIONS[QUESTION]
            result.append(
                Card(
                    id=uuid5(scope_id, "question"),
                    kind="lab",
                    title="먼저 친해져요",
                    message=title,
                    details=["선택한 답만 기억해요. 전화 선호가 있다면 채팅에서 직접 알려주세요."],
                    actions=[
                        secondary(f"lab_answer_{key}", label) for key, label in options.items()
                    ],
                )
            )
        result.append(
            Card(
                id=uuid5(scope_id, "shop"),
                kind="lab",
                title="택배와 반품 실험",
                message="가상 택배를 지켜보다 도착하면 알려드릴게요.",
                details=[
                    "배송, 사진 분석 결과, 주문, 접수, 통화와 입금 근거를 최대 2시간 기억해요. 사진은 반품 접수 전까지만 임시 보관해요.",
                    "실제 개인 정보는 입력하지 마세요. "
                    + (
                        "동의한 합성 사진과 제안에 필요한 대화는 OpenAI로 보냅니다."
                        if self.live_model
                        else "이 실험에서는 제공한 예시 사진만 로컬에서 구분해요."
                    ),
                ],
                actions=[
                    primary("shop_start", "동의하고 택배 지켜보기"),
                    secondary("shop_ambiguous", "동의하고 같은 상품 두 건으로 실험"),
                ],
            )
        )
        return result

    async def _cards(self, request: Request, case: Case | None) -> list[Card]:
        owner = request.state.scope
        if not case:
            return await self._intro(owner)
        view = self.shop.view(owner, case.id)
        if view.receipt:
            result = await returns.cards(request, case, view)
        else:
            if not case.arrived and not case.closed:
                request.state.inbox_poll = True
            valid = not case.facts.keys or await case.facts.valid(
                MemoryStore(self.storage.store, owner)
            )
            result = [
                case.before_return(
                    self.shop, owner, view, staged=case.id in self.photos, valid=valid
                )
            ]
        result.append(
            Card(
                id=case.stage(view, "reset"),
                kind="lab",
                title="택배 실험 관리",
                message=f"{local(case.expires)}까지 유효해요. 초기화하면 실험 주문과 사진, 여기서 만든 기억을 지워요.",
                details=["채팅, 질문 답변, 진료 일정과 별도 통화 기록은 유지해요."],
                actions=[secondary("shop_reset", "택배 실험 초기화")],
            )
        )
        return result

    async def cards(self, request: Request) -> list[Card]:
        try:
            case = await Case.load(self.storage, request.state.scope)
            return [*await self._cards(request, case), *await appointments.cards(request)]
        except ShopError:
            raise stale() from None

    async def photo(
        self, request: Request, body: Photo, reserve: Callable[[], Awaitable[None]]
    ) -> None:
        owner = request.state.scope
        case = await Case.load(self.storage, owner)
        if (
            not case
            or not body.consent
            or not any(
                card.id == body.target_id and any(b.style == "photo" for b in card.actions)
                for card in await self._cards(request, case)
            )
        ):
            raise stale()
        image = await asyncio.to_thread(photos.sanitize, body.image)
        # 응답이 유실돼도 전송한 카드의 동의로 다른 요청 ID를 발급해 재분석하지 않는다.
        await reserve()
        case.photo_attempt += 1
        await case.save(self.storage, owner)
        try:
            observation = await photos.inspect(request, image, live=self.live_model)
        except returns.ANALYSIS_FAILURES:
            raise HTTPException(
                503, "합성 사진을 분석하지 못했어요. 주문에는 첨부하지 않았어요."
            ) from None
        memories = MemoryStore(self.storage.store, owner)
        if case.expires <= now() or not await case.facts.valid(memories):
            raise stale()
        await case.keep_photo(memories, observation, image)
        await case.save(self.storage, owner)
        if observation.condition == "damaged":
            self.photos[case.id] = image

    async def act(self, request: Request, command: Command) -> None:
        owner, action = request.state.scope, command.action
        if action in ("lab_dental", "lab_checkup"):
            if not any(
                card.id == command.target_id and card.actions[0].action == action
                for card in await appointments.cards(request)
            ):
                raise stale()
            await appointments.act(request, command, await self._device(owner))
            return
        case = await Case.load(self.storage, owner)
        try:
            cards = await self._cards(request, case)
            if not any(
                card.id == command.target_id
                and any(b.action == action and b.style != "photo" for b in card.actions)
                for card in cards
            ):
                raise stale()
            if action.startswith("lab_answer_"):
                await save_answer(
                    request,
                    PreferenceAnswer(
                        question_id=QUESTION,
                        option_id=action.removeprefix("lab_answer_"),
                        answered_at=now(),
                    ),
                )
            elif action in ("shop_start", "shop_ambiguous"):
                await self._start(owner, command)
            elif case:
                await self._change(request, case, command)
            else:
                raise stale()
        except ShopError as exc:
            if exc.code == "busy":
                raise HTTPException(
                    503, "진행 중인 실험이 많아요. 잠시 후 다시 시도해 주세요."
                ) from None
            raise stale() from None

    async def _change(self, request: Request, case: Case, command: Command) -> None:
        owner, action = request.state.scope, command.action
        memories = MemoryStore(self.storage.store, owner)
        view = self.shop.view(owner, case.id)
        if action == "shop_reset":
            await case.erase(self.storage, owner)
            self._expire(owner, case)
            return
        if action == "shop_deliver":
            await self._deliver(owner, case)
            return
        if action in ("shop_revoke", "shop_retake", "shop_stop"):
            self.shop.revoke_login(owner, case.id)
            if action != "shop_revoke":
                self.photos.pop(case.id, None)
                await case.facts.forget(memories, "photo")
                case.photo_digest = case.observation = None
                case.closed = action == "shop_stop"
        elif action == "shop_login":
            self.shop.begin_login(owner, case.id)
        elif action == "shop_authorize" and view.challenge:
            self.shop.approve_login(owner, case.id, view.challenge.id)
            view = self.shop.view(owner, case.id)
            matches = case.matches(self.shop, owner, view)
            if len(matches) == 1:
                case.review(self.shop, owner, view, matches[0])
        elif action.startswith("shop_pick_"):
            matches = case.matches(self.shop, owner, view)
            order = next((o for o in matches if action == f"shop_pick_{o.id.hex}"), None)
            if order is None:
                raise stale()
            case.review(self.shop, owner, view, order)
        elif action == "shop_submit":
            await returns.submit(request, case, view, self.shop, self.photos)
        elif action == "shop_decline":
            case.call = "declined"
        elif action == "shop_call":
            await returns.call(request, case, self.shop, command.target_id)
        elif action == "shop_reassess" and view.receipt:
            await returns.consider(request, case, view.receipt)
        elif view.receipt and action in _OUTCOMES:
            self.shop.post_settlement(owner, case.id, view.receipt.id, _OUTCOMES[action])
            refund = self.shop.view(owner, case.id).refund
            if refund and refund.status == "refunded":
                await case.remember(
                    memories,
                    "credit",
                    f"시험 결제사: 반품 {view.receipt.number}에 해당하는 {refund.credited:,}원 입금 확인.",
                )
        else:
            raise stale()
        await case.save(self.storage, owner)
