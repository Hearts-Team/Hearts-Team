"""기억으로 만든 제안의 조회, 수락, 거절 API."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, Field

from app.memory import conversation
from app.memory.router import _memory_id
from app.runtime.router import StartRun, accepted_view, begin_run, get_run
from app.runtime.runs import RunView

from .memory_proposals import Item, MemoryProposals, ProposalClosed, ProposalNotFound

# 공용 서버의 프록시는 runs 아래의 경로만 설정을 바꾸지 않고 전달한다.
router = APIRouter(prefix="/runs/proposals", tags=["기억 기반 제안"])


class MemoryProposal(BaseModel):
    proposal_id: UUID
    message: str = Field(description="사용자에게 보여 줄 제안")
    request: str = Field(description="수락하면 그대로 실행할 부탁")
    created_at: AwareDatetime
    expires_at: AwareDatetime
    memory_ids: list[UUID] = Field(
        description="근거로 쓴 기억. GET /runs/memory의 memory_id와 같습니다."
    )


class MemoryProposalPage(BaseModel):
    retry_after_seconds: int | None = Field(
        default=None, exclude_if=lambda v: v is None, description="새 근거를 확인할 때까지 남은 초"
    )
    checking: bool = Field(
        description="새로 제안할 일을 확인하고 있는지. 확인 중이거나 재조회 시간이 있으면 다시 조회하세요."
    )
    items: list[MemoryProposal] = Field(description="유효한 제안. 오래된 것부터 최대 3개입니다.")


async def _service(request: Request) -> MemoryProposals:
    if not conversation.enabled():
        raise HTTPException(404, "이 서버에서는 기억으로 제안하지 않습니다.")
    return request.state.memory_proposals


Service = Annotated[MemoryProposals, Depends(_service)]


def _shown(item: Item) -> MemoryProposal:
    return MemoryProposal(
        proposal_id=item.proposal_id,
        message=item.draft.message,
        request=item.draft.request,
        created_at=item.draft.created_at,
        expires_at=item.draft.expires_at,
        memory_ids=[_memory_id(key) for key in item.draft.memories],
    )


@router.get(
    "",
    summary="기억으로 만든 제안 조회",
    responses={
        404: {"description": "이 서버에서 기억을 쓰지 않습니다."},
        503: {"description": "제안이나 근거를 확인하지 못했습니다."},
    },
)
async def list_proposals(request: Request, service: Service) -> MemoryProposalPage:
    """유효한 제안을 바로 반환합니다. 기억, 일정 또는 날짜가 바뀌었으면 새 제안을 따로 확인합니다."""
    try:
        found, retry = await service.page(
            request.state.scope,
            usage_key_id=getattr(request.state, "usage_key_id", None),
            log_key_id=getattr(request.state, "log_key_id", None),
        )
    except Exception:
        raise HTTPException(503, "제안을 확인하지 못했습니다.") from None
    return MemoryProposalPage(
        retry_after_seconds=retry,
        checking=found.checking,
        items=[_shown(item) for item in found.items],
    )


@router.post(
    "/{proposal_id}/accept",
    status_code=202,
    summary="제안을 수락하고 실행",
    responses={
        404: {"description": "제안이 없거나 수락한 실행의 기록이 만료되었습니다."},
        409: {"description": "거절했거나 만료됐거나 근거가 바뀐 제안입니다."},
        429: {"description": "동시 실행 한도 초과. 제안은 그대로 남습니다."},
        503: {"description": "근거나 실행 접수를 확인하지 못했습니다. 다시 요청하세요."},
    },
)
async def accept_proposal(request: Request, service: Service, proposal_id: UUID) -> RunView:
    """같은 제안을 다시 수락해도 처음 시작한 실행을 반환합니다. 전화는 별도의 승인을 받습니다."""

    async def start(message: str) -> UUID:
        body = StartRun(message=message, request_id=proposal_id)
        return (await begin_run(body, request, learn=False)).run_id

    try:
        run_id = await service.accept(request.state.scope, proposal_id, start)
    except HTTPException:
        raise
    except ProposalNotFound:
        raise HTTPException(404, "제안이 없습니다.") from None
    except ProposalClosed:
        raise HTTPException(409, "이미 닫았거나 근거가 바뀐 제안입니다.") from None
    except Exception:
        raise HTTPException(503, "제안을 수락했는지 확인하지 못했습니다.") from None
    return await accepted_view(await get_run(request, run_id))


@router.post(
    "/{proposal_id}/dismiss",
    status_code=204,
    summary="제안 거절",
    responses={
        404: {"description": "제안이 없습니다."},
        503: {"description": "거절을 저장했는지 확인하지 못했습니다. 다시 요청하세요."},
    },
)
async def dismiss_proposal(request: Request, service: Service, proposal_id: UUID) -> Response:
    """같은 근거로 다시 제안하지 않습니다. 이미 닫은 제안에 다시 보내도 204입니다."""
    try:
        await service.dismiss(request.state.scope, proposal_id)
    except ProposalNotFound:
        raise HTTPException(404, "제안이 없습니다.") from None
    except Exception:
        raise HTTPException(503, "제안을 거절했는지 확인하지 못했습니다.") from None
    return Response(status_code=204)
