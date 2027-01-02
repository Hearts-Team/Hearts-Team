"""반복 업무와 재검토 시각 관리.

지금은 연결된 서비스를 정해진 간격으로 확인해, 새 소식을 저장하고 판단까지 잇는 일만 한다. 무엇을
가져올지는 integration의 수집기가 정한다. 서버는 아직 이 코드를 실행하지 않는다.
"""

import asyncio
import logging
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from langchain_core.language_models import BaseChatModel

from app.contracts import Scope
from app.core.usage import log_phase
from app.integration.collect import Source, collect

from .detection import Sleep
from .inbox import Inbox, metadata, notices, signals
from .watch import Watcher, detect

logger = logging.getLogger(__name__)

# 새 소식을 늦어도 이만큼 뒤에는 가져온다. 사용자가 늘어 요청이 많아지면 늘린다(임시값).
INTERVAL = timedelta(minutes=1)


@dataclass(frozen=True)
class Connection:
    """정해진 간격으로 확인할 계정의 서비스 하나. 응답을 기다리는 시간은 source가 제한한다."""

    scope: Scope
    source: Source
    # 읽던 위치가 너무 오래되어 이어서 읽을 수 없다는 오류. 서비스마다 다르다.
    expired: tuple[type[Exception], ...] = ()


class Scheduler:
    """프로그램 하나에서만 실행한다. 둘이면 같은 소식을 두 번 판단할 수 있다."""

    def __init__(
        self,
        engine: sa.Engine,
        model: BaseChatModel | None,
        connections: Callable[[], Sequence[Connection]],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Sleep = asyncio.sleep,
    ):
        self._inbox = Inbox(engine, now)
        self._watcher = Watcher(engine, now)
        self._model = model
        self._connections = connections
        self._now = now
        self._sleep = sleep

    async def run(self, every: timedelta = INTERVAL, after: Callable[[], None] = lambda: None):
        """멈출 때까지 every마다 확인한다. after는 한 번 마칠 때마다 부른다."""
        while True:
            started = time.monotonic()
            try:
                await self.tick()
                after()
            except Exception as error:
                # 오류의 글에 소식의 내용이 섞일 수 있어 종류만 남긴다.
                logger.error("이번 확인을 마치지 못함, 다음에 다시 함: %s", type(error).__name__)
            # 판단이 every보다 오래 걸려도 밀린 횟수만큼 몰아서 하지 않는다.
            spent = time.monotonic() - started
            await self._sleep(max(0.0, every.total_seconds() - spent))

    async def tick(self) -> None:
        """모든 서비스를 한 번 확인하고, 저장된 소식을 판단한다."""
        with log_phase("scheduler", background=True):
            connections = list(self._connections())
            await asyncio.gather(*map(self._collect, connections))
            # 하나도 가져오지 못했어도 전에 남은 소식을 판단하고 기한이 다가온 일을 찾는다.
            until = partial(self._collected_until, connections)
            await detect(self._inbox, self._watcher, self._model, until, sleep=self._sleep)
            self._inbox.purge()

    async def _collect(self, connection: Connection) -> None:
        """한 서비스가 실패해도 다른 서비스는 계속한다. 읽던 위치가 그대로라 다음에 이어서 읽는다."""
        name = connection.source.name
        try:
            with log_phase("collect"):
                count = await self._read(connection)
        except Exception as error:
            logger.warning("%s 확인 실패, 다음에 다시 함: %s", name, type(error).__name__)
            return
        if count is None:
            logger.info("%s에서 읽는 동안 연결이 끊겼거나 다른 실행이 먼저 읽어 버림", name)
        elif count:
            logger.info("%s에서 새 소식 %d개", name, count)

    async def _read(self, connection: Connection) -> int | None:
        scope, source = connection.scope, connection.source
        # 읽는 동안 온 소식은 빠졌을 수 있으므로 읽기 시작한 때까지만 모두 가져왔다고 본다.
        started = self._now()
        before, lost = self._inbox.cursor(scope, source.name), False
        # 수집기는 응답을 기다리는 동안 스레드를 붙잡는다. 여기서 바로 부르면 다른 일도 모두 멈춘다.
        try:
            events, after = await asyncio.to_thread(collect, source, scope, before)
        except connection.expired:
            logger.warning("%s의 이력이 지워져 지금부터 다시 읽음. 놓친 소식이 있음", source.name)
            events, after = await asyncio.to_thread(collect, source, scope, None)
            lost = True
        return self._inbox.advance(scope, source.name, events, before, after, started, lost)

    def _collected_until(
        self, connections: Sequence[Connection], user_id: UUID, assistant_id: UUID
    ) -> datetime | None:
        """그 사용자의 모든 계정에서 빠짐없이 가져온 시각. 한 계정이라도 모르면 None이다."""
        found = [
            self._inbox.collected_until(connection.scope, connection.source.name)
            for connection in connections
            if (connection.scope.user_id, connection.scope.assistant_id) == (user_id, assistant_id)
        ]
        return min(found) if found and None not in found else None


def show(engine: sa.Engine, since: datetime, scope: Scope) -> None:
    """개발자 콘솔에도 원문이나 모델의 판단 이유를 보내지 않는다."""
    owned = sa.and_(
        notices.c.user_id == scope.user_id,
        notices.c.assistant_id == scope.assistant_id,
        notices.c.account_id == scope.account_id,
    )
    judged = (
        sa.select(sa.func.count()).select_from(notices).where(owned, notices.c.judged_at >= since)
    )
    cases = sa.select(notices.c.case_id).where(owned)
    found = (
        sa.select(sa.func.count())
        .select_from(signals)
        .where(
            signals.c.found_at >= since,
            signals.c.verdict.is_not(None),
            signals.c.case_id.in_(cases),
            sa.or_(signals.c.other_case_id.is_(None), signals.c.other_case_id.in_(cases)),
        )
    )
    with engine.connect() as conn:
        notices_count, signals_count = conn.scalar(judged), conn.scalar(found)
    if notices_count or signals_count:
        logger.info("판단한 소식 %d건, 확인한 문제 %d건", notices_count, signals_count)


def main() -> None:
    """개발자 컴퓨터에서 테스트 계정의 새 메일을 정해진 간격으로 확인한다.

    실제 모델을 부르므로 새 메일이 올 때마다 요금이 들고, 제목과 보낸 사람이 역할별로 설정한 모델 제공자에게 간다.
    """
    from app.core.config import ModelRoutes
    from app.core.quota import QuotaSettings
    from app.integration.connectors.gmail import GmailApi, GmailChanges, HistoryExpired
    from app.integration.oauth import SECRETS, GoogleToken, OAuthError

    logging.basicConfig(format="%(asctime)s %(message)s")
    logging.getLogger("app").setLevel(logging.INFO)
    logging.getLogger("uvicorn.error.hearts.events").setLevel(logging.INFO)
    try:
        source = GmailChanges(GmailApi(GoogleToken.load()))
        ModelRoutes.load()
        QuotaSettings.load()
    except (OAuthError, ValueError) as error:
        sys.exit(str(error))
    scope = Scope(
        user_id=uuid5(NAMESPACE_URL, "hearts:dev:user"),
        assistant_id=uuid5(NAMESPACE_URL, "hearts:dev:assistant"),
    )
    path = SECRETS / "proactivity.db"
    # 메일 제목이 들어가므로 나만 읽을 수 있게 만든다.
    path.touch(mode=0o600)
    engine = sa.create_engine(f"sqlite:///{path}", hide_parameters=True)
    metadata.create_all(engine)
    shown = datetime.now(UTC)

    def after() -> None:
        nonlocal shown
        since, shown = shown, datetime.now(UTC)
        show(engine, since, scope)

    scheduler = Scheduler(engine, None, lambda: [Connection(scope, source, (HistoryExpired,))])
    print(f"{INTERVAL.total_seconds():.0f}초마다 새 메일을 확인합니다. Ctrl+C로 멈춥니다.")
    try:
        asyncio.run(scheduler.run(after=after))
    except KeyboardInterrupt:
        print("멈췄습니다. 다시 실행하면 이어서 확인합니다.")


if __name__ == "__main__":
    #   uv run --locked python -m app.proactivity.scheduler
    main()
