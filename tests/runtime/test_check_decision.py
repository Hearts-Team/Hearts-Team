"""저장된 승인안의 소유자·선택과 첫 결정만 검사한다. 외부 실행은 닫아 둔다."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

from app.contracts import BookingDecision, BookingViewState
from app.contracts.operations import ResourceReadError
from app.runtime import checkpoint, router, runs
from app.runtime.check_delivery import CheckDelivery
from app.runtime.grants import select_option

from .check_fakes import CheckExample, Pause
from .check_helpers import delivery_for, prepare
from .test_check_acceptance import serve
from .test_check_execution import start
from .test_check_pending import OTHER
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def test_competing_options_commit_once_and_restore_the_selected_grant(monkeypatch, engine):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    source = stored(engine, scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            url = address + "/decision"
            candidate = run.check.candidate
            before = await checks.ledger.body(run.id)
            base = {"approval_id": str(run.approval.approval_id)}
            reject = base | {"approve": False}
            choices = [
                base | {"approve": True, "option_id": option}
                for option in ("inquire_only", "confirm_within_limits")
            ]
            assert (await client.post(url, json=choices[0], headers=OTHER)).status_code == 404
            wrong = choices[0] | {"approval_id": str(uuid4())}
            assert (await client.post(url, json=wrong)).status_code == 409
            # 같은 소유자라도 제한 표시를 지원하지 않는 요청에는 승인권을 주지 않는다.
            header = client.headers.pop(router.BOOKING_HEADER)
            for choice in choices:
                assert (await client.post(url, json=choice)).status_code == 409
            assert await checks.ledger.body(run.id) == before
            client.headers[router.BOOKING_HEADER] = header
            for malformed in (
                base | {"approve": True},
                reject | {"option_id": "inquire_only"},
                reject | {"edits": None},
                choices[0] | {"edits": {}},
            ):
                assert (await client.post(url, json=malformed)).status_code == 422

            capacity = runs.run_capacity()
            occupied = [capacity.reserve() for _ in range(runs.MAX_ACTIVE)]
            try:
                for payload in (choices[1], reject):
                    busy = await client.post(url, json=payload)
                    assert busy.status_code == 429 and busy.headers["X-Error-Code"] == "AGENT_BUSY"
            finally:
                for slot in occupied:
                    capacity.release(slot)
            assert await checks.ledger.body(run.id) == before

            responses = await asyncio.gather(*(client.post(url, json=item) for item in choices))
            codes = [response.status_code for response in responses]
            assert sorted(codes) == [200, 409]
            winner = codes.index(200)
            selected = BookingDecision.model_validate(choices[winner])
            state = BookingViewState.model_validate(responses[winner].json()["booking_state"])
            assert state.latest_decision == selected and state.current is None
            assert state.view_version == candidate.view.view_version + 1
            assert (await client.get("/api/pending")).json() == []
            assert (await client.post(url, json=reject)).status_code == 409
            record = runs.RunRecord.model_validate(await checks.ledger.body(run.id))
            assert not record.waiting and record.approval.status == "approved"
            assert record.check.approval_notice is None
            assert record.check.decision.decision == selected
            assert record.check.grant == select_option(candidate, selected, scene.now())
            assert (await client.get(address)).json()["booking_state"] == state.model_dump(
                mode="json"
            )
            scene.assert_read_only()

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            detail = await client.get(address)
            assert BookingViewState.model_validate(detail.json()["booking_state"]) == state
            assert (await client.get(address, headers=OTHER)).status_code == 404
            assert (await client.get("/api/pending")).json() == []
            assert (await client.post(url, json=choices[1 - winner])).status_code == 409
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_rejection_stops_pending_handoff_and_survives_restart(monkeypatch, engine):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    source = stored(engine, scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            url = address + "/decision"
            reject = {"approval_id": str(run.approval.approval_id), "approve": False}
            provider = replace(delivery_for(scene), release=AsyncMock())
            delivery = CheckDelivery(checks, provider)
            pause, verify = Pause(), checks.verify_candidate

            async def delayed(*args, **kwargs):
                result = await verify(*args, **kwargs)
                await pause()
                return result

            # 승인 알림 직전 검증이 끝난 뒤 원본 조회가 끊겨도 거절은 저장한다.
            monkeypatch.setattr(checks, "verify_candidate", delayed)
            delivering = asyncio.create_task(delivery.drain_once())
            async with pause:
                unavailable = AsyncMock(side_effect=ResourceReadError("unavailable"))
                monkeypatch.setattr(type(source), "inspect", unavailable)
                monkeypatch.setattr(scene.resources, "list_accounts", unavailable)
                monkeypatch.setattr(scene.phone, "assess", unavailable)
                header = client.headers.pop(router.BOOKING_HEADER)
                rejected = await client.post(url, json=reject)
                assert rejected.status_code == 200 and rejected.json()["status"] == "cancelled"
                assert "booking_state" not in rejected.json()
                client.headers[router.BOOKING_HEADER] = header
            await delivering
            provider.handoff.submit.assert_not_awaited()
            assert run.closed_check.reason == "rejected"
            # 거절한 제안을 다시 알리지 않고 종료 결과만 인계한다.
            await delivery.drain_once()
            ((owner, notice),) = provider.handoff.accepted
            assert owner == scene.scope and notice.kind == "result"
            provider.release.assert_not_awaited()
            provider.resolve.assert_not_awaited()
            response = await client.get(address)
            assert response.json()["status"] == "cancelled"
            state = BookingViewState.model_validate(response.json()["booking_state"])
            assert state.current is None and state.latest_decision == BookingDecision(**reject)
            saved = await checks.ledger.body(run.id)
            assert set(saved) == {"closed_check"}
            closed = saved["closed_check"]
            assert closed["decision"]["status"] == "rejected"
            assert "grant" not in closed and "approval_notice" not in closed
            assert (await client.post(url, json=reject)).status_code == 409
            assert (await client.get("/api/pending")).json() == []

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert (await client.get(address)).json() == response.json()
            assert (await client.post(url, json=reject)).status_code == 409
            assert (await client.post(url, json=reject, headers=OTHER)).status_code == 404
            unavailable.assert_not_awaited()
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))
