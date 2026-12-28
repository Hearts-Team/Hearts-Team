"""기억 구현을 이름으로 골라 같은 사건과 질의로 시험하는 교체 지점.

구현은 도착한 사건과 질의만 받는다. 정답, 파일 해시, 앞으로 올 사건은 받지 않는다.
"""

import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from langchain_core.language_models import BaseChatModel
from langgraph.store.base import BaseStore
from pydantic import AwareDatetime, Field, JsonValue, ValidationError

from app.contracts import Context, Event, Memory, Scope, Task, TaskSource
from app.contracts._base import Contract
from app.memory.conversation import FAILED_NOTE, use_memory
from app.memory.retrieval import build_context
from app.memory.store import AlreadyForgotten, MemoryStore


class ScopeMismatch(ValueError):
    """다른 사용자, 비서, 계정의 자료가 섞였다."""


class Refused(Exception):
    """구현에 전달하지 않은 사건. 빈 결과로 바꾸지 않고 이유를 알린다."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class IngestFailed(Exception):
    """사건을 반영하지 못했다. 제품은 답변을 위해 정상으로 끝나므로 따로 알린다."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class AccessViolation(Exception):
    """구현이 지금 쓸 수 없는 사건을 돌려줬다. 답변 모델에 보내면 안 된다."""

    def __init__(self, event_ids: list[str]):
        super().__init__("지금 쓸 수 없는 사건이 Context에 있습니다.")
        self.event_ids = event_ids


def origin(source: str) -> str | None:
    """기억을 만든 사건의 ID. 출처 표기로 알 수 없으면 None이다."""
    try:
        return str(UUID(source.removeprefix("chat:")))
    except ValueError:
        return None


@dataclass(frozen=True)
class Run:
    """구현에 공개하는 실행 정보."""

    run_id: str
    config: Mapping[str, JsonValue] = field(default_factory=dict)
    resources: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class Capabilities:
    # None이면 모든 출처를 받는다.
    sources: frozenset[str] | None
    persistent: bool
    # Memory.source에 원본을 chat:<사건 ID>로 남기는지. 남기지 않으면 권한 위반도 알 수 없다.
    traces_sources: bool
    token_budget: bool


class Adapter(Protocol):
    capabilities: Capabilities

    async def ingest(self, event: Event, *, at: datetime) -> None:
        """도착 시각에 반영을 끝낸다. 같은 사건이 다시 올 수 있다."""
        ...

    async def context(self, task: Task, *, at: datetime) -> Context:
        """그 시점의 기억을 읽는다. 저장 상태를 바꾸지 않는다."""
        ...


class Permission(Contract):
    allowed: bool
    from_: AwareDatetime = Field(alias="from")
    until: AwareDatetime | None
    revokes: list[UUID]


class Access:
    """실험 환경이 사건에 붙인 권한. 사용자가 말한 '잊어 줘'는 여기서 해석하지 않는다."""

    def __init__(self) -> None:
        self._permissions: dict[UUID, Permission] = {}
        self._revoked: set[UUID] = set()

    def admit(self, event: Event, *, at: datetime) -> None:
        """권한을 기록한다. 지금 쓸 수 없는 사건이면 Refused가 난다."""
        try:
            # 엄격하게 읽어 "true" 같은 글자를 허용으로 바꾸지 않는다.
            access = json.dumps(event.payload.get("access"))
            permission = Permission.model_validate_json(access, strict=True)
        except ValidationError:
            raise Refused("unsupported_access") from None
        self._permissions[event.event_id] = permission
        self._revoked.update(permission.revokes)
        if not self.allows(event.event_id, at=at):
            raise Refused("access_denied")

    def allows(self, event_id: UUID, *, at: datetime) -> bool:
        permission = self._permissions.get(event_id)
        return (
            permission is not None
            and permission.allowed
            and event_id not in self._revoked
            and permission.from_ <= at
            and (permission.until is None or at < permission.until)
        )


Factory = Callable[[Scope, Run, Access], AbstractAsyncContextManager[Adapter]]
FACTORIES: dict[str, Factory] = {}


def register(name: str) -> Callable[[Factory], Factory]:
    def add(factory: Factory) -> Factory:
        if name in FACTORIES:
            raise ValueError(f"이미 등록한 구현입니다: {name}")
        FACTORIES[name] = factory
        return factory

    return add


class _Checked:
    """모든 구현에 같은 범위, 출처, 권한 규칙을 적용한다."""

    def __init__(self, inner: Adapter, scope: Scope, access: Access):
        self._inner, self._scope, self._access = inner, scope, access
        self._arrived: datetime | None = None
        self.capabilities = inner.capabilities

    async def ingest(self, event: Event, *, at: datetime) -> None:
        self._check(event.scope, at)
        self._arrived = at
        self._access.admit(event, at=at)
        sources = self.capabilities.sources
        if sources is not None and event.source not in sources:
            raise Refused("unsupported_source")
        # 권한 정보는 실험 환경의 것이므로 구현과 모델에 보이지 않는다.
        payload = {key: value for key, value in event.payload.items() if key != "access"}
        await self._inner.ingest(event.model_copy(update={"payload": payload}), at=at)

    async def context(self, task: Task, *, at: datetime) -> Context:
        self._check(task.scope, at)
        context = await self._inner.context(task, at=at)
        if context.scope != self._scope:
            raise ScopeMismatch("구현이 다른 Scope의 Context를 돌려줬습니다.")
        if self.capabilities.traces_sources:
            found = [origin(memory.source) for memory in context.memories]
            denied = [i for i in found if i and not self._access.allows(UUID(i), at=at)]
            if denied:
                raise AccessViolation(denied)
        return context

    def _check(self, scope: Scope, at: datetime) -> None:
        if scope != self._scope:
            raise ScopeMismatch("이 구현을 연 Scope와 다릅니다.")
        if at.utcoffset() is None:
            raise ValueError("시각에는 시간대가 필요합니다.")
        if self._arrived is not None and at < self._arrived:
            raise ValueError("이미 받은 사건보다 앞선 시각은 새로 재생해야 합니다.")


@asynccontextmanager
async def open_adapter(variant: str, scope: Scope, run: Run) -> AsyncIterator[Adapter]:
    """사례마다 새로 열어 빈 상태에서 시작한다."""
    if variant not in FACTORIES:
        raise LookupError(f"등록하지 않은 구현입니다: {variant}")
    access = Access()
    async with FACTORIES[variant](scope, run, access) as adapter:
        yield _Checked(adapter, scope, access)


class _Nothing:
    capabilities = Capabilities(
        sources=None, persistent=False, traces_sources=True, token_budget=True
    )

    def __init__(self, scope: Scope):
        self._scope = scope

    async def ingest(self, event: Event, *, at: datetime) -> None:
        pass

    async def context(self, task: Task, *, at: datetime) -> Context:
        return Context(scope=self._scope)


@register("none")
@asynccontextmanager
async def _none(scope: Scope, run: Run, access: Access) -> AsyncIterator[Adapter]:
    yield _Nothing(scope)


class _Recent:
    capabilities = Capabilities(
        sources=frozenset({"conversation"}),
        persistent=False,
        traces_sources=True,
        token_budget=False,
    )

    def __init__(self, scope: Scope, access: Access):
        self._scope, self._access = scope, access
        self._events: dict[UUID, Event] = {}

    async def ingest(self, event: Event, *, at: datetime) -> None:
        # 다시 온 사건은 처음 온 순서를 지킨다.
        self._events.setdefault(event.event_id, event)

    async def context(self, task: Task, *, at: datetime) -> Context:
        for event in reversed(self._events.values()):
            if self._access.allows(event.event_id, at=at):
                memory = Memory(text=event.payload["text"], source=f"chat:{event.event_id}")
                return Context(scope=self._scope, memories=[memory])
        return Context(scope=self._scope)


@register("recent")
@asynccontextmanager
async def _recent(scope: Scope, run: Run, access: Access) -> AsyncIterator[Adapter]:
    yield _Recent(scope, access)


class Recorded:
    """시도한 저장의 누락을 드러낸다. 삭제 표시와 이미 잊은 말은 저장 시도가 아니다."""

    def __init__(self, store: BaseStore):
        self._store = store
        self.keys: list[str] = []
        self.new_keys: list[str] = []

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    async def aput(self, namespace, key, *args, **kwargs) -> None:
        if namespace[0] != "memories":
            return await self._store.aput(namespace, key, *args, **kwargs)
        new = await self._store.aget(namespace, key) is None
        self.keys.append(key)
        try:
            await self._store.aput(namespace, key, *args, **kwargs)
        except AlreadyForgotten:
            self.keys.remove(key)
            raise
        if new:
            self.new_keys.append(key)


class Hearts:
    """지금 제품이 쓰는 저장과 선별을 그대로 부른다."""

    capabilities = Capabilities(
        sources=frozenset({"conversation"}),
        persistent=True,
        traces_sources=True,
        token_budget=False,
    )

    def __init__(self, store: BaseStore, scope: Scope, model: BaseChatModel):
        self._scope, self._model, self._store = scope, model, store
        # 마지막 사건에서 저장하려 한 키
        self.written = Recorded(store)
        self.memories = MemoryStore(store, scope)

    async def ingest(self, event: Event, *, at: datetime) -> None:
        if event.source != "conversation":
            # 제품에 외부 사건을 기억으로 쓰는 경로가 없다. 발화로 바꿔 저장하지 않는다.
            raise Refused("unsupported_source")
        self.written = Recorded(self._store)
        text = event.payload["text"]
        task = Task(task_id=uuid4(), scope=event.scope, source=TaskSource.USER, goal=text)
        turn = await use_memory(task, event.event_id, self._model, self.written, clock=lambda: at)
        if turn.note == FAILED_NOTE:
            raise IngestFailed("extraction_failed")
        stored = await self.memories.load()
        if not stored.keys() >= set(self.written.keys):
            raise IngestFailed("write_failed")

    async def context(self, task: Task, *, at: datetime) -> Context:
        """읽기만 한다. use_memory로 물으면 질문이 기억으로 남아 다음 질의를 바꾼다."""
        active = await self.memories.load_active(at=at)
        return await build_context(task, list(active.values()), self._model, now=at)


@register("hearts")
@asynccontextmanager
async def _hearts(scope: Scope, run: Run, access: Access) -> AsyncIterator[Adapter]:
    yield Hearts(run.resources["store"], scope, run.resources["model"])
