"""한 호스트에서 API와 배정기를 분리해도 원 Run과 기능별 자원은 한 곳에서 관리한다."""

import asyncio
import json
import logging
import os
import stat
from contextlib import asynccontextmanager, suppress
from contextvars import Context
from pathlib import Path
from typing import Literal
from uuid import UUID

from psycopg import Error as DatabaseError
from starlette.requests import HTTPConnection

from .checkpoint import _SERVER_LOCK, _runtime_url
from .peer_watch import PeerWatch, observe, peer_pid
from .queue.commands import Record, Rejected, Ticket
from .queue.jobs import current, locked
from .queue.store import one
from .queued_turn import _KEY, TurnQueue

logger = logging.getLogger(__name__)
REGISTER = f"register 1 {_KEY}\n".encode()


def runtime_dir() -> Path:
    path = Path(os.getenv("HEARTS_RUNTIME_DIR", ""))
    if path.is_absolute() and path.exists():
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077:
            return path
    raise RuntimeError(
        "HEARTS_RUNTIME_DIR에 실행 계정 전용 디렉터리(0700)의 절대 경로가 필요합니다."
    )


def install_owner(app):
    if not _runtime_url():
        raise RuntimeError("공유 실행에는 Runtime PostgreSQL이 필요합니다.")
    app.state.cluster = Owner(runtime_dir())
    app.add_middleware(SocketHeaders)


class SocketHeaders:
    """Unix 구간에서 대소문자가 유지되는 헤더도 ASGI 규격대로 검사한다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            scope["headers"] = [(key.lower(), value) for key, value in scope["headers"]]
        await self.app(scope, receive, send)


class Assignment(Record):
    version: Literal[1]
    instance: UUID
    ticket: Ticket | None = None


class Owner:
    version = "hearts-1"

    def __init__(self, directory: Path):
        self.directory = directory
        self.connection = None
        self.turns: TurnQueue | None = None
        self.serving = False
        self.clients: set[asyncio.Task] = set()
        self.executing: set[UUID] = set()
        self.peers: dict[UUID, PeerWatch] = {}

    async def available(self, request: HTTPConnection | None = None) -> bool:
        # HTTP와 7b 모두 지정한 로컬 소켓만 연다. TCP 또는 다른 앱으로 우회하지 않는다.
        if request is not None and request.scope.get("server") != (
            str(self.directory / "owner.sock"),
            None,
        ):
            return False
        return self.serving and self.turns.available and await self.owns_lock() and self.serving

    async def owns_lock(self) -> bool:
        try:
            async with asyncio.timeout(4):
                # 잠금용 세션을 다시 만들거나 잠금을 중첩 획득하지 않는다.
                result = await self.connection.execute(
                    """SELECT NOT pg_is_in_recovery()
                           AND current_setting('transaction_read_only')='off'
                           AND EXISTS (SELECT FROM pg_locks WHERE locktype='advisory'
                               AND pid=pg_backend_pid() AND granted AND objsubid=2
                               AND classid::bigint=%s AND objid::bigint=%s)""",
                    _SERVER_LOCK,
                )
                return await result.fetchone() == (True,)
        except (DatabaseError, TimeoutError):
            return False

    def bind(self, connection, turns: TurnQueue):
        if connection is None or turns is None:
            raise RuntimeError("공유 실행의 DB와 대기열이 필요합니다.")
        self.connection, self.turns = connection, turns
        turns._jobs.candidates = self.candidates
        turns._jobs.owns_lock = self.owns_lock

    def ready(self):
        return {
            turn.queue_id: ref
            for ref, turn in self.turns._turns.items()
            if turn.queue_id
            and turn.admitted.is_set()
            and not turn.closed
            and turn.task is None
            and turn.queue_id not in self.turns._jobs.unconfirmed
        }

    async def candidates(self):
        # 원 배정기는 미확정 접수를 제외한 전체를 대조한다. 응답 유실로 원 참조가
        # 사라진 작업도 기존 enter의 권한 검사에서 실행 없이 종료해야 한다.
        return None if await self.available() else []

    @asynccontextmanager
    async def running(self):
        # 모든 복원 참조를 연결한 뒤 한 곳에서 스키마와 첫 배정기를 준비한다.
        await self.turns.start()
        self.serving = True
        try:
            if not await self.available():
                raise RuntimeError("Runtime 쓰기 DB와 소유권을 확인하지 못했습니다.")
            server = await asyncio.start_unix_server(
                self._serve, path=self.directory / "tickets.sock", limit=2048
            )
            supervisor = asyncio.create_task(self._supervise())
            try:
                yield
            finally:
                self.serving = False
                server.close()
                clients = (supervisor, *self.clients)
                for task in clients:
                    task.cancel()
                await asyncio.gather(*clients, return_exceptions=True)
                for peer in self.peers.values():
                    peer.close()
                self.peers.clear()
                await server.wait_closed()
        finally:
            self.serving = False

    async def _register(self, writer) -> bytes:
        if not await self.available():
            raise RuntimeError("원 실행부를 확인하지 못했습니다.")
        # 기존 기동 ID를 받아 감독 대상으로 바꾸지 않는다. 새 ID를 알려 주기 전에
        # 이 연결을 연 프로세스의 커널 핸들을 고정한다.
        try:
            peer = observe(writer)
        except OSError:
            peer = None
            logger.warning("7a 배정기 종료 감시 불가. 미확인 티켓은 자동 회수하지 않습니다.")
        try:
            instance = await self.turns._jobs.register()
        except BaseException:
            if peer:
                peer.close()
            raise
        if peer:
            self.peers[instance] = peer
        return str(instance).encode()

    async def _supervise(self):
        warned = set()
        while True:
            await asyncio.sleep(0.5)
            for instance, peer in tuple(self.peers.items()):
                try:
                    # 검증 중인 호출과 실행 취소 후 자식 정리까지 모두 끝나야 한다.
                    if not peer.finished() or peer.pending or not await self.available():
                        continue
                    async with self.turns._jobs.transaction() as cur:
                        needs_proof = await one(
                            cur,
                            """SELECT 1 FROM runtime.rt_instance WHERE instance_id=%s
                               AND handlers=ARRAY[%s]::text[]
                               AND (status<>'stopped' OR exit_proof IS NOT NULL)""",
                            (instance, _KEY),
                        )
                    if needs_proof:
                        try:
                            await self.turns._jobs.confirm_exit(instance, peer.proof)
                        except Rejected as exc:
                            if exc.code != "EXIT_CONFLICT":
                                raise
                            # 다른 감독 증거를 덮어쓰거나 같은 충돌을 계속 재시도하지 않는다.
                            logger.warning("7a 배정기 종료 증거 충돌. 기존 기록을 유지합니다.")
                except (OSError, DatabaseError, Rejected, TimeoutError):
                    # 응답을 잃어도 같은 기동과 증거로만 재확인한다.
                    if instance not in warned:
                        logger.warning("7a 배정기 종료 확인 보류")
                        warned.add(instance)
                    continue
                warned.discard(instance)
                self.peers.pop(instance)
                peer.close()

    async def _validate(self, call: Assignment) -> bytes | Ticket | None:
        if call.instance == self.turns._workers.instance_id or not await self.available():
            return None
        async with self.turns._jobs.transaction() as cur:
            if not await one(
                cur,
                """SELECT 1 FROM runtime.rt_instance WHERE instance_id=%s
                    AND status IN ('starting','active','draining') AND exit_proof IS NULL
                    AND handlers=ARRAY[%s]::text[]""",
                (call.instance, _KEY),
            ):
                return None
            if not (ticket := call.ticket):
                return json.dumps([str(ref) for ref in self.ready()]).encode()
            if ticket.instance_id != call.instance or ticket.claim_id in self.executing:
                return None
            run, row = await locked(cur, ticket)
            if not row or row["entry_id"] or run["handler"] != _KEY:
                return None
            if run["state"] == "ended":
                # 진입 전에 취소된 티켓의 반납만 허용한다.
                return str(ticket.claim_id).encode()
            if not current(run, row):
                return None
            ref = self.ready().get(ticket.run_id)
            if not ref or run["request"]["input_id"] != str(ref):
                await self.turns._jobs._return(cur, ticket)
                return str(ticket.claim_id).encode()
            return ticket

    async def _execute(self, reader, ticket):
        # 진입에서 다시 잠그고 실행권과 소유 범위를 검사한다. 긴 작업 중 DB 잠금은 없다.
        if not self.serving or ticket.claim_id in self.executing:
            return None
        self.executing.add(ticket.claim_id)
        try:
            async with asyncio.TaskGroup() as group:
                execution = group.create_task(
                    self.turns._workers._execute(ticket), context=Context()
                )
                disconnected = group.create_task(reader.read(1))
                await asyncio.wait((execution, disconnected), return_when=asyncio.FIRST_COMPLETED)
                if not execution.done():
                    execution.cancel()
                    return None
                disconnected.cancel()
            execution.result()
            return str(ticket.claim_id).encode()
        finally:
            self.executing.remove(ticket.claim_id)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        # 연결 하나에서 한 번만 처리한다. 입력·로그인·실행 본문은 배정기에 넘기지 않는다.
        task = asyncio.current_task()
        self.clients.add(task)
        peer = None
        try:
            async with asyncio.timeout(5):
                line = await reader.readline()
                if line == REGISTER:
                    reply = await self._register(writer)
                else:
                    call = Assignment.model_validate_json(line)
                    if watch := self.peers.get(call.instance):
                        if watch.finished() or watch.pid != peer_pid(writer):
                            return
                        peer = watch
                        peer.pending += 1
                    reply = await self._validate(call)
            if isinstance(reply, Ticket):
                if peer and peer.finished():
                    return
                reply = await self._execute(reader, reply)
            if reply is not None:
                writer.write(reply + b"\n")
                await writer.drain()
        except Exception:
            # 연결 유실을 성공이나 종료 증명으로 해석하지 않는다.
            return
        finally:
            if peer:
                peer.pending -= 1
            writer.close()
            self.clients.discard(task)
            with suppress(OSError):
                await writer.wait_closed()
