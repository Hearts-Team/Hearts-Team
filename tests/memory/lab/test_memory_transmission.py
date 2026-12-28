"""실제 제한기와 SQLite 예약 뒤, SDK 대역 직전에 기억이 바뀌는 경우."""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.core.config import OPENAI_MODEL_ID
from app.core.llm import _LimitedModel
from app.core.quota import QuotaManager
from app.core.usage import UsageTracker, using
from app.memory.conversation import SEOUL, use_memory
from app.memory.store import MemoryStore
from tests.memory.lab.test_mc27 import Model, Store, X, Y, seed
from tests.memory.test_conversation import scope, task_for
from tests.runtime.test_gateway import balances

END = datetime(2026, 12, 28, tzinfo=SEOUL)


class Limited(_LimitedModel, Model):
    region_name: str = "openai"
    model_id: str = OPENAI_MODEL_ID


@pytest.mark.parametrize("change", ["none", "delete", "expire", "read_error", "cancel"])
def test_quota_reservation_is_not_a_license_to_send(tmp_path, monkeypatch, change):
    ledger = tmp_path / "test.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(ledger))
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    reserve = QuotaManager.reserve
    load = MemoryStore.load_active

    async def scenario():
        at = END - timedelta(microseconds=1)
        owner, store = scope(), Store()
        x = X.model_copy(update={"expires_at": END})
        y = Y.model_copy(update={"about_user": False})
        saved = await seed(store, owner, x, y)
        key = next(iter(await saved.load()))
        booked = asyncio.Event()
        checking = asyncio.Event()
        release = asyncio.Event()
        held = []

        async def delayed(self, *args, **kwargs):
            if booked.is_set():
                held.append(max(balances(ledger).values()))
            reservation = await reserve(self, *args, **kwargs)
            booked.set()
            await release.wait()
            return reservation

        async def verify(self, **kwargs):
            if booked.is_set() and change == "cancel":
                checking.set()
                await asyncio.Future()
            if booked.is_set() and change == "read_error":
                raise RuntimeError("unavailable")
            return await load(self, **kwargs)

        monkeypatch.setattr(QuotaManager, "reserve", delayed)
        monkeypatch.setattr(MemoryStore, "load_active", verify)
        tracker = UsageTracker()
        script = Limited(seen=[], full=[])
        # 처리가 끝난 실행은 Extraction을 다시 하지 않는다. 한 번의 예약만 관찰한다.
        with using(tracker):
            async with asyncio.timeout(5):
                request = asyncio.create_task(
                    use_memory(
                        task_for(owner, "저녁 추천"),
                        uuid4(),
                        script,
                        store,
                        note="",
                        clock=lambda: at,
                    )
                )
                await booked.wait()
                assert max(balances(ledger).values()) > 0
                if change == "delete":
                    await saved.forget([key])
                elif change == "expire":
                    at = END
                release.set()
                if change in ("none", "delete", "expire"):
                    left = [x, y] if change == "none" else [y]
                    assert (await request).context.memories == left
                    # 예약만 하고 보내지 않은 요청은 전송으로 세지 않는다.
                    ((step, sent),) = script.full
                    assert step == "Selection" and tracker.memory_calls == 1
                    assert (x.text in sent) == (change == "none") and y.text in sent
                    # 다시 예약하기 전에 보내지 않은 요청의 예약을 푼다.
                    assert held == ([] if change == "none" else [0])
                    assert max(balances(ledger).values()) > 0  # 대역이 사용량을 보고하지 않았다.
                    return
                if change == "cancel":
                    await checking.wait()
                    request.cancel()
                with pytest.raises(asyncio.CancelledError if change == "cancel" else RuntimeError):
                    await request
        assert not script.full and tracker.summary() is None
        assert all(amount == 0 for amount in balances(ledger).values())

    asyncio.run(scenario())
