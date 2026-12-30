"""자리 대기와 예산 예약 뒤 남은 기억을 다시 확인한다. 429는 추가 전송을 허용하지 않는다."""

import asyncio
from copy import copy
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from langchain_core.messages import AIMessage

from app.core import bedrock_limiter
from app.core.bedrock_limiter import verify_evidence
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
from tests.runtime.run_helpers import until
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
        ("queue", (), False, ()),
        ("queue", (2, 4), False, (2, 4)),  # 본인 기억 4000자
        ("queue", (1, 2, 4), True, (4,)),  # 4001자면 고른 것만 남는다.
        ("queue", (2, 4, 5), True, (2, 4)),  # 5번은 다른 사람의 기억이다.
        ("queue", None, False, None),  # 조회 실패는 빈 목록이 아니다.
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
        script = PickFourth(seen=[], full=[])
        tracker = UsageTracker(routes=ModelRoutes.load("mock"))

        async def change():
            if live is None:
                load = MemoryStore.load_active

                async def fail_once(self, **kwargs):
                    # 마지막 확인은 성공하더라도 고르기 직전의 읽기 실패를 무시하면 안 된다.
                    monkeypatch.setattr(MemoryStore, "load_active", load)
                    raise OSError

                monkeypatch.setattr(MemoryStore, "load_active", fail_once)
            else:
                await saved.forget([key for i, key in enumerate(keys, 1) if i not in live])

        limiter = bedrock_limiter.shared_limiter()
        limiter.interval = 0
        monkeypatch.setattr(bedrock_limiter, "BEDROCK_CONCURRENCY", 1)
        if phase == "reserved":
            reserve = QuotaManager.reserve

            async def after_reservation(*args, **kwargs):
                reservation = await reserve(*args, **kwargs)
                assert max(balances(ledger).values()) > 0
                await change()
                return reservation

            monkeypatch.setattr(QuotaManager, "reserve", after_reservation)

        with using(tracker):
            async with limiter.request("other"):
                request = asyncio.create_task(
                    use_memory(
                        task_for(owner, "저녁 추천"),
                        uuid4(),
                        script,
                        store,
                        note="",
                        throttle_delays=(1,),
                    )
                )
                await until(lambda: limiter._pending)
                assert not script.seen and not limiter._pending[0].retry
                if phase == "queue":
                    await change()
            if live is None:
                with pytest.raises(MemoryChanged):
                    await request
            else:
                assert (await request).context.memories == [records[i - 1] for i in kept]

        expected = []
        if send:
            assert live is not None
            expected.append([(i, records[i - 1].text) for i in live])
        assert requests(script) == {"Selection": expected, "Extraction": []}
        assert tracker.memory_calls == int(send)
        assert tracker.retries == 0
        # 전송 전에 폐기한 요청은 예약을 풀고, 사용량을 알 수 없는 성공은 예약액을 유지한다.
        amounts = balances(ledger).values()
        assert max(amounts) > 0 if send else all(amount == 0 for amount in amounts)

    asyncio.run(scenario())


def test_throttled_selection_keeps_original_reservation_without_resending(ledger):
    async def scenario():
        owner, store = scope(), Store()
        await seed(store, owner, X, Y)
        script = PickFourth(seen=[], full=[], errors=[copy(BUSY)])
        tracker = UsageTracker(routes=ModelRoutes.load("mock"))
        with using(tracker), pytest.raises(ClientError) as error:
            await use_memory(
                task_for(owner, "저녁 추천"), uuid4(), script, store, note="", throttle_delays=(1,)
            )
        assert error.value.response["Error"]["Code"] == "ThrottlingException"
        assert requests(script) == {"Selection": [[(1, X.text), (2, Y.text)]], "Extraction": []}
        assert tracker.memory_calls == 1 and tracker.retries == 0
        assert tracker.summary().estimated_cost_usd is None
        budget = tracker.quotas.daily_budgets([None])[None]
        assert budget.spent_usd == 0 and budget.reserved_usd > 0
        assert max(balances(ledger).values()) == round(budget.reserved_usd * 1_000_000_000)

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


def test_deleted_duplicate_is_replaced_by_its_live_original_id_before_send():
    async def scenario():
        owner, store = scope(), Store()
        saved = await seed(store, owner, Y, X, Y)
        first, second, third = await saved.load()
        prepared = Script(seen=[])

        class Queued(Script):
            async def _agenerate(self, messages, *args, **kwargs):
                if not prepared.seen:
                    prepared.seen.append((self.tool, messages[-1].text))
                    await saved.forget([first])
                await verify_evidence()
                return await super()._agenerate(messages, *args, **kwargs)

        script = Queued(seen=[])
        turn = await use_memory(
            task_for(owner, "저녁 추천"), uuid4(), script, store, note="", throttle_delays=(1,)
        )

        assert requests(prepared)["Selection"] == [[(1, Y.text), (2, X.text)]]
        assert requests(script)["Selection"] == [[(2, X.text), (3, Y.text)]]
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


def test_skipping_selection_still_sends_an_explicit_deletion():
    async def scenario():
        owner, store = scope(), Store()
        first = Y.model_copy(update={"expires_at": END})
        saved = await seed(store, owner, first, X)
        at = END - TICK
        both = asyncio.Barrier(2)

        class Queued(Script):
            async def _agenerate(self, messages, *args, **kwargs):
                nonlocal at
                if at < END:
                    await both.wait()
                    at = END
                await verify_evidence()
                return await super()._agenerate(messages, *args, **kwargs)

        script = Queued(seen=[], asked=True, forget=[2])
        async with asyncio.timeout(5):
            turn = await use_memory(
                task_for(owner, "두 번째 기억을 지워 줘"),
                uuid4(),
                script,
                store,
                clock=lambda: at,
                throttle_delays=(1,),
            )
        assert requests(script) == {"Selection": [], "Extraction": [[(2, X.text)]]}
        assert turn.context.memories == [] and "1건을 삭제했습니다" in turn.note
        assert list((await saved.load()).values()) == [first]

    asyncio.run(scenario())
