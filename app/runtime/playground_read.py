"""Playground의 실제 조회에만 인증한 소유자의 원본 도구를 등록한다."""

from urllib.parse import urlsplit
from uuid import uuid4

from app.contracts import Scope, Task
from app.integration.connectors import schedule
from app.interaction.computer_use import transport
from app.memory import conversation

from .checkpoint import RuntimeStore, Storage
from .read_loop import run_read_request
from .read_tools import CalendarDays, PublicDocument, ReadTools


def _document(message: str) -> PublicDocument | None:
    # 주소는 사용자가 공백으로 구분한 한 개만 받는다. 모델이나 화면이 목적지를 바꿀 수 없다.
    urls = [word for word in message.split() if "://" in word]
    if not urls:
        return None
    (start,) = urls
    if (
        not transport.https(start)
        or not start.isascii()
        or not start.isprintable()
        or start.count("://") != 1
        or "?" in start
        or "#" in start
    ):
        raise ValueError
    parts = urlsplit(start)
    # 브라우저가 루트에 붙이는 / 외에는 다른 경로나 리디렉션을 근거로 삼지 않는다.
    destination = start if parts.path else start + "/"
    # 이 등록은 요청에 고정된다. 화면별 순번과 관찰 철회는 문서 검증기가 대조한다.
    return PublicDocument(start, destination, revision=lambda: 0)


class PlaygroundRead:
    """접수 날짜와 도구를 고정하고 처리 중 발생한 본인 일정 변경을 반영한다."""

    def __init__(self, scope: Scope, message: str, storage: Storage):
        has_calendar = isinstance(storage.store, RuntimeStore)
        if not has_calendar and not transport.enabled():
            raise LookupError
        self.task = Task(task_id=uuid4(), scope=scope, source="user", goal=message)
        self.received_at = conversation.now()
        self._listeners = storage.evidence_listeners
        self._version = 0
        document = _document(message)
        calendar = None
        if has_calendar and (days := schedule.personal_days(message)):
            calendar = CalendarDays(
                storage.store,
                self.received_at.astimezone(schedule.SEOUL).date(),
                days,
                revision=lambda: self._version,
            )
        self._progress = None
        self.catalog = ReadTools(
            owner=scope, document=document, calendar=calendar, report=self._frame
        )(self.task)

    def _frame(self, progress, jpeg, url):
        if self._progress:
            self._progress(progress, jpeg, url)

    def _changed(self, scope: Scope) -> None:
        if self.task.scope == scope:
            self._version += 1

    async def run(self, model, trace, routes, progress):
        self._progress = progress
        self._listeners.append(self._changed)
        try:
            return await run_read_request(
                self.task,
                model,
                trace=trace,
                routes=routes,
                tools=self.catalog.tools,
                options=self.catalog.options,
                coverage=self.catalog.coverage,
            )
        finally:
            self._progress = None
            self._listeners.remove(self._changed)
