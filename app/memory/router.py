"""기억과 사용자 선호 관리 API."""

import asyncio
from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_OID, UUID, uuid5

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from app.contracts import Memory, PreferenceAnswer
from app.core.config import ModelRoutes
from app.core.quota import QuotaSubject
from app.core.usage import UsageTracker
from app.runtime.runs import run_capacity

from .conversation import enabled
from .extraction import SECRET, judge, split_day
from .personalization import (
    AnswerChanged,
    PreferenceReason,
    ReasonReceipt,
    UnknownAnswer,
    check_reason,
    reason_receipt,
    remember_answer,
    remember_reason,
    valid_reason,
)
from .store import SENSITIVE, ConsentRequired, MemoryStore, SensitiveConsent

JUDGE_TIMEOUT = 25
DISPLAY_LIMIT = 100
DISPLAY_MAX_BYTES = 1_048_576

# 공용 서버의 프록시는 runs 아래의 경로만 설정을 바꾸지 않고 전달한다.
router = APIRouter(prefix="/runs/memory", tags=["기억"])


class ConsentChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agreed: bool = Field(strict=True, description="본인의 민감정보를 기억하는 데 동의하는지")


class MemoryEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=4000, description="고친 글 전체. 날짜는 빼고 보냄")


class SavedMemory(BaseModel):
    memory_id: UUID
    text: str
    content: str = Field(description="text에서 말한 날짜를 뺀 글. 고칠 때 입력란에 넣음")
    about_user: bool = Field(description="사용자 본인에 관한 내용으로 확인됐는지")
    sensitive: bool = Field(description="동의를 받아 저장한 본인의 민감정보인지")
    expires_at: AwareDatetime | None


class SavedMemories(BaseModel):
    items: list[SavedMemory]


class DisplayMemory(BaseModel):
    text: str
    sensitive: bool
    expires_at: AwareDatetime | None


class DisplayMemories(BaseModel):
    items: list[DisplayMemory]


_DISPLAY_JSON = TypeAdapter(DisplayMemories)


def _memories(request: Request) -> MemoryStore:
    return MemoryStore(request.state.storage.store, request.state.scope)


def _memory_id(key: str) -> UUID:
    """저장 키에는 민감정보 표시가 있어 주소에 그대로 쓰지 않는다."""
    return uuid5(NAMESPACE_OID, key)


def _saved(key: str, memory: Memory) -> SavedMemory:
    return SavedMemory(
        memory_id=_memory_id(key),
        text=memory.text,
        content=split_day(memory.text)[0],
        about_user=memory.about_user,
        sensitive=key.startswith(SENSITIVE),
        expires_at=memory.expires_at,
    )


def request_usage(request: Request) -> UsageTracker:
    """대화와 같은 예산과 키별 사용량에 넣는다."""
    storage, key_id = request.state.storage, getattr(request.state, "usage_key_id", None)
    tracker = UsageTracker()
    tracker.routes = ModelRoutes.load()
    tracker.quotas = storage.quotas
    if key_id is not None:
        tracker.quota_subject = QuotaSubject.key(key_id)
        tracker.meter = storage.usage, key_id
    return tracker


@router.get(
    "",
    summary="내 기억 목록",
    response_model=SavedMemories | DisplayMemories,
    responses={
        406: {"description": "읽기 전용 목록이 1 MiB를 넘습니다."},
        409: {"description": "읽기 전용 목록이 100건을 넘습니다."},
        503: {"description": "기억을 확인하지 못했습니다."},
    },
)
async def list_memories(
    request: Request, view: Literal["full", "display"] = "full"
) -> SavedMemories | Response:
    """유효한 기억을 최근에 저장한 순서로 모두 반환합니다.

    view=display는 글, 민감정보 여부, 만료 시각만 반환합니다. 100건이나 1 MiB를 넘으면 목록을 보내지 않습니다.
    """
    try:
        active = await _memories(request).load_active(at=datetime.now(UTC))
    except Exception:
        raise HTTPException(503, "기억 목록을 불러오지 못했습니다.") from None
    if view == "display":
        if len(active) > DISPLAY_LIMIT:
            raise HTTPException(409, "기억이 많아 한 번에 표시할 수 없습니다.")
        display = DisplayMemories(
            items=[
                DisplayMemory(
                    text=memory.text,
                    sensitive=key.startswith(SENSITIVE),
                    expires_at=memory.expires_at,
                )
                for key, memory in reversed(active.items())
            ]
        )
        # 앱이 읽지 못할 응답은 보내지 않는다. 크기를 확인한 바이트를 그대로 보낸다.
        body = _DISPLAY_JSON.dump_json(display)
        if len(body) > DISPLAY_MAX_BYTES:
            raise HTTPException(406, "기억 목록이 커서 한 번에 표시할 수 없습니다.")
        return Response(body, media_type="application/json")
    return SavedMemories(items=[_saved(key, memory) for key, memory in reversed(active.items())])


# 고정 경로를 /{memory_id}보다 먼저 등록한다.
@router.post(
    "/answers",
    status_code=204,
    summary="오늘의 친해지기 답 저장",
    responses={
        404: {"description": "이 서버에서 기억을 쓰지 않습니다."},
        422: {"description": "질문, 선택지 또는 답한 시각이 올바르지 않습니다."},
        503: {"description": "저장을 확인하지 못했습니다. 같은 답을 다시 요청하세요."},
    },
)
async def save_answer(request: Request, answer: PreferenceAnswer) -> Response:
    """질문마다 가장 늦게 고른 답만 기억합니다. 같은 답을 다시 보내도 한 번만 저장합니다.

    더 늦은 답이 있거나 사용자가 이미 지운 답이면 저장하지 않고 204를 반환합니다.
    """
    if not enabled():
        raise HTTPException(404, "이 서버에서는 기억을 쓰지 않습니다.")
    storage, scope = request.state.storage, request.state.scope
    try:
        changed = await remember_answer(_memories(request), answer, now=datetime.now(UTC))
    except UnknownAnswer:
        raise HTTPException(422, "질문과 고른 답, 답한 시각을 확인하세요.") from None
    except Exception:
        # 새 답을 저장한 뒤 이전 답을 지우다가 실패했을 수도 있다.
        storage.evidence_changed(scope)
        raise HTTPException(503, "답을 저장했는지 확인하지 못했습니다. 다시 요청하세요.") from None
    if changed:
        storage.evidence_changed(scope)
    return Response(status_code=204)


@router.post("/answers/reason", summary="오늘의 친해지기에서 직접 고른 답에 선택 이유 저장")
async def save_reason(request: Request, body: PreferenceReason) -> ReasonReceipt:
    if not enabled():
        raise HTTPException(404, "이 서버에서는 기억을 쓰지 않습니다.")
    text = body.reason.strip()
    if not valid_reason(text):
        raise HTTPException(422, "개인정보 없이 이 답을 고른 이유만 적어 주세요.")

    async def check(reason: str) -> None:
        capacity = run_capacity()
        if capacity.full:
            raise HTTPException(429, "잠시 뒤 다시 저장해 주세요.")
        slot = capacity.reserve()
        try:
            await check_reason(reason, request_usage(request), judge)
        except UnknownAnswer:
            raise
        except Exception:
            raise HTTPException(503, "이유를 확인하지 못해 저장하지 않았습니다.") from None
        finally:
            capacity.release(slot)

    storage, scope = request.state.storage, request.state.scope
    try:
        receipt, changed = await remember_reason(_memories(request), body, check)
    except HTTPException:
        raise
    except AnswerChanged:
        raise HTTPException(409, "선택이 바뀌었거나 이미 다른 이유를 저장했어요.") from None
    except UnknownAnswer:
        raise HTTPException(
            422, "고른 답과 동의를 확인하고 본인의 일반 취향만 적어 주세요."
        ) from None
    except Exception:
        storage.evidence_changed(scope)
        raise HTTPException(503, "이유를 저장했는지 확인하지 못했습니다.") from None
    if changed:
        storage.evidence_changed(scope)
    return receipt


@router.get("/answers/reason/{request_id}", summary="현재 답에 저장한 선택 이유의 접수 확인")
async def read_reason(request: Request, request_id: UUID) -> ReasonReceipt:
    if not enabled():
        raise HTTPException(404, "이 서버에서는 기억을 쓰지 않습니다.")
    try:
        return await reason_receipt(_memories(request), request_id)
    except AnswerChanged:
        raise HTTPException(404, "현재 답에 저장한 이유가 없습니다.") from None
    except Exception:
        raise HTTPException(503, "저장 여부를 확인하지 못했습니다.") from None


@router.get(
    "/sensitive-consent",
    summary="내 민감정보 기억 동의 조회",
    response_model_exclude={"decision_id"},
    responses={503: {"description": "동의 여부를 확인하지 못했습니다."}},
)
async def read_consent(request: Request) -> SensitiveConsent:
    """decided_at이 null이면 아직 고르지 않은 것이며 동의하지 않은 것으로 처리합니다."""
    try:
        return await _memories(request).consent()
    except Exception:
        raise HTTPException(503, "민감정보 기억 동의를 확인하지 못했습니다.") from None


@router.put(
    "/sensitive-consent",
    summary="내 민감정보 기억 동의 또는 철회",
    response_model_exclude={"decision_id"},
    responses={503: {"description": "저장이나 삭제를 확인하지 못했습니다. 다시 요청하세요."}},
)
async def decide_consent(request: Request, choice: ConsentChoice) -> SensitiveConsent:
    """목적, 항목, 보관 기간, 거부할 권리와 불이익을 약관과 분리해 알린 뒤에만 동의를 보냅니다.

    동의하지 않으면 이미 기억한 본인의 민감정보도 지우며 되돌릴 수 없습니다.
    """
    try:
        return await _memories(request).decide_consent(choice.agreed, at=datetime.now(UTC))
    except Exception:
        raise HTTPException(
            503, "민감정보 기억 동의를 바꾸지 못했습니다. 다시 요청하세요."
        ) from None


# 고정 경로인 sensitive-consent가 먼저 맞도록 뒤에 둔다.
@router.put(
    "/{memory_id}",
    summary="내 기억 한 건 고치기",
    responses={
        404: {"description": "기억이 없거나 이미 고쳤거나 지웠거나 기간이 끝났습니다."},
        409: {"description": "민감정보 기억에 동의하지 않았거나 서버의 기억이 꺼져 있습니다."},
        422: {"description": "글이 비었거나 너무 길거나 비밀번호 같은 값이 들어 있습니다."},
        429: {"description": "실행 중인 요청이 많습니다."},
        503: {"description": "민감정보인지 판단하지 못했거나 저장을 확인하지 못했습니다."},
    },
)
async def edit_memory(request: Request, memory_id: UUID, edit: MemoryEdit) -> SavedMemory:
    """기존 글은 바로 지우며 되돌릴 수 없습니다. 고친 기억의 memory_id는 달라집니다."""
    if not enabled():
        raise HTTPException(409, "이 서버는 지금 새로 기억하지 않아 고칠 수 없습니다.")
    memories = _memories(request)
    try:
        active = await memories.load_active(at=datetime.now(UTC))
        # 판단하는 동안 한 동의를 이 글에 적용하지 않도록 먼저 읽는다.
        consent = await memories.consent()
    except Exception:
        raise HTTPException(503, "기억을 확인하지 못해 고치지 않았습니다.") from None
    key = next((key for key in active if _memory_id(key) == memory_id), None)
    if key is None:
        raise HTTPException(404, "기억이 없거나 기간이 끝났습니다.")
    old = active[key]
    content, day = split_day(old.text)
    if edit.text == content:
        return _saved(key, old)
    if SECRET.search(edit.text):
        raise HTTPException(
            422, "비밀번호, 인증번호, 카드 번호 같은 값은 기억할 수 없어 고치지 않았습니다."
        )
    # 모델을 부르므로 대화와 같은 동시 실행 한도를 쓴다. 확인과 예약 사이에는 양보하지 않는다.
    capacity = run_capacity()
    if capacity.full:
        raise HTTPException(
            429, "실행 중인 요청이 많아 고치지 않았습니다. 잠시 뒤 다시 저장해 주세요."
        )
    slot = capacity.reserve()
    try:
        async with asyncio.timeout(JUDGE_TIMEOUT):
            found = await judge(edit.text, request_usage(request))
    except Exception:
        # 모델 오류에는 사용자의 글이 들어 있을 수 있다.
        raise HTTPException(
            503, "민감정보인지 판단하지 못해 고치지 않았습니다. 잠시 뒤 다시 저장해 주세요."
        ) from None
    finally:
        capacity.release(slot)
    # 직접 고친 글에는 원래 선택 이유의 접수증을 제시하지 않는다. 다음 선택의 교체 기준은 유지한다.
    source = old.source
    if source.startswith("balance_game_preference:"):
        source = source.partition("#reason=")[0]
    memory = old.model_copy(
        update={"text": edit.text + day, "about_user": found.about_user, "source": source}
    )
    try:
        new = await memories.replace(key, memory, sensitive=found.sensitive, consent=consent)
    except ConsentRequired:
        raise HTTPException(
            409,
            "건강, 종교 같은 본인의 민감정보로 보여 고치지 않았습니다. "
            "민감정보 기억에 동의한 뒤 다시 저장해 주세요.",
        ) from None
    except Exception:
        raise HTTPException(
            503, "고쳤는지 확인하지 못했습니다. 목록을 다시 불러와 확인해 주세요."
        ) from None
    if new is None:
        raise HTTPException(404, "기억이 없거나 기간이 끝났습니다.")
    request.state.storage.evidence_changed(request.state.scope)
    return _saved(new, memory)


@router.delete(
    "/{memory_id}",
    status_code=204,
    summary="내 기억 한 건 삭제",
    responses={
        404: {"description": "기억이 없거나 이미 지웠거나 기간이 끝났습니다."},
        503: {"description": "삭제를 확인하지 못했습니다. 다시 요청하세요."},
    },
)
async def delete_memory(request: Request, memory_id: UUID) -> Response:
    """되돌릴 수 없습니다."""
    memories = _memories(request)
    try:
        active = await memories.load_active(at=datetime.now(UTC))
        key = next((key for key in active if _memory_id(key) == memory_id), None)
        deleted = key is not None and await memories.forget([key])
    except Exception:
        raise HTTPException(503, "기억을 지웠는지 확인하지 못했습니다.") from None
    if key is None:
        raise HTTPException(404, "기억이 없거나 기간이 끝났습니다.")
    if not deleted:
        raise HTTPException(503, "기억을 지웠는지 확인하지 못했습니다.")
    request.state.storage.evidence_changed(request.state.scope)
    return Response(status_code=204)
