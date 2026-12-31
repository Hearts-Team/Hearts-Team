"""기존 Playground 실행 하나의 변경만 알린다. 실행·답변·결정·취소는 원 HTTP 경로가 담당한다."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from uuid import UUID, uuid4

from fastapi import HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, JsonValue
from sqlalchemy.exc import SQLAlchemyError

from app.runtime.router import CurrentRun
from app.runtime.runs import Run, RunView

from . import PROTOCOL, InvalidMessage
from .events import (
    AgentEvent,
    ApprovalEvent,
    Final,
    PendingApproval,
    PendingQuestion,
    Progress,
    QuestionEvent,
    ResultEvent,
    Sync,
    View,
)
from .messages import Applied, Error, Hello, Subscribe, Unsubscribe
from .transport import TransportClosed, WebSocketTransport

WINDOW = 64
RECHECK = 15
APPLY_TIMEOUT = 30
type CheckAccess = Callable[[], Awaitable[bool]]


class Timeline(BaseModel):
    view: RunView
    events: list[dict[str, JsonValue]]


def _eligible(run: Run) -> bool:
    # 앱 전용 실행이나 가려진 전용 채팅은 일반 웹 실행으로 보여 주지 않는다.
    return (
        run.accepted
        and not run.expired
        and run.mobile is None
        and run.checks is None
        and run.check is None
        and run.closed_check is None
        and not run.chat_only
        and run.voice_character is None
    )


async def timeline(run: CurrentRun, after: int = Query(0, ge=0)) -> Timeline:
    """한 시점의 원래 화면과 공개 추적만 읽는다. after는 AgentEvent.sequence다."""
    if not _eligible(run):
        raise HTTPException(404, "조회할 실행이 없습니다.")
    if run.submitting_answer:
        raise HTTPException(503, "답변 저장을 확인하고 있습니다.")
    return Timeline(
        view=run.view(),
        events=[
            event.data
            for event in run.events.saved
            if event.kind == "agent" and event.data["sequence"] > after
        ],
    )


def _update(run: Run, view: RunView, sub: Subscribe, seq: int):
    fields = dict(type="event", run_id=sub.run_id, sub_id=sub.sub_id, seq=seq, revision=seq + 1)
    status = view.status.value
    if run.result is not None:
        return ResultEvent(
            **fields,
            kind="result",
            data=Final(
                status=status,
                result_status="available",
                result_id=sub.run_id,
                result_version=1,
            ),
        )
    if view.clarification is not None:
        question = view.clarification
        return QuestionEvent(
            **fields,
            kind="clarification",
            data=PendingQuestion(
                question_id=str(question.question_id),
                expires_at=question.expires_at.isoformat(),
            ),
        )
    if status == "waiting_approval" and view.approval is not None:
        return ApprovalEvent(
            **fields,
            kind="approval",
            data=PendingApproval(
                approval_id=str(view.approval.approval_id),
                expires_at=view.approval.expires_at.isoformat(),
            ),
        )
    return AgentEvent(
        **fields,
        kind="agent",
        data=Progress(
            status=status,
            sequence=run.summary.sequence if run.summary else None,
        ),
    )


async def _authorized(socket: WebSocket, run: Run, allowed: CheckAccess) -> bool:
    # 조회 중 세션이 풀리거나 실행이 만료·제거됐으면 그 결과도 버린다.
    return (
        ((run.active and not run.waiting) or await run.retained() is True)
        and await allowed()
        and socket.state.runs.get(run.id) is run
        and run.task.scope == socket.state.scope
        and _eligible(run)
    )


async def _watch(
    socket: WebSocket, transport: WebSocketTransport, allowed: CheckAccess, sub: Subscribe
):
    run = socket.state.runs.get(UUID(sub.run_id))
    if run is None or run.task.scope != socket.state.scope or not _eligible(run):
        raise HTTPException(404)
    # 한 연결에 한 화면만 연다. 이전 연결의 순번이나 SSE 위치를 재사용하지 않는다.
    sent = applied = 0
    clock = asyncio.get_running_loop().time
    with run.changed.watch() as dirty:
        if not await _authorized(socket, run, allowed):
            raise HTTPException(404)
        dirty.clear()
        view = run.view()
        terminal = run.result is not None
        await transport.send(
            Sync(
                type="sync",
                run_id=sub.run_id,
                sub_id=sub.sub_id,
                mode="snapshot",
                view_id=str(uuid4()),
                through=0,
                revision=1,
                view=View(status=view.status.value),
            )
        )
        # 소켓에 쓰는 동안 바뀐 상태는 다음 순번으로 보낸다. 수신 대기는 계속 하나만 둔다.
        deadline = clock() + APPLY_TIMEOUT if terminal else None
        incoming = asyncio.create_task(transport.receive())
        wake = None
        recheck = clock() + RECHECK
        try:
            while True:
                if deadline is not None and clock() >= deadline:
                    raise TimeoutError
                publish = not terminal and sent - applied < WINDOW and dirty.is_set()
                if publish or clock() >= recheck:
                    if not await _authorized(socket, run, allowed):
                        return
                    recheck = clock() + RECHECK
                if publish:
                    dirty.clear()
                    if run.submitting_answer:
                        # 저장을 마치고 새 상태를 알릴 때까지 이전 질문을 다시 공개하지 않는다.
                        continue
                    terminal = run.result is not None
                    sent += 1
                    if deadline is None:
                        deadline = clock() + APPLY_TIMEOUT
                    await transport.send(_update(run, run.view(), sub, sent))

                waiting = {incoming}
                if not terminal and sent - applied < WINDOW:
                    wake = asyncio.create_task(dirty.wait())
                    waiting.add(wake)
                timeout = max(0, min(recheck, deadline or recheck) - clock())
                done, _ = await asyncio.wait(
                    waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if wake is not None:
                    wake.cancel()
                    await asyncio.gather(wake, return_exceptions=True)
                    wake = None
                if incoming not in done:
                    continue
                data = incoming.result()
                if (
                    not isinstance(data, (Applied, Unsubscribe))
                    or data.run_id != sub.run_id
                    or data.sub_id != sub.sub_id
                ):
                    raise InvalidMessage("invalid_subscription")
                if isinstance(data, Unsubscribe):
                    return
                if data.seq > sent:
                    raise InvalidMessage("invalid_position")
                if data.seq > applied:
                    applied = data.seq
                    deadline = clock() + APPLY_TIMEOUT if applied < sent else None
                if terminal and applied == sent:
                    return
                incoming = asyncio.create_task(transport.receive())
        finally:
            tasks = [task for task in (incoming, wake) if task is not None]
            if not incoming.done():
                # 수신 태스크만 취소하면 전송 계층이 내부 오류로 처리한다.
                with suppress(TransportClosed):
                    await transport.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def follow_run(socket: WebSocket, allowed: CheckAccess) -> None:
    await socket.accept(subprotocol=PROTOCOL)
    transport = WebSocketTransport(socket, max_receive_bytes=4096)
    try:
        await transport.send(
            Hello(
                type="hello",
                connection_id=str(uuid4()),
                features=["playground.timeline"],
                limits={"subscriptions": 1, "unapplied_per_run": WINDOW},
            )
        )
        async with asyncio.timeout(10):
            sub = await transport.receive()
        if not isinstance(sub, Subscribe) or sub.features_id is not None or len(sub.sub_id) > 80:
            raise InvalidMessage("expected_subscription")
        await _watch(socket, transport, allowed, sub)
    except (InvalidMessage, HTTPException, SQLAlchemyError):
        with suppress(TransportClosed):
            await transport.send(
                Error(type="error", code="subscription_unavailable", retryable=False)
            )
    except (TimeoutError, TransportClosed, WebSocketDisconnect):
        pass
    finally:
        with suppress(TransportClosed):
            await transport.close()
