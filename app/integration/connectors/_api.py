"""한 번의 제공자 요청만 기록한다. 도구의 최종 결과와 승인·반영 여부는 별개다."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPException
from time import monotonic
from typing import Literal

import httpx

from app.contracts.operations import ResourceReadError
from app.core.logging import PhaseResult
from app.core.usage import active_usage, keep_event


class ProviderError(ValueError):
    """HTTP 성공 응답 안의 제공자 오류."""


@dataclass(slots=True)
class ApiAttempt:
    name: Literal["tavily", "exa", "public_data", "odcloud", "hearts_agenda", "google_calendar"]
    op: Literal["search", "lookup", "list", "read", "update", "verify"]
    http_status: int | None = None
    empty: bool = False
    reason: Literal["parse_error", "provider_error", "page_limit"] | None = None
    _start: float = field(init=False)

    def __enter__(self):
        self._start = monotonic()
        return self

    @contextmanager
    def response_wait(self, deadline: asyncio.Timeout | None = None):
        """전송을 기다리는 실행에만 하위 단계를 추가한다. 기존 api 기록은 원래 부모에 남긴다."""
        tracker = active_usage.get()
        if tracker is None or self.name == "hearts_agenda":
            yield
            return
        if self.name in ("tavily", "exa"):
            stage = "search_api_wait"
        elif self.name == "google_calendar":
            stage = "calendar_api_wait"
        else:
            stage = "public_api_wait"
        result = PhaseResult(deadline=deadline)
        with tracker.log.phase(stage, result=result):
            try:
                yield
            except Exception as exc:
                result.error_code = {
                    "timeout": "TIMEOUT",
                    "http_error": "API_HTTP_ERROR",
                    "network_error": "API_NETWORK_ERROR",
                    "provider_error": "API_RESPONSE_ERROR",
                    "parse_error": "API_RESPONSE_ERROR",
                }.get(self._failure(exc))
                raise
            if self.http_status is not None and not 200 <= self.http_status < 300:
                result.status, result.error_code = "failed", "API_HTTP_ERROR"

    def _failure(self, error: BaseException | None) -> str | None:
        if isinstance(error, asyncio.CancelledError):
            return "cancelled"
        if isinstance(error, (TimeoutError, httpx.TimeoutException)):
            return "timeout"
        if self.reason:
            return self.reason
        if isinstance(error, httpx.HTTPStatusError) or (
            self.op != "search" and self.http_status is not None and self.http_status != 200
        ):
            return "http_error"
        if isinstance(error, (httpx.HTTPError, OSError, HTTPException)):
            return "network_error"
        if isinstance(error, ProviderError):
            return "provider_error"
        if isinstance(error, ResourceReadError):
            if isinstance(error.__context__, (httpx.HTTPError, TimeoutError)):
                return self._failure(error.__context__)
            return "parse_error" if error.code == "incomplete" else "provider_error"
        if isinstance(error, (ValueError, RecursionError, OverflowError)):
            return "parse_error"
        return "internal_error" if error else None

    def __exit__(self, exc_type, error, traceback):
        reason = self._failure(error)
        server = self.name == "hearts_agenda" or reason in {"internal_error", "page_limit"}
        status = self.http_status
        has_status = type(status) is int and 100 <= status <= 599
        keep_event(
            "api",
            name=self.name,
            op=self.op,
            duration_ms=round((monotonic() - self._start) * 1000),
            by="system" if reason == "cancelled" else "server" if server else "external",
            status="failed" if reason else "empty" if self.empty else "succeeded",
            **({"http_status": status} if has_status else {}),
            **({"reason": reason} if reason else {}),
        )
