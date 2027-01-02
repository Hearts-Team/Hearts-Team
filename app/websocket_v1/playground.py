"""한 연결에서 실행 하나를 구독한다. 명령은 기능을 합의한 웹 연결에서만 받는다."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, suppress
from uuid import UUID, uuid4

from fastapi import HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, JsonValue
from sqlalchemy.exc import SQLAlchemyError

from app.runtime.router import CurrentRun
from app.runtime.runs import Run, RunView

from . import PROTOCOL, InvalidMessage
from .commands import Answer, Cancel, Decision
from .control import FEATURE, REVISION, CommandBook
from .events import (
    AgentEvent,
    ApprovalEvent,
    Final,
    PendingApproval,
    PendingQuestion,
    PlaygroundTimeline,
    Progress,
    QuestionEvent,
    ResultEvent,
    Sync,
    TimelineFrame,
    View,
)
from .messages import (
    AcceptedFeatures,
    Ack,
    Applied,
    ClientFeatures,
    CommandStatus,
    Error,
    Hello,
    Subscribe,
    Unsubscribe,
)
from .transport import TransportClosed, WebSocketTransport

WINDOW = 64
RECHECK = 15
APPLY_TIMEOUT = 30
DETAILS = "playground.details"
type CheckAccess = Callable[[], Awaitable[bool]]
type CommandAccess = Callable[[], AbstractContextManager]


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


def _android_run(run: Run, key_id: UUID) -> bool:
    return (
        _eligible(run)
        and run.queued
        and not run.read_loop
        and run.tool_read is None
        and run.usage_key_id == key_id
    )


class AndroidTimeline(Timeline):
    through: int


async def android_timeline(
    request: Request, run: CurrentRun, after: int = Query(0, ge=0)
) -> AndroidTimeline:
    """같은 시점의 화면과 Android가 표시하는 검색·탐색 신호만 반환한다. 위치는 SSE id다."""
    if not request.state.android_7b or not _android_run(run, request.state.usage_key_id):
        raise HTTPException(404, "조회할 실행이 없습니다.")
    if run.submitting_answer:
        raise HTTPException(503, "답변 저장을 확인하고 있습니다.")
    events = []
    for event in run.events.saved:
        if event.sse_id <= after:
            continue
        data = event.data
        if event.kind == "search":
            events.append({"kind": "search", "search": data["search"]})
        elif event.kind == "agent" and data.get("event_type") == "tool_started":
            if data.get("tool_name") == "browser_use":
                events.append({"kind": "browser_use"})
            elif data.get("tool_name") == "web_search":
                events.append({"kind": "web_search", "search": data.get("search")})
    return AndroidTimeline(view=run.view(), events=events, through=run.events.last_sse_id)


async def timeline(run: CurrentRun, after: int = Query(0, ge=0)) -> Timeline:
    """한 시점의 원래 화면과 공개 추적만 읽는다. after는 AgentEvent.sequence다."""
    if not _eligible(run):
        raise HTTPException(404, "조회할 실행이 없습니다.")
    if run.submitting_answer:
        raise HTTPException(503, "답변 저장을 확인하고 있습니다.")
    return Timeline(view=run.view(), events=_trace(run, after=after))


def _trace(run: Run, *, after: int = 0, offset: int = 0) -> list[dict[str, JsonValue]]:
    # HTTP는 마지막 AgentEvent 순번, 웹 소켓은 이 구독에서 읽은 저장 목록 위치를 쓴다.
    saved = run.events.saved
    return [
        event.data
        for event in (saved[offset:] if offset else saved)
        if event.kind == "agent" and event.data["sequence"] > after
    ]


def _update(run: Run, view: RunView, sub: Subscribe, seq: int):
    revision = REVISION if sub.features_id else seq + 1
    fields = dict(type="event", run_id=sub.run_id, sub_id=sub.sub_id, seq=seq, revision=revision)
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
    socket: WebSocket,
    transport: WebSocketTransport,
    allowed: CheckAccess,
    sub: Subscribe,
    commands: CommandBook | None,
    access: CommandAccess,
    *,
    details: bool,
):
    run = socket.state.runs.get(UUID(sub.run_id))
    if run is None or run.task.scope != socket.state.scope:
        raise HTTPException(404)
    if run.phone_route == "14-8-2-kat" and (
        commands is None or run.usage_key_id != getattr(socket.state, "usage_key_id", None)
    ):
        raise HTTPException(404)
    if not (_android_run(run, socket.state.usage_key_id) if commands is None else _eligible(run)):
        raise HTTPException(404)

    async def authorized():
        return await _authorized(socket, run, allowed)

    async def handle(command):
        if commands is None:
            raise InvalidMessage("unsupported_features")
        # 계정 삭제와 경합하지 않는다. ID 선점 뒤 실행 직전에도 권한을 확인한다.
        with access():
            if not await authorized():
                return None
            return await commands.reply(socket.state.storage.store, run, command, authorized)

    async def respond(task):
        reply = await task
        if reply is None or not await authorized():
            return False
        await transport.send(reply)
        if details and isinstance(reply, Ack):
            # 접수와 실행 결과를 구분한다. 별도 상태 조회 없이 다음 화면을 받게 한다.
            dirty.set()
        return True

    offset = 0

    async def publish_view(frame: TimelineFrame, view: RunView):
        nonlocal offset
        if details:
            # 전송을 기다리는 사이에 새 추적이 쌓일 수 있어 같은 시점의 끝을 먼저 고정한다.
            frame.timeline = PlaygroundTimeline(
                view=view.model_dump(mode="json"), events=_trace(run, offset=offset)
            )
            offset = len(run.events.saved)
        await transport.send(frame)

    # 한 연결에 한 화면만 연다. 이전 연결의 순번이나 SSE 위치를 재사용하지 않는다.
    sent = 0
    # 상세 본문을 받는 구독은 첫 화면(0)도 반영한 뒤에 명령을 받는다.
    applied = -1 if details else 0
    clock = asyncio.get_running_loop().time
    with run.changed.watch() as dirty:
        if not await authorized() or (details and run.submitting_answer):
            raise HTTPException(404)
        dirty.clear()
        view = run.view()
        terminal = run.result is not None
        await publish_view(
            Sync(
                type="sync",
                run_id=sub.run_id,
                sub_id=sub.sub_id,
                mode="snapshot",
                view_id=str(uuid4()),
                through=0,
                revision=1,
                view=View(status=view.status.value),
            ),
            view,
        )
        # 소켓에 쓰는 동안 바뀐 상태는 다음 순번으로 보낸다. 수신 대기는 계속 하나만 둔다.
        deadline = clock() + APPLY_TIMEOUT if terminal or details else None
        incoming = asyncio.create_task(transport.receive())
        wake = None
        pending = set()
        recheck = clock() + RECHECK
        try:
            while True:
                if deadline is not None and clock() >= deadline:
                    raise TimeoutError
                # 이 연결이 보낸 명령의 접수 응답을 먼저 보낸다. 저장 중에도 수신은
                # 계속 열어 두어 중지 요청이 답변·승인 저장 뒤에 줄 서지 않게 한다.
                can_publish = not terminal and not pending and sent - applied < WINDOW
                publish = can_publish and dirty.is_set()
                if publish or clock() >= recheck:
                    if not await authorized():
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
                    view = run.view()
                    await publish_view(_update(run, view, sub, sent), view)

                waiting = {incoming, *pending}
                if can_publish:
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
                for task in pending.intersection(done):
                    pending.remove(task)
                    if not await respond(task):
                        return
                if incoming not in done:
                    continue
                data = incoming.result()
                if sub.features_id and isinstance(data, (Answer, Decision, Cancel, CommandStatus)):
                    if applied < 0 or data.run_id != sub.run_id or data.sub_id != sub.sub_id:
                        raise InvalidMessage("invalid_subscription")
                    if len(pending) >= 4 + int(isinstance(data, Cancel)):
                        raise InvalidMessage("too_many_commands")
                    pending.add(asyncio.create_task(handle(data)))
                    incoming = asyncio.create_task(transport.receive())
                    continue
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
                    for task in pending:
                        if not await respond(task):
                            break
                    return
                incoming = asyncio.create_task(transport.receive())
        finally:
            tasks = [task for task in (incoming, wake, *pending) if task is not None]
            if not incoming.done():
                # 수신 태스크만 취소하면 전송 계층이 내부 오류로 처리한다.
                with suppress(TransportClosed):
                    await transport.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def follow_run(
    socket: WebSocket, allowed: CheckAccess, commands: CommandBook | None, access: CommandAccess
) -> None:
    await socket.accept(subprotocol=PROTOCOL)
    transport = WebSocketTransport(socket, max_receive_bytes=4096)
    try:
        await transport.send(
            Hello(
                type="hello",
                connection_id=str(uuid4()),
                features=["android.timeline" if commands is None else "playground.timeline"],
                feature_negotiation=commands is not None,
                limits={"subscriptions": 1, "unapplied_per_run": WINDOW},
            )
        )
        grant = None
        details = False
        async with asyncio.timeout(10):
            sub = await transport.receive()
            if isinstance(sub, ClientFeatures):
                if (
                    commands is None
                    or sub.features not in ([FEATURE], [FEATURE, DETAILS])
                    or not await allowed()
                ):
                    raise InvalidMessage("unsupported_features")
                details = DETAILS in sub.features
                grant = str(uuid4())
                await transport.send(
                    AcceptedFeatures(
                        type="features.accepted", features=sub.features, features_id=grant
                    )
                )
                sub = await transport.receive()
        if not isinstance(sub, Subscribe) or sub.features_id != grant or len(sub.sub_id) > 80:
            raise InvalidMessage("expected_subscription")
        if grant:
            # 수정 후 승인에는 공개 입력 16개(각 최대 4,000자)가 들어갈 수 있다.
            transport.set_receive_limit(512 * 1024)
        await _watch(socket, transport, allowed, sub, commands, access, details=details)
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
