"""채팅 첨부 파일의 업로드와 취소. 본문은 파일 바이트 그대로 받고 크기를 넘으면 바로 멈춘다."""

import asyncio
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated
from unicodedata import normalize
from urllib.parse import unquote
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request, Response
from starlette.requests import ClientDisconnect

from app.contracts.files import (
    FILE_TYPES,
    MAX_FILE_BYTES,
    FileKind,
    FileProblem,
    Files,
    FileSupport,
    FileView,
)
from app.core.config import ModelRole, ModelRoutes, default_mode
from app.integration.files import files_for

UPLOAD_PATHS = ("/runs/files", "/api/runs/files")
# 앱이 기다리는 시간과 같다. 10MB를 140kbps로 보내는 연결까지 받는다.
BODY_SECONDS = 600
# 멈춘 연결이 업로드 자리를 계속 차지하지 못하게 한다. 공용 서버의 Nginx와 같은 값이다.
IDLE_SECONDS = 30
MAX_NAME = 120
UNNAMED = "첨부 파일"
_UPLOAD_REFUSALS = {
    400: "incomplete_body",
    404: "storage_disabled",
    408: "upload_timeout",
    411: "length_required",
    413: "too_large",
    422: "invalid_file_id",
}

router = APIRouter(prefix="/runs/files", tags=["Agent Loop"])


def support(request: Request) -> FileSupport | None:
    """원본을 저장할 수 있고 기본 대화 모델이 사진을 읽을 때만 앱의 전송을 연다."""
    storage = getattr(request.state, "storage", None)
    if storage is None or storage.blobs is None:
        return None
    if not ModelRoutes.load(default_mode()).uses_openai(ModelRole.AGENT):
        return None
    return FileSupport()


def _declared_size(value: str) -> int | None:
    return int(value) if len(value) <= 8 and value.isdecimal() else None


def refused_size(request: Request) -> tuple[int, str] | None:
    """본문을 읽기 전에 알린 크기를 확인하고, 거절할 상태 코드와 안내를 돌려준다."""
    size = request.headers.get("content-length")
    if size is None:
        return 411, "파일 크기를 확인할 수 없어요. 다시 보내 주세요."
    if (declared := _declared_size(size)) is None or declared > MAX_FILE_BYTES:
        problem = FileProblem("too_large")
        return problem.status, problem.detail
    return None


def _upload_recorder(request: Request) -> Callable[..., None] | None:
    # 채팅 실행 전의 독립 요청이다. 전송 중 새로 동의해도 소급해 기록하지 않는다.
    records = getattr(request.state.storage, "records", None)
    if records is None:
        return None
    return records.bind(request.state.scope, uuid4(), started_at=datetime.now(UTC))


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


def _record_refusal(
    request: Request,
    record: Callable[..., None] | None,
    status: int,
    reason: str | None = None,
    received_size: int | None = None,
) -> None:
    if record is None:
        return
    # 라우터에 도달하기 전에는 헤더도 검증되지 않았다. 원문을 그대로 남기지 않는다.
    media_type = _media_type(request)
    length = request.headers.get("content-length", "")
    try:
        file_id = str(UUID(request.headers.get("x-file-id", "")))
    except ValueError:
        file_id = None
    record(
        "attachment",
        stage="upload",
        op="upload",
        status="failed" if status >= 500 else "refused",
        http_status=status,
        reason=reason or _UPLOAD_REFUSALS.get(status, "upload_failed"),
        by="server",
        file_id=file_id,
        input_type="image" if FILE_TYPES.get(media_type) == FileKind.IMAGE else "file",
        media_type=media_type if media_type in FILE_TYPES else None,
        declared_size=_declared_size(length),
        received_size=received_size,
    )


def record_upload_refusal(request: Request, status: int) -> None:
    """본문을 받기 전에 인증된 요청의 크기나 파일 번호를 거절한 경우."""
    _record_refusal(request, _upload_recorder(request), status)


def file_name(encoded: str | None) -> str:
    """경로와 제어 문자를 뺀 이름. 길면 확장자를 남기고 줄인다."""
    try:
        name = unquote(encoded or "", errors="strict")
    except UnicodeDecodeError:
        name = ""
    name = " ".join(re.split(r"[/\\]", normalize("NFC", name))[-1].split())
    # 글자 방향을 바꿔 확장자를 속이는 문자도 여기서 빠진다.
    name = "".join(char for char in name if char.isprintable())
    if len(name) > MAX_NAME:
        stem, dot, suffix = name.rpartition(".")
        ending = dot + suffix if stem and len(suffix) <= 10 else ""
        name = name[: MAX_NAME - len(ending)] + ending
    return name if name.strip(". ") else UNNAMED


async def _body(request: Request) -> bytes:
    # 알린 크기보다 길게 보내도 한도를 넘는 순간 멈춘다.
    chunks, size = [], 0
    now = asyncio.get_running_loop().time
    end = now() + BODY_SECONDS
    try:
        async with asyncio.timeout(IDLE_SECONDS) as limit:
            async for chunk in request.stream():
                limit.reschedule(min(now() + IDLE_SECONDS, end))
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise FileProblem("too_large")
                chunks.append(chunk)
    except TimeoutError:
        raise HTTPException(408, "파일을 받는 시간이 지났어요. 다시 보내 주세요.") from None
    except ClientDisconnect:
        raise HTTPException(400, "파일을 끝까지 받지 못했어요. 다시 보내 주세요.") from None
    return b"".join(chunks)


def _files(request: Request) -> Files:
    files = files_for(request.state.storage, request.state.scope)
    if files is None:
        raise HTTPException(404, "이 서버에서는 파일을 보낼 수 없어요.")
    return files


def _refused(problem: FileProblem) -> HTTPException:
    return HTTPException(problem.status, problem.detail)


@router.post(
    "",
    status_code=201,
    summary="채팅에 첨부할 파일 업로드",
    description=(
        "파일 바이트를 본문에 그대로 보냅니다. 응답을 받지 못했으면 같은 X-File-Id로 다시 보내세요. "
        "메시지로 보내지 않은 파일은 60분 뒤 지웁니다."
    ),
    responses={
        404: {"description": "파일 저장소를 설정하지 않은 서버"},
        409: {"description": "다른 내용에 쓴 X-File-Id"},
        411: {"description": "Content-Length 누락"},
        413: {"description": "10MB 초과"},
        415: {"description": "지원하지 않는 형식"},
        422: {"description": "암호가 걸렸거나, 손상됐거나, 50쪽을 넘는 파일 또는 잘못된 X-File-Id"},
        429: {"description": "보관할 수 있는 개수나 용량 초과"},
        503: {"description": "저장소를 확인하지 못했습니다. 같은 X-File-Id로 다시 보내세요."},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                media_type: {"schema": {"type": "string", "format": "binary"}}
                for media_type in FILE_TYPES
            },
        }
    },
)
async def upload_file(
    request: Request,
    file_id: Annotated[UUID, Header(alias="X-File-Id", description="앱이 만든 UUID")],
    name: Annotated[
        str | None,
        Header(alias="X-File-Name", description="UTF-8 파일 이름을 percent-encoding한 값"),
    ] = None,
) -> FileView:
    record = _upload_recorder(request)
    received_size = None
    try:
        files = _files(request)
        if refusal := refused_size(request):
            raise HTTPException(*refusal)
        media_type = _media_type(request)
        if media_type not in FILE_TYPES:
            raise FileProblem("unsupported")
        # 자리가 날 때까지 본문을 읽지 않는다.
        async with request.state.storage.upload_slots:
            data = await _body(request)
            received_size = len(data)
            saved = await files.add(file_id, file_name(name), media_type, data)
    except FileProblem as problem:
        _record_refusal(request, record, problem.status, problem.code, received_size)
        raise _refused(problem) from None
    except HTTPException as exc:
        _record_refusal(request, record, exc.status_code)
        raise
    if record:
        record(
            "attachment",
            stage="upload",
            op="upload",
            status="stored",
            http_status=201,
            by="server",
            file_id=str(file_id),
            input_type="image" if saved.kind == FileKind.IMAGE else "file",
            media_type=saved.media_type if saved.media_type in FILE_TYPES else None,
            size=saved.size,
            received_size=received_size,
        )
    return saved.view()


@router.delete(
    "/{file_id}",
    status_code=204,
    summary="보내지 않은 첨부 파일 삭제",
    responses={
        404: {"description": "파일이 없거나 보관 기간이 지났습니다."},
        503: {"description": "삭제를 확인하지 못했습니다. 다시 요청하세요."},
    },
)
async def delete_file(request: Request, file_id: UUID) -> Response:
    try:
        if not await _files(request).delete(file_id):
            raise FileProblem("missing")
    except FileProblem as problem:
        raise _refused(problem) from None
    return Response(status_code=204)
