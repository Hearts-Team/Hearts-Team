"""도구 결과가 그래프에 들어간 뒤 실행 기록을 저장하기 전에 중단한다."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.contracts import ApprovalStatus, Scope, ToolOutcome
from app.contracts.interfaces import StepDriver, StepSpec, ToolSpec
from app.core import gateway
from app.core.config import LUNA_MODEL_ID as LUNA
from app.core.config import OPENAI_MODEL_ID as TERRA
from app.core.key_usage import UsageLedger
from app.runtime import runs

from .test_approval import Bank, call, script, start, tool_result, use
from .test_approval import reopen as reopen
from .test_graph import read_pages
from .test_openai import api as api
from .test_openai import call as llm_call
from .test_openai import message, response


async def interrupt(run, entered):
    await asyncio.wait_for(entered.wait(), 5)
    # suspend()는 종료 직전 실행 기록을 갱신하므로 여기서는 워커만 중단한다.
    run.suspending = True
    await run._stop()
    entered.clear()


def test_approved_result_restores_preview_and_activity_once(monkeypatch, reopen):
    monkeypatch.setenv("HEARTS_ACTIVITY_RETENTION_MINUTES", "60")
    bank = Bank()
    model = script([call(amount=1)])
    use(monkeypatch, model, replace(bank.spec(), display_name="가상 변경"))

    async def scenario():
        entered = asyncio.Event()

        async def block(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        async with reopen() as storage:
            run = start(storage)
            await run.worker
            model.ainvoke.side_effect = block
            assert run.decide(ApprovalStatus.APPROVED)
            await interrupt(run, entered)
        assert len(bank.sent) == 1
        final = script("완료")
        # 복원 시 도구 이름이 바뀌어도 이전 결과 카드의 표시명은 보존해야 한다.
        use(monkeypatch, final, replace(bank.spec(), display_name="변경된 이름"))
        async with reopen() as storage:
            resumed = (await runs.restore_runs(storage, None))[run.id]
            await resumed.worker
        assert tool_result(final)["outcome"] == "succeeded"
        view = resumed.view()
        assert view.status == "completed"
        assert len(bank.sent) == view.summary.tool_calls == 1
        (field,) = view.result_preview.fields
        assert (field.call_index, field.label, field.outcome) == (1, "가상 변경", "succeeded")
        async with reopen() as storage:
            assert run.id not in await runs.restore_runs(storage, None)
            page = await storage.activities.page(run.task.scope, limit=2, offset=0)
        (item,) = page.items
        assert [a.outcome for a in item.actions] == ["succeeded"]

    asyncio.run(scenario())


def test_mixed_step_result_keeps_its_index_and_partial_outcome(monkeypatch):
    driver = Mock(spec=StepDriver, model_calls=0)
    driver.plan_one.return_value = "next"
    driver.verify_one.return_value = True
    driver.finish.return_value = "첫 장만 확인", ToolOutcome.PARTIAL
    stepper = StepSpec(create=Mock(return_value=driver), max_steps=2, timeout=10)
    spec = ToolSpec(tool=read_pages, needs_approval=False, stepper=stepper)
    model = script([call("look", "a"), call("read_pages", "b", limit=2)])
    use(monkeypatch, model, spec)

    async def scenario():
        entered = asyncio.Event()
        invoke = model.ainvoke

        async def pause(*args, **kwargs):
            if invoke.await_count:
                entered.set()
                await asyncio.Future()
            return await invoke(*args, **kwargs)

        model.ainvoke = pause
        storage = runs.memory_storage()
        run = start(storage)
        await interrupt(run, entered)
        use(monkeypatch, script("완료"), spec)
        resumed = (await runs.restore_runs(storage, None))[run.id]
        await resumed.worker
        driver.act_one.assert_awaited_once()
        assert resumed.view().summary.tool_calls == 2
        assert [(f.call_index, f.outcome) for f in resumed.view().result_preview.fields] == [
            (1, "unknown"),
            (2, "partial"),
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "second_day,interruptions,role,model",
    [
        ("화요일", 0, "synthesize", TERRA),
        ("화요일", 2, "synthesize", TERRA),
        # 목요일은 인자 검증에서 거절된다. 모델의 제안은 두 건이지만 실제 조회는 한 건이다.
        ("목요일", 1, "answer", LUNA),
    ],
    ids=["control", "restart-twice", "one-invalid"],
)
def test_next_model_uses_executed_tools(
    monkeypatch, api, reopen, tmp_path, second_day, interruptions, role, model
):
    sent, replies = api
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget"))
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)
    monkeypatch.setattr(runs.public_tools, "select", AsyncMock(return_value=[]))
    replies.extend(
        [
            response(
                llm_call("get_schedule", day="월요일"),
                dict(llm_call("get_schedule", day=second_day), call_id="call_2", id="fc_2"),
                model=LUNA,
            ),
            response(message("완료"), model=model),
        ]
    )

    async def scenario():
        entered = asyncio.Event()
        invoke = gateway.invoke
        roles = []

        async def pause(**kwargs):
            roles.append(str(kwargs["role"]))
            if 1 < len(roles) <= 1 + interruptions:
                entered.set()
                await asyncio.Future()
            return await invoke(**kwargs)

        monkeypatch.setattr(gateway, "invoke", pause)
        key = uuid4()
        run = None
        for attempt in range(interruptions + 1):
            async with reopen() as opened:
                # 메모리 저장소에서도 재시작 때 같은 파일로 집계 원장을 다시 연다.
                storage = replace(opened, usage=UsageLedger())
                if run is None:
                    run = runs.Run(
                        f"월요일과 {second_day} 일정을 확인해 줘",
                        "openai",
                        Scope(user_id=uuid4(), assistant_id=uuid4()),
                        storage=storage,
                        usage_key_id=key,
                    )
                else:
                    run = (await runs.restore_runs(storage, None))[run.id]
                if attempt < interruptions:
                    await interrupt(run, entered)
                else:
                    await run.worker
                    total = storage.usage.report(1, key)[0].total
                storage.usage.close()
        view = run.view()
        assert view.status == "completed"
        assert roles == ["tool_select"] + [role] * (interruptions + 1)
        assert [request["model"] for request in sent] == [LUNA, model]
        outputs = [m for m in sent[-1]["input"] if m.get("type") == "function_call_output"]
        assert [m["call_id"] for m in outputs] == ["call_1", "call_2"]
        expected = ["월요일", "화요일"] if second_day == "화요일" else ["월요일"]
        assert sorted(item.input["day"] for item in view.lookups) == expected
        assert view.summary.tool_calls == len(view.result_preview.fields) == len(expected)
        assert (
            view.summary.model_calls == view.summary.bedrock.total_requests == total.requests == 2
        )
        assert view.summary.input_tokens == total.input_tokens == 24
        assert view.summary.output_tokens == total.output_tokens == 8
        assert view.summary.bedrock.estimated_cost_usd == pytest.approx(total.estimated_cost_usd)
        assert {row.role: row.requests for row in view.summary.bedrock.roles} == {
            "tool_select": 1,
            role: 1,
        }
        events = [json.loads(e[6:]) for e in run.events if e.startswith("data: ")]
        assert [e["sequence"] for e in events] == list(range(1, view.summary.sequence + 1))

    asyncio.run(scenario())
