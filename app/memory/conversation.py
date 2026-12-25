"""대화 한 번에서 필요한 기억을 꺼내고, 새로 들은 말을 저장한다."""

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langgraph.store.base import BaseStore
from pydantic import BaseModel

from app.contracts import Context, Memory, Task, TaskSource

from .extraction import SEOUL, extract
from .retrieval import build_context
from .store import MemoryStore

logger = logging.getLogger(__name__)
# 안내에는 처리 종류와 건수만 넣는다. 기억의 글을 넣으면 방금 지운 말이 모델과 실행 기록에 남는다.
FAILED_NOTE = (
    "이번 말에서 기억하거나 잊을 내용을 고르지 못해 저장하거나 지운 것이 없습니다. "
    "사용자가 기억하거나 잊어 달라고 부탁했을 때만 처리하지 못했다고 말하세요."
)

NOTHING_NOTE = (
    "사용자가 기억하거나 잊어 달라고 했지만 저장하거나 지운 것이 없습니다. "
    "비밀번호, 인증번호, 카드 번호, 주민등록번호는 저장하지 않습니다. "
    "그런 정보였으면 저장하지 않았다고, 아니면 해당하는 내용을 찾지 못했다고 짧게 말하세요."
)

# 이전 버전이 남긴 안내를 대신한다. 이전 안내에는 지운 기억의 글이 들어 있을 수 있다.
UNKNOWN_NOTE = (
    "이번 말의 기억 처리는 끝났지만 결과를 확인할 수 없습니다. "
    "사용자가 기억하거나 잊어 달라고 부탁했을 때만 결과를 확인하지 못했다고 말하세요."
)

RESULT_NOTE = (
    "사용자가 기억하거나 잊어 달라고 한 부탁의 처리 결과입니다. "
    "이 결과와 다르게 말하지 말고 짧게 알리세요."
)
RESULTS = (
    " 기억 {}건을 삭제했습니다.",
    " 기억 {}건은 지우지 못했습니다.",
    " 기억 {}건을 저장했습니다.",
    " 기억 {}건은 저장했는지 확인하지 못했습니다.",
)
RESULT_FORMAT = re.compile(
    re.escape(RESULT_NOTE)
    + "".join(f"(?:{re.escape(r)})?".replace(r"\{\}", "[1-9][0-9]*") for r in RESULTS)
)


class MemoryPlan(BaseModel):
    """이번 말에서 저장할 기억과 지울 기억의 키. 중단되면 다시 고르지 않고 이대로 마저 처리한다."""

    remember: list[Memory]
    forget: list[str]
    asked: bool


class Turn(NamedTuple):
    context: Context
    # 답변 모델에 전달할 기억 처리 결과. 알릴 것이 없으면 빈 문자열이다.
    note: str


def enabled() -> bool:
    return os.getenv("HEARTS_MEMORY") == "1"


def safe_note(note: str | None) -> str | None:
    """저장된 안내 중 지금 쓰는 형식만 그대로 돌려준다. None은 아직 처리하지 않았다는 뜻이다."""
    if note in (None, "", FAILED_NOTE, NOTHING_NOTE, UNKNOWN_NOTE) or RESULT_FORMAT.fullmatch(note):
        return note
    return UNKNOWN_NOTE


async def use_memory(
    task: Task,
    run_id: UUID,
    model: BaseChatModel,
    store: BaseStore,
    *,
    note: str | None = None,
    plan: MemoryPlan | None = None,
    save_plan: Callable[[MemoryPlan], Awaitable[None]] | None = None,
    throttle_delays: Sequence[float] = (),
    clock: Callable[[], datetime] = lambda: datetime.now(SEOUL),
) -> Turn:
    """기억을 고르지 못하면 예외가 난다. 알레르기 같은 기억을 빠뜨린 채 답하지 않기 위해서다.
    잊어 달라고 한 기억이 지워졌는지 확인하지 못해도 예외가 난다.

    note는 이 실행에서 이미 받은 처리 결과다. 있으면 같은 말을 다시 저장하지 않는다.
    save_plan은 기억을 바꾸기 전에 계획을 저장한다. 처리 도중 중단됐으면 저장한 계획을 plan으로 넘긴다.
    """
    memories = MemoryStore(store, task.scope)
    # 고르기와 저장이 같은 시각, 같은 목록을 쓴다.
    now = clock()
    records = await memories.load_active(at=now)
    selecting = build_context(
        task, list(records.values()), model, now=now, throttle_delays=throttle_delays
    )
    if note is not None or task.source != TaskSource.USER:
        return Turn(await selecting, safe_note(note) or "")

    # 고르기가 실패해도 이미 들은 말은 끝까지 저장한다. 취소되면 둘 다 멈춘 뒤에 돌아간다.
    context, learned = await asyncio.gather(
        selecting,
        _learn(task.goal, run_id, records, model, memories, now, throttle_delays, plan, save_plan),
        return_exceptions=True,
    )
    for result in (context, learned):
        if isinstance(result, BaseException):
            raise result
    note, forgotten = learned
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
    plan: MemoryPlan | None,
    save_plan: Callable[[MemoryPlan], Awaitable[None]] | None,
) -> tuple[str, list[Memory]]:
    try:
        if plan is None:
            changes = await extract(
                message,
                list(records.values()),
                model,
                source=f"chat:{run_id}",
                now=now,
                throttle_delays=throttle_delays,
            )
            order = list(records)
            plan = MemoryPlan(
                remember=changes.remember,
                forget=[order[i] for i in changes.forget],
                asked=changes.asked,
            )
            # 지운 뒤 다시 고르면 같은 번호가 다른 기억을 가리킨다. 저장하지 못하면 바꾸지 않는다.
            if save_plan and (plan.remember or plan.forget):
                await save_plan(plan)
    except Exception as exc:
        # 저장하지 못해도 답변은 한다. 오류 본문에는 사용자의 말이 들어갈 수 있다.
        logger.warning("기억할 말 고르기 실패 (%s)", type(exc).__name__)
        return FAILED_NOTE, []
    # 지워졌는지 모르는 기억으로 답하지 않도록 여기서 난 예외는 답변까지 멈춘다.
    keys = await memories.forget(plan.forget)
    # 중단되기 전에 이미 지운 기억은 records에 없다.
    forgotten = [records[key] for key in keys if key in records]
    saved = 0
    try:
        for memory in plan.remember:
            await memories.remember(run_id, [memory])
            saved += 1
    except Exception as exc:
        logger.warning("기억 저장 실패 (%s)", type(exc).__name__)
    if not plan.asked:
        return "", forgotten
    if not plan.remember and not plan.forget:
        return NOTHING_NOTE, forgotten
    counts = (len(keys), len(plan.forget) - len(keys), saved, len(plan.remember) - saved)
    done = "".join(line.format(n) for line, n in zip(RESULTS, counts, strict=True) if n)
    return RESULT_NOTE + done, forgotten
