"""한 번의 제공자 요청만 기록한다. 도구의 최종 결과와 승인·반영 여부는 별개다."""

import asyncio
from dataclasses import dataclass, field
from http.client import HTTPException
from time import monotonic
from typing import Literal

import httpx

from app.contracts.operations import ResourceReadError
from app.core.usage import keep_event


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
