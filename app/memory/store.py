"""사용자별 기억 저장소. 실행 상태와 같은 LangGraph store를 쓰되 보관 기간을 두지 않는다."""

from collections.abc import Iterable
from uuid import UUID, uuid5

from langgraph.store.base import BaseStore

from app.contracts import Memory, Scope

PAGE = 500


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
        """저장한 순서대로 모든 기억을 반환한다."""
        items = []
        while True:
            page = await self.store.asearch(self.namespace, limit=PAGE, offset=len(items))
            items += page
            if len(page) < PAGE:
                break
        items.sort(key=lambda item: item.created_at)
        return {item.key: Memory.model_validate(item.value) for item in items}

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

    async def forget(self, keys: Iterable[str]) -> None:
        for key in keys:
            await self.store.adelete(self.namespace, key)
