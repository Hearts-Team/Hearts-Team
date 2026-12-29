"""접수 결과, 승인받은 모의 전화, 결제사 입금은 서로 대체할 수 없는 원본이다."""

from datetime import timedelta
from uuid import UUID

import httpx
from fastapi import HTTPException, Request
from openai import OpenAIError

from app.contracts import Action, ToolOutcome, ToolResult
from app.contracts.inbox import Button, Card
from app.contracts.interfaces import ExecutionClaim
from app.core.budget import BudgetExceeded
from app.integration.connectors.kat import CallSpec
from app.memory.evidence import MemoryChanged
from app.memory.store import MemoryStore

from . import evidence
from .orders import Case, local, now, primary, secondary, stale
from .shop import Receipt, Shop, ShopError, View

SELLER_REPLY = "시험 판매자가 파손 반품을 확인하고 환불하겠다고 답했어요."
ANALYSIS_FAILURES = (
    OpenAIError,
    BudgetExceeded,
    MemoryChanged,
    RuntimeError,
    ValueError,
    TimeoutError,
)


async def consider(request: Request, case: Case, receipt: Receipt) -> None:
    case.facts.personal_offer = None
    case.facts.review_failed = False
    current = await evidence.snapshot(request, case.facts, receipt)
    if not current:
        return
    try:
        personal = await evidence.judge(
            request, current, live=request.app.state.journey_lab.live_model
        )
        await current.live.require_original()
        if personal:
            case.facts.personal_offer = current.digest
    except ANALYSIS_FAILURES:
        # 접수는 이미 성공했다. 제안만 따로 다시 요청할 수 있다.
        case.facts.review_failed = True


async def submit(request: Request, case: Case, view: View, shop: Shop, photos: dict) -> None:
    scope, storage = request.state.scope, request.state.storage
    operations = request.state.operations
    review, grant = view.review, view.grant
    image = photos.get(case.id)
    memories = MemoryStore(storage.store, scope)
    if not (review and grant and image and await case.facts.valid(memories)):
        raise stale()
    order = next((o for o in case.matches(shop, scope, view) if o.id == review.order_id), None)
    if not order or order.amount != review.amount or review.image_sha256 != case.photo_digest:
        raise stale()
    action = case.action(
        scope,
        "submit_return",
        approval=review.id,
        review=str(review.id),
        order=str(order.id),
        amount=order.amount,
        photo=case.photo_digest,
    )
    claim = await operations.try_claim(action)
    if not isinstance(claim, ExecutionClaim):
        raise stale()
    # 권한 만료로 거절된 승인과 새 로그인 후의 승인은 서로 다른 작업이다.
    try:
        if not await case.facts.valid(memories):
            raise stale()
        receipt = shop.submit_return(scope, case.id, grant.id, review.id, image)
    except (ShopError, HTTPException):
        await operations.record_result(
            claim, ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.FAILED)
        )
        raise
    photos.pop(case.id, None)
    await operations.record_result(
        claim, ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.SUCCEEDED)
    )
    await case.remember(
        memories,
        "order",
        f"시험 주문 {order.id.hex[:8]}: {order.seller} · {order.item} 1개 · {order.amount:,}원.",
    )
    await case.remember(
        memories,
        "return",
        f"시험 상점: {receipt.contact_subject}. 신청은 입금 확인이 아님.",
    )
    await case.save(storage, scope)
    await consider(request, case, receipt)


def _action(request: Request, case: Case, receipt: Receipt) -> Action:
    spec = CallSpec(
        phone_number="02-000-0000",
        objective=f"{receipt.seller}에 {receipt.contact_subject} 진행 상황 문의",
        conditions="반품 접수 번호와 품목만 전달하고 처리 여부만 확인",
        restrictions="결제, 계좌·인증 정보 제공, 추가 접수 및 변경 금지",
    )
    return case.action(request.state.scope, "make_phone_call", **spec.model_dump())


async def _offer(request: Request, case: Case, view: View) -> str | None:
    if not view.receipt or not view.refund or view.refund.status not in ("pending", "partial"):
        return None
    if view.receipt.submitted_at + timedelta(minutes=10) <= now():
        return None
    valid = await evidence.snapshot(request, case.facts, view.receipt)
    return valid.digest if valid else None


async def call(request: Request, case: Case, shop: Shop, target: UUID) -> None:
    owner, operations = request.state.scope, request.state.operations
    view = shop.view(owner, case.id)
    phone = request.state.booking.phone
    if (
        not phone
        or not isinstance(phone.client.transport, httpx.MockTransport)
        or phone.client.settings.result_url != "https://kat.invalid/kat/result"
    ):
        raise HTTPException(503, "모의 전화 연결이 없어 발신하지 않았어요.")
    digest = await _offer(request, case, view)
    if not view.receipt or case.call or not digest or target != case.stage(view, f"call:{digest}"):
        raise stale()
    action = _action(request, case, view.receipt)
    claim = await operations.try_claim(action)
    if not isinstance(claim, ExecutionClaim):
        raise stale()
    case.call = "approved"
    await case.save(request.state.storage, owner)
    # 선점과 저장을 기다린 동안에 새로 지워진 근거가 있으면 발신하지 않는다.
    latest = shop.view(owner, case.id)
    if digest != await _offer(request, case, latest):
        await operations.record_result(
            claim, ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.FAILED)
        )
        raise stale()
    result = await phone.call_approved(action)
    await operations.record_result(
        claim, ToolResult(operation_id=action.operation_id, outcome=result.outcome)
    )
    if result.outcome == ToolOutcome.SUCCEEDED and result.data.get("summary") == SELLER_REPLY:
        await case.remember(
            MemoryStore(request.state.storage.store, owner),
            "call",
            f"{view.receipt.number}: {SELLER_REPLY} 입금 확인은 아님.",
        )


async def _call_card(request: Request, case: Case, view: View) -> Card | None:
    receipt = view.receipt
    if not receipt or not view.refund:
        raise stale()
    action = _action(request, case, receipt)
    details = [f"{receipt.seller} · {receipt.contact_subject}"]
    actions = []
    key = "call"
    claim = await request.state.operations.lookup(action)
    if case.call == "declined":
        title, message = "전화하지 않았어요", "반품 접수는 그대로예요."
    elif case.call == "approved" or claim is not None:
        title = "판매자 통화 결과"
        phone = request.state.booking.phone
        record = phone.calls.get(action.operation_id) if phone else None
        if record and record.approval.action == action:
            report = record.view(phone.client)
            if (
                report.status == "COMPLETED"
                and report.result
                and report.result.outcome == "ANSWERED"
            ):
                message = f"{report.result.summary} 입금 여부는 별도로 확인해요."
            elif not record.finished:
                message = "기존 전화의 결과를 기다리고 있어요. 다시 발신하지 않아요."
                request.state.inbox_poll = True
            else:
                message = "응답을 확인하지 못했어요. 다시 발신하지 않았어요."
        elif isinstance(claim, ToolResult) and claim.outcome == ToolOutcome.FAILED:
            message = "발신하지 못했어요. 다시 발신하지 않았어요."
        else:
            message = "전화 결과를 확인할 수 없어요. 다시 발신하지 않았어요."
    elif digest := await _offer(request, case, view):
        key = f"call:{digest}"
        personal = digest == case.facts.personal_offer
        title = (
            "제가 판매자에게 대신 전화해 볼까요?" if personal else "판매자에게 전화로 확인할까요?"
        )
        message = "파손 반품이 어떻게 처리되고 있는지 물어볼게요."
        if personal:
            message = (
                "직접 전화하기 부담스러우시면 제가 물어볼게요. 파손 반품의 진행 상황만 확인해요."
            )
        details += [
            "모의 전화 1회 · 02-000-0000 · 품목과 접수 번호만 전달",
            "결제, 계좌·인증 정보 제공, 추가 접수와 변경은 하지 않아요.",
            f"이번 전화에만 동의해 주세요. 승인 기한: {local(min(case.expires, receipt.submitted_at + timedelta(minutes=10)))} (한국 시간)",
        ]
        actions = [
            primary("shop_call", "모의 전화 1회 승인"),
            Button(action="shop_decline", label="전화하지 않기", style="danger"),
        ]
    elif case.facts.review_failed and view.refund.status == "pending":
        title, message = (
            "추가로 도울 일 확인 실패",
            "반품은 이미 접수됐어요. 주문은 다시 제출하지 않아요.",
        )
        actions = [secondary("shop_reassess", "제안만 다시 확인")]
    else:
        return None
    return Card(
        id=case.stage(view, key),
        kind="call",
        title=title,
        message=message,
        details=details,
        actions=actions,
    )


async def cards(request: Request, case: Case, view: View) -> list[Card]:
    receipt, refund = view.receipt, view.refund
    if not receipt or not refund:
        raise stale()
    result = []
    if item := await _call_card(request, case, view):
        result.append(item)
    other = any(
        entry.kind == "credit" and entry.order_id != receipt.order_id for entry in view.ledger
    )
    details = [
        f"{receipt.seller} · {receipt.item} · 주문 {receipt.order_id.hex[:8]} · 반품 {receipt.number}",
        f"결제사 입금: {refund.credited:,}원 · 신청액: {refund.expected:,}원",
    ]
    if other:
        details.append("다른 주문의 입금은 제외했어요.")
    title, message = {
        "pending": ("반품 접수 · 입금 대기", "지금은 환불 입금 내역이 없어요."),
        "refunded": ("환불 입금 확인", "주문과 반품 접수 번호가 일치하는 입금 내역을 확인했어요."),
        "partial": (
            "일부 금액만 입금됐어요",
            f"{refund.expected - refund.credited:,}원은 아직 입금되지 않았어요.",
        ),
        "denied": ("환불 거절", "결제사에서 거절했어요. 입금 내역은 없어요."),
    }[refund.status]
    result.append(
        Card(
            id=case.stage(view, "ledger"),
            kind="refund",
            title=title,
            message=message,
            details=details,
        )
    )
    if refund.status in ("pending", "partial"):
        actions = [secondary("shop_refunded", "남은 금액 입금" if refund.credited else "전액 입금")]
        if not refund.credited:
            actions += [
                secondary("shop_partial", "일부만 입금"),
                secondary("shop_denied", "환불 거절"),
            ]
        if not other:
            actions.append(secondary("shop_other_order", "다른 주문에 입금"))
        result.append(
            Card(
                id=case.stage(view, "simulator"),
                kind="lab",
                title="결제사 실험",
                message="통화와 관계없이 가상 결제 내역만 바꿔요. 실제 돈은 오가지 않아요.",
                actions=actions,
            )
        )
    return result
