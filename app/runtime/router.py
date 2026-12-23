"""개발용 단일 프로세스의 Agent 실행 API."""

import asyncio
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.interaction.computer_use import transport
from app.interaction.voice import VoiceCharacter

from .runs import Mode, Run, RunView

MAX_RUNS = 50
MAX_ACTIVE = 4
NOT_FOUND = {404: {"description": "실행 기록이 없거나 만료되었습니다."}}


@asynccontextmanager
async def lifespan(app: FastAPI):
    runs: dict[UUID, Run] = {}
    server = await transport.start_egress(transport.SOCKET_DIR) if transport.enabled() else None
    try:
        yield {"runs": runs}
    finally:
        if server:
            server.close()
            await server.wait_closed()
        await asyncio.gather(*(run.cancel() for run in runs.values() if not run.worker.done()))


router = APIRouter(prefix="/runs", tags=["Agent Loop"])


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=4000)
    mode: Mode = "bedrock"
    voice: bool = Field(
        default=False,
        strict=True,
        description="최종 답변을 문장별로 전송합니다. Bedrock 모드에서는 Eleven v4 음성도 전송합니다.",
    )
    voice_character: VoiceCharacter = Field(
        default="woman",
        description="음성 출력에 사용할 캐릭터입니다. voice가 false이면 합성하지 않습니다.",
    )


def get_run(request: Request, run_id: UUID) -> Run:
    run = request.state.runs.get(run_id)
    if run is None or run.task.scope != request.state.scope:
        raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    return run


CurrentRun = Annotated[Run, Depends(get_run)]


@router.post(
    "",
    status_code=202,
    summary="Agent Loop 실행",
    responses={429: {"description": "동시 실행 한도 초과"}},
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "example": {"message": "화요일 팀 회의는 몇 시야?", "mode": "mock"}
                }
            }
        }
    },
)
async def start_run(body: StartRun, request: Request) -> RunView:
    runs: dict[UUID, Run] = request.state.runs
    if sum(run.result is None for run in runs.values()) >= MAX_ACTIVE:
        raise HTTPException(429, "실행 중인 요청이 많습니다. 잠시 후 다시 시도하세요.")
    if len(runs) >= MAX_RUNS:
        oldest = next(key for key, run in runs.items() if run.result is not None)
        del runs[oldest]
    run = Run(
        body.message,
        body.mode,
        request.state.scope,
        voice=body.voice,
        voice_character=body.voice_character,
        phone=getattr(request.app.state, "phone", None),
    )
    runs[run.id] = run
    return run.view()


@router.get("/{run_id}", summary="실행 결과 조회", responses=NOT_FOUND)
async def get_status(run: CurrentRun, after: int | None = None) -> RunView:
    return run.view(after)


@router.get(
    "/{run_id}/events",
    summary="실행 이벤트 구독 · SSE",
    response_class=StreamingResponse,
    responses={
        **NOT_FOUND,
        400: {"description": "Last-Event-ID가 실행 이벤트 범위를 벗어났습니다."},
        200: {
            "description": (
                "실행 이벤트와 최종 result를 전송합니다. 발신 승인 대기 시 phone_approval을, "
                "voice 요청 시 sentence, audio, audio_end, audio_error를 추가로 전송합니다."
            ),
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
    },
)
async def events(run: CurrentRun, last_event_id: Annotated[int, Header(ge=0)] = 0):
    if last_event_id > len(run.events):
        raise HTTPException(400, "실행 이벤트 범위를 벗어났습니다.")
    return StreamingResponse(
        run.stream(last_event_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/{run_id}/cancel", summary="실행 취소", responses=NOT_FOUND)
async def cancel_run(run: CurrentRun) -> RunView:
    await run.cancel()
    return run.view()
