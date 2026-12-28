"""사용자별 기억 저장소. 실행 상태와 같은 LangGraph store를 쓰되 보관 기간을 두지 않는다."""

from collections.abc import Iterable
from datetime import datetime
from uuid import UUID, uuid5

from langgraph.store.base import BaseStore
from psycopg import AsyncConnection

from app.contracts import Memory, Scope

# 저장소는 개수 제한 없이 읽는 방법을 제공하지 않는다.
NO_LIMIT = 2**31 - 1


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
        self.namespace = (
            "memories",
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id or "none"),
        )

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
