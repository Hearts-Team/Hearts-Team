"""가상 쇼핑몰이 소유자, 만료, 재전송, 실제 입금 여부를 구분하는지 확인한다."""

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts.task import Scope
from tools.phone_lab.orders import Case
from tools.phone_lab.shop import IMAGE_LIMIT, Shop, ShopError

IMAGE = b"\xff\xd8\xff\xe0synthetic\xff\xd9"
DIGEST = hashlib.sha256(IMAGE).hexdigest()


class Lab:
    def __init__(self, *, ambiguous=False, limit=32):
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.shop = Shop(lambda: self.now, limit)
        self.key = (Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4()), uuid4())
        self.shop.open(*self.key, ambiguous=ambiguous)

    def view(self):
        return self.shop.view(*self.key)

    def parcel(self, kind="mug", status=None):
        return next(
            parcel
            for parcel in self.view().parcels
            if parcel.kind == kind and status in (None, parcel.status)
        )

    def login(self):
        challenge = self.shop.begin_login(*self.key)
        return self.shop.approve_login(*self.key, challenge.id)

    def prepare(self, grant, parcel, kind="mug"):
        return self.shop.prepare_return(
            *self.key, grant.id, parcel.order_id, kind=kind, image_sha256=DIGEST
        )

    def ready(self):
        parcel = self.shop.advance_delivery(*self.key, self.parcel().id)
        grant = self.login()
        return grant, self.prepare(grant, parcel)

    def claim(self):
        grant, review = self.ready()
        return self.shop.submit_return(*self.key, grant.id, review.id, IMAGE)

    def settle(self, receipt, outcome):
        return self.shop.post_settlement(*self.key, receipt.id, outcome)


def fails(code, call, *args, **kwargs):
    with pytest.raises(ShopError) as error:
        call(*args, **kwargs)
    assert error.value.code == code


def test_case_is_bound_to_full_scope_and_attempt():
    lab = Lab()
    scope, attempt = lab.key
    challenge = lab.shop.begin_login(*lab.key)
    others = [
        (scope.model_copy(update={name: uuid4()}), attempt)
        for name in ("user_id", "assistant_id", "account_id")
    ] + [(scope, uuid4())]
    for other in others:
        fails("not_found", lab.shop.view, *other)
        lab.shop.open(*other)
        fails("conflict", lab.shop.approve_login, *other, challenge.id)
        fails("not_found", lab.shop.advance_delivery, *other, lab.parcel().id)
    assert lab.view().challenge == challenge and lab.parcel().status == "in_transit"

    grant = lab.shop.approve_login(*lab.key, challenge.id)
    lab.shop.begin_login(*others[0])
    fails("login_required", lab.shop.orders, *others[0], grant.id)


def test_case_expires_at_two_hours_even_after_reopen():
    lab = Lab()
    lab.now += timedelta(minutes=119)
    expires_at = lab.shop.open(*lab.key).expires_at
    assert lab.login().expires_at == expires_at
    lab.now += timedelta(minutes=1)
    fails("not_found", lab.shop.view, *lab.key)


def test_open_cases_are_limited_and_expired_ones_free_space():
    lab = Lab(limit=1)
    fails("busy", lab.shop.open, lab.key[0], uuid4())
    lab.now += timedelta(minutes=120)
    lab.shop.open(lab.key[0], uuid4())


def test_login_expires_and_replay_keeps_the_same_grant():
    lab = Lab()
    late = lab.shop.begin_login(*lab.key)
    lab.now += timedelta(minutes=5)
    fails("conflict", lab.shop.approve_login, *lab.key, late.id)

    challenge = lab.shop.begin_login(*lab.key)
    grant = lab.shop.approve_login(*lab.key, challenge.id)
    lab.now += timedelta(minutes=1)
    assert lab.shop.approve_login(*lab.key, challenge.id) == grant
    lab.shop.orders(*lab.key, grant.id)
    lab.now = grant.expires_at
    fails("login_required", lab.shop.orders, *lab.key, grant.id)
    fails("conflict", lab.shop.approve_login, *lab.key, challenge.id)


def test_revoked_login_cannot_submit_or_be_replayed():
    lab = Lab()
    challenge = lab.shop.begin_login(*lab.key)
    grant = lab.shop.approve_login(*lab.key, challenge.id)
    parcel = lab.shop.advance_delivery(*lab.key, lab.parcel().id)
    review = lab.prepare(grant, parcel)
    lab.shop.revoke_login(*lab.key)
    fails("login_required", lab.shop.submit_return, *lab.key, grant.id, review.id, IMAGE)
    fails("conflict", lab.shop.approve_login, *lab.key, challenge.id)


def test_only_the_delivered_matching_order_can_be_reviewed():
    lab = Lab()
    grant = lab.login()
    fails("conflict", lab.prepare, grant, lab.parcel())
    fails("conflict", lab.prepare, grant, lab.parcel("plate"))
    delivered = lab.shop.advance_delivery(*lab.key, lab.parcel().id)
    lab.now += timedelta(minutes=1)
    assert lab.shop.advance_delivery(*lab.key, delivered.id) == delivered
    assert lab.prepare(grant, delivered).order_id == delivered.order_id
    assert lab.view().receipt is None


def test_ambiguous_case_has_two_delivered_mugs_and_claims_the_chosen_one():
    lab = Lab(ambiguous=True)
    chosen = lab.parcel(status="delivered")
    lab.shop.advance_delivery(*lab.key, lab.parcel(status="in_transit").id)
    mugs = [parcel for parcel in lab.view().parcels if parcel.kind == "mug"]
    assert [parcel.status for parcel in mugs] == ["delivered", "delivered"]
    grant = lab.login()
    review = lab.prepare(grant, chosen)
    receipt = lab.shop.submit_return(*lab.key, grant.id, review.id, IMAGE)
    assert receipt.order_id == chosen.order_id
    other = next(parcel for parcel in mugs if parcel.id != chosen.id)
    fails("conflict", lab.prepare, grant, other)


def test_submission_needs_the_reviewed_jpeg():
    lab = Lab()
    grant, review = lab.ready()
    changed = b"\xff\xd8\xff\xe0changed\xff\xd9"
    oversized = b"\xff\xd8\xff" + bytes(IMAGE_LIMIT) + b"\xff\xd9"
    fails("conflict", lab.shop.submit_return, *lab.key, grant.id, review.id, changed)
    for image in (b"", b"text", oversized):
        fails("invalid_image", lab.shop.submit_return, *lab.key, grant.id, review.id, image)
    assert lab.view().receipt is None


def test_stale_review_cannot_submit():
    lab = Lab()
    grant, old = lab.ready()
    current = lab.prepare(grant, lab.parcel())
    fails("conflict", lab.shop.submit_return, *lab.key, grant.id, old.id, IMAGE)
    lab.now = current.expires_at
    fails("conflict", lab.shop.submit_return, *lab.key, grant.id, current.id, IMAGE)


def test_submission_replay_returns_one_receipt():
    lab = Lab()
    grant, review = lab.ready()
    receipt = lab.shop.submit_return(*lab.key, grant.id, review.id, IMAGE)
    assert (receipt.order_id, receipt.image_sha256) == (lab.parcel().order_id, DIGEST)
    assert receipt.number in receipt.contact_subject
    # 첫 응답을 잃고 로그인이 끝난 뒤 다시 보내도 접수는 하나다.
    lab.now = grant.expires_at
    assert lab.shop.submit_return(*lab.key, grant.id, review.id, IMAGE) == receipt
    fails("conflict", lab.shop.submit_return, *lab.key, grant.id, uuid4(), IMAGE)
    fails("conflict", lab.prepare, lab.login(), lab.parcel())


def test_no_credit_before_a_claim_and_a_claim_is_not_a_refund():
    lab = Lab()
    before = lab.view().ledger
    lab.ready()
    fails("not_found", lab.shop.post_settlement, *lab.key, uuid4(), "refunded")
    fails("not_found", lab.shop.post_settlement, *lab.key, uuid4(), "other_order")
    assert lab.view().ledger == before

    lab = Lab()
    receipt = lab.claim()
    refund = lab.view().refund
    assert (refund.status, refund.expected, refund.credited) == ("pending", receipt.amount, 0)


def test_full_refund_is_posted_once():
    lab = Lab()
    receipt = lab.claim()
    before = lab.view().ledger
    entry = lab.settle(receipt, "refunded")
    assert lab.settle(receipt, "refunded") == entry
    assert lab.view().ledger == (*before, entry)
    assert (lab.view().refund.status, lab.view().refund.credited) == ("refunded", receipt.amount)
    fails("conflict", lab.settle, receipt, "denied")
    fails("conflict", lab.settle, receipt, "partial")


def test_partial_refund_becomes_full_only_with_the_remainder():
    lab = Lab()
    receipt = lab.claim()
    entry = lab.settle(receipt, "partial")
    assert lab.settle(receipt, "partial") == entry
    refund = lab.view().refund
    assert refund.status == "partial" and 0 < refund.credited < refund.expected
    fails("conflict", lab.settle, receipt, "denied")
    lab.settle(receipt, "refunded")
    refund = lab.view().refund
    assert (refund.status, refund.credited) == ("refunded", refund.expected)


def test_denial_is_final_and_moves_no_money():
    lab = Lab()
    receipt = lab.claim()
    assert lab.settle(receipt, "denied").amount == 0
    fails("conflict", lab.settle, receipt, "refunded")
    assert (lab.view().refund.status, lab.view().refund.credited) == ("denied", 0)


@pytest.mark.parametrize("item", ["plate", "mug"])
def test_same_amount_for_another_order_does_not_settle_the_claim(item):
    lab = Lab()
    lab.shop.advance_delivery(*lab.key, lab.parcel().id)
    grant = lab.login()
    review = lab.prepare(grant, lab.parcel(item), item)
    receipt = lab.shop.submit_return(*lab.key, grant.id, review.id, IMAGE)
    entry = lab.settle(receipt, "other_order")
    assert entry.kind == "credit" and entry.amount == receipt.amount
    assert entry.order_id != receipt.order_id
    assert lab.view().refund.status == "pending"
    lab.settle(receipt, "refunded")
    assert lab.view().refund.status == "refunded"


@pytest.mark.parametrize("other", ["plate", "mug"])
def test_settlement_for_another_parcel_does_not_relabel_the_watched_mug(other):
    lab = Lab(ambiguous=True)
    watched = lab.parcel("mug", "in_transit")
    returned = lab.parcel(other, "delivered")
    lab.shop.advance_delivery(*lab.key, watched.id)
    grant = lab.login()
    review = lab.prepare(grant, returned, other)
    receipt = lab.shop.submit_return(*lab.key, grant.id, review.id, IMAGE)
    lab.settle(receipt, "refunded")
    view = lab.view()
    case = Case(id=lab.key[1], parcel_id=watched.id, expires=view.expires_at)
    assert view.refund.status == "refunded"
    assert "배송 완료" in case.widget(view).short


def test_discard_and_clear_remove_cases():
    lab = Lab()
    lab.shop.discard(*lab.key)
    fails("not_found", lab.shop.view, *lab.key)
    lab.shop.open(*lab.key)
    lab.shop.clear()
    fails("not_found", lab.shop.view, *lab.key)
