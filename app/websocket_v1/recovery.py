"""공통 Runtime의 공개 위치만 hearts.v1 재구독 메시지로 옮긴다."""

import asyncio
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

from app.contracts import Scope
from app.runtime.queue import views
from app.runtime.queue.commands import Rejected

from . import InvalidMessage, encode_message
from .events import AgentEvent, Approval, Final, Progress, Question, ResultEvent, Sync, View
from .messages import Subscribe
from .transport import MessageTransport

type Frame = AgentEvent | ResultEvent | Sync
type Supports = Callable[[Frame], bool]

_TERMINAL = {"completed", "partial_failed", "failed", "cancelled"}


def _cursor(sub: Subscribe) -> views.Cursor | None:
    after = sub.after
    if after is None:
        return None
    if after.run_id == sub.run_id:
        try:
            view_id = UUID(after.view_id)
            if str(view_id) == after.view_id:
                return views.Cursor(run_id=UUID(after.run_id), view_id=view_id, seq=after.seq)
        except ValueError:
            pass
    raise InvalidMessage("invalid_cursor")


def _view(state: views.Sync) -> View:
    # 구형 SSE에는 대기 종류만 있고 유효한 대기 참조가 없을 수 있다.
    if state.wait_id is not None or state.expires_at is not None:
        if state.wait_id is None or state.expires_at is None:
            raise InvalidMessage("invalid_wait")
        expires = state.expires_at.astimezone(UTC).isoformat()
        if state.status == "waiting_approval":
            approval = Approval(approval_id=str(state.wait_id), expires_at=expires)
            return View(status=state.status, approval=approval)
        if state.status == "waiting_clarification":
            question = Question(question_id=str(state.wait_id), expires_at=expires)
            return View(status=state.status, clarification=question)
        raise InvalidMessage("invalid_wait")
    if state.status in _TERMINAL:
        return View(status=state.status, result_status="unavailable")
    return View(status=state.status)


def _frames(sub: Subscribe, state: views.Sync) -> tuple[Frame, ...]:
    if state.run_id != UUID(sub.run_id):
        raise InvalidMessage("invalid_subscription")
    frames: list[Frame] = []
    target = dict(run_id=sub.run_id, sub_id=sub.sub_id)
    if state.mode == "replay":
        after = sub.after
        if (
            after is None
            or str(state.view_id) != after.view_id
            or len(state.events) > views.LIMIT
            or state.through != after.seq + len(state.events)
        ):
            raise InvalidMessage("invalid_position")
        for seq, item in enumerate(state.events, start=after.seq + 1):
            if seq != item.seq or (item.kind == "result") != (item.status in _TERMINAL):
                raise InvalidMessage("invalid_position")
            fields = dict(**target, type="event", seq=seq, revision=item.revision)
            if item.kind == "result":
                data = Final(status=item.status, result_status="unavailable")
                frames.append(ResultEvent(**fields, kind="result", data=data))
            else:
                frames.append(AgentEvent(**fields, kind="agent", data=Progress(status=item.status)))
    elif state.through or state.events:
        raise InvalidMessage("invalid_snapshot")
    frames.append(
        Sync(
            **target,
            type="sync",
            view_id=str(state.view_id),
            through=state.through,
            revision=state.revision,
            mode=state.mode,
            view=_view(state),
        )
    )
    return tuple(frames)


async def recover(
    source: views.Views,
    scope: Scope,
    sub: Subscribe,
    *,
    max_bytes: int,
    deadline: float,
    supports: Supports | None = None,
) -> tuple[Frame, ...]:
    """전송 없이 묶음 전체를 준비한다. max_bytes와 단조 시계 기한은 재생에만 적용한다."""
    if type(max_bytes) is not int or max_bytes < 0 or not math.isfinite(deadline):
        raise ValueError("invalid_replay_limits")
    cursor = _cursor(sub)
    candidate: tuple[views.Sync, tuple[Frame, ...]] | None = None

    def encoded_size(state: views.Sync) -> int | None:
        nonlocal candidate
        try:
            frames = _frames(sub, state)
            size = sum(len(encode_message(f, sender="server").encode("utf-8")) for f in frames)
        except ValueError:
            return None
        if supports is not None and not all(supports(f.model_copy(deep=True)) for f in frames):
            return None
        candidate = (state, frames)
        return size

    # 검사기는 DB 거래 안에서 호출된다. 최종 권한 검사와 거래 종료 전에 내보내지 않는다.
    state = await source.recover(
        scope, UUID(sub.run_id), cursor, replay=views.Replay(encoded_size, max_bytes, deadline)
    )
    if state.mode == "replay":
        if monotonic() >= deadline:
            raise TimeoutError
    elif encoded_size(state) is None:
        raise InvalidMessage("unsupported_snapshot")
    if candidate is None or candidate[0] != state:
        raise InvalidMessage("invalid_replay")
    return candidate[1]


async def send_recovery(
    transport: MessageTransport,
    source: views.Views,
    scope: Scope,
    sub: Subscribe,
    *,
    max_bytes: int,
    deadline: float,
    allowed: Callable[[Sync], Awaitable[bool]],
    supports: Supports | None = None,
) -> Sync:
    """연결 소유자가 매 전송 직전 세션·공개 범위와 현재 대기 자격을 다시 판정한다."""
    frames = await recover(
        source, scope, sub, max_bytes=max_bytes, deadline=deadline, supports=supports
    )
    sync = frames[-1]
    assert isinstance(sync, Sync)
    wait = sync.view.approval or sync.view.clarification
    expires = datetime.fromisoformat(wait.expires_at) if wait and wait.expires_at else None

    async def check_access() -> None:
        if not await allowed(sync.model_copy(deep=True)) or (
            expires and datetime.now(UTC) >= expires
        ):
            raise Rejected(403, "FORBIDDEN")
        if sync.mode == "replay" and monotonic() >= deadline:
            raise TimeoutError

    remaining = deadline - monotonic() if sync.mode == "replay" else None
    async with asyncio.timeout(remaining):
        for frame in frames:
            await transport.send(frame, before_write=check_access)
    return sync
