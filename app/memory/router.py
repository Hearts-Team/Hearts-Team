"""기억과 사용자 선호 관리 API."""

from datetime import UTC, datetime
from uuid import NAMESPACE_OID, UUID, uuid5

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.contracts import PreferenceAnswer

from .conversation import enabled
from .personalization import UnknownAnswer, remember_answer
from .store import SENSITIVE, MemoryStore, SensitiveConsent

# 공용 서버의 프록시는 runs 아래의 경로만 설정을 바꾸지 않고 전달한다.
router = APIRouter(prefix="/runs/memory", tags=["기억"])


class ConsentChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agreed: bool = Field(strict=True, description="본인의 민감정보를 기억하는 데 동의하는지")


class SavedMemory(BaseModel):
    memory_id: UUID
    text: str
    about_user: bool = Field(description="사용자 본인에 관한 내용으로 확인됐는지")
    sensitive: bool = Field(description="동의를 받아 저장한 본인의 민감정보인지")
    expires_at: AwareDatetime | None


class SavedMemories(BaseModel):
    items: list[SavedMemory]


def _memories(request: Request) -> MemoryStore:
    return MemoryStore(request.state.storage.store, request.state.scope)


def _memory_id(key: str) -> UUID:
    """저장 키에는 민감정보 표시가 있어 주소에 그대로 쓰지 않는다."""
    return uuid5(NAMESPACE_OID, key)


@router.get(
    "",
    summary="내 기억 목록",
    responses={503: {"description": "기억을 확인하지 못했습니다."}},
)
async def list_memories(request: Request) -> SavedMemories:
    """유효한 기억을 최근에 저장한 순서로 모두 반환합니다."""
    try:
        active = await _memories(request).load_active(at=datetime.now(UTC))
    except Exception:
        raise HTTPException(503, "기억 목록을 불러오지 못했습니다.") from None
    return SavedMemories(
        items=[
            SavedMemory(
                memory_id=_memory_id(key),
                text=memory.text,
                about_user=memory.about_user,
                sensitive=key.startswith(SENSITIVE),
                expires_at=memory.expires_at,
            )
            for key, memory in reversed(active.items())
        ]
    )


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
