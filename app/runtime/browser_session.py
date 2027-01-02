"""한 7a 턴의 공개 브라우저 호출을 하나의 기능 명령과 Unix 연결에 묶는다."""

import asyncio
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from app.core.worker import active_turn
from app.interaction.computer_use import transport

from .queue.commands import Rejected
from .queue.features import BrowserClosed, BrowserOpen, Command, Service, prepare


@dataclass
class Binding:
    request: BrowserOpen
    command: Command | None = None
    result: BrowserClosed | None = None
    consumed: bool = False


@dataclass(frozen=True, eq=False)
class BrowserService(Service):
    original: Callable[[Command], Binding | None]

    @classmethod
    def for_turns(cls, turns):
        def original(cmd):
            turn = turns.get(cmd.input_id)
            if (
                not turn
                or turn.closed
                or turn.scope != cmd.scope
                or turn.queue_id != cmd.ticket.run_id
                or cmd.scope.account_id is not None
            ):
                return None
            return turn.browsers.get(cmd.key.command_id)

        def allowed(cmd):
            binding = original(cmd)
            return bool(
                binding
                and binding.request == cmd.request
                and (binding.command is None or binding.command == cmd)
            )

        # 등록된 원 명령의 정리는 턴이 취소되어도 가능하다. 자료 조회 권한은 주지 않는다.
        return cls(
            service_id=uuid5(NAMESPACE_URL, "hearts:public-browser"),
            generation=1,
            allowed=allowed,
            may_stop=lambda cmd: isinstance(cmd.request, BrowserOpen),
            execute=None,
            original=original,
        )

    def validate(self, cmd, receipt, result):
        super().validate(cmd, receipt, result)
        binding = self.original(cmd)
        if not binding or binding.result != result:
            raise Rejected(403, "FORBIDDEN")


def managed_browser(spec, turns, run_id, trace):
    """동일한 계획·관찰 검증기를 쓰되 잃어버린 세션에서 조작을 재생하지 않는다."""
    policy = spec.stepper

    def create(args, steps, model_calls):
        lease = active_turn.get()
        session = trace.session
        if (
            not lease
            or lease.run_id != run_id
            or lease.work.scope != trace.task.scope
            or not session
            or session.name != "browser_use"
            or steps
        ):
            raise Rejected(403, "FORBIDDEN")
        driver = policy.create(args, steps, model_calls)
        key = uuid5(run_id, f"browser/{session.index}")
        driver.session = BrowserSession(turns, lease, trace, key, policy.timeout)
        return driver

    return replace(spec, stepper=replace(policy, create=create, allow_reopen=False))


class BrowserSession:
    def __init__(self, turns, lease, trace, key, timeout):
        self.queue = turns._jobs
        self.service = turns.browser
        self.lease = lease
        self.trace = trace
        self.scope = lease.work.scope
        self.key = key
        self.binding = Binding(
            BrowserOpen(
                role="browser",
                branch_id=key,
                deadline=datetime.now(UTC) + timedelta(seconds=timeout),
            )
        )
        self.turn = turns._turns.get(lease.work.input_id)
        self.writer = self.receipt = self.proof = None
        self.sent = self.seen = 0
        self.starting = self.opened = self.closing = False

    async def _check(self):
        if not transport.enabled() or active_turn.get() is not self.lease:
            raise Rejected(403, "FORBIDDEN")
        await self.lease.check()
        if self.receipt:
            await self.service.confirm_start(self.queue, self.binding.command, self.receipt)
        self.trace.raise_if_stopped()

    async def ready(self, directory, queued):
        if self.writer:
            await self._check()
            return
        await self._check()
        # 최초 조작이 검증된 뒤에 등록한다. 조작 전 입력 오류는 정정할 수 있다.
        if not self.turn or self.turn.closed or self.key in self.turn.browsers:
            raise Rejected(409, "FEATURE_CONFLICT")
        if any(not previous.consumed for previous in self.turn.browsers.values()):
            raise Rejected(409, "FEATURE_UNCONFIRMED")
        self.turn.browsers[self.key] = self.binding
        service, cmd, fresh = await prepare(
            self.queue, self.lease.work.ticket, self.key, self.binding.request
        )
        if not fresh or service is not self.service:
            raise Rejected(409, "FEATURE_CONFLICT")
        self.binding.command = cmd
        self.receipt = await service.accept(self.queue, self.scope, cmd)
        # 연결만으로는 워커가 세션을 열지 않는다. 연결 거절은 시작 전 취소로 남긴다.
        self.reader, self.writer = await asyncio.open_unix_connection(
            directory / "worker.sock", limit=transport.MAX_MESSAGE
        )
        self.starting = True
        if not await service.start(self.queue, self.scope, cmd, self.receipt):
            self.starting = False
            raise Rejected(409, "FEATURE_CLOSED")
        await self._check()
        self.opened = True
        self._write({"session": str(self.receipt), "version": 1})
        await self.writer.drain()
        while "queue" in (reply := await self._read()):
            queued(reply["queue"])
        if reply != {"ready": str(self.receipt)}:
            raise Rejected(409, "FEATURE_MISMATCH")
        # 공용 엔진의 앞 세션이 정리되는 사이에 취소되었을 수 있다.
        await self._check()

    def _write(self, value):
        self.writer.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")

    async def _read(self):
        line = await self.reader.readline()
        if not line:
            raise ConnectionError("browser disconnected")
        data = json.loads(line)
        if not isinstance(data, dict):
            raise Rejected(409, "FEATURE_MISMATCH")
        if data.get("cleaned") == str(self.receipt) and set(data) in (
            {"cleaned", "proof"},
            {"cleaned", "proof", "error"},
        ):
            self.proof = UUID(data["proof"])
        return data

    def send(self, action):
        if self.sent != self.seen or self.proof or self.closing or "scope" in action:
            raise Rejected(409, "FEATURE_CLOSED")
        self.sent += 1
        self._write({"session": str(self.receipt), "seq": self.sent, "command": action})

    async def observe(self):
        await self.writer.drain()
        reply = await self._read()
        if (
            reply.get("session") != str(self.receipt)
            or type(reply.get("seq")) is not int
            or reply["seq"] != self.sent
            or not isinstance(reply.get("observation"), dict)
        ):
            raise Rejected(409, "FEATURE_MISMATCH")
        await self._check()
        self.seen = self.sent
        return reply["observation"]

    async def _clean(self):
        if not self.opened or self.proof:
            return
        # 연결 종료 자체는 증거가 아니다. 중단 직전에 도착한 관찰은 폐기한다.
        async with asyncio.timeout(5):
            if not self.closing:
                self.closing = True
                self._write({"close": str(self.receipt)})
                await self.writer.drain()
            while not self.proof:
                await self._read()

    async def finish(self):
        if not self.binding.command:
            return
        if not self.sent or self.sent != self.seen:
            raise Rejected(409, "FEATURE_UNCONFIRMED")
        await self._clean()
        await self._check()
        cmd = self.binding.command
        result = self.binding.result = BrowserClosed(
            receipt_id=self.receipt, cleaned=self.proof, steps=self.seen
        )
        service = self.service
        try:
            event = await service.finish(self.queue, self.scope, cmd, self.receipt, result)
            if event:
                await service.deliver(self.queue, self.scope, cmd, self.receipt, event)
        except Rejected as exc:
            if exc.code != "FEATURE_UNCONFIRMED":
                raise
        # 응답을 잃어도 대조만 한다. 동일한 조작이나 세션을 다시 시작하지 않는다.
        if await service.direct(self.queue, self.scope, cmd) != result:
            raise Rejected(409, "FEATURE_MISMATCH")
        self.binding.consumed = True

    async def close(self):
        # HTTP 취소와 큐의 중지 알림이 겹쳐도 소켓 정리와 증거 기록은 끝까지 기다린다.
        cleanup = asyncio.create_task(self._cleanup())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def _cleanup(self):
        try:
            try:
                await self._clean()
            finally:
                if self.writer:
                    self.writer.close()
                    with suppress(OSError, TimeoutError):
                        await asyncio.wait_for(self.writer.wait_closed(), 1)
        finally:
            if (cmd := self.binding.command) and not self.binding.consumed:
                await self.service.cancel(self.queue, self.scope, cmd)
                proof = self.proof
                if self.starting and not self.opened:
                    # 유일한 송신자가 연결을 닫을 때까지 첫 프레임을 쓰지 않았다.
                    # 이때만 원 예약을 미송신 근거로 사용한다. 송신 시도 후에는 워커 증거만 쓴다.
                    pending = await self.service.stop_pending(self.queue, self.scope, cmd)
                    if pending == self.receipt:
                        proof = cmd.key.reservation_id
                if proof:
                    await self.service.stopped(self.queue, self.scope, cmd, self.receipt, proof)
