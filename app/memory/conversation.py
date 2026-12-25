"""대화 한 번에서 필요한 기억을 꺼내고, 새로 들은 말을 저장한다."""

import asyncio
import json
import logging
import os
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langgraph.store.base import BaseStore

from app.contracts import Context, Memory, Task, TaskSource

from .extraction import SEOUL, extract
from .retrieval import build_context
from .store import MemoryStore

logger = logging.getLogger(__name__)
FAILED_NOTE = (
    "이번 말은 기억에 저장하거나 지우지 못했습니다. "
    "사용자가 기억하거나 잊어 달라고 부탁했을 때만 처리하지 못했다고 말하세요."
)

NOTHING_NOTE = (
    "사용자가 기억하거나 잊어 달라고 했지만 저장하거나 지운 것이 없습니다. "
    "비밀번호, 인증번호, 카드 번호, 주민등록번호는 저장하지 않습니다. "
    "그런 정보였으면 저장하지 않았다고, 아니면 해당하는 내용을 찾지 못했다고 짧게 말하세요."
)


class Turn(NamedTuple):
    context: Context
    # 답변 모델에 전달할 기억 처리 결과. 알릴 것이 없으면 빈 문자열이다.
    note: str


def enabled() -> bool:
    return os.getenv("HEARTS_MEMORY") == "1"


async def use_memory(
    task: Task,
    run_id: UUID,
    model: BaseChatModel,
    store: BaseStore,
    *,
    note: str | None = None,
    throttle_delays: Sequence[float] = (),
    clock: Callable[[], datetime] = lambda: datetime.now(SEOUL),
) -> Turn:
    """기억을 고르지 못하면 예외가 난다. 알레르기 같은 기억을 빠뜨린 채 답하지 않기 위해서다.

    note는 이 실행에서 이미 받은 처리 결과다. 있으면 같은 말을 다시 저장하지 않는다.
    """
    memories = MemoryStore(store, task.scope)
    # 고르기와 저장이 같은 시각, 같은 목록을 쓴다.
    now = clock()
    records = await memories.load_active(at=now)
    selecting = build_context(
        task, list(records.values()), model, now=now, throttle_delays=throttle_delays
    )
    if note is not None or task.source != TaskSource.USER:
        return Turn(await selecting, note or "")

    # 고르기가 실패해도 이미 들은 말은 끝까지 저장한다.
    learning = asyncio.create_task(
        _learn(task.goal, run_id, records, model, memories, now, throttle_delays)
    )
    try:
        context = await selecting
    except asyncio.CancelledError:
        learning.cancel()
        raise
    finally:
        await asyncio.wait([learning])
    note, forgotten = learning.result()
    # 방금 잊은 기억은 이번 답변부터 쓰지 않는다.
    context.memories = [m for m in context.memories if m not in forgotten]
    return Turn(context, note)


async def _learn(
    message: str,
    run_id: UUID,
    records: dict[str, Memory],
    model: BaseChatModel,
    memories: MemoryStore,
    now: datetime,
    throttle_delays: Sequence[float],
) -> tuple[str, list[Memory]]:
    try:
        changes = await extract(
            message,
            list(records.values()),
            model,
            source=f"chat:{run_id}",
            now=now,
            throttle_delays=throttle_delays,
        )
        keys = [list(records)[i] for i in changes.forget]
        await memories.forget(keys)
        await memories.remember(run_id, changes.remember)
    except Exception as exc:
        # 저장하지 못해도 답변은 한다. 오류 본문에는 사용자의 말이 들어갈 수 있다.
        logger.warning("기억 저장 실패 (%s)", type(exc).__name__)
        return FAILED_NOTE, []
    forgotten = [records[key] for key in keys]
    if not changes.asked:
        return "", forgotten
    if not changes.remember and not forgotten:
        return NOTHING_NOTE, forgotten
    done = json.dumps(
        {"저장": [m.text for m in changes.remember], "삭제": [m.text for m in forgotten]},
        ensure_ascii=False,
    )
    return (
        "사용자가 기억하거나 잊어 달라고 한 부탁은 이미 처리했습니다. "
        "이 결과와 다르게 말하지 말고 짧게 알리세요. " + done,
        forgotten,
    )
