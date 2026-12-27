"""저장된 승인안의 소유자·선택과 첫 결정만 검사한다. 외부 실행은 닫아 둔다."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

from app.contracts import BookingDecision, BookingViewState
from app.contracts.operations import ResourceReadError
from app.runtime import checkpoint, router, runs
from app.runtime.grants import select_option

from .check_fakes import CheckExample
from .test_approval import call, script
from .test_check_acceptance import body, path, serve
from .test_check_pending import OTHER, prepare
from .test_check_questions import add_alternative
from .test_proposal_checks import proposal
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def test_competing_options_commit_once_and_restore_the_selected_grant(monkeypatch, engine):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    source = stored(engine, scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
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


def test_reject_needs_no_provider_or_model_and_survives_restart(monkeypatch, engine):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    source = stored(engine, scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            address = f"/api/runs/{run.id}"
            url = address + "/decision"
            reject = {"approval_id": str(run.approval.approval_id), "approve": False}
            unavailable = AsyncMock(side_effect=ResourceReadError("unavailable"))
            monkeypatch.setattr(type(source), "inspect", unavailable)
            monkeypatch.setattr(scene.resources, "list_accounts", unavailable)
            monkeypatch.setattr(scene.phone, "assess", unavailable)
            header = client.headers.pop(router.BOOKING_HEADER)
            rejected = await client.post(url, json=reject)
            assert rejected.status_code == 200 and rejected.json()["status"] == "cancelled"
            assert "booking_state" not in rejected.json()
            client.headers[router.BOOKING_HEADER] = header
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


def test_question_and_unoffered_option_cannot_consume_approval(monkeypatch, engine):
    scene, storage = CheckExample("checkup"), checkpoint.memory_storage()
    add_alternative(scene)
    source = stored(engine, scene)
    model = script(
        [call("ask_user", "ask", question="계정 선택", candidate_refs=["choice_1", "choice_2"])],
        [call("inspect_booking", "read"), call("check_availability", "free")],
        [proposal()],
    )

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            address = f"/api/runs/{run.id}"
            url = address + "/decision"
            question = run.pending_question
            qid = str(question.question_id)
            invalid = {"approval_id": qid, "approve": True, "option_id": "inquire_only"}
            assert (await client.post(url, json=invalid)).status_code == 409
            answer = {"question_id": qid, "option_id": question.preview.options[1].id}
            assert (await client.post(address + "/answer", json=answer)).status_code == 200
            await run.worker
            (view,) = (await client.get("/api/pending")).json()
            assert view["allowed_options"] == ["confirm_within_limits"]
            invalid["approval_id"] = view["approval"]["approval_id"]
            assert (await client.post(url, json=invalid)).status_code == 422
            assert (await client.get("/api/pending")).json() == [view]
            assert run.check.decision is run.check.grant is None
            assert model.ainvoke.await_count == 3
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))
