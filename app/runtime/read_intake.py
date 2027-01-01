"""Playground 7a 가상 조회의 최초 제출과 공개 실행을 연결한다."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from app.contracts import Scope

from .queue.commands import Rejected, Request
from .queue.receipts import Intake, Status
from .queue.store import Commands

_PREFIX = "7a1451"
READ_KEY_PATTERN = _PREFIX + "__-____-8%"


def _read_key() -> UUID:
    # UUIDv8의 웹 조회 전용 영역. 재기동으로 메모리가 비어도 일반 실행으로 바꾸지 않는다.
    random = uuid4().hex
    return UUID(hex=_PREFIX + random[6:12] + "8" + random[13:])


def is_read_key(key: UUID) -> bool:
    return key.version == 8 and key.hex.startswith(_PREFIX)


@dataclass(repr=False)
class ReadAdmission:
    """한 제출 기회의 근거. 본문과의 대조값은 현재 프로세스 밖으로 내보내지 않는다."""

    scope: Scope
    owner_key: UUID | None
    digest: bytes
    expires: datetime
    evidence: UUID = field(default_factory=uuid4)
    run_id: UUID | None = None
    admitted: asyncio.Future[UUID | None] = field(default_factory=asyncio.Future)

    def current(self, scope: Scope, owner_key: UUID | None) -> bool:
        return (
            self.scope == scope and self.owner_key == owner_key and datetime.now(UTC) < self.expires
        )

    def authorize(self, scope, kind, evidence, target, payload):
        return (
            kind == "request"
            and scope == self.scope
            and evidence == self.evidence
            and datetime.now(UTC) < self.expires
            and (payload is None or payload == Request(name="playground.turn", input_id=evidence))
            and (
                not self.admitted.done()
                # 접수와 직후 조회 응답을 모두 잃었어도 조회만 다시 할 수 있다.
                or (
                    payload is None
                    and target is not None
                    and self.admitted.result() in (None, target)
                )
            )
        )

    def finish(self, queue_id: UUID | None) -> None:
        if not self.admitted.done():
            self.admitted.set_result(queue_id)


class ReadIntake:
    """원래 7c 가상 조회와 같이 서버가 종료되면 제출 근거도 사라진다."""

    def __init__(self, jobs: Commands):
        self.jobs = jobs
        self.entries: dict[UUID, ReadAdmission] = {}
        self._issuing = asyncio.Lock()

    async def issue(self, scope: Scope, owner_key: UUID | None, message: str) -> UUID:
        async with self._issuing:
            # 실행을 시작하지 않는 발급만으로 서버 메모리를 소진하지 않게 제한한다.
            if (
                len(self.entries) >= 1024
                or sum(item.scope == scope for item in self.entries.values()) >= 128
            ):
                raise Rejected(429, "USER_LIMIT")
            entry = ReadAdmission(
                scope,
                owner_key,
                sha256(message.encode()).digest(),
                datetime.now(UTC) + timedelta(hours=2),
            )
            key = await Intake(self.jobs, entry.authorize, new_key=_read_key).issue(
                scope, entry.evidence, expires_at=entry.expires
            )
            self.entries[key] = entry
            delay = (entry.expires - datetime.now(UTC)).total_seconds()
            asyncio.get_running_loop().call_later(delay, self.entries.pop, key, None)
            return key

    def require(self, key: UUID, scope: Scope, owner_key: UUID | None, message: str):
        entry = self.entries.get(key)
        if (
            not entry
            or not entry.current(scope, owner_key)
            or entry.digest != sha256(message.encode()).digest()
        ):
            raise Rejected(409, "KEY_CONFLICT")
        return entry

    async def status(self, key, scope, owner_key, runs) -> Status:
        unknown = Status(state="unknown_outcome")
        entry = self.entries.get(key)
        if not entry or not entry.current(scope, owner_key) or not entry.admitted.done():
            return unknown
        status = await Intake(self.jobs, entry.authorize).request_status(scope, key)
        # 큐는 턴마다 별도 ID를 쓴다. 외부에는 아직 열 수 있는 원 실행만 돌려준다.
        run = runs.get(entry.run_id)
        if (
            status.state != "accepted"
            or status.run_id is None
            or entry.admitted.result() not in (None, status.run_id)
            or run is None
            or run.expired
            or self.entries.get(key) is not entry
            or run.request_id != key
            or run.task.scope != scope
            or run.usage_key_id != owner_key
            or not entry.current(scope, owner_key)
        ):
            return unknown
        return Status(state="accepted", run_id=run.id)

    def forget(self, scope: Scope):
        for key, entry in list(self.entries.items()):
            if entry.scope == scope:
                del self.entries[key]
