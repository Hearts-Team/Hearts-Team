"""모델에 고른 기억만 보낸다. 키·버전·Scope는 서버와 체크포인트 안에서만 쓴다."""

from collections.abc import Callable, Collection
from datetime import datetime

from langgraph.store.base import BaseStore
from pydantic import BaseModel, ConfigDict

from app.contracts import Memory, Scope
from app.core.bedrock_limiter import EvidenceChanged

from .store import MemoryStore, is_active


class MemoryChanged(RuntimeError):
    """이미 보낸 요청이나 승인안의 근거를 확인할 수 없다."""


class MemoryReduced(MemoryChanged, EvidenceChanged):
    """근거 일부가 지워지거나 만료됐다. 저장소를 읽지 못한 경우와 달리 나머지는 확인했다."""


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scope: Scope
    versions: dict[str, str]


class MemoryInput:
    """판단 한 건의 읽기 권한. 처음의 키와 버전 중 아직 유효한 것만 남긴다."""

    def __init__(self, store: BaseStore, evidence: Evidence, clock: Callable[[], datetime]):
        self.store = MemoryStore(store, evidence.scope)
        self.clock = clock
        self.original = self.current = evidence

    def restore(self, saved: dict, scope: Scope) -> None:
        evidence = Evidence.model_validate(saved)
        if evidence.scope != scope or evidence.scope != self.original.scope:
            raise MemoryChanged
        self.current = self.original = evidence

    @property
    def changed(self) -> bool:
        # 근거를 잃을 때만 current를 새 객체로 바꾼다. 빠진 키를 다시 받지 않는다.
        return self.current is not self.original

    def accept_current(self) -> None:
        """모델의 답이 아직 없을 때만 부른다. 남은 근거를 처음부터 고른 것으로 삼는다."""
        self.original = self.current

    async def _read_current(self) -> dict[str, Memory]:
        if not self.current.versions:
            return {}
        try:
            versions = {}
            active = await self.store.load_active(
                at=self.clock(), versions=versions, keys=self.current.versions
            )
            now = self.clock()  # DB를 기다리는 동안에도 만료될 수 있다.
        except Exception as exc:
            raise MemoryChanged from exc
        for key, version in self.current.versions.items():
            if key in active and (versions.get(key) != version or not is_active(active[key], now)):
                del active[key]
        if len(active) != len(self.current.versions):
            self.current = Evidence(
                scope=self.original.scope,
                versions={key: v for key, v in self.current.versions.items() if key in active},
            )
        return active

    async def refresh(self) -> dict[str, Memory]:
        # PostgreSQL의 키 조회 순서와 상관없이 처음 고른 순서로 보낸다.
        active = await self._read_current()
        return {key: active[key] for key in self.current.versions}

    async def positions(self) -> Collection[int]:
        live = await self._read_current()
        if not self.changed:
            return range(len(self.original.versions))
        return {i for i, key in enumerate(self.original.versions) if key in live}

    async def verify(self) -> None:
        """전송 대기나 응답 대기 중 바뀌었으면 기존 요청을 폐기한다."""
        previous = self.current
        await self._read_current()
        if self.current is not previous:
            raise MemoryReduced

    async def require_original(self) -> None:
        await self._read_current()
        if self.changed:
            raise MemoryChanged
