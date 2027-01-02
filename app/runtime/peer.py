"""추가 7a 배정기. python -m app.runtime.peer 로 독립 기동·종료한다."""

import asyncio
import os
import signal
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from psycopg_pool import AsyncConnectionPool
from pydantic import TypeAdapter

from app.core.server_logging import protect_server_logs

from .checkpoint import _runtime_url
from .cluster import REGISTER, Assignment, runtime_dir
from .queue.commands import Registry
from .queue.pool import WorkerPool
from .queued_turn import _KEY, _Jobs

_READY = TypeAdapter(list[UUID])


class _Versions(Registry):
    # 이 프로세스는 배정만 담당한다. 원 실행의 입력 권한·모델·도구는 소유자가 검사한다.
    def keys(self):
        return [_KEY]


class PeerJobs(_Jobs):
    def __init__(self, pool, directory: Path):
        super().__init__(pool, _Versions())
        self.socket = directory / "tickets.sock"
        self.instance = None
        self.candidates = self.eligible
        self._checked = False

    async def exchange(self, ticket=None) -> bytes:
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_unix_connection(self.socket, limit=16384)
        try:
            if self.instance is None:
                writer.write(REGISTER)
            else:
                call = Assignment(version=1, instance=self.instance, ticket=ticket)
                writer.write(call.model_dump_json().encode() + b"\n")
            await writer.drain()
            reply = await reader.readline()
            if not reply.endswith(b"\n"):
                raise RuntimeError("원 실행부의 확인 응답이 없습니다.")
            return reply[:-1]
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def register(self):
        # 원 실행부가 소켓의 프로세스를 확인하고 새 기동 ID를 발급한다.
        async with asyncio.timeout(6):
            self.instance = UUID((await self.exchange()).decode())
        return self.instance

    async def eligible(self) -> list[UUID]:
        async with asyncio.timeout(6):
            return _READY.validate_json(await self.exchange())

    async def sweep(self):
        # 수거는 소유자만 한다. 같은 DB에 등록된 기동·처리기인지 활성화 전에도 확인한다.
        if not self._checked:
            await self.eligible()
            self._checked = True


class PeerPool(WorkerPool):
    async def run(self):
        try:
            await super().run()
        finally:
            if self.instance_id and not self.ready.is_set():
                await self.queue.retire_unstarted(self.instance_id)

    async def _execute(self, ticket):
        # 원 실행부가 같은 티켓으로 진입·갱신·정산한다. 응답이 없으면 반납하거나 재전송하지 않는다.
        if await self.queue.exchange(ticket) != str(ticket.claim_id).encode():
            raise RuntimeError("원 실행의 정산을 확인할 수 없습니다.")


async def run():
    url = _runtime_url()
    if not url or os.getenv("PLAYGROUND_MODE") != "shared":
        raise RuntimeError("추가 배정기에는 공유 모드와 Runtime PostgreSQL이 필요합니다.")
    directory = runtime_dir()
    async with AsyncConnectionPool(
        url,
        min_size=1,
        max_size=3,
        open=False,
        timeout=5,
        kwargs={
            "autocommit": True,
            "connect_timeout": 3,
            "prepare_threshold": None,
            "options": "-c search_path=runtime -c statement_timeout=5000",
        },
    ) as pool:
        workers = PeerPool(PeerJobs(pool, directory))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, workers.stop)
        try:
            await workers.run()
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)


if __name__ == "__main__":
    protect_server_logs()
    try:
        asyncio.run(run())
    except Exception:
        raise SystemExit("7a 배정기 기동 또는 종료를 확인하지 못했습니다.") from None
