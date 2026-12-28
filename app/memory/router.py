"""기억과 사용자 선호 관리 API."""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .store import MemoryStore, SensitiveConsent

# 공용 서버의 프록시는 runs 아래의 경로만 설정을 바꾸지 않고 전달한다.
router = APIRouter(prefix="/runs/memory", tags=["기억"])


class ConsentChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agreed: bool = Field(strict=True, description="본인의 민감정보를 기억하는 데 동의하는지")


def _memories(request: Request) -> MemoryStore:
    return MemoryStore(request.state.storage.store, request.state.scope)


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
