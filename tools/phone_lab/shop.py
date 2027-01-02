"""휴대폰 시험에서 쓰는 가상 쇼핑몰, 택배사, 결제 원장. 메모리에만 두고 실제 계정에 닿지 않는다."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from app.contracts.task import Scope

CASE_TTL = timedelta(minutes=120)
LOGIN_TTL = timedelta(minutes=5)
GRANT_TTL = timedelta(minutes=30)
REVIEW_TTL = timedelta(minutes=10)
IMAGE_LIMIT = 43_008
MERCHANT = "Iris 시험 쇼핑몰"
PERMISSIONS = ("주문 내역 조회", "반품 접수")

Outcome = Literal["refunded", "partial", "denied", "other_order"]


class ShopError(Exception):
    def __init__(
        self, code: Literal["not_found", "login_required", "conflict", "invalid_image", "busy"]
    ):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Order:
    id: UUID
    item: str
    kind: str
    amount: int
    ordered_at: datetime
    seller: str


@dataclass(frozen=True)
class Parcel:
    id: UUID
    order_id: UUID
    item: str
    kind: str
    status: Literal["in_transit", "delivered"]
    delivered_at: datetime | None


@dataclass(frozen=True)
class Challenge:
    id: UUID
    merchant: str
    permissions: tuple[str, ...]
    expires_at: datetime


@dataclass(frozen=True)
class Grant:
    id: UUID
    merchant: str
    permissions: tuple[str, ...]
    expires_at: datetime


@dataclass(frozen=True)
class Review:
    id: UUID
    order_id: UUID
    item: str
    amount: int
    reason: Literal["damaged"]
    image_sha256: str
    expires_at: datetime


@dataclass(frozen=True)
class Receipt:
    id: UUID
    number: str
    order_id: UUID
    item: str
    amount: int
    reason: Literal["damaged"]
    image_sha256: str
    submitted_at: datetime
    seller: str
    contact_subject: str


@dataclass(frozen=True)
class LedgerEntry:
    id: UUID
    order_id: UUID
    receipt_id: UUID | None
    kind: Literal["charge", "credit", "denied"]
    amount: int
    posted_at: datetime


@dataclass(frozen=True)
class Refund:
    status: Literal["pending", "partial", "refunded", "denied"]
    expected: int
    credited: int


@dataclass(frozen=True)
class View:
    expires_at: datetime
    parcels: tuple[Parcel, ...]
    challenge: Challenge | None
    grant: Grant | None
    review: Review | None
    receipt: Receipt | None
    ledger: tuple[LedgerEntry, ...]
    refund: Refund | None


@dataclass
class _Case:
    expires_at: datetime
    ambiguous: bool
    orders: dict[UUID, Order] = field(default_factory=dict)
    parcels: dict[UUID, Parcel] = field(default_factory=dict)
    ledger: tuple[LedgerEntry, ...] = ()
    challenge: Challenge | None = None
    grant: Grant | None = None
    # 응답을 잃은 로그인과 접수를 다시 보내도 새 권한이나 접수를 만들지 않는다.
    granted_by: UUID | None = None
    review: Review | None = None
    receipt: Receipt | None = None
    submitted_by: UUID | None = None
    settled: dict[Outcome, LedgerEntry] = field(default_factory=dict)


class Shop:
    def __init__(self, clock: Callable[[], datetime] = lambda: datetime.now(UTC), limit: int = 32):
        self._clock = clock
        self._limit = limit
        self._cases: dict[tuple[Scope, UUID], _Case] = {}

    def open(self, scope: Scope, attempt: UUID, *, ambiguous: bool = False) -> View:
        now = self._now()
        case = self._cases.get((scope, attempt))
        if case is None:
            if len(self._cases) >= self._limit:
                raise ShopError("busy")
            case = self._cases[scope, attempt] = _seed(now, ambiguous)
        elif case.ambiguous != ambiguous:
            raise ShopError("conflict")
        return self._view(case, now)

    def view(self, scope: Scope, attempt: UUID) -> View:
        case, now = self._case(scope, attempt)
        return self._view(case, now)

    def discard(self, scope: Scope, attempt: UUID) -> None:
        self._cases.pop((scope, attempt), None)

    def clear(self) -> None:
        self._cases.clear()

    def advance_delivery(self, scope: Scope, attempt: UUID, parcel_id: UUID) -> Parcel:
        case, now = self._case(scope, attempt)
        parcel = case.parcels.get(parcel_id)
        if parcel is None:
            raise ShopError("not_found")
        if parcel.status == "in_transit":
            parcel = replace(parcel, status="delivered", delivered_at=now)
            case.parcels[parcel_id] = parcel
        return parcel

    def begin_login(self, scope: Scope, attempt: UUID) -> Challenge:
        case, now = self._case(scope, attempt)
        case.challenge = Challenge(
            uuid4(), MERCHANT, PERMISSIONS, min(now + LOGIN_TTL, case.expires_at)
        )
        return case.challenge

    def approve_login(self, scope: Scope, attempt: UUID, challenge_id: UUID) -> Grant:
        case, now = self._case(scope, attempt)
        grant = _live(case.grant, now)
        if grant and case.granted_by == challenge_id:
            return grant
        challenge = _live(case.challenge, now)
        if challenge is None or challenge.id != challenge_id:
            raise ShopError("conflict")
        case.challenge = None
        case.granted_by = challenge_id
        case.grant = Grant(
            uuid4(),
            challenge.merchant,
            challenge.permissions,
            min(now + GRANT_TTL, case.expires_at),
        )
        return case.grant

    def revoke_login(self, scope: Scope, attempt: UUID) -> None:
        case, _ = self._case(scope, attempt)
        case.challenge = case.grant = case.granted_by = case.review = None

    def orders(self, scope: Scope, attempt: UUID, grant_id: UUID) -> tuple[Order, ...]:
        case, now = self._case(scope, attempt)
        _require_login(case, grant_id, now)
        return tuple(case.orders.values())

    def prepare_return(
        self,
        scope: Scope,
        attempt: UUID,
        grant_id: UUID,
        order_id: UUID,
        *,
        kind: str,
        image_sha256: str,
    ) -> Review:
        """접수할 내용을 고정한다. 이 호출만으로는 접수하지 않는다."""
        case, now = self._case(scope, attempt)
        _require_login(case, grant_id, now)
        order = case.orders.get(order_id)
        if order is None:
            raise ShopError("not_found")
        delivered = any(
            parcel.order_id == order_id and parcel.status == "delivered"
            for parcel in case.parcels.values()
        )
        if case.receipt or not delivered or order.kind != kind:
            raise ShopError("conflict")
        case.review = Review(
            uuid4(),
            order.id,
            order.item,
            order.amount,
            "damaged",
            image_sha256,
            min(now + REVIEW_TTL, case.expires_at),
        )
        return case.review

    def submit_return(
        self, scope: Scope, attempt: UUID, grant_id: UUID, review_id: UUID, image: bytes
    ) -> Receipt:
        """사용자가 검토한 내용을 따로 승인했을 때만 호출한다. 사진은 확인한 뒤 보관하지 않는다."""
        case, now = self._case(scope, attempt)
        if (
            len(image) > IMAGE_LIMIT
            or not image.startswith(b"\xff\xd8\xff")
            or not image.endswith(b"\xff\xd9")
        ):
            raise ShopError("invalid_image")
        digest = hashlib.sha256(image).hexdigest()
        if case.receipt:
            if case.submitted_by == review_id and case.receipt.image_sha256 == digest:
                return case.receipt
            raise ShopError("conflict")
        _require_login(case, grant_id, now)
        review = _live(case.review, now)
        if review is None or review.id != review_id or review.image_sha256 != digest:
            raise ShopError("conflict")
        receipt_id = uuid4()
        number = f"R-{receipt_id.hex[:8].upper()}"
        case.receipt = Receipt(
            receipt_id,
            number,
            review.order_id,
            review.item,
            review.amount,
            review.reason,
            digest,
            now,
            case.orders[review.order_id].seller,
            f"{review.item} 파손 반품 접수 {number}",
        )
        case.submitted_by = review_id
        case.review = None
        return case.receipt

    def post_settlement(
        self, scope: Scope, attempt: UUID, receipt_id: UUID, outcome: Outcome
    ) -> LedgerEntry:
        """결제사의 처리를 원장에 남긴다. 판매자가 통화에서 한 약속으로 호출하지 않는다."""
        case, now = self._case(scope, attempt)
        receipt = case.receipt
        if receipt is None or receipt.id != receipt_id:
            raise ShopError("not_found")
        if posted := case.settled.get(outcome):
            return posted
        order_id, linked, kind = receipt.order_id, receipt.id, "credit"
        if outcome == "other_order":
            # 금액이 같아도 다른 주문의 입금은 이 반품의 환불 근거가 아니다.
            other = next(order for order in case.orders.values() if order.id != receipt.order_id)
            order_id, linked, amount = other.id, None, other.amount
        else:
            refund = _refund(receipt, case.ledger)
            if refund.status in ("refunded", "denied") or (refund.credited and outcome == "denied"):
                raise ShopError("conflict")
            if outcome == "denied":
                kind, amount = "denied", 0
            elif outcome == "partial":
                amount = receipt.amount // 2
            else:
                amount = receipt.amount - refund.credited
        entry = LedgerEntry(uuid4(), order_id, linked, kind, amount, now)
        case.ledger += (entry,)
        case.settled[outcome] = entry
        return entry

    def _now(self) -> datetime:
        now = self._clock()
        for key in [key for key, case in self._cases.items() if case.expires_at <= now]:
            del self._cases[key]
        return now

    def _case(self, scope: Scope, attempt: UUID) -> tuple[_Case, datetime]:
        now = self._now()
        case = self._cases.get((scope, attempt))
        if case is None:
            raise ShopError("not_found")
        return case, now

    @staticmethod
    def _view(case: _Case, now: datetime) -> View:
        return View(
            case.expires_at,
            tuple(case.parcels.values()),
            _live(case.challenge, now),
            _live(case.grant, now),
            _live(case.review, now),
            case.receipt,
            case.ledger,
            _refund(case.receipt, case.ledger) if case.receipt else None,
        )


def _seed(now: datetime, ambiguous: bool) -> _Case:
    case = _Case(now + CASE_TTL, ambiguous)
    # 품목, 종류, 금액, 판매자, 주문 후 지난 날, 배송 완료 후 지난 날
    items = [
        ("세라믹 머그", "mug", 18_900, "시험 도자기 상점", 3, None),
        ("세라믹 접시", "plate", 18_900, "시험 도자기 상점", 6, 2),
        ("면 티셔츠", "shirt", 24_000, "시험 의류 상점", 9, 5),
        ("요리책", "book", 16_500, "시험 서점", 1, None),
    ]
    if ambiguous:
        items.append(("세라믹 머그", "mug", 21_000, "시험 도자기 상점", 7, 1))
    for item, kind, amount, seller, ordered, delivered in items:
        order = Order(uuid4(), item, kind, amount, now - timedelta(days=ordered), seller)
        parcel = Parcel(
            uuid4(),
            order.id,
            item,
            kind,
            "in_transit" if delivered is None else "delivered",
            None if delivered is None else now - timedelta(days=delivered),
        )
        case.orders[order.id] = order
        case.parcels[parcel.id] = parcel
        case.ledger += (LedgerEntry(uuid4(), order.id, None, "charge", amount, order.ordered_at),)
    return case


def _live[T: (Challenge, Grant, Review)](record: T | None, now: datetime) -> T | None:
    return record if record and now < record.expires_at else None


def _require_login(case: _Case, grant_id: UUID, now: datetime) -> None:
    grant = _live(case.grant, now)
    if grant is None or grant.id != grant_id:
        raise ShopError("login_required")


def _refund(receipt: Receipt, ledger: tuple[LedgerEntry, ...]) -> Refund:
    entries = [
        entry
        for entry in ledger
        if entry.receipt_id == receipt.id and entry.order_id == receipt.order_id
    ]
    credited = sum(entry.amount for entry in entries if entry.kind == "credit")
    if credited >= receipt.amount:
        status = "refunded"
    elif credited:
        status = "partial"
    elif any(entry.kind == "denied" for entry in entries):
        status = "denied"
    else:
        status = "pending"
    return Refund(status, receipt.amount, credited)
