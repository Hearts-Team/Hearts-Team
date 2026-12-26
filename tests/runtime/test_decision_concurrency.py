"""재시작 직후 복원·만료 처리와 신규 요청이 같은 실행 한도를 지키는지 확인한다."""

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from fastapi import FastAPI
from langchain_core.messages import AIMessage

from app.contracts import ApprovalStatus, Scope, TaskStatus
from app.runtime import runs
from app.runtime.router import router

from .test_approval import Bank, call, script, until, use
from .test_approval import reopen as reopen


def client_for(owner, storage, restored):
    """인증을 마친 소유자와 서버 시작 시 복원한 실행을 실제 라우터에 전달한다."""
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def state(request, call_next):
        request.state.scope = owner
        request.state.storage = storage
        request.state.runs = restored
        return await call_next(request)

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def decide(client, run, approve):
    return await client.post(
        f"/runs/{run.id}/decision",
        json={"approval_id": str(run.approval.approval_id), "approve": approve},
    )


async def send_twice(client, run, approve):
    results = await asyncio.gather(decide(client, run, approve), decide(client, run, approve))
    assert sorted(response.status_code for response in results) == [200, 409]


def test_only_owner_can_retry_unknown_operation_once(reopen, monkeypatch):
    bank = Bank()
    bank.block = True
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    other = owner.model_copy(update={"user_id": uuid4()})
    model = script([call(amount=3)], "완료")
    use(monkeypatch, model, bank.spec(recover=False))

    async def scenario():
        async with reopen() as storage:
            run = runs.Run("보내 줘", "mock", owner, storage=storage)
            await run.worker
            assert run.decide(ApprovalStatus.APPROVED)
            await until(lambda: bank.sent)
            await run.suspend()

        bank.block = False
        async with reopen() as storage:
            restarted = (await runs.restore_runs(storage, None))[run.id]
            await until(lambda: restarted.waiting or restarted.result)
            assert restarted.waiting and not restarted.active
            approval = restarted.approval
            assert approval.recovery_reason == "unknown_outcome"
            assert approval.approval_id != run.approval.approval_id
            assert approval.action == run.approval.action
            await restarted.suspend()

        async with reopen() as storage:
            restored = await runs.restore_runs(storage, None)
            pending = restored[run.id]
            assert pending.waiting and pending.approval == approval
            async with client_for(other, storage, restored) as client:
                assert (await client.get(f"/runs/{run.id}")).status_code == 404
                assert (await decide(client, pending, True)).status_code == 404
            async with client_for(owner, storage, restored) as client:
                assert (await decide(client, run, True)).status_code == 409
                assert bank.sent == [approval.action] and model.ainvoke.await_count == 1
                await send_twice(client, pending, True)
                await pending.worker
                assert pending.result.status == TaskStatus.COMPLETED
                assert bank.sent == [approval.action, approval.action]
                assert not await runs.restore_runs(storage, None)

    asyncio.run(asyncio.wait_for(scenario(), timeout=20))


def test_decisions_and_new_requests_compete_with_restored_work(reopen, monkeypatch):
    bank = Bank()
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    use(monkeypatch, script(*[[call(amount=i)] for i in range(1, 6)]), bank.spec())

    async def scenario():
        async with reopen() as storage:
            pending = [runs.Run("보내 줘", "mock", owner, storage=storage) for _ in range(5)]
            await asyncio.gather(*(run.worker for run in pending))
            assert all(run.waiting for run in pending)
            approve, reject, expired, late, retry = pending
            past = datetime.now(UTC) - timedelta(seconds=1)
            expired.approval = expired.approval.model_copy(update={"expires_at": past})
            for run in pending:
                await run.suspend()
            for _ in range(4):
                await runs.Run("조회", "mock", owner, storage=storage).suspend()

        # 모델 응답만 늦춰 자리를 유지한다. 예약 수와 별도로 실제 실행 구간을 센다.
        release = asyncio.Event()
        entered = Counter()
        active = peak = 0
        execute = runs.Run._execute

        async def track(run):
            nonlocal active, peak
            entered[run.id] += 1
            active += 1
            peak = max(peak, active)
            try:
                await execute(run)
            finally:
                active -= 1

        async def hold(*args, **kwargs):
            await release.wait()
            return AIMessage(content="완료")

        model = script()
        model.ainvoke.side_effect = hold
        use(monkeypatch, model, bank.spec())
        monkeypatch.setattr(runs.Run, "_execute", track)

        async with reopen() as storage:
            restored = await runs.restore_runs(storage, None)
            async with client_for(owner, storage, restored) as client:
                # 복원 4건과 자동 만료 1건이 실행 중이다. 남은 세 자리를 동시에 요청한다.
                await until(lambda: active == 5)
                assert restored[expired.id].approval.status == ApprovalStatus.EXPIRED
                new = {"mode": "mock", "message": "조회"}
                _, _, started = await asyncio.gather(
                    send_twice(client, approve, True),
                    send_twice(client, reject, False),
                    client.post("/runs", json=new),
                )
                assert started.status_code == 202
                await until(lambda: active == 8)

                # 기한이 지났지만 타이머가 처리하기 전에 요청이 먼저 도착한 경우.
                overdue = restored[late.id]
                overdue.approval = overdue.approval.model_copy(update={"expires_at": past})
                assert (await decide(client, late, True)).status_code == 409
                assert overdue.approval.status == ApprovalStatus.EXPIRED
                assert overdue.view().progress_preview.stage == "queued"
                for response in await asyncio.gather(
                    client.post("/runs", json=new), decide(client, retry, False)
                ):
                    assert response.status_code == 429
                    assert response.headers["X-Error-Code"] == "AGENT_BUSY"
                assert restored[retry.id].waiting and restored[retry.id].approval == retry.approval

                release.set()
                await asyncio.gather(*(run.worker for run in restored.values() if run.worker))
                assert (await decide(client, retry, False)).status_code == 200
                await restored[retry.id].worker

            assert peak == 8 and active == 0
            assert len(restored) == 10
            assert entered == Counter(restored.keys())
            assert all(run.result.status == TaskStatus.COMPLETED for run in restored.values())
            assert [restored[run.id].approval.status for run in pending] == [
                "approved",
                "rejected",
                "expired",
                "expired",
                "rejected",
            ]
            assert bank.sent == [approve.approval.action]
            assert not await storage.store.asearch(runs.RUNS)

    asyncio.run(asyncio.wait_for(scenario(), timeout=20))
