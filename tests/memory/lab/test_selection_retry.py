"""예산 예약 뒤와 429 재시도 직전에 남은 기억으로 Selection 전송 여부를 다시 정한다."""

import asyncio
from copy import copy
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.core import bedrock_limiter, throttling
from app.core.config import ModelRoutes
from app.core.quota import QuotaManager
from app.core.usage import UsageTracker, using
from app.memory import ranking
from app.memory.conversation import load_active, use_memory
from app.memory.evidence import MemoryChanged, MemoryInput
from app.memory.retrieval import select_indices
from app.memory.store import MemoryStore
from tests.memory.lab.test_mc26 import END, TICK, requests
from tests.memory.lab.test_mc27 import Store, X, Y, seed
from tests.memory.lab.test_memory_transmission import Limited
from tests.memory.test_conversation import BUSY, Script, scope, task_for
from tests.runtime.test_gateway import balances
from tests.runtime.test_gateway import ledger as ledger


class PickFourth(Limited):
    """4번만 고른다. 2번이 답변에 남는다면 본인 기억으로 자동 포함된 것이다."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append((self.tool, messages[-1].text))
        if self.errors:
            raise self.errors.pop(0)
        call = {"name": self.tool, "args": {"ids": [4]}, "id": "c1"}
        return self._reply(AIMessage(content="", tool_calls=[call]))


@pytest.mark.parametrize(
    ("phase", "live", "send", "kept"),
    [
        ("reserved", (), False, ()),
        ("reserved", (2, 4), False, (2, 4)),
        ("retry", (), False, ()),
        ("retry", (2, 4), False, (2, 4)),  # 본인 기억 4000자
        ("retry", (1, 2, 4), True, (4,)),  # 4001자면 고른 것만 남는다.
        ("retry", (2, 4, 5), True, (2, 4)),  # 5번은 다른 사람의 기억이다.
        ("retry", None, False, None),  # 조회 실패는 빈 목록이 아니다.
    ],
)
def test_selection_rechecks_before_sending(ledger, monkeypatch, phase, live, send, kept):
    async def scenario():
        owner, store = scope(), Store()
        records = [
            X.model_copy(update={"text": "가"}),
            X,
            Y.model_copy(update={"text": "이번에 지울 기억"}),
            X.model_copy(update={"text": "나" * (4000 - len(X.text))}),
            Y,
        ]
        saved = await seed(store, owner, *records)
        keys = list(await saved.load())
        retry = phase == "retry"
        script = PickFourth(seen=[], full=[], errors=[copy(BUSY)] if retry else [])
        tracker = UsageTracker(routes=ModelRoutes.load("mock"))

        async def change(*args, **kwargs):
            if live is None:
                load = MemoryStore.load_active

                async def fail_once(self, **kwargs):
                    # 마지막 확인은 성공하더라도 고르기 직전의 읽기 실패를 무시하면 안 된다.
                    monkeypatch.setattr(MemoryStore, "load_active", load)
                    raise OSError

                monkeypatch.setattr(MemoryStore, "load_active", fail_once)
            else:
                await saved.forget([key for i, key in enumerate(keys, 1) if i not in live])

        # 실제 제한기와 SQLite 정산을 거치되 재시도 시각까지 기다리지는 않는다.
        bedrock_limiter.shared_limiter().interval = 0
        monkeypatch.setattr(bedrock_limiter, "BEDROCK_THROTTLE_DELAYS", (0,))
        if retry:
            monkeypatch.setattr(throttling, "defer_retry", change)
        else:
            reserve = QuotaManager.reserve

            async def after_reservation(*args, **kwargs):
                reservation = await reserve(*args, **kwargs)
                assert max(balances(ledger).values()) > 0
                await change()
                return reservation

            monkeypatch.setattr(QuotaManager, "reserve", after_reservation)

        with using(tracker):
            request = use_memory(
                task_for(owner, "저녁 추천"), uuid4(), script, store, note="", throttle_delays=(1,)
            )
            if live is None:
                with pytest.raises(MemoryChanged):
                    await request
            else:
                assert (await request).context.memories == [records[i - 1] for i in kept]

        expected = [[(i, m.text) for i, m in enumerate(records, 1)]] if retry else []
        if send:
            assert live is not None
            expected.append([(i, records[i - 1].text) for i in live])
        assert requests(script) == {"Selection": expected, "Extraction": []}
        assert tracker.memory_calls == int(retry)
        assert tracker.retries == int(send)
        # 전송 전 취소와 429는 0원이다. 사용량을 알 수 없는 성공만 예약액을 유지한다.
        amounts = balances(ledger).values()
        assert max(amounts) > 0 if send else all(amount == 0 for amount in amounts)

    asyncio.run(scenario())


def test_foreign_account_evidence_never_reaches_selection_or_auto_include():
    async def scenario():
        owner, store = scope(), Store()
        other = owner.model_copy(update={"account_id": uuid4()})
        await seed(store, other, X)
        active = await load_active(task_for(other, "조회"), store, END)
        live = MemoryInput(store, active.basis, lambda: END)
        script = Script(seen=[])
        with pytest.raises(MemoryChanged):
            await select_indices(
                task_for(owner, "추천"),
                list(active.records.values()),
                script,
                throttle_delays=(),
                live=live,
            )
        assert not script.seen

    asyncio.run(scenario())


def test_deleted_duplicate_is_replaced_by_its_live_original_id_on_retry(monkeypatch):
    async def scenario():
        owner, store = scope(), Store()
        saved = await seed(store, owner, Y, X, Y)
        first, second, third = await saved.load()
        script = Script(errors=[copy(BUSY)], seen=[])

        async def change(*args, **kwargs):
            await saved.forget([first])

        monkeypatch.setattr(throttling, "defer_retry", change)
        turn = await use_memory(
            task_for(owner, "저녁 추천"), uuid4(), script, store, note="", throttle_delays=(1,)
        )

        assert requests(script)["Selection"] == [
            [(1, Y.text), (2, X.text)],
            [(2, X.text), (3, Y.text)],
        ]
        assert turn.context.memories == [X, Y]
        assert list(turn.evidence.versions) == [second, third]

    asyncio.run(scenario())


def test_read_only_fast_path_does_not_return_a_partial_context(monkeypatch):
    async def scenario():
        owner, store = scope(), Store()
        task = task_for(owner, "저녁 추천")
        await seed(store, owner, X, X)
        current = await load_active(task, store, END)
        script = Script(seen=[])
        monkeypatch.setattr(ranking, "CONTEXT_MAX_TOKENS", 1)

        with pytest.raises(RuntimeError, match="Context"):
            await use_memory(task, uuid4(), script, store, active=current, read_only=True)
        assert not script.seen

    asyncio.run(scenario())


def test_skipping_selection_still_retries_an_explicit_deletion(monkeypatch):
    async def scenario():
        owner, store = scope(), Store()
        first = Y.model_copy(update={"expires_at": END})
        saved = await seed(store, owner, first, X)
        at = END - TICK
        both = asyncio.Barrier(2)

        async def wait(_):
            nonlocal at
            await both.wait()
            at = END

        monkeypatch.setattr(throttling, "sleep", wait)
        script = Script(errors=[copy(BUSY), copy(BUSY)], seen=[], asked=True, forget=[2])
        async with asyncio.timeout(5):
            turn = await use_memory(
                task_for(owner, "두 번째 기억을 지워 줘"),
                uuid4(),
                script,
                store,
                clock=lambda: at,
                throttle_delays=(1,),
            )
        original = [(1, first.text), (2, X.text)]
        assert requests(script) == {"Selection": [original], "Extraction": [original, original[1:]]}
        assert turn.context.memories == [] and "1건을 삭제했습니다" in turn.note
        assert list((await saved.load()).values()) == [first]

    asyncio.run(scenario())
