"""사용자별 기억 저장소. 실행 상태와 같은 LangGraph store를 쓰되 보관 기간을 두지 않는다."""

from collections.abc import Iterable
from datetime import datetime
from typing import Self
from uuid import UUID, uuid4, uuid5

from langgraph.store.base import BaseStore
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator

from app.contracts import Memory, Scope

# 저장소는 개수 제한 없이 읽는 방법을 제공하지 않는다.
NO_LIMIT = 2**31 - 1
CONSENT_KEY = "sensitive"
# 민감정보는 저장 키로 구분한다. Memory에 필드를 더하면 이전 버전이 그 사용자의 기억을 모두 읽지 못한다.
SENSITIVE = "sensitive:"


class SensitiveConsent(BaseModel):
    """본인의 민감정보를 기억해도 되는지에 대한 선택. decided_at이 없으면 아직 고르지 않았다."""

    agreed: bool = Field(default=False, strict=True)
    decided_at: AwareDatetime | None = None
    # 철회한 뒤 다시 한 동의를 이전 동의와 구별한다. 시각은 같거나 되돌아갈 수 있다.
    decision_id: UUID | None = None

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if self.agreed and (self.decided_at is None or self.decision_id is None):
            raise ValueError("동의한 시각과 ID가 필요합니다.")
        return self


def _decide(saved: dict | None, agreed: bool, at: datetime) -> SensitiveConsent:
    """이미 한 동의는 그대로 둔다. 읽을 수 없는 기록은 동의로 보지 않는다."""
    try:
        previous = SensitiveConsent.model_validate(saved or {})
    except ValidationError:
        previous = SensitiveConsent()
    if agreed and previous.agreed:
        return previous
    return SensitiveConsent(agreed=agreed, decided_at=at, decision_id=uuid4())


def is_active(memory: Memory, at: datetime) -> bool:
    """만료 시각이 되는 순간부터 쓰지 않는다."""
    return memory.expires_at is None or at < memory.expires_at


async def delete_expired_memories(conn: AsyncConnection) -> int:
    """모든 사용자의 만료된 기억을 지우고 건수를 반환한다. 만료 판단은 is_active와 같다."""
    # 저장소의 expires_at 열은 비어 있다. 기억에 적힌 시각을 보므로 예전에 저장한 기억도 지운다.
    deleted = await conn.execute(
        "DELETE FROM store WHERE prefix LIKE 'memories.%' "
        "AND (value->>'expires_at')::timestamptz <= now()"
    )
    return deleted.rowcount


class MemoryStore:
    def __init__(self, store: BaseStore, scope: Scope):
        self.store = store
        # 사용자, 비서, 계정이 모두 같은 기억만 읽고 쓴다.
        owner = (
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id or "none"),
        )
        self.namespace = ("memories", *owner)
        self.consent_namespace = ("memory_consent", *owner)

    async def load(self) -> dict[str, Memory]:
        """저장한 순서대로 모든 기억을 반환한다. 아직 지우지 않은 만료 기억도 있으므로 모델에 보내지 않는다."""
        # 나눠 읽으면 그사이 만료된 기억이 지워질 때 뒤에 있던 유효한 기억을 건너뛴다.
        items = await self.store.asearch(self.namespace, limit=NO_LIMIT)
        items.sort(key=lambda item: item.created_at)
        return {item.key: Memory.model_validate(item.value) for item in items}

    async def load_active(self, *, at: datetime) -> dict[str, Memory]:
        """at에 유효한 기억만 저장한 순서대로 반환한다."""
        if at.utcoffset() is None:
            raise ValueError("조회 시각에는 시간대가 필요합니다.")
        return {key: m for key, m in (await self.load()).items() if is_active(m, at)}

    async def consent(self) -> SensitiveConsent:
        item = await self.store.aget(self.consent_namespace, CONSENT_KEY)
        return SensitiveConsent.model_validate(item.value) if item else SensitiveConsent()

    async def decide_consent(self, agreed: bool, *, at: datetime) -> SensitiveConsent:
        """선택을 저장한다. 동의하지 않으면 저장된 민감정보도 함께 지우며, 실패하면 둘 다 바뀌지 않는다."""
        pool = getattr(self.store, "conn", None)
        if pool is None:
            # 메모리 저장소의 동기 호출 사이에는 다른 작업이 끼어들지 않는다.
            saved = self.store.get(self.consent_namespace, CONSENT_KEY)
            decided = _decide(saved and saved.value, agreed, at)
            value = decided.model_dump(mode="json")
            self.store.put(self.consent_namespace, CONSENT_KEY, value, index=False)
            if not agreed:
                for item in self.store.search(self.namespace, limit=NO_LIMIT):
                    if item.key.startswith(SENSITIVE):
                        self.store.delete(self.namespace, item.key)
            return decided
        async with pool.connection() as conn, conn.transaction():
            # 첫 선택에는 잠글 행이 없으므로 먼저 만든다. 동시에 온 다른 첫 선택은 여기서 기다린다.
            await conn.execute(
                "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s) "
                "ON CONFLICT (prefix, key) DO NOTHING",
                (
                    ".".join(self.consent_namespace),
                    CONSENT_KEY,
                    Jsonb(SensitiveConsent().model_dump(mode="json")),
                ),
            )
            rows = await conn.execute(
                "SELECT value FROM store WHERE prefix = %s AND key = %s FOR UPDATE",
                (".".join(self.consent_namespace), CONSENT_KEY),
            )
            row = await rows.fetchone()
            decided = _decide(row and row["value"], agreed, at)
            value = decided.model_dump(mode="json")
            # 이 행을 잠근 채 지운다. 진행 중인 저장은 먼저 끝나 함께 지워지거나, 끝난 뒤의 선택을 본다.
            await conn.execute(
                "UPDATE store SET value = %s, updated_at = now() WHERE prefix = %s AND key = %s",
                (Jsonb(value), ".".join(self.consent_namespace), CONSENT_KEY),
            )
            if not agreed:
                await conn.execute(
                    "DELETE FROM store WHERE prefix = %s AND starts_with(key, %s)",
                    (".".join(self.namespace), SENSITIVE),
                )
        return decided

    async def remember(self, run_id: UUID, memories: Iterable[Memory]) -> None:
        """같은 실행에서 같은 말을 다시 저장해도 하나만 남는다."""
        for memory in memories:
            await self.store.aput(
                self.namespace,
                str(uuid5(run_id, memory.text)),
                memory.model_dump(mode="json"),
                index=False,
                ttl=None,
            )

    async def remember_sensitive(
        self, run_id: UUID, memory: Memory, consent: SensitiveConsent
    ) -> bool:
        """consent가 지금도 유효한 동의일 때만 저장한다. 철회한 뒤 다시 동의했으면 다른 동의다."""
        if not consent.agreed:
            return False
        key = f"{SENSITIVE}{uuid5(run_id, memory.text)}"
        value, expected = memory.model_dump(mode="json"), consent.model_dump(mode="json")
        pool = getattr(self.store, "conn", None)
        if pool is None:
            saved = self.store.get(self.consent_namespace, CONSENT_KEY)
            if saved is None or saved.value != expected:
                return False
            self.store.put(self.namespace, key, value, index=False)
            return True
        async with pool.connection() as conn:
            # 확인과 저장을 한 문장으로 한다. FOR SHARE는 저장이 끝날 때까지 철회를 기다리게 한다.
            written = await conn.execute(
                "INSERT INTO store (prefix, key, value) "
                "SELECT %s, %s, %s FROM store WHERE prefix = %s AND key = %s AND value = %s "
                "FOR SHARE "
                "ON CONFLICT (prefix, key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                (
                    ".".join(self.namespace),
                    key,
                    Jsonb(value),
                    ".".join(self.consent_namespace),
                    CONSENT_KEY,
                    Jsonb(expected),
                ),
            )
            return written.rowcount == 1

    async def forget(self, keys: Iterable[str]) -> list[str]:
        """지워진 것이 확인된 키만 반환한다. 지워졌는지 확인할 수 없으면 예외가 난다."""
        forgotten = []
        for key in keys:
            try:
                await self.store.adelete(self.namespace, key)
            except Exception:
                # 응답만 잃고 실제로는 지워졌을 수 있다.
                if await self.store.aget(self.namespace, key) is not None:
                    continue
            forgotten.append(key)
        return forgotten
