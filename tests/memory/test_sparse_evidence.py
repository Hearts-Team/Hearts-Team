"""오래된 삭제 대상과 충돌 양쪽이 후보에서 사라지면 안 된다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import Memory
from app.memory import conversation
from app.memory.evidence import MemoryChanged
from app.memory.store import MemoryStore
from app.runtime.checkpoint import memory_storage
from tests.memory.test_conversation import NOW, Script, said, scope, task_for
from tools.memory_lab.request import read_memory_request


@pytest.mark.parametrize("during_selection", [False, True])
def test_distant_forget_and_conflict_survive_unrelated_recent_messages(
    monkeypatch, during_selection
):
    target = "잔디숲 주문 취소"
    correction = "금요일에 영화 보러 갈 거야"
    old_time = "한빛식당 예약은 여섯 시야"
    new_time = "한빛식당 예약은 일곱 시야"

    may_delete, deleted = asyncio.Event(), asyncio.Event()
    select = conversation.select_indices

    async def select_and_notify(*args, **kwargs):
        chosen = await select(*args, **kwargs)
        may_delete.set()
        return chosen

    monkeypatch.setattr(conversation, "select_indices", select_and_notify)

    class FindByText(Script):
        async def _agenerate(self, messages, **kwargs):
            if self.tool == "Selection" and during_selection:
                # 모델이 목록을 받은 뒤, 응답의 근거를 대조하기 전에 외부 삭제를 끝낸다.
                may_delete.set()
                await deleted.wait()
            return self._generate(messages, **kwargs)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if self.tool == "Extraction":
                rows = read_memory_request(messages[-1].text)["memories"]
                self.forget = [r["id"] for r in rows if r["text"] == target]
            return super()._generate(messages, stop, run_manager, **kwargs)

    async def scenario():
        store = memory_storage().store
        owner = scope()
        memories = MemoryStore(store, owner)
        texts = ["창가 자리로 예약해 줘", target, old_time, "화요일에 영화 보러 갈 거야"]
        texts.extend(f"무관한 소식 {i}" for i in range(100))
        texts.append(new_time)
        await memories.remember(uuid4(), [Memory(text=t, source="chat:1") for t in texts])
        before = await memories.load_active(at=NOW)
        first, forgotten, *_ = before

        async def save(plan, note):
            if plan is not None:
                # 다른 실행이 앞 행을 지워도 모델이 가리킨 번호를 다시 계산하지 않는다.
                await may_delete.wait()
                await memories.forget([first])
                deleted.set()

        request = conversation.use_memory(
            task_for(owner, f"{target}만 잊어 줘. {correction}. 한빛식당은 몇 시야?"),
            uuid4(),
            FindByText(remember=[said(correction)], asked=True),
            store,
            clock=lambda: NOW,
            save=save,
        )
        if during_selection:
            with pytest.raises(MemoryChanged):
                await request
        else:
            turn = await request
            context = [m.text for m in turn.context.memories]
            assert target not in context and texts[0] not in context
            assert [t for t in context if t in (old_time, new_time)] == [old_time, new_time]
        after = await memories.load_active(at=NOW)
        assert before.keys() - after.keys() == {first, forgotten}
        (added,) = after.keys() - before.keys()
        assert after[added].text.startswith(correction)

    asyncio.run(asyncio.wait_for(scenario(), 5))
