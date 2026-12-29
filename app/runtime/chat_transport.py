"""입력·응답에 일반 채팅만 있는 앱의 표시 어댑터. 실행과 승인 상태는 기존 Run이 소유한다."""

import asyncio
import re
from collections.abc import AsyncIterator
from typing import NamedTuple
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

from . import chat_preferences, chat_reply
from . import router as api
from .runs import Run, RunView
from .venue_tools import CHAT_ACTIONS

_locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
# 구버전 지시문을 현재 대기에 대한 새 동의로 오인하지 않는다.
_LEGACY = re.compile(
    r"(?:선택|답변|승인|거절|중단|제안수락|제안거절) [0-9a-fA-F]{10}(?: .+)?", re.DOTALL
)


class _Prompt(NamedTuple):
    identifier: UUID
    kind: chat_reply.Kind
    message: str
    context: str


def _repeated(run: Run, target: UUID | None, text: str) -> bool:
    last = run.chat_last_reply
    return last is not None and last[0] != target and last[1] == hash(text)


def _message(run: Run, identifier: UUID, message: str) -> str:
    run.chat_shown = identifier
    if run.chat_repeated == identifier:
        return (
            f"{message}\n\n직전 답변과 같아 진행하지 않았어요. 원하는 내용을 다른 말로 알려 주세요."
        )
    return message


def _matches(request: Request, ledger: Ledger | None) -> bool:
    return bool(
        ledger
        and ledger.source.chat_only
        and ledger.chat_key == getattr(request.state, "usage_key_id", None)
    )


def _conflict():
    return HTTPException(409, "현재 대기 중인 내용을 다시 확인해 주세요.")


def _prompt(run: Run) -> _Prompt:
    if question := run.pending_question:
        preview = question.preview
        lines = [preview.title]
        lines.extend(f"{i}. {option.label}" for i, option in enumerate(preview.options, 1))
        if preview.notice:
            lines.append(preview.notice)
        context = "\n".join(lines)
        lines.append("원하는 항목을 골라 주세요." if preview.options else "채팅으로 답해 주세요.")
        return _Prompt(
            question.question_id, "choice" if preview.options else "text", "\n".join(lines), context
        )
    approval = run.approval
    if (
        not approval
        or not approval.preview
        or approval.action.tool_name not in CHAT_ACTIONS
        or approval.preview.inputs
    ):
        raise _conflict()
    card = approval.preview
    lines = [f"[승인 대기] {card.title}"]
    lines.extend(f"{f.label} · {f.value}" for f in card.fields)
    if card.notice:
        lines.append(card.notice)
    if approval.recovery_reason == "unknown_outcome":
        lines.append("결과가 불확실합니다. 승인해도 원래 결과만 다시 조회합니다.")
    # 선택 이유는 사용자에게만 다시 표시한다. 승인 의도 판정에는 저장 대상의 종류만 필요하다.
    context = card.title if approval.action.tool_name == "remember_preference" else "\n".join(lines)
    lines.append(
        f"이대로 진행할까요? (한국 시간 {approval.expires_at.astimezone(SEOUL):%m/%d %H:%M:%S}까지)"
    )
    return _Prompt(approval.approval_id, "approval", "\n".join(lines), context)


def _runs(request: Request, ledger: Ledger, mode: str) -> list[Run]:
    return [
        r
        for r in request.state.runs.values()
        if r.task.scope == request.state.scope
        and r.usage_key_id == ledger.chat_key
        and r.mode == mode
        and not r.expired
        and r.chat_only
        and r.venues.round_id == ledger.round_id
    ]


async def _recheck(request: Request, run: Run, shown: UUID, *, proposal: bool = False) -> None:
    """모델 판정 중 취소·만료·회차 교체·다른 대기가 생기면 새 대상에 답변을 적용하지 않는다."""
    if await api.get_run(request, run.id) is not run:
        raise _conflict()
    try:
        ledger = await Book(run.storage, run.task.scope).read()
    except Exception:
        raise HTTPException(503, "채팅 상태를 확인하지 못했습니다.") from None
    if (
        not _matches(request, ledger)
        or ledger.round_id != run.venues.round_id
        or run.chat_shown != shown
    ):
        raise _conflict()
    runs = _runs(request, ledger, run.mode)
    active = [r for r in runs if r.result is None]
    if proposal:
        if active or not runs or runs[-1] is not run:
            raise _conflict()
    elif active != [run]:
        raise _conflict()


def _current(run: Run) -> _Prompt:
    pending = run.pending_question or run.approval
    if not run.waiting or run.submitting_answer or not pending or run.now() >= pending.expires_at:
        raise _conflict()
    return _prompt(run)


async def _reply(request: Request, run: Run, text: str | None) -> RunView:
    prompt = _current(run)
    if not text or prompt.identifier != run.chat_shown:
        return await text_view(request, run)
    if _repeated(run, prompt.identifier, text):
        run.chat_repeated = prompt.identifier
        return await text_view(request, run)
    run.chat_repeated = None

    async def verify() -> None:
        await _recheck(request, run, prompt.identifier)
        if _current(run) != prompt:
            raise _conflict()

    intent = await chat_reply.classify(run, prompt.kind, prompt.context, text, verify)
    await verify()
    worker = run.worker
    try:
        await _submit(run, prompt, intent, text)
    finally:
        # HTTP가 저장 중 끊겨도 접수된 worker는 계속된다. 접수 전 거부된 답은 다시 보낼 수 있다.
        if run.worker is not worker or run.result is not None:
            run.chat_last_reply = (prompt.identifier, hash(text))
    return await text_view(request, run)


async def _submit(run: Run, prompt: _Prompt, intent: chat_reply.ReplyIntent, text: str) -> None:
    if question := run.pending_question:
        options = question.preview.options
        if intent.decision == "cancel":
            await api.cancel_run(run, False)
        elif intent.decision == "choose" and intent.option and 1 <= intent.option <= len(options):
            answer = ClarificationAnswer(
                question_id=prompt.identifier, option_id=options[intent.option - 1].id
            )
            await api.answer_run(answer, run, False)
        elif intent.decision == "answer" and not options and len(text) <= 500:
            await api.answer_run(
                ClarificationAnswer(question_id=prompt.identifier, text=text), run, False
            )
    elif intent.decision in ("approve", "reject"):
        await api.decide_run(
            api.DecideRun(approval_id=prompt.identifier, approve=intent.decision == "approve"), run
        )


async def _proposal(
    request: Request, body: api.StartRun, ledger: Ledger, run: Run, text: str | None
) -> RunView | None:
    scope = request.state.scope
    service = request.state.memory_proposals
    key = run.chat_shown
    items = await service.for_reply(scope)
    item = next(
        (i for i in items if i.proposal_id == key and i.draft.round_id == ledger.round_id), None
    )
    if not item:
        run.chat_shown = None
        raise _conflict()
    if not text or _repeated(run, key, text):
        if text:
            run.chat_repeated = key
        return await text_view(request, run)
    run.chat_repeated = None

    async def verify() -> None:
        await _recheck(request, run, key, proposal=True)
        if (
            not conversation.enabled()
            or item not in await service.for_reply(scope)
            or run.chat_shown != key
        ):
            raise _conflict()

    context = f"{item.draft.message}\n{item.draft.request}"
    intent = await chat_reply.classify(run, "proposal", context, text, verify)
    await verify()
    if intent.decision == "other":
        return None
    if intent.decision == "dismiss":
        await service.dismiss(scope, key)
        run.chat_shown = None
        run.chat_last_reply = (key, hash(text))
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

    if intent.decision != "accept":
        return await text_view(request, run)

    async def start(message: str) -> UUID:
        task = api.StartRun(message=message, mode=body.mode, request_id=key)
        view = await api.begin_run(
            task, request, learn=False, chat_round=ledger.round_id, chat_reply_hash=hash(text)
        )
        return view.run_id

    run_id = await service.accept(scope, key, start, chat_round=ledger.round_id)
    run.chat_shown = None
    return await text_view(request, await api.get_run(request, run_id))


async def text_request(request: Request, body: api.StartRun) -> RunView | None:
    """시연 계정에서 명시적으로 켠 키에만 적용한다. 앱 버전이나 주제는 추측하지 않는다."""
    scope = request.state.scope
    text = chat_preferences.reply_text(body.message)
    legacy = _LEGACY.fullmatch(text or "")

    # 이번 POST가 먼저 도착했다면 장부를 읽는 사이에 새로 표시한 항목에는 답할 수 없다.
    shown = {
        r.id: r.chat_shown
        for r in request.state.runs.values()
        if r.chat_only and r.task.scope == scope and not r.expired
    }

    lock = _locks.setdefault(scope, asyncio.Lock())
    # 첫 답변이 새 승인안을 띄워도 동시에 도착한 두 번째 답변을 거기에 적용하지 않는다.
    if lock.locked() and shown:
        raise _conflict()
    async with lock:
        try:
            ledger = await Book(request.state.storage, scope).read()
        except Exception:
            if legacy or shown or chat_preferences.has_preference_block(body.message):
                raise HTTPException(503, "채팅 상태를 확인하지 못했습니다.") from None
            return None
        if not _matches(request, ledger):
            pending = any(
                r.id in shown and (r.result is None or r.chat_shown)
                for r in request.state.runs.values()
            )
            if ledger and ledger.source.chat_only and (legacy or pending):
                raise _conflict()
            return None
        if legacy:
            raise _conflict()
        runs = _runs(request, ledger, body.mode)
        active = [r for r in runs if r.result is None]
        if len(active) > 1:
            raise _conflict()
        if active:
            run = await api.get_run(request, active[0].id)
            if shown.get(run.id) != run.chat_shown:
                return await text_view(request, run)
            return await _reply(request, run, text)
        if runs and runs[-1].chat_shown and conversation.enabled():
            await api.authorize_run(runs[-1])
            if shown.get(runs[-1].id) != runs[-1].chat_shown:
                return await text_view(request, runs[-1])
            try:
                if view := await _proposal(request, body, ledger, runs[-1], text):
                    return view
            except (ProposalNotFound, ProposalClosed):
                raise _conflict() from None
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(503, "제안 처리 결과를 확인하지 못했습니다.") from None
        if runs and text and _repeated(runs[-1], None, text):
            raise _conflict()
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
    view = await _text_view(request, run)
    await api.authorize_run(run)
    return view


async def _text_view(request: Request, run: Run) -> RunView:
    if getattr(request.state, "usage_key_id", None) != run.usage_key_id:
        raise HTTPException(404, "실행을 찾을 수 없습니다.")
    if run.waiting and run.worker and not run.worker.done():
        await asyncio.shield(run.worker)
    # 선택 이유와 도구 내부 인자 등은 완료·거절·취소 응답에도 싣지 않는다.
    view = run.view().model_copy(update={"approval": None, "clarification": None})
    if run.waiting:
        prompt = _prompt(run)
        message = _message(run, prompt.identifier, run.venues.with_booking(prompt.message))
        # completed는 이 채팅 응답에만 쓰며 Run/장부/이벤트의 실제 대기 상태는 바꾸지 않는다.
        return view.model_copy(
            update={"status": TaskStatus.COMPLETED, "message": message, "progress_preview": None}
        )
    if run.result is None or view.status != TaskStatus.COMPLETED or not conversation.enabled():
        run.chat_shown = None
        return view
    try:
        ledger = await Book(run.storage, run.task.scope).read()
        if not _matches(request, ledger) or ledger.round_id != run.venues.round_id:
            return view
        page = await request.state.memory_proposals.in_chat(
            run.task.scope, usage_key_id=run.usage_key_id, log_key_id=run.log_key_id
        )
        item = next((i for i in page.items if i.draft.round_id == run.venues.round_id), None)
        if item and _runs(request, ledger, run.mode)[-1:] == [run]:
            message = f"{view.message}\n\n[제안] {item.draft.message}\n{item.draft.request}"
            return view.model_copy(update={"message": _message(run, item.proposal_id, message)})
        run.chat_shown = None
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
        try:
            view = await text_view(request, run)
        except HTTPException:
            return
        yield f"event: result\ndata: {view.model_dump_json()}\n\n"
