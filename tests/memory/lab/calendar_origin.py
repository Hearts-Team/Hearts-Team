"""작업자와 별개로 시험 진행자가 소유하는 가상 일정. 실제 Google 커넥터의 HTTP 경계만 대체한다."""

import asyncio
import json
import multiprocessing
import signal
from dataclasses import dataclass
from datetime import timedelta

import httpx

from app.integration.connectors.google_calendar import MARK, GoogleCalendar
from tests.integration.test_google_calendar import DENTAL, NOW


@dataclass(frozen=True)
class Entry:
    kind: str
    revision: str
    start: str
    end: str
    marker: str | None
    condition: str | None = None


class CalendarOrigin:
    """하나의 승인 대상. 같은 요청도 조건이 맞으면 매번 적용한다."""

    def __init__(self, action, *, lose=None):
        self.scope = action.scope
        self.event = DENTAL.copy()
        self.log: list[Entry] = []
        self.lose = lose
        self.offline = False

    def record(self, kind, condition=None):
        private = self.event.get("extendedProperties", {}).get("private", {})
        self.log.append(
            Entry(
                kind,
                self.event["etag"],
                self.event["start"]["dateTime"],
                self.event["end"]["dateTime"],
                private.get(MARK),
                condition,
            )
        )

    def edit(self, start, end):
        window = {"start": {"dateTime": start}, "end": {"dateTime": end}}
        self._apply("external", self.event | window)

    def _apply(self, actor, body):
        revision = int(self.event["etag"].strip('"')) + 1
        self.event = body | {"etag": f'"{revision}"'}
        self.record(actor)

    def handle(self, method, target, condition, body):
        # 버전 확인과 적용 사이에 다른 요청을 처리하지 않는다.
        if target != self.event["id"]:
            self.record("missing")
            return 404, {}
        if method == "GET":
            self.record("unavailable" if self.offline else "read")
            return (503, {}) if self.offline else (200, self.event)
        assert method == "PUT"
        self.record("attempt", condition)
        loss, self.lose = self.lose, None
        if loss == "before":
            self.record("lost")
            return None
        if condition is not None and condition != self.event["etag"]:
            self.record("conflict", condition)
            return 412, {}
        self._apply("apply", body)
        if loss == "after":
            self.record("lost")
            return None
        self.record("response")
        return 200, self.event

    def connector(self, *, transport=None):
        # 각 worker가 연 연결만 새로 만든다. 원본과 이력은 공유한다.
        return connector(
            self.scope, transport or self.handle, lambda: NOW + timedelta(seconds=len(self.log))
        )

    @property
    def history(self):
        return [row.kind for row in self.log]


def connector(scope, dispatch, clock):
    def send(request):
        # 계정 인증 정보는 작업자 경계 밖으로 전달하지 않는다.
        result = dispatch(
            request.method,
            request.url.path.rsplit("/", 1)[-1],
            request.headers.get("If-Match"),
            json.loads(request.content) if request.content else None,
        )
        if result is None:
            raise httpx.ReadTimeout("synthetic loss", request=request)
        status, body = result
        return httpx.Response(status, json=body)

    return GoogleCalendar(
        {scope.account_id: lambda: "synthetic"},
        http=httpx.AsyncClient(transport=httpx.MockTransport(send)),
        now=clock,
    )


def _worker(pipe, action, write):
    def dispatch(*request):
        pipe.send(request)
        return pipe.recv()

    asyncio.run(write(connector(action.scope, dispatch, lambda: NOW), action))


def interrupt_update(source, action, write=GoogleCalendar.update):
    """원본은 부모에 두고 자식이 변경 응답을 받기 전에 강제 종료한다."""
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    with parent, child:
        process = ctx.Process(target=_worker, args=(child, action, write))
        process.start()
        child.close()
        try:
            assert parent.poll(30)
            parent.send(source.handle(*parent.recv()))
            assert parent.poll(10)
            lost = source.lose is not None
            reply = source.handle(*parent.recv())
            assert (reply is None) == lost
            if reply is not None:
                source.record("withheld")
            assert "attempt" in source.history
            assert process.is_alive()
        finally:
            process.kill()
            process.join(timeout=10)
        assert process.exitcode == -signal.SIGKILL
        process.close()
