"""대화 한 번에서 필요한 기억을 꺼내고, 새로 들은 말을 저장한다."""

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langgraph.store.base import BaseStore
from pydantic import BaseModel, Field

from app.contracts import Context, Memory, Task, TaskSource
from app.core.budget import BudgetExceeded
from app.core.usage import log_phase

from .evidence import Evidence, MemoryChanged, MemoryInput
from .extraction import SEOUL, extract
from .ranking import ensure_fits
from .retrieval import own_memories, select_indices
from .store import MemoryStore, SensitiveConsent, memory_key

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
    " 민감정보 {}건은 저장에 동의했는지 확인되지 않아 저장하지 않았습니다.",
)
RESULT_FORMAT = re.compile(
    re.escape(RESULT_NOTE)
    + "".join(f"(?:{re.escape(r)})?".replace(r"\{\}", "[1-9][0-9]*") for r in RESULTS)
)


# 실패한 실행의 사용자에게 보여 준다. "첫 번째" 같은 말을 다시 보내면 남은 기억이 지워질 수 있다.
DELETED_NOTICE = " 기억 {}건은 이미 지웠어요. 다시 요청할 때는 잊어 달라는 말을 빼고 보내 주세요."
UNFINISHED_NOTICE = (
    " 잊어 달라는 부탁을 끝까지 처리했는지 확인하지 못했어요. "
    "다시 요청할 때는 잊을 기억을 순서가 아니라 내용으로 말해 주세요."
)


# 기존 iOS·Android의 requestText도 읽는다. 기기의 선호 뒤에 붙은 한 줄 인용만 구분한다.
QUOTE_HEADER = re.compile(r"(?:Iris|Hearts)의 이전 메시지")
_QUOTED = re.compile(
    r"((?:관련 선호\(참고용, 현재 요청 우선\)\n(?:[^\n]+\n)+\n)?)"
    rf"(?P<header>{QUOTE_HEADER.pattern})\n> [^\n]*\n\n"
)


def model_message(message: str) -> str:
    """모델에 보일 앱 인용 표지만 통일한다. 인용 내용과 사용자가 직접 쓴 글은 보존한다."""
    if quoted := _QUOTED.match(message):
        return quoted[1] + "Iris의 이전 메시지" + message[quoted.end("header") :]
    return message


def model_task(task: Task) -> Task:
    """요청 중복 확인에 쓰는 원문을 바꾸지 않고 모델에 전달할 업무를 만든다."""
    goal = model_message(task.goal)
    return task if goal == task.goal else task.model_copy(update={"goal": goal})


def own_words(message: str) -> str:
    """앱이 맨 앞에 붙인 인용 한 덩어리를 뺀 사용자의 말. 뒤에 비슷한 글을 직접 썼어도 그대로 둔다."""
    quoted = _QUOTED.match(message)
    return quoted[1] + message[quoted.end() :] if quoted else message


class MemoryPlan(BaseModel):
    """이번 말에서 저장할 기억과 지울 기억의 키. 중단되면 다시 고르지 않고 이대로 마저 처리한다."""

    remember: list[Memory]
    forget: list[str]
    asked: bool
    # 본인의 민감정보. 고를 때의 동의인 consent가 저장할 때도 유효해야 저장한다.
    sensitive: list[Memory] = Field(default_factory=list)
    consent: SensitiveConsent | None = None
    # 동의가 없어 sensitive에도 넣지 않은 민감정보의 건수
    withheld: int = 0
    # 구버전이 남긴 계획은 삭제 표시가 없던 시기의 재저장일 수 있다.
    checks_deletions: bool = False

    def saved_keys(self, run_id: UUID) -> set[str]:
        return {memory_key(run_id, m.text) for m in self.remember} | {
            memory_key(run_id, m.text, sensitive=True) for m in self.sensitive
        }


class Exchange(BaseModel):
    """앞에서 주고받은 말. 사용자가 그 답에 이어 말할 때만 다음 실행에 넘긴다."""

    # role은 user 또는 assistant다. user로 시작해 번갈아 나온다.
    messages: list[dict[Literal["role", "text"], str]]
    # 이 말에 내용이 들어 있을 수 있는 기억. 하나라도 지웠거나 고쳤으면 넘기지 않는다.
    memory_keys: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class ActiveMemories:
    at: datetime
    basis: Evidence
    records: dict[str, Memory] = field(repr=False)


async def load_active(task: Task, store: BaseStore, at: datetime) -> ActiveMemories:
    """서버에서 바로 답할지 판단할 때와 기억을 고를 때 같은 키·버전·내용을 쓴다."""
    with log_phase("memory_load"):
        versions = {}
        records = await MemoryStore(store, task.scope).load_active(at=at, versions=versions)
    return ActiveMemories(at, Evidence(scope=task.scope, versions=versions), records)


@dataclass(frozen=True)
class Turn:
    context: Context
    # 답변 모델에 전달할 기억 처리 결과. 알릴 것이 없으면 빈 문자열이다.
    note: str
    evidence: Evidence | None = field(default=None, repr=False, compare=False)


def now() -> datetime:
    return datetime.now(SEOUL)


def enabled() -> bool:
    return os.getenv("HEARTS_MEMORY") == "1"


def safe_note(note: str | None) -> str | None:
    """저장된 안내 중 지금 쓰는 형식만 그대로 돌려준다. None은 아직 처리하지 않았다는 뜻이다."""
    if note in (None, "", FAILED_NOTE, NOTHING_NOTE, UNKNOWN_NOTE) or RESULT_FORMAT.fullmatch(note):
        return note
    return UNKNOWN_NOTE


def retry_notice(note: str | None, plan: MemoryPlan | None) -> str:
    """답변을 마치지 못한 실행에서 기억을 지웠거나 지우던 중이었으면 덧붙일 안내."""
    if plan is not None and plan.forget:
        return UNFINISHED_NOTICE
    deleted = re.search(re.escape(RESULTS[0]).replace(r"\{\}", "([0-9]+)"), note or "")
    return DELETED_NOTICE.format(deleted[1]) if deleted else ""


async def use_memory(
    task: Task,
    run_id: UUID,
    model: BaseChatModel,
    store: BaseStore,
    *,
    note: str | None = None,
    request_id: UUID | None = None,
    said_at: datetime | None = None,
    save: Callable[[MemoryPlan | None, str | None], Awaitable[None]] | None = None,
    throttle_delays: Sequence[float] = (),
    clock: Callable[[], datetime] = now,
    active: ActiveMemories | None = None,
    read_only: bool = False,
    skip_extraction: bool = False,
    forget_only_message: str | None = None,
    own: str | None = None,
    has_files: bool = False,
    previous: Exchange | None = None,
) -> Turn:
    """기억을 고르지 못하면 예외가 난다. 알레르기 같은 기억을 빠뜨린 채 답하지 않기 위해서다.
    잊어 달라고 한 기억이 지워졌는지 확인하지 못해도 예외가 난다.

    note는 이 실행에서 이미 받은 처리 결과다. 있으면 같은 말을 다시 저장하지 않는다.
    request_id는 다시 받은 요청을 구별한다. 이미 처리한 요청이면 저장하거나 지우지 않는다.
    said_at은 요청을 받은 시각이다. 재시작한 실행이 늦게 처리해도 말한 순서와 날짜를 지킨다.
    save는 기억을 바꾸기 전에 계획을, 바꾼 뒤에 처리 결과를 저장한다. 그사이 중단됐으면
    저장한 계획을 apply_plan으로 마저 처리하고 그 결과를 note로 넘긴다.
    active는 서버가 바로 답할 수 있는지 확인하면서 미리 읽은 기억이다.
    read_only인 요청은 답변에 쓸 기억만 고르고 저장·삭제를 판단하지 않는다.
    skip_extraction은 저장·삭제 판단만 생략한다. 요청 접수와 처리 완료는 그대로 기록한다.
    forget_only_message가 있으면 별도 승인 전에는 이 본문의 기존 기억 삭제 요청만 처리한다.
    own은 요청에서 사용자가 직접 쓴 부분이다. 저장하는 말은 여기에 있어야 한다. 생략하면 요청 전체를 쓴다.
    has_files는 이 실행에서 예전 파일을 찾거나 지울 수 있다는 뜻이다.
    previous는 답변 모델에만 넘긴다. 저장하거나 지울 말은 이번 말에서만 고른다.
    """
    if active is None:
        active = await load_active(task, store, clock())
    basis, records = active.basis, active.records
    if basis.scope != task.scope:
        raise MemoryChanged
    selection = MemoryInput(store, basis, clock)

    def with_previous(live: dict[str, Memory], kept: list[str]) -> tuple[list[str], list[dict]]:
        """앞말의 근거도 함께 넣는다. 실행 도중에 그 기억을 지우면 앞말까지 뺄 수 있다."""
        if previous is None or not live.keys() >= set(previous.memory_keys):
            return kept, []
        needed = {*kept, *previous.memory_keys}
        both = [key for key in live if key in needed]
        try:
            ensure_fits(task.scope, (live[key] for key in both))
        except RuntimeError:
            return kept, []
        return both, previous.messages

    if read_only:
        # SDK를 준비하는 동안 만료·삭제된 기억 때문에 고르기 모델을 부르지 않는다.
        live = await selection.refresh()
        current = list(live.values())
        if len(own_memories(current)) == len(current):
            ensure_fits(task.scope, current)
            if current and save:
                await save(None, "")
            _, recent = with_previous(live, list(live))
            context = Context(scope=task.scope, memories=current, recent_messages=recent)
            return Turn(context, "", selection.current)
        # 고르는 경우에는 재시도에서도 최초 번호를 유지한다.
    order, candidates = list(records), list(records.values())
    memories = MemoryStore(store, task.scope)
    hears = note is None and task.source == TaskSource.USER and not read_only
    again = forgot = False
    if hears and request_id:
        # 같은 부탁을 다시 처리하면 지운 말이 돌아오거나 "첫 번째"가 남은 다른 기억을 가리킨다.
        # 지운 뒤 저장에 실패한 요청은 저장만 다시 하고, 처음 받은 날과 순서로 저장한다.
        again, forgot, said_at = await memories.receive(request_id, said_at or active.at)
    selecting = select_indices(
        task, candidates, model, live=selection, throttle_delays=throttle_delays
    )

    async def finish(chosen: list[int], result: str, forgotten: Sequence[str] = ()) -> Turn:
        # 늦게 끝난 다른 판단이나 같은 실행의 삭제가 바꾼 키도 제외한다.
        live = await selection.refresh()
        kept = [order[i] for i in chosen if order[i] in live]
        if forgotten and kept:
            # 글과 출처가 같아도 만료 시각 또는 본인 여부가 다르면 다른 기억이다.
            removed: dict[tuple[str, str], list[Memory]] = {}
            for key in forgotten:
                memory = records[key]
                removed.setdefault((memory.text, memory.source), []).append(memory)
            kept = [
                key for key in kept if (m := live[key]) not in removed.get((m.text, m.source), ())
            ]
        recent = []
        if not forgotten:
            kept, recent = with_previous(live, kept)
        return Turn(
            Context(scope=task.scope, memories=[live[key] for key in kept], recent_messages=recent),
            result,
            Evidence(scope=task.scope, versions={key: basis.versions[key] for key in kept}),
        )

    if note is not None or task.source != TaskSource.USER:
        return await finish(await selecting, safe_note(note) or "")
    if read_only:
        turn = await finish(await selecting, "")
        if turn.context.memories and save:
            await save(None, "")
        return turn

    if again:
        turn = await finish(await selecting, UNKNOWN_NOTE)
        if save:
            await save(None, turn.note)
        return turn

    # 이미 지우기 시작한 요청이면 저장할 말이 남았을 수 있다.
    if forget_only_message is None:
        should_extract = forgot or not skip_extraction
    else:
        # 삭제할 후보가 없거나 이미 삭제를 시작했다면 다시 고를 필요가 없다.
        should_extract = bool(candidates and forget_only_message.strip()) and not (
            forgot or skip_extraction
        )
    if should_extract:
        extraction = MemoryInput(store, basis, clock)
        # 취소되면 둘 다 멈춘 뒤에 돌아간다.
        chosen, plan = await asyncio.gather(
            selecting,
            _choose(
                task.goal if forget_only_message is None else forget_only_message,
                run_id,
                memories,
                candidates,
                order,
                model,
                active.at,
                throttle_delays,
                save,
                extraction,
                said_at,
                forgot,
                forget_only=forget_only_message is not None,
                **({"has_files": True} if has_files else {}),
                **({"own": own} if own not in (None, task.goal) else {}),
            ),
            return_exceptions=True,
        )
    else:
        plan = MemoryPlan(remember=[], forget=[], asked=False, checks_deletions=True)
        # 고르기가 실패해도 요청 처리를 기록한 뒤에 예외를 낸다.
        (chosen,) = await asyncio.gather(selecting, return_exceptions=True)
    if isinstance(plan, BaseException):
        raise plan
    # 고르기 요청은 대기하거나 재시도할 수 있다. 지운 기억이 다시 전송되지 않게 끝난 뒤에 지운다.
    # 고르기가 실패해도 이미 들은 말은 끝까지 처리한다.
    note, forgotten = FAILED_NOTE, []
    if plan is not None:
        # 이미 저장한 키만 적용한다. 다른 기억이 지워져도 번호로 다시 고르지 않는다.
        note, forgotten = await apply_plan(plan, run_id, memories, request_id, said_at)
        if forgot and plan.asked:
            # 처음 실행에서 몇 건을 지웠는지는 남아 있지 않다.
            note = UNKNOWN_NOTE
    if save:
        await save(None, note)
    if isinstance(chosen, BaseException):
        raise chosen
    return await finish(chosen, note, forgotten)


async def _consent(memories: MemoryStore) -> SensitiveConsent:
    """확인하지 못하면 동의하지 않은 것으로 본다. 다른 말과 잊어 달라는 부탁은 그대로 처리한다."""
    try:
        return await memories.consent()
    except Exception as exc:
        logger.warning("민감정보 동의 확인 실패 (%s)", type(exc).__name__)
        return SensitiveConsent()


async def _choose(
    message: str,
    run_id: UUID,
    memories: MemoryStore,
    candidates: Sequence[Memory],
    order: Sequence[str],
    model: BaseChatModel,
    now: datetime,
    throttle_delays: Sequence[float],
    save: Callable[[MemoryPlan | None, str | None], Awaitable[None]] | None,
    live: MemoryInput,
    said_at: datetime | None,
    forgot: bool,
    *,
    forget_only: bool = False,
    has_files: bool = False,
    own: str | None = None,
) -> MemoryPlan | None:
    """저장하고 지울 것을 고른다. 고르지 못했으면 None이다."""
    # 고르는 동안 한 동의를 이번 말에 적용하지 않도록 먼저 읽는다.
    consent = SensitiveConsent() if forget_only else await _consent(memories)
    try:
        changes = await extract(
            message,
            candidates,
            model,
            source=f"chat:{run_id}",
            live=live,
            now=now,
            said_at=said_at,
            throttle_delays=throttle_delays,
            has_files=has_files,
            own=own,
        )
        if forget_only:
            # 선택과 이유는 승인 도구가 따로 처리한다. 재개용 계획에도 자동 저장 후보를 넣지 않는다.
            changes = changes._replace(remember=[], sensitive=[], asked=bool(changes.forget))
        # 고르는 사이 철회했으면 실행 기록에 저장할 계획에도 민감정보를 넣지 않는다.
        agreed = bool(changes.sensitive) and consent.agreed and await _consent(memories) == consent
        plan = MemoryPlan(
            checks_deletions=True,
            remember=changes.remember,
            forget=[] if forgot else [order[i] for i in changes.forget],
            asked=changes.asked,
            sensitive=changes.sensitive if agreed else [],
            consent=consent if agreed else None,
            withheld=0 if agreed else len(changes.sensitive),
        )
        # 지운 뒤 다시 고르면 같은 번호가 다른 기억을 가리킨다. 저장하지 못하면 바꾸지 않는다.
        if save and (plan.remember or plan.sensitive or plan.forget):
            await save(plan, None)
    except (BudgetExceeded, MemoryChanged):
        raise
    except Exception as exc:
        # 저장하지 못해도 답변은 한다. 오류 본문에는 사용자의 말이 들어갈 수 있다.
        logger.warning("기억할 말 고르기 실패 (%s)", type(exc).__name__)
        return None
    return plan


async def apply_plan(
    plan: MemoryPlan,
    run_id: UUID,
    memories: MemoryStore,
    request_id: UUID | None = None,
    said_at: datetime | None = None,
) -> tuple[str, list[str]]:
    """계획대로 지우고 저장한 뒤 안내와 지운 키를 반환한다. 중단된 뒤 다시 불러도 결과가 같다.

    지워졌는지 확인하지 못하면 예외가 난다. 모르는 상태로 답하지 않도록 호출자는 답변을 멈춘다.
    """
    keys = []
    if plan.forget:
        with log_phase("memory_write"):
            if request_id:
                # 일부만 지우고 멈춘 부탁을 다시 받아도 다른 기억을 지우지 않게 먼저 남긴다.
                await memories.start_forgetting(request_id)
            keys = await memories.forget(plan.forget)
    saved, withheld = 0, plan.withheld
    unconfirmed = len(plan.remember) + len(plan.sensitive)
    if plan.remember or plan.sensitive or request_id:
        try:
            with log_phase("memory_write"):
                saved, refused = await memories.remember(
                    run_id, plan.remember, plan.sensitive, plan.consent, request_id, said_at
                )
                withheld += refused
                # 유효한 동의가 있어도 이미 잊은 말은 저장·거절 건수에서 모두 뺀다.
                unconfirmed = 0
        except Exception as exc:
            logger.warning("기억 저장 실패 (%s)", type(exc).__name__)
    if not plan.asked:
        return "", keys
    counts = (len(keys), len(plan.forget) - len(keys), saved, unconfirmed, withheld)
    if not any(counts):
        return NOTHING_NOTE, keys
    done = "".join(line.format(n) for line, n in zip(RESULTS, counts, strict=True) if n)
    return RESULT_NOTE + done, keys
