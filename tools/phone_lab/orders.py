"""소유자별 반품 진행 상태. 주문·배송·정산의 사실 확인은 상점에서만 한다."""

import hashlib
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, Field

from app.contracts import Action, Scope
from app.contracts.inbox import Button, Card
from app.contracts.widget import WidgetCandidate
from app.integration.widget_store import owner_key
from app.memory.store import MemoryStore
from app.runtime.checkpoint import Storage

from .evidence import Facts
from .photos import Observation
from .shop import Order, Parcel, Shop, View

_NAMESPACE = ("lab_return",)
ITEM = {
    "mug": "머그컵",
    "plate": "접시",
    "shirt": "셔츠",
    "book": "책",
    "other": "다른 상품",
    "unknown": "미확인 상품",
}


def local(instant: datetime) -> str:
    return instant.astimezone(ZoneInfo("Asia/Seoul")).strftime("%m월 %d일 %H:%M")


def now() -> datetime:
    return datetime.now(UTC)


def stale() -> HTTPException:
    return HTTPException(409, "원본이나 처리 단계가 바뀌었어요. 다시 확인해 주세요.")


def primary(action: str, label: str) -> Button:
    return Button(action=action, label=label, style="primary")


def secondary(action: str, label: str) -> Button:
    return Button(action=action, label=label)


def order_label(order: Order) -> str:
    return (
        f"{order.item} · {order.amount:,}원 · {local(order.ordered_at)} 주문 · {order.id.hex[:8]}"
    )


class Case(BaseModel):
    id: UUID
    parcel_id: UUID
    expires: AwareDatetime
    revision: int = 1
    arrived: bool = False
    observation: Observation | None = None
    photo_attempt: int = 0
    photo_digest: str | None = None
    facts: Facts = Field(default_factory=Facts)
    call: Literal["declined", "approved"] | None = None
    closed: bool = False

    @property
    def delivery_id(self) -> UUID:
        return uuid5(self.id, "delivered")

    async def save(self, storage: Storage, owner: Scope) -> None:
        minutes = (self.expires - now()).total_seconds() / 60
        if minutes <= 0:
            raise stale()
        self.revision += 1
        await storage.store.aput(
            _NAMESPACE, owner_key(owner), self.model_dump(mode="json"), index=False, ttl=minutes
        )
        storage.evidence_changed(owner)

    @classmethod
    async def load(cls, storage: Storage, owner: Scope) -> "Case | None":
        saved = await storage.store.aget(_NAMESPACE, owner_key(owner), refresh_ttl=False)
        if saved:
            case = cls.model_validate(saved.value)
            if case.expires > now():
                return case
        return None

    async def erase(self, storage: Storage, owner: Scope) -> None:
        await self.facts.forget(MemoryStore(storage.store, owner), *self.facts.keys)
        await storage.store.adelete(_NAMESPACE, owner_key(owner))
        storage.evidence_changed(owner)

    def action(
        self, owner: Scope, name: str, *, approval: UUID | None = None, **arguments
    ) -> Action:
        return Action(
            operation_id=uuid5(approval or self.id, name),
            task_id=self.id,
            scope=owner,
            tool_name=name,
            arguments=arguments,
        )

    def stage(self, view: View, key: str) -> UUID:
        # 서버가 새로 읽은 승인 대상과 비용이 같은 카드만 받는다. 만료와 재로그인도 구분한다.
        refs = (view.challenge, view.grant, view.review, view.receipt)
        return uuid5(
            self.id, f"{key}:{self.revision}:{[r.id for r in refs if r]}:{len(view.ledger)}"
        )

    def parcel(self, view: View) -> Parcel:
        return next(p for p in view.parcels if p.id == self.parcel_id)

    def widget(self, view: View) -> WidgetCandidate:
        parcel = self.parcel(view)
        label = "배송 완료" if parcel.status == "delivered" else "배송 중"
        refund = view.refund if view.receipt and view.receipt.order_id == parcel.order_id else None
        if refund:
            label = {
                "pending": "반품 접수",
                "partial": "부분 환불",
                "refunded": "환불 입금 확인",
                "denied": "환불 거절",
            }[refund.status]
        name = f"{parcel.item} · {label}"
        return WidgetCandidate(
            id=f"parcel_{self.parcel_id.hex}",
            revision=str(self.revision),
            kind="work",
            short=name,
            title=f"시험 택배 · {name}",
            subtitle="제안함에서 진행 상황 보기",
            body="택배사와 결제사 시험 기록을 확인한 결과예요.",
            completed=bool(self.closed or (refund and refund.status in ("refunded", "denied"))),
        )

    def matches(self, shop: Shop, owner: Scope, view: View) -> list[Order]:
        photo = self.observation
        if not view.grant or not photo or photo.condition != "damaged":
            return []
        delivered = {
            p.order_id for p in view.parcels if p.status == "delivered" and p.kind == photo.kind
        }
        return [
            o
            for o in shop.orders(owner, self.id, view.grant.id)
            if o.id in delivered and o.kind == photo.kind
        ]

    def review(self, shop: Shop, owner: Scope, view: View, order: Order) -> None:
        if not view.grant or not self.observation or not self.photo_digest:
            raise stale()
        shop.prepare_return(
            owner,
            self.id,
            view.grant.id,
            order.id,
            kind=self.observation.kind,
            image_sha256=self.photo_digest,
        )

    async def remember(self, memories: MemoryStore, source: str, text: str) -> None:
        await self.facts.remember(memories, self.id, self.expires, source, text)

    async def keep_photo(
        self, memories: MemoryStore, observation: Observation, pixels: bytes
    ) -> None:
        self.observation = observation
        self.photo_digest = (
            hashlib.sha256(pixels).hexdigest() if observation.condition == "damaged" else None
        )
        description = {
            "damaged": "파손이 보임",
            "intact": "파손이 보이지 않음",
            "uncertain": "파손 여부 불확실",
        }
        await self.facts.remember(
            memories,
            uuid5(self.id, str(self.photo_attempt)),
            self.expires,
            "photo",
            f"합성 사진 분석: {ITEM[observation.kind]} · {description[observation.condition]}.",
        )

    def before_return(
        self, shop: Shop, owner: Scope, view: View, *, staged: bool, valid: bool
    ) -> Card:
        parcel = self.parcel(view)
        title = f"{parcel.item} 배송 중"
        message = "택배가 도착하면 알려드릴게요. 받고 나서 파손 여부를 확인해 주세요."
        details, actions = [], []
        kind, key = "return", self.stage(view, "return")
        if self.closed:
            title, message = "반품을 진행하지 않았어요", "사진을 지우고 상점 연결을 해제했어요."
        elif not self.arrived:
            kind = "delivery"
            details = ["시험 택배사가 잠시 뒤 배송 소식을 보내요. 지금 도착시킬 수도 있어요."]
            actions = [secondary("shop_deliver", "시험 택배 도착시키기")]
        elif not valid or (self.photo_digest and not staged):
            title, message = (
                "기존 근거를 쓸 수 없어요",
                "기억이 바뀌었거나 사진 보관이 끝났어요. 반품을 제출하지 않았어요.",
            )
        elif not self.observation:
            kind = "delivery"
            key = self.stage(view, "retake") if self.photo_attempt else self.delivery_id
            title = f"기다리던 {parcel.item}가 도착했어요"
            message = "괜찮게 도착했나요? 깨졌다면 사진 한 장으로 반품할 주문을 찾아드릴게요."
            details = ["사진 한 장만 분석해요. 작성 중인 글과 답장은 보내지 않아요."]
            actions = [Button(action="shop_photo", label="파손 사진 선택", style="photo")]
        elif self.observation.condition != "damaged" or self.observation.kind not in (
            "mug",
            "plate",
            "shirt",
            "book",
        ):
            title = "파손 상품을 확인하지 못했어요"
            message = "이 사진으로는 반품을 진행하지 않아요. 물건과 파손 부위가 함께 보이는 합성 사진을 다시 보내 주세요."
            actions = [secondary("shop_retake", "다른 사진 사용")]
        elif challenge := view.challenge:
            title, message = (
                f"{challenge.merchant} 로그인",
                "시험 구매자 계정으로 아래 권한을 허용할까요? 비밀번호는 필요 없어요.",
            )
            details = [
                " · ".join(challenge.permissions),
                f"{local(challenge.expires_at)}까지 선택 · 연결은 최대 30분",
                "로그인으로 반품이 신청되지는 않아요.",
            ]
            actions = [
                primary("shop_authorize", "시험 계정으로 로그인"),
                secondary("shop_revoke", "로그인 취소"),
            ]
        elif not view.grant:
            title = f"사진에서 {ITEM[self.observation.kind]} 파손이 보여요"
            message = "구매 내역에서 배송이 끝난 같은 품목을 찾을까요?"
            actions = [
                primary("shop_login", "시험 상점 연결하기"),
                secondary("shop_retake", "다른 사진 사용"),
            ]
        else:
            orders = self.matches(shop, owner, view)
            if review := view.review:
                order = next((o for o in orders if o.id == review.order_id), None)
                if not order or review.image_sha256 != self.photo_digest:
                    raise stale()
                title, message = "이 주문으로 반품을 신청할까요?", order_label(order)
                details = [
                    f"판매자: {order.seller} · 1개 · 파손 반품",
                    "모의 판매자에게 확인한 사진 한 장과 주문 번호를 보내요. 전화와 실제 환불은 하지 않아요.",
                    f"승인 기한(한국 시간): {local(min(view.grant.expires_at, review.expires_at))}",
                ]
                actions = [primary("shop_submit", "사진 첨부와 반품 신청 승인")]
            elif orders:
                title = (
                    "어느 주문으로 반품할까요?" if len(orders) > 1 else "일치하는 주문을 찾았어요"
                )
                message = (
                    "배송이 끝난 같은 상품이 여러 개라 임의로 정하지 않았어요."
                    if len(orders) > 1
                    else "신청할 내용을 먼저 확인해 주세요."
                )
                actions = [
                    secondary(f"shop_pick_{o.id.hex}", f"{o.seller} · {order_label(o)}")
                    for o in orders
                ]
            else:
                title, message = (
                    "일치하는 주문이 없어요",
                    "사진과 같은 종류로 배송이 끝난 주문만 반품할 수 있어요.",
                )
            actions += [
                secondary("shop_retake", "다른 사진 사용"),
                secondary("shop_revoke", "상점 연결 해제"),
            ]
        if not self.closed:
            actions.append(secondary("shop_stop", "반품하지 않기"))
        return Card(
            id=key, kind=kind, title=title, message=message, details=details, actions=actions
        )
