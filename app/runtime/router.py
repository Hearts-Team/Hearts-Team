"""개발용 단일 프로세스의 Agent 실행 API."""

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import StreamingResponse
from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.contracts import (
    ApprovalStatus,
    BookingApproval,
    BookingApprovalView,
    BookingDecision,
    ClarificationAnswer,
    LocationReply,
    ProposalCheck,
    Scope,
)
from app.contracts.files import MAX_FILES, FileProblem
from app.contracts.mobile_use import (
    MobileOffer,
    MobileReply,
    MobileRoute,
    MobileSteer,
    MobileTurn,
    RouteRequest,
    SteerReply,
)
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem
from app.contracts.shopping import ShoppingAction, ShoppingTurn
from app.core.config import (
    BedrockConfig,
    GatewayPolicy,
    ModelRoutes,
    bedrock_preset,
    default_mode,
    openai_api_key,
)
from app.core.key_usage import today
from app.core.metrics import RETENTION_DAYS
from app.core.metrics_report import MetricsReport, build
from app.core.quota import QuotaManager, QuotaSettings, QuotaSubject
from app.core.usage import UsageTracker
from app.integration.files import files_for
from app.integration.venues import (
    Book,
    CalendarPlan,
    Changed,
    FixtureRequest,
    LedgerView,
    Link,
    ResumeView,
)
from app.interaction import mobile_route, shopping
from app.interaction.computer_use import transport
from app.interaction.voice import VoiceCharacter
from app.memory import conversation
from app.memory.conversation import own_words

from . import mobile
from .activity import ActivityPage
from .check_decision import DecisionBusy, InvalidChoice
from .check_openapi import (
    BOOKING_HEADER,
    BOOKING_HEADERS,
    BOOKING_VERSION,
    DECISION_EXAMPLES,
    DECISION_RESPONSE,
    PENDING_EXAMPLE,
    STATUS_RESPONSE,
)
from .check_requests import CheckRequests
from .check_state import ClosedCheck
from .check_store import CheckConflict
from .checkpoint import (
    RUNS,
    decode_run_entry,
    memory_storage,
    open_storage,
    queue_identity,
    runtime_owner,
)
from .dashboard import DashboardFilter, Review, aggregate, review_record
from .file_tools import NO_TEXT
from .kat_phone import KatLines
from .queue.commands import Rejected
from .queue.receipts import Intake, Status
from .queued_turn import QueueFull, QueueUnavailable, TurnQueue, first_turn_key
from .read_intake import ReadAdmission, is_read_key
from .run_records import RecordConsent, RecordFilter, RunRecords
from .runs import AnswerSaveError, Mode, Run, RunView, restore_runs, run_capacity

MAX_RUNS = 50
MOBILE_DECISION_SECONDS = 25
NOT_FOUND = {404: {"description": "실행 기록이 없거나 만료되었습니다."}}
ANSWER_UNCONFIRMED = "답변 저장을 확인하지 못했습니다. 실행 상태를 다시 조회하세요."
RETENTION_UNCONFIRMED = "실행 보관 기한을 확인하지 못했습니다."
# 짧은 기간을 골라도 그 전과 비교해 달라진 점을 찾는다.
BASELINE_DAYS = 30


@asynccontextmanager
async def lifespan(app: FastAPI):
    default_mode()  # 잘못된 모델 선택은 실행을 복원하거나 요청을 받기 전에 알린다.
    ModelRoutes.load()
    QuotaSettings.load()
    phone = getattr(app.state, "phone", None)
    async with (
        runtime_owner() as owner,
        open_storage() as storage,
        storage.metrics.collecting(),
        AsyncExitStack() as stack,
    ):
        storage = replace(
            storage,
            shared=getattr(app.state, "shared", False),
            quotas=QuotaManager(person_of=getattr(app.state, "person_of", None)),
        )
        if phone:
            await phone.restore(storage.store)
            if storage.turns:
                await stack.enter_async_context(KatLines(storage.turns, phone))
        server = await transport.start_egress(transport.SOCKET_DIR) if transport.enabled() else None
        providers = getattr(app.state, "check_providers", None)
        booking = None
        if open_booking := getattr(app.state, "open_booking", None):
            booking = await stack.enter_async_context(open_booking(storage, phone))
            if booking:
                providers = booking.providers
        checks = CheckRequests(storage, providers, require_room) if providers is not None else None
        cluster = getattr(app.state, "cluster", None)
        if cluster:
            cluster.bind(owner, storage.turns)
        runs = await restore_runs(storage, phone, checks=checks)
        try:
            if checks:
                checks.start()
            async with (
                cluster.running() if cluster else nullcontext(),
                booking.delivering(checks) if booking else nullcontext(),
            ):
                yield {"runs": runs, "storage": storage, "checks": checks, "booking": booking}
        finally:
            if checks:
                await checks.close()
            if server:
                server.close()
                await server.wait_closed()
            await asyncio.gather(*(run.suspend() for run in runs.values()))
            if phone:
                await phone.drain()
            await asyncio.to_thread(storage.usage.close)


router = APIRouter(prefix="/runs", tags=["Agent Loop"])
dashboard_router = APIRouter(prefix="/runs", include_in_schema=False)
check_router = APIRouter(tags=["Agent Loop"])
mobile_router = APIRouter(prefix="/runs", tags=["Mobile Use"])


def booking_v2(
    request: Request,
    response: Response,
    version: Annotated[
        str | None, Header(alias=BOOKING_HEADER, description=BOOKING_VERSION, examples=["2"])
    ] = None,
) -> bool:
    # 형식 협상은 권한이나 결정으로 쓰지 않는다. 중복 헤더는 지원 의사로 해석하지 않는다.
    if (
        getattr(request.state, "checks", None)
        and version == "2"
        and len(request.headers.getlist(BOOKING_HEADER)) == 1
    ):
        response.headers[BOOKING_HEADER] = "2"
        return True
    return False


BookingV2 = Annotated[bool, Depends(booking_v2)]


@check_router.get(
    "/pending",
    summary="현재 소유자의 예약 승인 대기 조회",
    responses={
        200: {
            "description": (
                "버전 2에서는 BookingApprovalView 목록을 반환합니다. 기존 형식에서는 "
                "두 선택과 한 마감으로 표시할 수 있는 최초 BookingApproval만 반환합니다."
            ),
            "headers": BOOKING_HEADERS,
            "content": {"application/json": {"example": PENDING_EXAMPLE}},
        },
        503: {"description": "승인 대기나 현재 조건을 확인하지 못했습니다. 다시 조회하세요."},
    },
)
async def pending(
    request: Request, v2: BookingV2
) -> list[BookingApprovalView] | list[BookingApproval]:
    checks = getattr(request.state, "checks", None)
    if not checks:
        raise HTTPException(503, "제안 확인 저장소를 확인할 수 없습니다.")
    try:
        if v2:
            return await checks.pending_views(request.state.scope)
        return await checks.pending(request.state.scope)
    except Exception:
        raise HTTPException(503, "승인 대기를 확인하지 못했습니다. 다시 조회하세요.") from None


async def completed_checks(request: Request) -> list[ClosedCheck]:
    """종료하면 실행 목록에서 빠진다. 소유자의 보관 중인 종료 기록만 읽는다."""
    checks, scope = request.state.checks, request.state.scope
    # 원문 대화와 다른 소유자의 실행은 가져오지 않고, 읽기로 TTL을 연장하지 않는다.
    try:
        async with checks.storage.store.conn.connection() as db:
            cursor = await db.execute(
                "SELECT key, value, updated_at FROM store WHERE prefix=%s "
                "AND value->'closed_check'->'scope'=%s AND expires_at > now() "
                "ORDER BY updated_at DESC, key",
                (RUNS[0], Jsonb(scope.model_dump(mode="json"))),
            )
            rows = await cursor.fetchall()
    except (DatabaseError, TimeoutError):
        raise HTTPException(503, "저장한 문의 결과를 확인하지 못했어요.") from None
    results = []
    for row in rows:
        try:
            if UUID(row["key"]) in checks.ledger.quarantined:
                continue
            closed = decode_run_entry(row["key"], row["value"], row["updated_at"])
        except ValueError:
            raise HTTPException(503, "저장한 문의 결과를 대조하지 못했어요.") from None
        if (
            isinstance(closed, ClosedCheck)
            and closed.scope == scope
            and closed.result
            and closed.expires_at
            and closed.expires_at > checks.providers.now()
        ):
            results.append(closed)
    return results


class CheckAccepted(BaseModel):
    run_id: UUID


@check_router.post(
    "/proposals/{proposal_id}/check",
    status_code=202,
    summary="제안 처리 가능 여부 확인",
    description=(
        "전화나 일정 변경 없이 조회합니다. 재전송 때 같은 request_id를 사용하세요. "
        "최초 접수에서 버전 2를 지원하지 않으면 별도 마감이나 소요 시간 등 "
        "기존 형식에 표시할 수 없는 승인을 열지 않습니다."
    ),
    responses={
        202: {"description": "접수한 실행의 run_id를 반환합니다.", "headers": BOOKING_HEADERS},
        404: {"description": "제안이 없거나 접근할 수 없습니다."},
        409: {"description": "유효하지 않거나 이미 처리한 제안 또는 다른 제안에 쓴 요청 ID"},
        429: {"description": "동시 실행 또는 보관 가능한 대기 수 초과"},
        503: {"description": "실행부 준비, 제안 근거 또는 접수 저장 상태를 확인하지 못했습니다."},
    },
)
async def check_proposal(
    proposal_id: UUID, body: ProposalCheck, request: Request, v2: BookingV2
) -> CheckAccepted:
    checks = getattr(request.state, "checks", None)
    if checks is None:
        raise HTTPException(503, "제안 확인 저장소를 확인할 수 없습니다.")
    try:
        run_id = await checks.check_proposal(
            request.state.scope,
            proposal_id,
            body,
            supports_v2=v2,
            log_key_id=getattr(request.state, "log_key_id", None),
            usage_key_id=getattr(request.state, "usage_key_id", None),
        )
    except HTTPException:
        raise
    except (StaleProblem, CheckConflict):
        raise HTTPException(409, "이미 처리했거나 유효하지 않은 제안 또는 요청입니다.") from None
    except ResourceReadError as exc:
        if exc.code in ("not_found", "revoked"):
            raise HTTPException(404, "제안이 없습니다.") from None
        raise HTTPException(503, "제안의 근거 또는 접수 상태를 확인하지 못했습니다.") from None
    except Exception:
        raise HTTPException(503, "제안 접수를 확인하지 못했습니다.") from None
    return CheckAccepted(run_id=run_id)


class RequestLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=4000)
    mobile: MobileOffer | None = Field(
        default=None,
        description="모바일 탐색에만 사용합니다. request_id와 X-Mobile-Token이 필요합니다.",
    )
    files: list[UUID] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_FILES,
        description="먼저 올린 파일의 file_id입니다. 중복 없이 보냅니다. "
        "OpenAI 모드의 텍스트 실행에서만 사용할 수 있습니다.",
    )
    request_id: UUID | None = Field(
        default=None,
        description="같은 요청을 다시 보낼 때만 재사용하는 UUID입니다. 실행 기록이 남아 있는 동안 유효합니다.",
    )
    previous_run_id: UUID | None = Field(
        default=None,
        description="사용자가 바로 앞의 답에 이어 말할 때 그 실행의 run_id입니다. "
        "끝난 지 30분이 지났거나 이어 갈 수 없는 실행이면 오류 없이 새 대화로 시작합니다.",
    )
    location: bool = Field(
        default=False,
        strict=True,
        description="사용자가 이 기기에서 현재 위치 사용을 허용했으면 true입니다. 좌표는 넣지 않습니다. "
        "필요할 때만 location_request로 요청합니다.",
    )
    can_show_map: bool = Field(
        default=False,
        strict=True,
        description="앱이 결과의 nearby_map을 지도로 그릴 수 있으면 true입니다. "
        "보내지 않으면 장소를 글과 링크로만 안내합니다.",
    )
    mode: Mode = Field(
        default_factory=default_mode,
        description="생략하면 서버 설정을 따릅니다. GET /config에서 default_mode를 확인하세요.",
    )
    voice: bool = Field(
        default=False,
        strict=True,
        description="최종 답변을 문장별로 전송합니다. OpenAI와 Bedrock 모드에서는 Eleven v4 음성도 전송합니다.",
    )
    voice_character: VoiceCharacter = Field(
        default="woman",
        description="음성 출력에 사용할 캐릭터입니다. voice가 false이면 합성하지 않습니다.",
    )

    @model_validator(mode="after")
    def unique_files(self) -> Self:
        if self.files and len(set(self.files)) != len(self.files):
            raise ValueError("같은 파일을 두 번 첨부할 수 없습니다.")
        return self


class DecideRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: UUID = Field(description="사용자가 확인한 승인안의 ID")
    approve: bool = Field(strict=True)
    edits: dict[str, str] | None = Field(default=None, description="승인할 때 수정할 도구 인자")


class InputIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class RunInputError(BaseModel):
    detail: str | list[InputIssue] = Field(
        description="요청 형식 오류는 오류 목록, 질문이나 승인안에 맞지 않는 값은 문자열입니다."
    )


ANSWER_EXAMPLES = {
    "single_choice": {
        "summary": "선택형 · 현재 질문의 선택지 ID 사용",
        "value": {"question_id": "00000000-0000-4000-8000-000000000001", "option_id": "opt_1"},
    },
    "text": {
        "summary": "직접 입력형",
        "value": {"question_id": "00000000-0000-4000-8000-000000000002", "text": "화요일"},
    },
}


def check_capacity() -> None:
    if run_capacity().full:
        raise HTTPException(
            429,
            "실행 중인 요청이 많습니다. 잠시 후 다시 시도하세요.",
            headers={"X-Error-Code": "AGENT_BUSY"},
        )


def require_room(runs: dict[UUID, Run], pending: int) -> None:
    check_capacity()
    while len(runs) + pending >= MAX_RUNS:
        oldest = next(
            (key for key, run in runs.items() if run.result is not None or run.expired), None
        )
        if oldest is None:
            raise HTTPException(429, "응답을 기다리는 요청이 많습니다. 먼저 처리해 주세요.")
        del runs[oldest]


async def _read_run(
    request: Request, run_id: UUID, *, cancelling: bool, deciding: bool = False
) -> Run:
    run = request.state.runs.get(run_id)
    checks = getattr(request.state, "checks", None)
    scope = request.state.scope
    if run is not None and (run.task.scope != scope or (run.expired and not run.checks)):
        raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    if (
        run is not None
        and (run.chat_only or run.phone_route == "14-8-2-kat")
        and run.usage_key_id != getattr(request.state, "usage_key_id", None)
    ):
        raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    if run is not None and run.mobile is not None:
        if not run.mobile.authorized(request) or run.usage_key_id != getattr(
            request.state, "usage_key_id", None
        ):
            raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    # 종료 후에는 저장된 최소 기록을 사용한다. 진행 중이면 조회 장애 중에도 먼저 중단한다.
    if checks and (run is None or run.checks is not None):
        if cancelling and run is not None and not run.expired and run.result is None:
            return run
        try:
            run = await checks.read_run(scope, run_id, deciding=deciding)
        except Exception:
            raise HTTPException(503, RETENTION_UNCONFIRMED) from None
    if run is None:
        raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    return run


async def owned_run(request: Request, run_id: UUID) -> Run:
    return await _read_run(request, run_id, cancelling=True)


async def get_run(request: Request, run_id: UUID) -> Run:
    run = await _read_run(request, run_id, cancelling=False)
    if run.checks is not None:
        return run
    if run.waiting or not run.active:
        valid = await run.retained()
        if valid is False:
            raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
        if valid is None:
            raise HTTPException(503, RETENTION_UNCONFIRMED)
    return run


async def conversation_run(request: Request, run_id: UUID) -> Run:
    run = await get_run(request, run_id)
    if run.mobile is not None:
        raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    return run


async def decision_run(request: Request, run_id: UUID) -> Run:
    run = request.state.runs.get(run_id)
    if run is not None and run.checks is None:
        return await conversation_run(request, run_id)
    return await _read_run(request, run_id, cancelling=False, deciding=True)


CurrentRun = Annotated[Run, Depends(get_run)]
ConversationRun = Annotated[Run, Depends(conversation_run)]


@router.post(
    "/status",
    summary="생성 요청의 접수 여부 조회",
    response_model_exclude_none=True,
    responses={403: {"description": "현재 접수 기록을 확인할 권한이 없습니다."}},
)
async def request_status(body: RequestLookup, request: Request) -> Status:
    """서버가 발급한 요청 ID만 조회합니다. 확인 불가는 미접수나 재실행 허가를 뜻하지 않습니다."""
    if request.query_params:
        raise HTTPException(422, "요청 형식을 확인하세요.")
    if is_read_key(body.request_id) and request.url.path != "/runs/status":
        return Status(state="unknown_outcome")
    return await _lookup_request_status(body.request_id, request)


async def _lookup_request_status(request_id: UUID, request: Request) -> Status:
    # 과거 실행의 request_id는 접수 근거가 아니다. 기존 Run을 열거나 다시 생성하지 않는다.
    intake = getattr(request.app.state, "runtime_intake", None)
    try:
        if is_read_key(request_id):
            turns = request.state.storage.turns
            if turns is None:
                return Status(state="unknown_outcome")
            return await turns.reads.status(
                request_id,
                request.state.scope,
                getattr(request.state, "usage_key_id", None),
                request.state.runs,
            )
        if isinstance(intake, Intake):
            return await intake.request_status(request.state.scope, request_id)
        return Status(state="unknown_outcome")
    except Rejected as error:
        if error.status == 403:
            raise HTTPException(403, "요청의 접수 여부를 확인할 권한이 없습니다.") from None
        return Status(state="unknown_outcome")
    except (DatabaseError, TimeoutError, ValidationError):
        return Status(state="unknown_outcome")


@router.post(
    "",
    status_code=202,
    summary="Agent Loop 실행",
    responses={
        404: {
            "description": "같은 request_id로 접수한 실행이 만료되었거나 첨부한 파일이 없습니다."
        },
        409: {"description": "다른 요청에 사용한 request_id"},
        429: {"description": "동시 실행 한도 초과"},
        503: {"description": "최초 저장 또는 재요청한 실행의 상태를 확인하지 못했습니다."},
    },
    openapi_extra={
        "requestBody": {
            "content": {"application/json": {"example": {"message": "오늘 내 일정을 알려줘."}}}
        }
    },
)
async def start_run(body: StartRun, request: Request) -> RunView:
    if body.model_fields_set == {"message", "mode"} and body.mode != "mock":
        from .chat_transport import text_request

        if reply := await text_request(request, body):
            return reply
    # 일반 채팅에도 앱이 지도 표시 가능 여부와 위치 사용 허용 여부를 보낸다.
    # 좌표는 실행 중 별도 요청으로만 받는다. 음성·파일·기기 작업 등은 기존 경로를 유지한다.
    android_chat = (
        getattr(request.state, "mobile_api", False)
        and request.headers.getlist("x-hearts-platform") == ["android"]
        and body.request_id is not None
        and body.model_fields_set
        <= {"message", "request_id", "previous_run_id", "can_show_map", "location"}
    )
    return await begin_run(body, request, android_chat=android_chat)


class StartRead(BaseModel):
    """Playground 전용. 파일·음성·앱 작업·이전 대화는 이 경로에 받지 않는다."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=4000)
    mode: Mode
    request_id: UUID


async def start_read(body: StartRead, request: Request) -> RunView:
    return await begin_run(StartRun(**body.model_dump()), request, learn=False, read_loop=True)


class StartTools(StartRead):
    """공개 문서와 본인 일정 전용. 가상 조회는 기존 요청으로만 받는다."""

    mode: Literal["openai", "bedrock"]
    agent_loop: Literal["7c-tools"]
    llm_gateway: GatewayPolicy | None = None


async def start_tools(body: StartTools, request: Request) -> RunView:
    if body.llm_gateway is not None and body.mode != "openai":
        raise HTTPException(422, "Gateway 선택에는 OpenAI가 필요합니다.")
    return await begin_run(
        StartRun(message=body.message, mode=body.mode, request_id=body.request_id),
        request,
        learn=False,
        read_loop=True,
        real_tools=True,
        llm_gateway=body.llm_gateway,
    )


class StartGateway(BaseModel):
    """웹에서만 OpenAI 상위 모델의 선택 방식을 바꾼다."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=4000)
    mode: Literal["openai"]
    request_id: UUID
    llm_gateway: GatewayPolicy
    agent_loop: Literal["7c"] | None = None
    previous_run_id: UUID | None = None


class StartQueue(BaseModel):
    """Playground에서만 큐에 보낼 텍스트 실행을 명시한다."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=4000)
    mode: Mode
    request_id: UUID
    runtime: Literal["7a"]
    agent_loop: Literal["7c", "7c-tools"] | None = None
    browser_route: Literal["14-8-1"] | None = None
    phone_route: Literal["14-8-2", "14-8-2-kat"] | None = None
    previous_run_id: UUID | None = None
    llm_gateway: GatewayPolicy | None = None


class PrepareRead(BaseModel):
    """웹의 가상 조회 한 종류만 서버 발급 ID를 사용한다."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=4000)
    mode: Literal["mock"]
    runtime: Literal["7a"]
    agent_loop: Literal["7c"]


class SubmitRead(PrepareRead):
    request_id: UUID


async def prepare_read(body: PrepareRead, request: Request) -> RequestLookup:
    if request.query_params or "x-mobile-token" in request.headers:
        raise HTTPException(422, "요청 형식을 확인하세요.")
    turns = request.state.storage.turns
    await _prepare_queue(turns, request.state.scope)
    try:
        key = await turns.reads.issue(
            request.state.scope, getattr(request.state, "usage_key_id", None), body.message
        )
    except Rejected as exc:
        if exc.status == 429:
            raise HTTPException(429, "가상 조회 요청 한도에 도달했습니다.") from None
        raise HTTPException(503, "요청 ID를 발급하지 못했습니다.") from None
    return RequestLookup(request_id=key)


async def submit_read(body: SubmitRead, request: Request) -> RunView:
    if request.query_params or "x-mobile-token" in request.headers:
        raise HTTPException(422, "요청 형식을 확인하세요.")
    turns = request.state.storage.turns
    if turns is None:
        raise HTTPException(503, "7a 접수 상태를 확인할 수 없습니다.")
    try:
        read = turns.reads.require(
            body.request_id,
            request.state.scope,
            getattr(request.state, "usage_key_id", None),
            body.message,
        )
    except Rejected:
        raise HTTPException(409, "원래 발급한 요청을 확인할 수 없습니다.") from None
    if read.admitted.done():
        # 이미 종료된 첫 제출은 영수증과 원 실행이 모두 있을 때만 다시 보여 준다.
        if read.admitted.result() is not None:
            status = await _lookup_request_status(body.request_id, request)
            if status.state == "accepted" and status.run_id is not None:
                return await accepted_view(await get_run(request, status.run_id))
        raise HTTPException(503, "7a 접수 여부를 확인하지 못했습니다. 원 요청을 조회하세요.")
    view = await begin_run(
        StartRun(message=body.message, mode=body.mode, request_id=body.request_id),
        request,
        learn=False,
        read_loop=True,
        queued=True,
        read_admission=read,
    )
    # Run의 메모리 저장과 큐의 접수 확정은 별개다. 연결 종료가 공유 대기를 취소하지 않는다.
    if await asyncio.shield(read.admitted) is None:
        raise HTTPException(503, "7a 접수 여부를 확인하지 못했습니다. 원 요청을 조회하세요.")
    return view


async def start_queue(body: StartQueue, request: Request) -> RunView:
    if body.phone_route and (
        request.url.path != "/runs/queue"
        or body.agent_loop is not None
        or "x-mobile-token" in request.headers
        or body.mode == "mock"
        or request.state.scope.account_id is not None
    ):
        raise HTTPException(
            422,
            "선택한 전화는 Playground의 7a 기존 루프와 OpenAI 또는 Bedrock에서만 지원합니다.",
        )
    if body.phone_route == "14-8-2-kat" and (
        not request.app.state.phone or not request.app.state.phone.lines
    ):
        raise HTTPException(503, "7a 실제 KAT 전화를 사용할 수 없습니다.")
    if body.browser_route and (
        request.url.path != "/runs/queue"
        or body.mode == "mock"
        or body.agent_loop == "7c"
        or request.state.scope.account_id is not None
    ):
        raise HTTPException(422, "브라우저 세션은 Playground의 7a 공개 웹 탐색에서만 지원합니다.")
    if body.llm_gateway is not None and body.mode != "openai":
        raise HTTPException(422, "Gateway는 OpenAI 모드에서만 선택할 수 있습니다.")
    return await _start_selected(body, request)


async def start_gateway(body: StartGateway, request: Request) -> RunView:
    return await _start_selected(body, request)


async def _start_selected(body: StartGateway | StartQueue, request: Request) -> RunView:
    read_loop = body.agent_loop is not None
    real_tools = body.agent_loop == "7c-tools"
    if real_tools and body.mode not in ("openai", "bedrock"):
        raise HTTPException(422, "7c 실제 조회에는 OpenAI 또는 Bedrock이 필요합니다.")
    if body.llm_gateway == "hybrid" and not read_loop:
        raise HTTPException(422, "혼합 정책은 7c 조회에서만 사용할 수 있습니다.")
    if read_loop and body.previous_run_id is not None:
        raise HTTPException(422, "7c는 이전 대화를 이어갈 수 없습니다.")
    start = StartRun(
        message=body.message,
        mode=body.mode,
        request_id=body.request_id,
        previous_run_id=body.previous_run_id,
    )
    return await begin_run(
        start,
        request,
        learn=not read_loop,
        read_loop=read_loop,
        real_tools=real_tools,
        llm_gateway=body.llm_gateway,
        queued=isinstance(body, StartQueue),
        browser_route=body.browser_route if isinstance(body, StartQueue) else None,
        phone_route=body.phone_route if isinstance(body, StartQueue) else None,
    )


async def _send_files(body: StartRun, request: Request) -> dict[UUID, str] | HTTPException:
    """첨부한 파일을 보낸 것으로 바꾼다. 실패는 돌려주기만 하고 먼저 접수한 실행이 있는지 호출자가 본다."""
    check_capacity()  # 실행하지 못할 요청의 파일을 오래 보관하지 않는다.
    files = files_for(request.state.storage, request.state.scope)
    try:
        if files is None:
            raise FileProblem("missing")
        # 인용한 Iris의 답과 앱이 대신 넣은 문장은 사용자가 파일에 대해 한 말이 아니다.
        said = own_words(body.message)
        sent = await files.send(body.files, "" if said == NO_TEXT else said)
    except FileProblem as exc:
        return HTTPException(exc.status, exc.detail)
    except Exception:
        problem = FileProblem("unavailable")
        return HTTPException(problem.status, problem.detail)
    return {file.file_id: file.revision for file in sent}


async def _prepare_queue(turns: TurnQueue | None, scope: Scope) -> None:
    if turns is None:
        raise HTTPException(503, "7a 실행에는 Runtime PostgreSQL이 필요합니다.")
    try:
        await turns.prepare(scope)
    except QueueFull:
        raise HTTPException(429, "7a 큐가 가득 찼습니다. 잠시 후 다시 시도하세요.") from None
    except QueueUnavailable:
        raise HTTPException(503, "7a 큐를 준비하지 못했습니다.") from None


async def begin_run(
    body: StartRun,
    request: Request,
    *,
    learn: bool = True,
    read_loop: bool = False,
    real_tools: bool = False,
    llm_gateway: GatewayPolicy | None = None,
    queued: bool = False,
    browser_route: Literal["14-8-1"] | None = None,
    phone_route: Literal["14-8-2", "14-8-2-kat"] | None = None,
    read_admission: ReadAdmission | None = None,
    android_chat: bool = False,
    chat_round: UUID | None = None,
    chat_reply_hash: int | None = None,
) -> RunView:
    """learn이 False면 서버가 쓴 부탁이다. 실행은 같고, 그 문장에서 기억을 저장하거나 지우지 않는다."""
    started = conversation.now()
    if body.request_id and is_read_key(body.request_id) and read_admission is None:
        raise HTTPException(409, "가상 조회 전용 request_id입니다.")

    def refused_files(reason: str) -> None:
        records = request.state.storage.records
        if body.mode != "mock" and records:
            record = records.bind(
                request.state.scope, uuid4(), started_at=started, request_id=body.request_id
            )
            if record:
                record(
                    "request",
                    source="attachment",
                    feature="chat",
                    input_type="file",
                    file_ids=body.files,
                )
                record("end", by="server", status="failed", reason=reason)

    if body.files and (body.mobile is not None or body.voice or body.mode != "openai"):
        refused_files("unsupported_mode")
        raise HTTPException(422, "파일은 OpenAI 모드의 텍스트 대화에만 첨부할 수 있습니다.")
    session = None
    if body.mobile is not None:
        if not mobile.enabled(request, body.mobile.platform) or (
            body.mobile.platform == "ios"
            and not mobile.iphone_enabled()
            and (body.mobile.vision or body.mobile.allowed_apps[0].startswith("web:"))
        ):
            raise HTTPException(404, "모바일 탐색을 사용할 수 없습니다.")
        digest = mobile.token_digest(request)
        if not digest:
            raise HTTPException(401, "기기 토큰이 필요합니다.")
        if body.mode == "mock":
            raise HTTPException(422, "모바일 탐색에는 실제 모델이 필요합니다.")
        if not body.request_id or body.voice:
            raise HTTPException(422, "모바일 실행에는 요청 ID와 텍스트 지시가 필요합니다.")
        session_factory = getattr(request.app.state, "mobile_session_factory", mobile.MobileSession)
        session = session_factory(body.mobile, digest, body.message)
    elif "x-mobile-token" in request.headers:
        raise HTTPException(422, "모바일 실행 정보가 필요합니다.")
    if android_chat:
        queued = getattr(request.state, "android_queue", False)
        if queued and body.mode == "openai":
            llm_gateway = request.state.android_gateway
    runs: dict[UUID, Run] = request.state.runs
    checks = getattr(request.state, "checks", None)
    if checks and len(runs) + checks.pending_count >= MAX_RUNS:
        await checks.expire_decisions()

    storage = request.state.storage
    key = (request.state.scope, str(first_turn_key(body.request_id))) if body.request_id else None
    if key in storage.isolated:
        try:
            released = await storage.release_deleted(key)
        except (DatabaseError, PoolTimeout, TimeoutError):
            raise HTTPException(503, "원 실행 경로를 확인할 수 없습니다.") from None
        # 원 행이 사라진 격리 건만 정리한다. 일반 만료·완료 응답은 기존 정책을 따른다.
        for run_id, run in list(runs.items()):
            if str(run_id) in released and run.expired and run.task.scope == request.state.scope:
                runs.pop(run_id)

    def accepted_before() -> Run | None:
        """같은 요청으로 이미 접수한 실행. 재전송은 실행 자리를 추가로 쓰지 않는다."""
        if body.request_id is None:
            return None
        if key in storage.isolated:
            raise HTTPException(503, "원 실행 경로를 확인할 수 없습니다.")
        if read_admission and (
            request.state.storage.turns.reads.entries.get(body.request_id) is not read_admission
            or not read_admission.current(
                request.state.scope, getattr(request.state, "usage_key_id", None)
            )
        ):
            raise HTTPException(409, "원래 발급한 요청을 확인할 수 없습니다.")
        # 저장 응답과 직후 조회를 모두 잃으면 실행 객체가 없어도 첫 선택은 유지한다.
        pending = storage.unconfirmed.get((request.state.scope, body.request_id))
        if pending:
            identity = (
                queue_identity(
                    body.message,
                    body.mode,
                    body.previous_run_id,
                    getattr(request.state, "usage_key_id", None),
                    browser_route,
                    phone_route,
                )
                if queued
                else None
            )
            if pending.llm_gateway != llm_gateway or pending.queued != identity:
                raise HTTPException(409, "다른 요청에 사용한 request_id입니다.")
        for run in runs.values():
            if (
                run.checks is not None
                or run.request_id != body.request_id
                or run.task.scope != request.state.scope
            ):
                continue
            if run.chat_only and (
                run.usage_key_id != getattr(request.state, "usage_key_id", None)
                or chat_round != run.venues.round_id
            ):
                raise HTTPException(409, "현재 요청과 다른 실행입니다.")
            if (
                (read_admission is not None and read_admission.run_id != run.id)
                or run.read_loop != read_loop
                or run.browser_route != browser_route
                or run.phone_route != phone_route
                or (run.tool_read is not None) != real_tools
                # Android는 큐와 모델 정책을 지정하지 않는다. 재전송에는 최초 배정을 유지한다.
                or (
                    not android_chat
                    and (
                        run.queued != queued
                        or (run.routes.llm_gateway if run.routes else None) != llm_gateway
                    )
                )
                or (
                    # 이전 실행 ID는 7a만 복원한다. 최초 경로의 중복 판정을 그대로 따른다.
                    run.queued
                    and (
                        run.previous_run_id != body.previous_run_id
                        or run.usage_key_id != getattr(request.state, "usage_key_id", None)
                    )
                )
                or (run.mobile is None) != (session is None)
                or (
                    run.mobile is not None
                    and (
                        run.mobile.offer != body.mobile
                        or not run.mobile.authorized(request)
                        or run.usage_key_id != request.state.usage_key_id
                    )
                )
                or run.task.goal != body.message
                or run.files != (body.files or [])
                or run.mode != body.mode
                or run.voice_character != (body.voice_character if body.voice else None)
            ):
                raise HTTPException(409, "다른 요청에 사용한 request_id입니다.")
            return run
        if read_admission and read_admission.run_id is not None:
            # 공개 실행이 정리된 뒤 같은 발급 기록으로 새 실행을 만들지 않는다.
            raise HTTPException(409, "원 실행을 확인할 수 없습니다.")
        return None

    # 재전송이면 그사이 파일이 지워졌어도 처음 접수한 실행을 돌려준다.
    run = accepted_before()
    if run is None and queued:
        if browser_route and not transport.enabled():
            raise HTTPException(503, "공개 브라우저를 사용할 수 없습니다.")
        try:
            await _prepare_queue(request.state.storage.turns, request.state.scope)
        except HTTPException:
            if run := accepted_before():
                return await accepted_view(await get_run(request, run.id))
            raise
        # 최초 스키마 준비·Worker 기동 중 다른 요청이 먼저 등록될 수 있다.
        run = accepted_before()
    file_revisions = {}
    if run is None and body.files:
        sent = await _send_files(body, request)
        # 파일을 확인하는 동안 같은 요청이 먼저 접수됐을 수 있다.
        run = accepted_before()
        if isinstance(sent, HTTPException):
            if run is None:
                refused_files("file_unavailable")
                raise sent
        else:
            file_revisions = sent
    if run is not None:
        return await accepted_view(await get_run(request, run.id))
    # 위의 마지막 조회부터 등록까지 양보하지 않는다.
    gateway_routes = None
    if llm_gateway is not None:
        # 기존 실행을 찾은 뒤 새 접수에만 현재 설정을 적용한다. 실패해도 실행 자리를 쓰지 않는다.
        try:
            openai_api_key()
            gateway_routes = ModelRoutes.load(body.mode, llm_gateway=llm_gateway)
            if llm_gateway == "hybrid":
                # 이 실행만 혼합 접수와 일반 호출에 같은 비용 원장을 사용한다.
                settings = QuotaSettings.load(require_path=True)
                storage = replace(storage, quotas=replace(storage.quotas, plan_path=settings.path))
        except ValueError:
            if llm_gateway == "hybrid":
                raise HTTPException(
                    422, "OpenAI 키와 혼합 정책의 모델·비용 원장 설정을 확인하세요."
                ) from None
            raise HTTPException(422, "OpenAI 키와 Gateway 역할별 모델 설정을 확인하세요.") from None
    tool_read = None
    if read_loop:
        if (request.state.scope, body.request_id) in storage.unconfirmed:
            raise HTTPException(409, "기존 실행의 접수 여부를 확인할 수 없습니다.")
        if real_tools:
            from .playground_read import PlaygroundRead

            # 본인 일정은 원 저장소에서 읽되 실행 기록은 다른 7c와 같이 분리한다.
            try:
                tool_read = PlaygroundRead(request.state.scope, body.message, storage)
            except LookupError:
                raise HTTPException(503, "공개 브라우저나 일정 저장소가 필요합니다.") from None
            except (ValueError, OverflowError):
                raise HTTPException(
                    422,
                    "공개 HTTPS 문서의 제목·설치 명령 또는 날짜를 지정한 내 일정만 조회할 수 있습니다.",
                ) from None
            if llm_gateway is None:
                try:
                    if body.mode == "openai":
                        openai_api_key()
                    else:
                        BedrockConfig.from_env(preset=bedrock_preset())
                except ValueError:
                    raise HTTPException(422, "선택한 모델의 서버 설정을 확인하세요.") from None
        # 조회 세션은 현재 프로세스에서만 유효하다. 재기동 때 일반 그래프로
        # 복원하지 않도록 실행 기록만 분리하고 할당량과 사용량 원장은 공유한다.
        local = memory_storage()
        storage = replace(storage, store=local.store, saver=local.saver, unconfirmed={})
    if session:
        if (request.state.scope, body.request_id) in request.state.storage.unconfirmed:
            raise mobile.conflict()
        if any(
            other.mobile
            and other.task.scope == request.state.scope
            and (
                other.mobile.offer.session_id == session.offer.session_id
                or other.mobile.authorized(request)
            )
            for other in runs.values()
        ):
            raise mobile.conflict()
    # 자리를 비우면서 앞 실행을 지울 수 있으므로 먼저 읽는다.
    before = runs.get(body.previous_run_id) if body.previous_run_id else None
    previous = None
    previous_files = ()
    previous_visit = None
    # 모델 제공자를 바꾸면 앞에서 주고받은 말을 새 제공자에 보내지 않는다.
    if before and before.task.scope == request.state.scope and before.mode == body.mode:
        if before.phone_route != phone_route or (
            phone_route == "14-8-2-kat"
            and before.usage_key_id != getattr(request.state, "usage_key_id", None)
        ):
            raise HTTPException(409, "전화 모드를 바꾸면 새 대화로 시작하세요.")
        if before.chat_only and (
            before.usage_key_id != getattr(request.state, "usage_key_id", None)
            or chat_round != before.venues.round_id
        ):
            raise HTTPException(409, "현재 채팅에서 이어 갈 수 없습니다.")
        if (
            not session
            and not before.result
            and before.approval
            and before.approval.action.tool_name == "reserve_venue"
        ):
            raise HTTPException(409, "앞선 예약 결과를 먼저 확인하세요.")
        previous = before.exchange()
        previous_files = before.seen_files()
        for turn in previous_files:
            for file_id in turn:
                if file_id in before.file_revisions:
                    file_revisions.setdefault(file_id, before.file_revisions[file_id])
        previous_visit = before.suggested_visit()
    require_room(runs, checks.pending_count if checks else 0)
    run = Run(
        body.message,
        body.mode,
        request.state.scope,
        voice=body.voice,
        voice_character=body.voice_character,
        phone=None if phone_route == "14-8-2" else getattr(request.app.state, "phone", None),
        storage=storage,
        request_id=body.request_id,
        record_start=started,
        mobile=session,
        read_loop=read_loop,
        tool_read=tool_read,
        queued=queued,
        browser_route=browser_route,
        phone_route=phone_route,
        decision_7c=android_chat and queued and getattr(request.state, "android_decision", False),
        gateway_routes=gateway_routes,
        log_key_id=getattr(request.state, "log_key_id", None),
        usage_key_id=getattr(request.state, "usage_key_id", None),
        learn=learn,
        files=body.files or (),
        file_revisions=file_revisions,
        previous=previous,
        previous_files=previous_files,
        continues=body.previous_run_id is not None,
        previous_run_id=body.previous_run_id,
        previous_visit=previous_visit,
        chat_round=chat_round,
        location=body.location,
        can_show_map=body.can_show_map,
    )
    if chat_round and body.request_id and chat_reply_hash is not None:
        # 제안 수락 기록을 저장하기 전에 연결이 끊겨도 재전송을 새 질문에 적용하지 않는다.
        run.chat_last_reply = (body.request_id, chat_reply_hash)
    runs[run.id] = run
    if read_admission:
        read_admission.run_id = run.id

    def discard_failed(_):
        if read_admission:
            read_admission.finish(None)
        # 응답을 기다리던 클라이언트가 연결을 끊어도 실패한 요청을 정리한다.
        if not run.accepted:
            runs.pop(run.id, None)

    run.worker.add_done_callback(discard_failed)
    if session:
        # 짧은 최종 조회 기간 후에는 실행과 기기 검증값까지 버린다.
        def forget(_):
            asyncio.get_running_loop().call_later(120, runs.pop, run.id, None)

        run.worker.add_done_callback(forget)
    return await accepted_view(run)


async def accepted_view(run: Run) -> RunView:
    if run.submitting_answer:
        raise HTTPException(503, ANSWER_UNCONFIRMED)
    view = run.view()
    # 복원된 실행이나 이미 접수한 실행은 이후 승인·답변의 저장을 기다리지 않는다.
    if not run.accepted and not await run.wait_saved():
        raise HTTPException(503, "실행 요청의 저장을 확인하지 못했습니다.")
    return view


@router.post("/venue-data", summary="내 시연용 매장 정보와 결제 이력 준비")
async def seed_venues(request: Request, body: FixtureRequest) -> LedgerView:
    try:
        view = await Book(request.state.storage, request.state.scope).seed(
            body, datetime.now(UTC), key=getattr(request.state, "usage_key_id", None)
        )
        request.state.storage.evidence_changed(request.state.scope)
        return view
    except Changed:
        raise HTTPException(409, "기존 자료의 회차를 확인하세요.") from None
    except Exception:
        raise HTTPException(
            503, "처리 여부를 확인할 수 없습니다. 같은 요청 ID로 재시도하세요."
        ) from None


@router.get("/venue-data", summary="내 시연 장부의 예약 번호와 상태 확인")
async def read_venues(request: Request) -> LedgerView:
    try:
        ledger = await Book(request.state.storage, request.state.scope).read()
    except Exception:
        raise HTTPException(503, "장부를 다시 조회하세요.") from None
    if not ledger or (
        ledger.source.chat_only and ledger.chat_key != getattr(request.state, "usage_key_id", None)
    ):
        raise HTTPException(404, "시연 장부가 없습니다.")
    return ledger.view()


async def _venue_link(request: Request, run_id: UUID) -> Link:
    book = Book(request.state.storage, request.state.scope)
    run = request.state.runs.get(run_id)
    if run and run.task.scope == book.scope and not run.result:
        raise HTTPException(503, "앞선 실행 결과를 다시 확인하세요.")
    try:
        ledger = await book.read()
        if (
            ledger
            and ledger.source.chat_only
            and ledger.chat_key != getattr(request.state, "usage_key_id", None)
        ):
            raise KeyError(run_id)
        link = await book.restore(run_id, datetime.now(UTC))
        if run and (
            run.task.scope != book.scope
            or run.mode != link.mode
            or run.venue_calendar != link.calendar
        ):
            raise Changed
        return link
    except KeyError:
        raise HTTPException(404, "확인한 예약이 없습니다.") from None
    except ResourceReadError as exc:
        if exc.code in ("unavailable", "incomplete"):
            raise HTTPException(503, "일정 원본을 다시 조회하세요.") from None
        raise HTTPException(409, "일정 원본을 확인할 수 없습니다.") from None
    except Changed:
        raise HTTPException(409, "일정이나 예약 원본이 바뀌었거나 기한이 지났습니다.") from None
    except Exception:
        raise HTTPException(503, "장부를 다시 조회하세요.") from None


@router.get("/{run_id}/venue-resume", summary="예약을 재실행하지 않고 원본에서 확인")
async def resume_venues(request: Request, run_id: UUID) -> ResumeView:
    link = await _venue_link(request, run_id)
    return ResumeView(stage="calendar" if link.calendar else "continue", message=link.description())


@router.get("/{run_id}/venue-calendar", summary="기기에 저장하기 전에 승인된 예약 원본 확인")
async def venue_calendar(request: Request, run_id: UUID) -> CalendarPlan:
    plan = (await _venue_link(request, run_id)).calendar
    if not plan:
        raise HTTPException(404, "저장할 일정이 없습니다.")
    return plan


async def _mobile_decision[T, R](
    request: Request,
    body: T,
    decide: Callable[[T, UsageTracker], Awaitable[R]],
    failure: str,
    source: Literal["mobile-route", "shopping-step"],
) -> R:
    """실행을 만들지 않는 모델 판단 한 번. 실행과 동일한 한도와 사용량 집계를 적용한다."""
    if not mobile.enabled(request):
        raise HTTPException(404, "모바일 탐색을 사용할 수 없습니다.")
    check_capacity()
    capacity = run_capacity()
    slot = capacity.reserve()
    started = datetime.now(UTC)
    record = None
    try:
        await slot.wait()
        tracker = UsageTracker()
        tracker.routes = ModelRoutes.load()
        tracker.quotas = request.state.storage.quotas
        key_id = request.state.usage_key_id
        tracker.quota_subject = QuotaSubject.key(key_id)
        tracker.meter = request.state.storage.usage, key_id
        if records := request.state.storage.records:
            # 실행을 만들지 않고 끝나도 분류가 잘못된 사례를 찾을 수 있어야 한다.
            # 구형 앱에는 이 헤더가 없다. 문장이나 시간으로 추측해 연결하지 않는다.
            try:
                request_id = UUID(request.headers.get("X-Hearts-Request-Id", ""))
            except ValueError:
                request_id = None
            record = tracker.record = records.bind(
                request.state.scope, tracker.run_id, started_at=started, request_id=request_id
            )
        if record:
            record(
                "request",
                message=getattr(body, "message", None) or body.goal,
                source=source,
                input_type="text",
            )
        async with asyncio.timeout(MOBILE_DECISION_SECONDS):
            decided = await decide(body, tracker)
        if record:
            record("end", status="completed", message=decided, by="model", reason="completed")
        return decided
    except Exception as exc:
        if record:
            record(
                "end",
                status="failed",
                by="system",
                reason="timeout" if isinstance(exc, TimeoutError) else "decision_failed",
            )
        # 모델 또는 검증 오류에 들어 있는 요청 내용을 반환하지 않는다.
        raise HTTPException(503, failure) from None
    finally:
        capacity.release(slot)


@mobile_router.post("/mobile-route", summary="기기 작업 여부 판단")
async def route_mobile(request: Request, body: RouteRequest) -> MobileRoute:
    ios = request.headers.get("x-hearts-platform", "").lower() == "ios"
    return await _mobile_decision(
        request,
        body,
        partial(mobile_route.classify, ios=ios),
        "모바일 요청을 구분하지 못했습니다.",
        "mobile-route",
    )


@mobile_router.post(
    "/shopping-step",
    summary="상품 비교의 다음 동작 판단",
    description=(
        "사용자 요청과 현재 화면, 행동 기록으로 다음 동작 하나를 고릅니다. 관측과 선택은 저장하지 않습니다. "
        "응답은 장바구니에 담을 권한이 아니며 기기가 사용자의 승인을 따로 확인합니다."
    ),
    responses={
        429: {"description": "동시 실행 한도 초과"},
        503: {"description": "모델 호출 실패 또는 현재 목록에서 할 수 없는 선택"},
    },
)
async def shopping_step(request: Request, body: ShoppingTurn) -> ShoppingAction:
    return await _mobile_decision(
        request,
        body,
        shopping.choose,
        "다음 쇼핑 동작을 정하지 못했습니다.",
        "shopping-step",
    )


def _mobile_session(request: Request, run: Run) -> mobile.MobileSession:
    if not run.mobile or not mobile.enabled(request, run.mobile.offer.platform):
        raise HTTPException(404, "모바일 실행을 찾을 수 없습니다.")
    return run.mobile


@mobile_router.post("/{run_id}/mobile", summary="현재 화면을 보내거나 다음 동작 조회")
async def mobile_step(request: Request, run: CurrentRun, turn: MobileTurn) -> MobileReply:
    return await _mobile_session(request, run).turn(turn)


@mobile_router.post("/{run_id}/steer", summary="모바일 탐색 일시 정지와 지시 변경")
async def mobile_steer(request: Request, run: CurrentRun, event: MobileSteer) -> SteerReply:
    return _mobile_session(request, run).steer(event)


@router.get("/activities", summary="내가 마친 활동 목록")
async def list_activities(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ActivityPage:
    try:
        return await request.state.storage.activities.page(
            request.state.scope, limit=limit, offset=offset
        )
    except Exception:
        raise HTTPException(503, "활동 내역을 불러오지 못했습니다.") from None


@router.delete(
    "/activities/{activity_id}",
    status_code=204,
    summary="내 활동 내역 한 건 삭제",
    responses={404: {"description": "활동 내역이 없거나 만료되었습니다."}},
)
async def delete_activity(request: Request, activity_id: UUID) -> Response:
    try:
        deleted = await request.state.storage.activities.delete(request.state.scope, activity_id)
    except Exception:
        raise HTTPException(503, "활동 내역 삭제를 확인하지 못했습니다.") from None
    if not deleted:
        raise HTTPException(404, "활동 내역이 없거나 만료되었습니다.")
    request.state.storage.refresh_widgets(request.state.scope)
    return Response(status_code=204)


def _records(request: Request) -> RunRecords:
    if records := request.state.storage.records:
        return records
    raise HTTPException(404, "이 서버에서는 사용 기록을 남기지 않습니다.")


class RecordChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agreed: bool = Field(strict=True)


@router.get("/record-consent", summary="개선용 사용 기록 동의 조회")
async def read_record_consent(request: Request) -> RecordConsent:
    """decided_at이 null이면 아직 고르지 않은 것이며 동의하지 않은 것으로 처리합니다."""
    try:
        return await _records(request).consent(request.state.scope)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "사용 기록 동의를 확인하지 못했습니다.") from None


@router.put("/record-consent", summary="개선용 사용 기록 동의 또는 철회")
async def decide_record_consent(request: Request, choice: RecordChoice) -> RecordConsent:
    """목적, 항목, 30일 보관, 거부할 권리를 알린 뒤에만 동의를 보냅니다.

    동의하지 않으면 이미 남긴 기록도 지우며 되돌릴 수 없습니다.
    """
    try:
        return await _records(request).decide(request.state.scope, choice.agreed)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "사용 기록 동의를 바꾸지 못했습니다. 다시 요청하세요.") from None


class RecordNote(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=2000)


def _record_access(*permissions: Literal["can_manage_keys", "can_view_dashboard"]):
    def authorized(request: Request, response: Response) -> RunRecords:
        if not any(getattr(request.state, name, False) is True for name in permissions):
            raise HTTPException(403, "관리자 권한이 필요합니다.")
        response.headers["Cache-Control"] = "no-store"
        return _records(request)

    return authorized


# 기존 CLI의 검색 경로와 전용 호스트의 조회 권한을 분리한다.
OperatorRecords = Annotated[RunRecords, Depends(_record_access("can_manage_keys"))]
DashboardRecords = Annotated[RunRecords, Depends(_record_access("can_view_dashboard"))]
_detail_records = _record_access("can_manage_keys", "can_view_dashboard")
DetailRecords = Annotated[RunRecords, Depends(_detail_records)]


def _inspector_records(request: Request) -> RunRecords | None:
    if getattr(request.state, "can_view_dashboard", False) is not True:
        raise HTTPException(403, "대시보드 조회 권한이 필요합니다.")
    if getattr(request.state, "inspector_configured", False) is not True:
        return None
    return request.state.storage.records


def _inspector_choice(body: bytes) -> bool:
    # 중복 키가 마지막 값으로 덮이지 않게 객체의 모든 항목을 검사한다.
    try:
        pairs = json.loads(body, object_pairs_hook=tuple)
        if isinstance(pairs, tuple) and len(pairs) == 1:
            ((name, value),) = pairs
            if name == "enabled" and type(value) is bool:
                return value
    except (ValueError, RecursionError):
        pass
    raise HTTPException(422, "표시 설정을 확인하세요.")


@dashboard_router.api_route("/dashboard/inspect", methods=["GET", "POST"])
async def inspector_settings(request: Request):
    records = _inspector_records(request)
    manager = getattr(request.state, "can_manage_inspector", False) is True
    if request.query_params:
        raise HTTPException(422, "조회 조건을 확인하세요.")
    try:
        if request.method == "POST":
            if not manager:
                raise HTTPException(403, "표시 설정을 변경할 권한이 필요합니다.")
            if records is None:
                raise HTTPException(503, "표시 설정을 저장할 수 없습니다.")
            enabled = _inspector_choice(await request.body())
            await records.set_inspector(enabled)
        else:
            enabled = records is not None and await records.inspector_enabled()
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "표시 설정을 확인하지 못했습니다.") from None
    return {"enabled": enabled, "can_manage": manager and records is not None}


@dashboard_router.get("/dashboard")
async def read_dashboard(
    request: Request, records: DashboardRecords, wanted: Annotated[DashboardFilter, Query()]
):
    try:
        async with request.state.storage.store.conn.connection() as conn:
            return await aggregate(conn, wanted, actor=request.state.scope.user_id)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "사용 기록을 집계하지 못했습니다.") from None


@dashboard_router.post("/records/{run_id}/review", status_code=204)
async def review_run(
    request: Request, records: DashboardRecords, run_id: UUID, review: Review
) -> Response:
    try:
        async with request.state.storage.store.conn.connection() as conn:
            found = await review_record(conn, run_id, review, actor=request.state.scope.user_id)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "검토 결과를 저장하지 못했습니다.") from None
    if not found:
        raise HTTPException(404, "사용 기록이 없거나 만료되었습니다.")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


async def _find_records(request: Request, records: RunRecords, wanted: RecordFilter):
    try:
        return await records.search(wanted, actor=request.state.scope.user_id)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "사용 기록을 불러오지 못했습니다.") from None


@router.get("/records", include_in_schema=False)
async def search_records(
    request: Request, records: OperatorRecords, wanted: Annotated[RecordFilter, Query()]
):
    return await _find_records(request, records, wanted)


@dashboard_router.post("/records/search")
async def search_records_body(request: Request, records: DashboardRecords, wanted: RecordFilter):
    """관리자 화면에서는 검색 문구와 연결 키를 URL에 넣지 않는다."""
    return await _find_records(request, records, wanted)


@router.get("/records/{run_id}", include_in_schema=False)
async def read_record(request: Request, response: Response, run_id: UUID):
    try:
        if "inspect" in request.query_params:
            records = _inspector_records(request)
            if request.query_params.getlist("inspect") != ["true"]:
                raise HTTPException(422, "조회 조건을 확인하세요.")
            rows = (
                await records.inspect(run_id, actor=request.state.scope.user_id)
                if records is not None
                else None
            )
            if rows is None:
                raise HTTPException(403, "메시지 보기가 꺼져 있습니다.")
        else:
            records = _detail_records(request, response)
            rows = await records.read(run_id, actor=request.state.scope.user_id)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "사용 기록을 불러오지 못했습니다.") from None
    if not rows:
        raise HTTPException(404, "사용 기록이 없거나 만료되었습니다.")
    return rows


@router.post("/records/{run_id}/note", status_code=204, include_in_schema=False)
async def note_record(records: DetailRecords, run_id: UUID, note: RecordNote) -> Response:
    try:
        found = await records.annotate(run_id, note.text)
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "메모를 저장하지 못했습니다.") from None
    if not found:
        raise HTTPException(404, "사용 기록이 없거나 만료되었습니다.")
    return Response(status_code=204)


class MetricsPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(
        default=7,
        ge=1,
        le=RETENTION_DAYS,
        description="한국 시간으로 오늘을 포함한 최근 일수",
    )


@router.get(
    "/metrics",
    summary="기능별 병목과 배포 전후로 달라진 점",
    responses={
        403: {"description": "팀원 전용"},
        503: {"description": "기능별 수치 저장소 조회 실패"},
    },
)
def read_metrics(request: Request, period: Annotated[MetricsPeriod, Query()]) -> MetricsReport:
    """팀 전체의 실행을 단계별로 합산한 수치입니다. 사람별 수치, 실행 ID, 대화 내용은 없습니다.
    suspects는 원인을 확인할 후보이며 원인으로 확정한 배포가 아닙니다. 확인하지 못한 값은
    null이거나 별도 건수로 표시합니다.
    """
    if not request.state.can_view_metrics:
        raise HTTPException(403, "팀원만 기능별 수치를 볼 수 있습니다.")
    end = today()
    ledger = request.state.storage.metrics
    try:
        cells = ledger.cells(end - timedelta(days=max(period.days, BASELINE_DAYS) - 1))
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "기능별 수치를 읽지 못했습니다.") from None
    return build(
        cells,
        start=end - timedelta(days=period.days - 1),
        end=end,
        persistent=ledger.persistent,
        release=ledger.release,
    )


@router.get(
    "/{run_id}",
    summary="실행 결과 조회",
    responses={
        **NOT_FOUND,
        200: {"headers": BOOKING_HEADERS, "description": STATUS_RESPONSE},
        503: {"description": "답변 저장, 승인 대기 또는 실행 보관 기한 미확인"},
    },
)
async def get_status(
    run: CurrentRun, v2: BookingV2, after: int | None = None, *, request: Request = None
) -> RunView:
    if run.submitting_answer:
        raise HTTPException(503, ANSWER_UNCONFIRMED)
    if run.chat_only:
        from .chat_transport import text_view

        if request is None:
            raise HTTPException(404, "실행을 찾을 수 없습니다.")
        return await text_view(request, run)
    return run.view(after, booking_v2=v2)


@router.get(
    "/{run_id}/events",
    summary="실행 이벤트 구독 · SSE",
    response_class=StreamingResponse,
    responses={
        **NOT_FOUND,
        400: {"description": "Last-Event-ID가 실행 이벤트 범위를 벗어났습니다."},
        503: {"description": RETENTION_UNCONFIRMED},
        200: {
            "headers": BOOKING_HEADERS,
            "description": (
                "실행 이벤트와 최종 result를 전송합니다. 공개 검색 시 search를, "
                "현재 위치가 필요하면 location_request를, 추가 질문에는 clarification을, 승인이 필요하면 approval을, "
                "voice 요청 시 sentence, audio, audio_end, audio_error를 추가로 전송합니다."
            ),
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
    },
)
async def events(
    run: ConversationRun,
    last_event_id: Annotated[int, Header(ge=0)] = 0,
    v2: BookingV2 = False,
    request: Request = None,
):
    if not run.closed_check and last_event_id > run.events.last_sse_id and not run.restored:
        raise HTTPException(400, "실행 이벤트 범위를 벗어났습니다.")
    # 실행 행보다 그래프가 최신일 수 있다. 늦게 복원한 사건에도 원래 수신 위치를 적용한다.
    stream = run.stream(last_event_id, booking_v2=v2)
    if run.chat_only:
        from .chat_transport import text_stream

        if request is None:
            raise HTTPException(404, "실행을 찾을 수 없습니다.")
        stream = text_stream(request, run, stream)
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            **({BOOKING_HEADER: "2"} if v2 else {}),
        },
    )


@router.post(
    "/{run_id}/decision",
    summary="도구 실행 승인 또는 거절",
    description=(
        "예약 승인에는 표시된 option_id 하나를 제출합니다. 거절할 때는 option_id를 생략합니다. "
        "예약에는 edits를 보낼 수 없습니다. 승인 시에는 대기 조회와 같은 표시 버전을 사용하세요."
    ),
    responses={
        **NOT_FOUND,
        200: {"headers": BOOKING_HEADERS, "description": DECISION_RESPONSE},
        409: {
            "description": (
                "승인 ID 불일치, 처리 완료, 만료, 조건 변경 또는 버전 2가 필요한 승인에 "
                "헤더 누락·중복. 현재 승인 ID로 거절할 때는 헤더를 생략할 수 있습니다."
            )
        },
        422: {"model": RunInputError, "description": "요청 형식 오류 또는 허용되지 않는 선택·수정"},
        429: {"description": "동시 실행 한도 초과"},
        503: {
            "description": "실행부 준비, 승인 조건 또는 결정 저장 미확인. 같은 실행을 다시 조회하세요."
        },
    },
)
async def decide_run(
    body: Annotated[DecideRun | BookingDecision, Body(openapi_examples=DECISION_EXAMPLES)],
    run: Annotated[Run, Depends(decision_run)],
    v2: BookingV2 = False,
) -> RunView:
    # 명시적인 edits: null도 보존한다. 요청 형식으로 실행의 종류를 바꿀 수 없다.
    raw = body.model_dump(exclude_unset=True)
    if run.checks is not None:
        try:
            decision = BookingDecision.model_validate(raw)
        except ValidationError:
            raise HTTPException(422, "예약 승인에는 표시된 선택 하나만 제출하세요.") from None
        try:
            return await run.checks.decide_view(run, decision, booking_v2=v2)
        except InvalidChoice:
            raise HTTPException(422, "현재 승인안에 없는 선택입니다.") from None
        except CheckConflict:
            raise HTTPException(409, "이미 처리했거나 유효하지 않은 승인안입니다.") from None
        except DecisionBusy:
            raise HTTPException(
                429,
                "실행 중인 요청이 많습니다. 잠시 후 다시 시도하세요.",
                headers={"X-Error-Code": "AGENT_BUSY"},
            ) from None
        except Exception:
            raise HTTPException(
                503, "결정을 확인하지 못했습니다. 같은 실행을 다시 조회하세요."
            ) from None
    try:
        body = DecideRun.model_validate(raw)
    except ValidationError:
        raise HTTPException(422, "일반 도구 승인 형식을 확인하세요.") from None
    if run.answer_unconfirmed:
        raise HTTPException(503, "결정 저장을 확인하지 못했습니다. 실행 상태를 확인하세요.")
    if run.queued and run.waiting and not run.pending_question:
        await _prepare_queue(run.storage.turns, run.task.scope)
    approval = run.approval
    if (
        not run.waiting
        or run.pending_question
        or not approval
        or approval.approval_id != body.approval_id
    ):
        raise HTTPException(409, "이미 처리했거나 만료된 요청입니다.")
    if datetime.now(UTC) >= approval.expires_at:
        run.decide(ApprovalStatus.EXPIRED)
        raise HTTPException(409, "이미 처리했거나 만료된 요청입니다.")
    check_capacity()
    try:
        run.decide(ApprovalStatus.APPROVED if body.approve else ApprovalStatus.REJECTED, body.edits)
    except ValueError:
        raise HTTPException(422, "수정할 수 있는 항목과 입력 내용을 확인하세요.") from None
    view = run.decision_view()  # 대기 중 다음 승인안까지 진행돼도 이번 결정의 내용을 반환한다.
    if not await run.wait_saved():
        raise HTTPException(503, "결정 저장을 확인하지 못했습니다. 실행 상태를 확인하세요.")
    return view


@router.post(
    "/{run_id}/answer",
    summary="추가 질문에 답하고 같은 실행 재개",
    responses={
        **NOT_FOUND,
        200: {"headers": BOOKING_HEADERS},
        409: {"description": "현재 질문과 다르거나 이미 처리 또는 만료된 질문"},
        422: {"model": RunInputError, "description": "요청 형식 오류 또는 질문과 맞지 않는 답변"},
        429: {"description": "동시 실행 한도 초과. 질문은 대기 상태로 유지됩니다."},
        503: {"description": "답변 저장 또는 실행 보관 기한 미확인"},
    },
)
async def answer_run(
    body: Annotated[ClarificationAnswer, Body(openapi_examples=ANSWER_EXAMPLES)],
    run: ConversationRun,
    v2: BookingV2,
) -> RunView:
    if run.queued and run.pending_question and not run.submitting_answer:
        await _prepare_queue(run.storage.turns, run.task.scope)
    if run.answer_unconfirmed:
        raise HTTPException(503, ANSWER_UNCONFIRMED)
    question = run.pending_question
    if (
        not question
        or run.submitting_answer
        or question.question_id != body.question_id
        or run.now() >= question.expires_at
    ):
        raise HTTPException(409, "현재 답변할 수 있는 질문이 아닙니다.")
    check_capacity()
    try:
        if not await run.submit_answer(body):
            raise HTTPException(409, "현재 답변할 수 있는 질문이 아닙니다.")
    except ValueError:
        raise HTTPException(422, "추가 질문의 선택지와 입력 내용을 확인하세요.") from None
    except AnswerSaveError:
        raise HTTPException(503, ANSWER_UNCONFIRMED) from None
    return run.view(booking_v2=v2)


@router.post(
    "/{run_id}/location",
    status_code=204,
    summary="요청받은 현재 위치 한 번 보내기",
    description=(
        "실행 조회나 이벤트의 location_request에 있는 request_id로 한 번만 보냅니다. "
        "거부했거나 읽지 못했으면 위도와 경도를 모두 생략합니다. 좌표는 저장하지 않습니다."
    ),
    responses={**NOT_FOUND, 409: {"description": "이미 받았거나 만료된 위치 요청"}},
)
async def send_location(body: LocationReply, run: ConversationRun) -> Response:
    if not run.submit_location(body):
        raise HTTPException(409, "현재 기다리는 위치 요청이 아닙니다.")
    return Response(status_code=204)


@router.post(
    "/{run_id}/cancel",
    summary="실행 취소",
    responses={
        **NOT_FOUND,
        200: {"headers": BOOKING_HEADERS},
        503: {"description": "실행 종료 저장 미확정"},
    },
)
async def cancel_run(run: Annotated[Run, Depends(owned_run)], v2: BookingV2) -> RunView:
    # DB 조회 장애 중에도 모델과 도구를 먼저 중단한다.
    active_check = run.checks is not None and run.result is None
    if (
        run.trace
        and not run.trace.termination
        and not run.suspending
        and run.result is None
        and run._ending is None
    ):
        run.trace.termination = ("user", "cancelled")
    await run.cancel()
    if active_check:
        # 중단 신호와 종료 저장이 경합했으면 메모리의 이전 판정 대신 저장된 결과를 사용한다.
        try:
            run = await run.checks.read_run(run.task.scope, run.id, closed_only=True)
        except Exception:
            raise HTTPException(503, RETENTION_UNCONFIRMED) from None
        if run is None:
            raise HTTPException(404, "실행 기록이 없거나 만료되었습니다.")
    if run.result is None:
        raise HTTPException(503, "취소가 확인되지 않았습니다. 같은 실행에서 다시 시도하세요.")
    return run.view(booking_v2=v2)
