"""HTTP 접수부터 복원까지. 인증 범위와 대역만 테스트에서 주입한다."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.contracts import ApprovalStatus
from app.contracts.operations import ResourceReadError
from app.runtime import check_registry, check_requests, checkpoint, router, runs
from app.runtime.check_requests import CheckInputs, CheckProviders, ProposalRegistry
from app.runtime.check_state import identify_target
from app.runtime.checks import ProposalNotRegistered

from .check_fakes import CheckExample, Pause
from .check_helpers import prepare
from .run_helpers import call, script, until
from .test_check_questions import add_alternative
from .test_proposal_checks import limits_for, proposal
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def body():
    return {"request_id": str(uuid4())}


def path(scene):
    return f"/api/proposals/{scene.basis.proposal.proposal_id}/check"


def inputs_for(scene, *, source=None, limits=None):
    return CheckInputs(
        proposals=source or scene.proposals,
        resources=scene.resources,
        calendar=scene.resources,
        phone=scene.phone,
        permissions=lambda: scene.permissions,
        limits=limits or limits_for(scene),
    )


class _DecisionOnly(CheckProviders):
    """결정 저장에서 끝나는 기존 단위 시험만 실행부 없이 승인을 허용한다."""

    def can_approve(self, owner, proposal_id):
        return True


_DECISION_ONLY = object()


@asynccontextmanager
async def serve(
    monkeypatch,
    scene,
    model,
    storage,
    *,
    source=None,
    limits=None,
    execution=_DECISION_ONLY,
    model_mode="mock",
    delivery=None,
    other_scene=None,
    registry=None,
):
    @asynccontextmanager
    async def open_storage():
        yield storage

    monkeypatch.setattr(router, "open_storage", open_storage)
    if registry is None:
        registry = ProposalRegistry()
        registry.register(
            scene.scope,
            scene.basis.proposal.proposal_id,
            inputs_for(scene, source=source, limits=limits),
        )
        if other_scene is not None:
            registry.register(
                other_scene.scope, other_scene.basis.proposal.proposal_id, inputs_for(other_scene)
            )
    provider = _DecisionOnly if execution is _DECISION_ONLY else CheckProviders
    app = FastAPI()
    app.state.check_providers = provider(
        inputs=registry.lookup,
        now=scene.now,
        mock_model=lambda: model,
        model_mode=model_mode,
        execution=None if execution is _DECISION_ONLY else execution,
        delivery=delivery,
    )
    app.include_router(router.router, prefix="/api")
    app.include_router(router.check_router, prefix="/api")
    async with router.lifespan(app) as state:

        @app.middleware("http")
        async def authenticated(request, call_next):
            request.scope["state"] = dict(state)
            request.state.scope = scene.scope
            if "other" in request.headers:
                request.state.scope = (
                    other_scene.scope
                    if other_scene
                    else scene.scope.model_copy(update={"user_id": uuid4()})
                )
            return await call_next(request)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"X-Hearts-Booking-View": "2"},
        ) as client:
            yield client, state["checks"]


def test_live_proposal_registration_and_restart_keep_original_terms(monkeypatch):
    async def scenario(change):
        scene, storage = CheckExample(), checkpoint.memory_storage()
        owner, pid = scene.scope, scene.basis.proposal.proposal_id
        model = prepare()
        registry = ProposalRegistry(capacity=2)
        request = body()
        if change == "windows":
            # 일반 채팅에서 7c 조회용으로 구분하는 UUID도 제안 원장에서는 독립적이다.
            request = {"request_id": "7a145100-0000-8000-8000-000000000001"}
        async with serve(monkeypatch, scene, model, storage, registry=registry) as (client, checks):
            assert (await client.post(path(scene), json=request)).status_code == 404
            original = inputs_for(scene)
            until = scene.now() + timedelta(seconds=1)
            registry.register(owner, pid, original, expires_at=until)
            other = CheckExample("checkup", scope=owner, anchor=scene.now())
            other_id = other.basis.proposal.proposal_id
            unused = inputs_for(other)
            registry.register(owner, other_id, unused, expires_at=until)
            registry.register(owner, other_id, unused)
            assert registry.lookup(owner, other_id) is unused
            with pytest.raises(ResourceReadError, match="unavailable"):
                registry.register(owner, uuid4(), inputs_for(other))
            with pytest.raises(ValueError):
                registry.register(owner, pid, inputs_for(other))
            assert registry.lookup(owner, pid) is original
            assert (
                await client.post(path(scene), json=request, headers={"other": "1"})
            ).status_code == 404
            assert (await client.post(path(scene), json=request)).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            # 접수 기한이 지난 두 건 중 실제 승인에 연결된 입력은 그대로 유지한다.
            scene.clock = until
            registry.register(owner, uuid4(), inputs_for(other))
            assert registry.lookup(owner, pid) is original
            with pytest.raises(ProposalNotRegistered):
                registry.lookup(owner, other_id)
            with pytest.raises(ValueError):
                registry.register(owner, other_id, inputs_for(other))
            (view,) = (await client.get("/api/pending")).json()
            assert view["approval"]["run_id"] == str(run.id)

        # 재기동 직후 제공자 등록이 늦으면 이전 대기를 숨기고 등록 뒤 같은 ID만 살린다.
        restored = ProposalRegistry(capacity=1)
        async with serve(monkeypatch, scene, model, storage, registry=restored) as (client, checks):
            assert (await client.get("/api/pending")).status_code == 503
            # 1자리뿐인 등록부에서 새 제안이 복원을 기다리는 승인의 자리를 빼앗지 못한다.
            with pytest.raises(ResourceReadError, match="unavailable"):
                restored.register(owner, other_id, inputs_for(other))
            restored.register(owner, pid, inputs_for(scene))
            assert (await client.get("/api/pending")).json() == [view]

        if change == "windows":
            scene.windows = scene.windows[1:]
        else:
            source = scene.basis.source.model_copy(update={"resource_id": "other"})
            scene.proposals.add(owner, scene.basis.model_copy(update={"source": source}))
        changed = ProposalRegistry({(owner, pid): inputs_for(scene)})
        async with serve(monkeypatch, scene, model, storage, registry=changed) as (client, checks):
            assert (await client.get("/api/pending")).json() == []
            assert (await checks.ledger.body(run.id))["closed_check"]["reason"] == "stale"
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    for change in ("windows", "source"):
        asyncio.run(asyncio.wait_for(scenario(change), 10))


def test_registry_limits_count_restore_and_retired_keys_without_logging_ids(monkeypatch, caplog):
    monkeypatch.setattr(check_registry, "_MAX_KEYS", 2)
    scene = CheckExample()
    owner, pid = scene.scope, scene.basis.proposal.proposal_id
    original = inputs_for(scene)
    restored = {(owner, pid)}
    registry = ProposalRegistry(capacity=2)

    def snapshot():
        return scene.now(), restored.copy()

    async def scenario():
        registry.start(snapshot)
        try:
            registry.register(owner, uuid4(), original, expires_at=scene.now())
            registry.collect()
            with pytest.raises(ResourceReadError, match="unavailable"):
                registry.register(owner, uuid4(), original)
            registry.register(owner, pid, original, expires_at=scene.now())
            assert registry.lookup(owner, pid) is original
            restored.clear()
            registry.collect()
            with pytest.raises(ProposalNotRegistered):
                registry.lookup(owner, pid)
            with pytest.raises(ResourceReadError, match="unavailable"):
                registry.register(owner, uuid4(), original)
        finally:
            registry.stop(snapshot)

    asyncio.run(scenario())
    assert "용량 90%" in caplog.text and caplog.text.count("누적 키 한도 90%") == 1
    assert str(owner.user_id) not in caplog.text and str(pid) not in caplog.text


def test_hold_capacity_is_reserved_before_admission_and_marker_writes(monkeypatch):
    monkeypatch.setattr(check_requests, "MAX_PENDING_HOLDS", 1)
    scene = CheckExample()
    other = CheckExample("checkup", anchor=scene.now())
    model = prepare(runs=2)

    async def scenario():
        async with serve(
            monkeypatch, scene, model, checkpoint.memory_storage(), other_scene=other
        ) as (client, checks):
            pending, marker = Pause(), Pause()
            reserve, save = checks.ledger.reserve, checks.ledger.save
            hold = AsyncMock(wraps=scene.proposals.hold)
            monkeypatch.setattr(scene.proposals, "hold", hold)

            async def accepting(*args):
                await pending()
                return await reserve(*args)

            async def marking(key, record, version):
                if record["check"].get("hold_pending"):
                    await marker()
                return await save(key, record, version)

            monkeypatch.setattr(checks.ledger, "reserve", accepting)
            monkeypatch.setattr(checks.ledger, "save", marking)
            request = body()

            async def retry():
                return await client.post(path(other), json=request, headers={"other": "1"})

            attempt = asyncio.create_task(client.post(path(scene), json=body()))
            async with pending:
                assert (await retry()).status_code == 503 and checks.pending_count == 1
            async with marker:
                assert (await attempt).status_code == 202
                assert (await retry()).status_code == 503
                (run,) = checks.runs.values()
                assert run.check.hold_ready and not run.check.hold_pending
                hold.assert_not_awaited()
            await run.worker
            hold.assert_awaited_once()
            assert run.approval and not run.check.hold_ready and not run.check.hold_pending
            assert (await retry()).status_code == 202
            second = next(r for r in checks.runs.values() if r is not run)
            await second.worker
            assert second.approval and not checks._holds and not checks._reserved_holds
            scene.assert_read_only()
            other.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_only_current_unsent_admission_can_initiate_hold_after_restart(monkeypatch):
    monkeypatch.setattr(check_requests, "RECHECK_SECONDS", 0.01)

    async def scenario(legacy):
        scene, storage = CheckExample(), checkpoint.memory_storage()
        model = prepare()
        hold = AsyncMock(wraps=scene.proposals.hold)
        monkeypatch.setattr(scene.proposals, "hold", hold)
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            before_marker = asyncio.Event()

            async def interrupt(*args):
                before_marker.set()
                await asyncio.Future()

            monkeypatch.setattr(checks, "_start_hold", interrupt)
            assert (await client.post(path(scene), json=body())).status_code == 202
            await before_marker.wait()
            (run,) = checks.runs.values()
            saved = await checks.ledger.body(run.id)
            assert saved["check"]["version"] == 1 and saved["check"]["hold_ready"]
        if legacy:
            # PR #159에서는 전송 직후 중단된 경우에도 이 형태가 남는다.
            del saved["check"]["hold_ready"]
            await storage.store.aput(checkpoint.RUNS, str(run.id), saved)
        async with serve(monkeypatch, scene, model, storage) as (_, checks):
            restored = checks.runs[run.id]
            if legacy:
                await until(lambda: restored._slot is None)
                hold.assert_not_awaited()
                model.ainvoke.assert_not_awaited()
                scene.proposals.add(
                    scene.scope, scene.basis.model_copy(update={"hold_state": "accepted"})
                )
            await restored.worker
            assert restored.approval and model.ainvoke.await_count == 2
            assert hold.await_count == int(not legacy)
            scene.assert_read_only()

    for legacy in (True, False):
        asyncio.run(asyncio.wait_for(scenario(legacy), 5))


def test_two_devices_one_commit_and_result_after_restart(monkeypatch, engine):
    scene = CheckExample()
    source = stored(engine, scene)
    storage, model = checkpoint.memory_storage(), prepare()
    first, other = body(), body()
    url = path(scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            writing, release, reply = asyncio.Event(), asyncio.Event(), asyncio.Event()
            reserve = checks.ledger.reserve
            invoke = model.ainvoke

            async def slow_write(*args):
                writing.set()
                await release.wait()
                return await reserve(*args)

            async def slow_model(*args, **kwargs):
                await reply.wait()
                return await invoke(*args, **kwargs)

            monkeypatch.setattr(checks.ledger, "reserve", slow_write)
            monkeypatch.setattr(model, "ainvoke", slow_model)
            assert (await client.post(url, json=first, headers={"other": "1"})).status_code == 404
            assert (await client.post(url, json=first | {"scope": {}})).status_code == 422
            # 나머지 일곱 자리를 사용 중일 때 최초 저장과 일반 실행이 마지막 자리를 놓고 경합한다.
            occupied = [runs.run_capacity().reserve() for _ in range(runs.MAX_ACTIVE - 1)]
            attempt = asyncio.create_task(client.post(url, json=first))
            await asyncio.wait_for(writing.wait(), 3)
            retry = asyncio.create_task(client.post(url, json=other))
            regular = {"message": "일정 확인", "mode": "mock", **first}
            busy = await client.post("/api/runs", json=regular, headers={"other": "1"})
            assert busy.status_code == 429 and busy.headers["X-Error-Code"] == "AGENT_BUSY"
            assert not checks.runs and checks.pending_count == 1
            assert not attempt.done() and not retry.done() and not invoke.await_count
            release.set()
            accepted, duplicate = await asyncio.gather(attempt, retry)
            assert accepted.status_code == duplicate.status_code == 202
            (run,) = checks.runs.values()
            assert accepted.json() == duplicate.json() == {"run_id": str(run.id)}
            assert run.task.source == "proactive" and await run.wait_saved()
            assert (
                await client.post(f"/api/proposals/{uuid4()}/check", json=other)
            ).status_code == 409
            for slot in occupied:
                runs.run_capacity().release(slot)
            reply.set()
            await run.worker
            assert run.waiting and run.approval and invoke.await_count == 2
            key = identify_target(scene.scope, scene.target.refs)
            assert run.check.selection.target_key == key and run.check.version == 4
            assert key == identify_target(
                scene.scope, scene.target.refs.model_copy(update={"booking_ref": None})
            )
            assert key != identify_target(
                scene.scope, scene.target.refs.model_copy(update={"target_ref": "other"})
            )
            address = f"/api/runs/{run.id}"
            view = (await client.get(address)).json()
            assert view["status"] == "waiting_approval" and view["approval"] is None
            assert not run.decide(ApprovalStatus.APPROVED)
            saved = str(await checks.ledger.body(run.id))
            for hidden in (
                scene.target.destination,
                scene.basis.proposal.message,
                scene.basis.problem_ref,
            ):
                assert hidden not in saved
            assert not await runs.restore_runs(
                storage, None
            )  # 제공자가 없으면 일반 도구로 재개 금지
            ordinary = await client.post("/api/runs", json=regular)
            assert ordinary.status_code == 202 and ordinary.json()["run_id"] != str(run.id)
            await (next(r for r in checks.runs.values() if r.id != run.id)).cancel()

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert checks.runs[run.id].approval == run.approval
            assert (await client.post(url, json=first)).json() == accepted.json()
            cancelled = await client.post(address + "/cancel")
            assert cancelled.json()["status"] == "cancelled"
            assert set(await checks.ledger.body(run.id)) == {"closed_check"}

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert not checks.runs
            assert (await client.get(address)).json() == cancelled.json()
            events = await client.get(address + "/events", headers={"Last-Event-ID": "9999"})
            assert events.text.count("event: result") == 1 and "event: approval" not in events.text
            scene.clock += timedelta(hours=2)
            assert (await client.get(address)).status_code == 404
            assert (await client.post(url, json=other)).json() == accepted.json()
            assert (await client.post(url, json=body())).status_code == 409
            assert not checks.runs and invoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 12))


def test_multiple_target_question_cannot_outlive_the_inspection(monkeypatch):
    async def scenario(stage):
        scene = CheckExample()
        add_alternative(scene)
        deadline = scene.resources.valid_until = scene.now() + timedelta(seconds=1)
        model = script(
            [call("inspect_booking", "read")],
            [call("ask_user", "ask", question="일정", candidate_refs=["choice_1", "choice_2"])],
        )
        inspect_target = AsyncMock(wraps=scene.resources.inspect_target)
        monkeypatch.setattr(scene.resources, "inspect_target", inspect_target)
        inspect = scene.proposals.inspect
        replies = model.ainvoke.side_effect

        async def recheck(*args):
            current = await inspect(*args)
            if stage == "recheck" and inspect_target.await_count:
                scene.clock = deadline
            return current

        async def reply(messages):
            if stage == "question" and inspect_target.await_count:
                scene.clock = deadline
            return next(replies)

        monkeypatch.setattr(scene.proposals, "inspect", recheck)
        model.ainvoke.side_effect = reply
        async with serve(monkeypatch, scene, model, checkpoint.memory_storage()) as (
            client,
            checks,
        ):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            inspect_target.assert_awaited_once()
            if stage == "valid":
                assert run.pending_question.expires_at == deadline
                assert len(run.pending_question.preview.options) == 2
            else:
                assert not run.pending_question and not run.waiting and not run.approval
                assert not any("event: clarification" in event for event in run.events)
                if stage == "recheck":
                    assert "choice_1" not in str(model.ainvoke.await_args_list)
            scene.assert_read_only()

    for stage in ("valid", "recheck", "question"):
        asyncio.run(asyncio.wait_for(scenario(stage), 5))


def test_question_and_answer_survive_restart_without_grant(monkeypatch, engine):
    scene = CheckExample("checkup")
    add_alternative(scene)
    source = stored(engine, scene)
    storage = checkpoint.memory_storage()
    model = script(
        [call("ask_user", "ask", question="계정 선택", candidate_refs=["choice_1", "choice_2"])],
        [call("inspect_booking", "read"), call("check_availability", "free")],
        [proposal()],
    )

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            saving = asyncio.Event()
            release = asyncio.Event()
            save = checks.ledger.save

            async def delayed(*args):
                if args[1].get("waiting") and args[1].get("clarification"):
                    saving.set()
                    await release.wait()
                await save(*args)

            monkeypatch.setattr(checks.ledger, "save", delayed)
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            address = f"/api/runs/{run.id}"
            await saving.wait()
            assert not run.waiting and not run.pending_question
            assert not any("event: clarification" in event for event in run.events)
            assert (await client.get(address)).json()["clarification"] is None
            release.set()
            await run.worker
            question = run.pending_question
            assert question and run.check.version == 4
            assert (await client.get("/api/pending")).json() == []
            assert (await checks.ledger.body(run.id))["check"]["approval_notice"] is None

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            current = checks.runs[run.id]
            assert current.pending_question == question
            invalid = {
                "approval_id": str(question.question_id),
                "approve": True,
                "option_id": "inquire_only",
            }
            assert (await client.post(address + "/decision", json=invalid)).status_code == 409
            response = {
                "question_id": str(question.question_id),
                "option_id": question.preview.options[1].id,
            }
            assert (
                await client.post(address + "/answer", json=response | {"option_id": "bad"})
            ).status_code == 422
            # 답변은 저장됐지만 다음 모델 호출 전에 프로세스가 중단된다.
            blocked = asyncio.Event()

            async def pause(*_):
                blocked.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(checks, "tools_for", pause)
            assert (await client.post(address + "/answer", json=response)).status_code == 200
            await blocked.wait()
            assert current.check.version == 5 and current.check.selection.account == scene.account
            assert model.ainvoke.await_count == 1

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            # 그래프는 승인 대기를 저장했지만 실행 행의 전이 직전에 다시 중단한다.
            proposed = asyncio.Event()

            async def pause_wait(self, *, approval, **_):
                nonlocal approval_id
                approval_id = approval.approval_id
                proposed.set()
                await asyncio.Event().wait()

            approval_id = None
            with monkeypatch.context() as patch:
                patch.setattr(runs.Run, "_save_wait", pause_wait)
                await proposed.wait()
            assert model.ainvoke.await_count == 3

        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            restored = checks.runs[run.id]
            await restored.worker
            assert restored.approval and restored.approval.approval_id == approval_id
            assert restored.waiting and restored.approval and restored.check.version == 6
            state = (await client.get(address)).json()["booking_state"]
            assert state["view_version"] == 4
            assert (await client.get("/api/pending")).json() == [state["current"]]
            assert state["current"]["approval"]["approval_id"] == str(approval_id)
            assert state["current"]["allowed_options"] == ["confirm_within_limits"]
            assert state["current"]["approval"]["calendar_effect"] == "none"
            assert state["current"]["calendar_before"] is None
            assert scene.confirm.matches_view(restored.check.candidate.view)
            assert (await client.post(address + "/answer", json=response)).status_code == 409
            assert restored.check.decision is restored.check.grant is None
            assert model.ainvoke.await_count == 3
            assert scene.account.label not in str(model.ainvoke.await_args_list)
            await restored.cancel()
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_unknown_receipt_and_wait_recover_without_resubmission(monkeypatch):
    scene = CheckExample()
    storage = checkpoint.memory_storage()
    claim = "예약을 금요일 11시로 바꿨어요. 더 도와드릴까요?"
    model = script([call("ask_user", "ask", question=claim, candidate_refs=[])])
    monkeypatch.setattr(check_requests, "RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(runs, "ANSWER_RECHECK_SECONDS", 0.01)
    other = CheckExample(scope=scene.scope.model_copy(update={"user_id": uuid4()}))
    proposal = scene.basis.proposal.model_copy(update={"proposal_id": uuid4()})
    other.basis = other.basis.model_copy(update={"proposal": proposal})
    other.proposals.add(other.scope, other.basis)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, other_scene=other) as (client, checks):
            request, url = body(), path(scene)
            scene.proposals.unavailable = True
            assert (await client.post(url, json=request)).status_code == 503
            assert not checks.runs and checks.pending_count == 0
            scene.proposals.unavailable = False
            ledger = checks.ledger
            reserve, save, confirm, read = ledger.reserve, ledger.save, ledger.confirm, ledger.body
            writing, online, readable = asyncio.Event(), asyncio.Event(), asyncio.Event()
            before_save = Pause()

            async def competing_starts(*, active_full):
                responses = await asyncio.gather(
                    client.post(
                        f"/api/proposals/{proposal.proposal_id}/check",
                        json=body(),
                        headers={"other": "1"},
                    ),
                    client.post("/api/runs", json={"mode": "mock", "message": "질문"}),
                )
                for response in responses:
                    assert response.status_code == 429
                    assert response.headers.get("X-Error-Code") == (
                        "AGENT_BUSY" if active_full else None
                    )

            async def lost(*args):
                await before_save()
                await reserve(*args)
                raise TimeoutError

            async def unavailable(*args):
                if not online.is_set():
                    raise TimeoutError
                return await confirm(*args)

            async def lost_wait(*args):
                await save(*args)
                if args[1]["check"]["version"] <= 3:
                    return  # 보류 요청 표식과 최초 조회 범위 저장은 정상 응답한다.
                writing.set()
                raise TimeoutError

            async def unavailable_wait(*args):
                if writing.is_set() and not readable.is_set():
                    raise TimeoutError
                return await read(*args)

            monkeypatch.setattr(ledger, "reserve", AsyncMock(side_effect=lost))
            monkeypatch.setattr(ledger, "confirm", unavailable)
            monkeypatch.setattr(ledger, "save", AsyncMock(side_effect=lost_wait))
            monkeypatch.setattr(ledger, "body", unavailable_wait)
            # 첫 저장을 기다리는 제안이 마지막 실행 자리를 이미 확보했다.
            capacity = runs.run_capacity()
            occupied = [capacity.reserve() for _ in range(runs.MAX_ACTIVE - 1)]
            attempt = asyncio.create_task(client.post(url, json=request))
            async with before_save:
                assert capacity.full and checks.pending_count == 1
                await competing_starts(active_full=True)
            assert (await attempt).status_code == 503
            assert not checks.runs and checks.pending_count == 1
            assert not capacity.full and not model.ainvoke.await_count
            # 응답 유실 후에는 실행 자리가 비어도 미확정 접수 한 건이 목록을 채운다.
            monkeypatch.setattr(router, "MAX_RUNS", 1)
            await competing_starts(active_full=False)
            assert (await client.post(url, json=body())).status_code == 503
            online.set()
            await writing.wait()
            await until(lambda: not runs.run_capacity().full)
            (run,) = checks.runs.values()
            assert not run.waiting and not checks.pending_count
            readable.set()
            await run.worker
            assert run.pending_question and run.check.version == 4
            assert ledger.reserve.await_count == model.ainvoke.await_count == 1
            assert ledger.save.await_count == 3  # 보류 표식, 조회 범위, 질문을 한 번씩 저장
            assert (await client.post(url, json=request)).json() == {"run_id": str(run.id)}
            # 답변 저장은 커밋됐으나 전이 확인이 불가능한 동안 취소한다.
            writing.clear()
            readable.clear()
            address = f"/api/runs/{run.id}"
            waiting = (await client.get(address)).json()
            assert waiting["status"] == "waiting_clarification"
            assert "계정과 예약" in waiting["clarification"]["preview"]["title"]
            assert claim not in str(waiting) and not run.approval
            answer = {"question_id": str(run.pending_question.question_id), "text": "조건 입력"}
            assert (await client.post(address + "/answer", json=answer)).status_code == 503
            assert writing.is_set() and run.answer_unconfirmed
            assert "조건 입력" not in str(await read(run.id))
            monkeypatch.setattr(ledger, "save", save)
            monkeypatch.setattr(runs, "END_RETRY_SECONDS", 0.01)
            assert (await client.post(address + "/cancel")).status_code == 503
            readable.set()
            await until(lambda: run.result is not None)
            await run._commit
            closed = (await read(run.id))["closed_check"]
            # 답변 저장과 종료 뒤 그래프 정리로 내부 버전만 한 번 더 바뀐다.
            assert run.closed_check.version == 6 and closed["version"] == 7
            assert not closed["cleanup_pending"] and closed["result_version"] == 1
            assert closed["view_version"] == run.view_version
            assert not checks.runs and not checks.pending_count and not capacity.full
            for slot in occupied:
                capacity.release(slot)

        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            assert not checks.runs and model.ainvoke.await_count == 1
            assert (await client.get(address)).json()["status"] == "cancelled"
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))
