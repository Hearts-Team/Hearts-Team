"""입력·응답에 일반 채팅만 있는 앱의 표시 어댑터. 실행과 승인 상태는 기존 Run이 소유한다."""

import asyncio
import re
from collections.abc import AsyncIterator
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from fastapi import HTTPException, Request

from app.contracts import ClarificationAnswer, Scope, TaskStatus
from app.contracts.preview import TaskPreview
from app.core.config import CLARIFICATION_TTL
from app.integration.notice_times import SEOUL
from app.integration.venues import Book, Ledger
from app.memory import conversation
from app.proactivity.memory_proposals import ProposalClosed, ProposalNotFound

from . import chat_preferences
from . import router as api
from .runs import Run, RunView
from .venue_tools import CHAT_ACTIONS

_locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
# 모델이나 인용문의 승인 표현을 해석하지 않는다. 현재 카드의 독립된 제어 메시지만 받는다.
_COMMAND = re.compile(
    r"(선택|답변|승인|거절|중단|제안수락|제안거절) ([0-9a-fA-F]{10})(?: (.+))?", re.DOTALL
)


def _ref(identifier: UUID) -> str:
    return identifier.hex[:10]


def _matches(request: Request, ledger: Ledger | None) -> bool:
    return bool(
        ledger
        and ledger.source.chat_only
        and ledger.chat_key == getattr(request.state, "usage_key_id", None)
    )


def _conflict():
    return HTTPException(409, "현재 대기 중인 항목과 번호를 확인해 주세요.")


def _prompt(run: Run) -> tuple[UUID, str]:
    if question := run.pending_question:
        preview = question.preview
        ref = _ref(question.question_id)
        lines = [preview.title]
        lines.extend(f"{i}. {option.label}" for i, option in enumerate(preview.options, 1))
        if preview.options:
            lines.append(f"번호를 골라 ‘선택 {ref} 번호’로 보내세요.")
        else:
            lines.append(f"‘답변 {ref} 내용’으로 보내세요.")
        if preview.notice:
            lines.append(preview.notice)
        lines.append(f"그만하려면 ‘중단 {ref}’를 보내세요.")
        return question.question_id, "\n".join(lines)
    approval = run.approval
    if (
        not approval
        or not approval.preview
        or approval.action.tool_name not in CHAT_ACTIONS
        or approval.preview.inputs
    ):
        raise _conflict()
    card = approval.preview
    ref = _ref(approval.approval_id)
    lines = [f"[승인 대기] {card.title}"]
    lines.extend(f"{f.label} · {f.value}" for f in card.fields)
    if card.notice:
        lines.append(card.notice)
    if approval.recovery_reason == "unknown_outcome":
        lines.append("결과가 불확실합니다. 승인해도 원래 결과만 다시 조회합니다.")
    lines.append(
        f"한국 시간 {approval.expires_at.astimezone(SEOUL):%m/%d %H:%M:%S}까지 ‘승인 {ref}’ 또는 ‘거절 {ref}’를 보내세요."
    )
    return approval.approval_id, "\n".join(lines)


async def _reply(request: Request, run: Run, verb: str, code: str, value: str | None) -> RunView:
    identifier, _ = _prompt(run)
    if code != _ref(identifier) or not run.waiting or run.submitting_answer:
        raise _conflict()
    if verb == "중단" and not value:
        await api.cancel_run(run, False)
        return await text_view(request, run)
    if question := run.pending_question:
        options = question.preview.options
        if verb == "선택" and value in {str(i) for i in range(1, len(options) + 1)}:
            answer = ClarificationAnswer(
                question_id=identifier, option_id=options[int(value) - 1].id
            )
        elif verb == "답변" and not options and value and len(value) <= 500:
            answer = ClarificationAnswer(question_id=identifier, text=value)
        else:
            raise _conflict()
        await api.answer_run(answer, run, False)
    elif verb in ("승인", "거절") and not value:
        await api.decide_run(api.DecideRun(approval_id=identifier, approve=verb == "승인"), run)
    else:
        raise _conflict()
    return await text_view(request, run)


async def _proposal(
    request: Request, body: api.StartRun, ledger: Ledger, verb: str, code: str
) -> RunView:
    if not conversation.enabled():
        raise _conflict()
    scope = request.state.scope
    service = request.state.memory_proposals
    items = await service.for_reply(scope)
    found = [
        i for i in items if i.draft.round_id == ledger.round_id and _ref(i.proposal_id) == code
    ]
    if len(found) != 1:
        raise _conflict()
    key = found[0].proposal_id
    if verb == "제안거절":
        await service.dismiss(scope, key)
        # 앱이 POST의 응답만 읽고 끝낼 수 있는 수신 확인. 모델 실행이나 외부 동작은 없다.
        return RunView(
            run_id=key,
            task_id=uuid4(),
            mode=body.mode,
            status=TaskStatus.COMPLETED,
            message="제안을 닫았어요.",
            task_preview=TaskPreview(title="제안 거절", source="user"),
            lookups=[],
            summary=None,
        )

    async def start(message: str) -> UUID:
        task = api.StartRun(message=message, mode=body.mode, request_id=key)
        view = await api.begin_run(task, request, learn=False, chat_round=ledger.round_id)
        return view.run_id

    run_id = await service.accept(scope, key, start, chat_round=ledger.round_id)
    return await text_view(request, await api.get_run(request, run_id))


async def text_request(request: Request, body: api.StartRun) -> RunView | None:
    """시연 계정에서 명시적으로 켠 키에만 적용한다. 앱 버전이나 주제는 추측하지 않는다."""
    scope = request.state.scope
    command = _COMMAND.fullmatch(body.message)
    if not command and (answer := chat_preferences.attached_answer(body.message)):
        # 앱이 직접 답변에 다시 붙인 관련 선호는 이유 본문이 아니다. 승인·수락에는 적용하지 않는다.
        command = _COMMAND.fullmatch(answer)

    def has_chat():
        return any(
            r.chat_only and r.task.scope == scope and not r.expired
            for r in request.state.runs.values()
        )

    async with _locks.setdefault(scope, asyncio.Lock()):
        try:
            ledger = await Book(request.state.storage, scope).read()
        except Exception:
            if command or has_chat() or chat_preferences.has_preference_block(body.message):
                raise HTTPException(503, "채팅 상태를 확인하지 못했습니다.") from None
            # 시연 장부가 없는 기존 대화는 매장 도구를 제외한 일반 실행을 그대로 사용한다.
            return None
        if not _matches(request, ledger):
            if command and ((ledger and ledger.source.chat_only) or has_chat()):
                raise _conflict()
            return None
        # 텍스트 앱은 실행 ID를 보내지 않는다. 같은 키·회차·모드에서만 직전 대화에 연결한다.
        runs = [
            r
            for r in request.state.runs.values()
            if r.task.scope == scope
            and r.usage_key_id == ledger.chat_key
            and r.mode == body.mode
            and not r.expired
            and r.chat_only
            and r.venues.round_id == ledger.round_id
        ]
        active = [r for r in runs if r.result is None]
        if len(active) > 1:
            raise _conflict()
        if active:
            run = await api.get_run(request, active[0].id)
            if not command:
                if not run.waiting:
                    raise _conflict()
                return await text_view(request, run)
            return await _reply(request, run, command[1], command[2].lower(), command[3])
        if command:
            if command[1] not in ("제안거절", "제안수락") or command[3]:
                raise _conflict()
            try:
                return await _proposal(request, body, ledger, command[1], command[2].lower())
            except (ProposalNotFound, ProposalClosed):
                raise _conflict() from None
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(503, "제안 처리 결과를 확인하지 못했습니다.") from None
        previous = None
        if runs:
            last = runs[-1]
            if (
                last.summary
                and last.result.status == TaskStatus.COMPLETED
                and last.now() - last.summary.occurred_at < CLARIFICATION_TTL
            ):
                previous = last.id
        if not previous and ledger.links:
            # 재시작으로 대화가 없어졌을 때에는 원본을 다시 확인한 장부 참조만 전달한다.
            latest = max(ledger.links, key=lambda key: ledger.links[key].until)
            link = ledger.links[latest]
            if link.mode == body.mode and link.until > conversation.now():
                previous = latest
        start = body.model_copy(update={"previous_run_id": previous})
        return await api.begin_run(start, request, chat_round=ledger.round_id)


async def text_view(request: Request, run: Run) -> RunView:
    if getattr(request.state, "usage_key_id", None) != run.usage_key_id:
        raise HTTPException(404, "실행을 찾을 수 없습니다.")
    if run.waiting and run.worker and not run.worker.done():
        await asyncio.shield(run.worker)
    # 선택 이유와 도구 내부 인자 등은 완료·거절·취소 응답에도 싣지 않는다.
    view = run.view().model_copy(update={"approval": None, "clarification": None})
    if run.waiting:
        _, message = _prompt(run)
        message = run.venues.with_booking(message)
        # completed는 이 채팅 응답에만 쓰며 Run/장부/이벤트의 실제 대기 상태는 바꾸지 않는다.
        return view.model_copy(
            update={"status": TaskStatus.COMPLETED, "message": message, "progress_preview": None}
        )
    if run.result is None or view.status != TaskStatus.COMPLETED or not conversation.enabled():
        return view
    try:
        ledger = await Book(run.storage, run.task.scope).read()
        if not _matches(request, ledger) or ledger.round_id != run.venues.round_id:
            return view
        page = await request.state.memory_proposals.in_chat(
            run.task.scope, usage_key_id=run.usage_key_id, log_key_id=run.log_key_id
        )
        item = next((i for i in page.items if i.draft.round_id == run.venues.round_id), None)
        if item:
            ref = _ref(item.proposal_id)
            message = f"{view.message}\n\n[제안] {item.draft.message}\n{item.draft.request}\n‘제안수락 {ref}’ 또는 ‘제안거절 {ref}’"
            return view.model_copy(update={"message": message})
    except Exception:
        # 제안 조회가 실패해도 완료된 본래 답은 전달한다.
        pass
    return view


async def text_stream(request: Request, run: Run, stream: AsyncIterator[str]) -> AsyncIterator[str]:
    async for chunk in stream:
        if chunk.startswith("event: result\n"):
            break
        if "\nevent: approval\n" not in chunk and "\nevent: clarification\n" not in chunk:
            yield chunk
    if run.waiting or run.result:
        view = await text_view(request, run)
        yield f"event: result\ndata: {view.model_dump_json()}\n\n"
