"""API 서버의 미처리 예외는 출처와 허용된 분류만 기록한다."""

import asyncio
import logging

_ERROR_TYPES = (
    TimeoutError,
    ConnectionError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
    ExceptionGroup,
    asyncio.CancelledError,
)
_LIFESPAN_ERRORS = {
    "Application startup failed. Exiting.": "startup_failed",
    "Application shutdown failed. Exiting.": "shutdown_failed",
}


def _safe_error(record: logging.LogRecord) -> bool | logging.LogRecord:
    # 앱 시작·종료 실패는 traceback이 이미 본문에 들어 있어 exc_info가 없을 수 있다.
    if record.levelno < logging.ERROR and not (
        record.exc_info or record.exc_text or record.stack_info
    ):
        return True

    source = "ASYNCIO_ERROR" if record.name == "asyncio" else "UVICORN_ERROR"
    # 외부 예외의 클래스 이름이나 메시지를 그대로 출력하지 않는다.
    error_type = record.exc_info[0] if record.exc_info else type(record.msg)
    kind = next((cls.__name__ for cls in _ERROR_TYPES if error_type is cls), "other")
    if record.name == "uvicorn.error" and type(record.msg) is str:
        kind = _LIFESPAN_ERRORS.get(record.msg, kind)

    # Python 3.12 이상에서 필터는 모든 핸들러에 전달할 새 레코드를 반환할 수 있다.
    # 기존 인자, 예외 체인, 캐시된 문자열과 추가 필드는 복사하지 않는다.
    safe = logging.LogRecord(record.name, record.levelno, "", 0, f"{source} {kind}", (), None)
    safe.taskName = None
    return safe


def protect_server_logs() -> None:
    # 로거 필터는 하위 로거에서 전파된 공통 실행 이벤트에는 적용되지 않는다.
    for name in ("uvicorn.error", "asyncio"):
        logging.getLogger(name).addFilter(_safe_error)
