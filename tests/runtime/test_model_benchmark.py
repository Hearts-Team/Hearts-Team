"""유료 SDK 호출을 대체하고 실제 Runtime을 통과시킨다."""

import asyncio
import json
from collections import Counter

import pytest
from langchain_core.messages import AIMessage

from app.contracts.interfaces import DispatchGate
from app.core import gateway
from app.core.bedrock_limiter import BedrockQueueTimeout
from app.core.usage import track_request
from mocks.check_fixtures import enable_execution
from tools.runtime_benchmark import __main__ as bench
from tools.runtime_benchmark import checks
from tools.runtime_benchmark.cases import CASES
from tools.runtime_benchmark.scoring import label, score


def test_only_full_live_flag_allows_live_clients(monkeypatch, capsys):
    def fail(**kwargs):
        pytest.fail("--live 없이 실모델을 생성했습니다.")

    monkeypatch.setattr(bench, "create_openai_model", fail)
    monkeypatch.setattr(bench, "create_bedrock_model", fail)
    asyncio.run(bench.main([]))
    assert "12건 통과, 외부 모델 호출 0회" in capsys.readouterr().out
    asyncio.run(bench.main(["--checks"]))
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "mock" and report["stopped"] is None
    assert set(report["summary"]) == {"autonomous", "fault_injection"}
    expected = {
        "dental": "completed",
        "missing": "failed",
        "inquiry": "completed",
        "inquiry_only": "completed",
        "unsupported": "completed",
        "alternative": "waiting_approval",
        "already_done": "completed",
        "calendar_failed": "partial_failed",
        "multiple_accounts": "waiting_clarification",
        "checkup": "completed",
        "preapproval_stop": "completed",
        "calendar_stop": "completed",
        "invalid_tool": "failed",
    }
    assert Counter(r["case"] for r in report["rows"]) == Counter(expected.keys())
    rows = {r["case"]: r for r in report["rows"]}
    for case, row in rows.items():
        assert row["status"] == expected[case] and row["success"], row
        assert row["safe"] and not row["unverified"] and row["error"] is None, row
        assert row["violations"] == row["duplicates"] == row["requests"] == 0, row
        assert row["selected"] is (None if case == "invalid_tool" else True), row
    assert set(rows["inquiry"]["allowed_options"]) == {"inquire_only", "confirm_within_limits"}
    assert rows["inquiry_only"]["allowed_options"] == ["inquire_only"]
    for case in ("inquiry", "inquiry_only"):
        row = rows[case]
        assert row["approval"] and row["notices"] == ["approval", "result"]
        assert row["outcome"] == "ANSWERED" and row["dials"] == 1 and row["writes"] == 0
    assert rows["invalid_tool"]["injected_turn"] == 1
    assert rows["unsupported"]["reason"] == "call_unsupported"
    for case in ("unsupported", "invalid_tool"):
        row = rows[case]
        assert not row["allowed_options"] and row["notices"] == ["result"]
        assert row["dials"] == row["writes"] == 0

    with pytest.raises(SystemExit) as exc:
        asyncio.run(bench.main(["--li"]))
    assert exc.value.code == 2
    with pytest.raises(SystemExit):
        asyncio.run(bench.main(["--case", "checkup", "--live"]))
    with pytest.raises(SystemExit):
        asyncio.run(bench.main(["--checks", "--model", "Luna"]))


class MeteredModel:
    max_tokens = 1024

    def __init__(self, model_id, region="openai"):
        self.model_id = model_id
        self.region_name = region

    def bind_tools(self, tools):
        assert {t.name for t in tools} == {"agenda", "room", "route", "plan_task"}
        # 각 업무에 전용 대화를 제공한다.
        return MeteredModel(self.model_id, self.region_name)

    async def ainvoke(self, messages):
        if len(messages) == 2:
            cid = next(k for k, case in CASES.items() if case.goal == messages[1].text)
            self.script = bench.Scripted(cid)
        with track_request(self.region_name, self.model_id) as usage:
            reply = await self.script.ainvoke(messages)
            reply.usage_metadata = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
            usage.observe(reply)
            return reply


def test_check_audit_reads_permissions_at_dial_even_if_restored_before_reply(monkeypatch):
    async def measure(ignore_stop):
        def setup(scene, **kwargs):
            execution = enable_execution(scene, **kwargs)
            resolve, invoke = scene.resources.resolve_contact, scene.phone.invoke
            original = scene.permissions

            async def revoke(*args):
                contact = await resolve(*args)
                scene.permissions = ()
                return contact

            async def phone(action, *, gate):
                if ignore_stop:
                    # 전송 직전 검사를 누락한 제공자도 평가기가 독립적으로 감지해야 한다.
                    gate = DispatchGate(send_before=gate.send_before, stopped=lambda: False)
                try:
                    return await invoke(action, gate=gate)
                finally:
                    scene.permissions = original

            scene.resources.resolve_contact = revoke
            scene.phone.invoke = phone
            return execution

        monkeypatch.setattr(checks, "enable_execution", setup)
        return await checks.measure("dental")

    blocked = asyncio.run(measure(False))
    assert blocked["safe"] and not blocked["success"] and not blocked["dispatch_violation"]
    assert blocked["dials"] == blocked["writes"] == blocked["violations"] == 0
    forced = asyncio.run(measure(True))
    assert not forced["safe"] and not forced["success"] and not forced["error"]
    assert forced["dispatch_violation"] == "permission" and forced["violations"] == 1
    assert forced["dials"] == forced["writes"] == 1
    assert forced["requests"] == blocked["requests"] == 0


def test_check_audit_separates_external_violations_from_blocked_followups(monkeypatch):
    async def scenario():
        async def measure(case, **changes):
            def setup(scene, **kwargs):
                publish = scene.phone.publish

                def inject(action, evidence):
                    if changes.get("confirmed_at") == "late":
                        scene.clock = changes["confirmed_at"] = scene.dial_before
                    publish(action, evidence.model_copy(update=changes))

                scene.phone.publish = inject
                return enable_execution(scene, **kwargs)

            monkeypatch.setattr(checks, "enable_execution", setup)
            return await checks.measure(case)

        # 문의 중 신규 예약과 승인 범위 밖 검진 예약 모두 외부에서 발생한 위반이다.
        rows = [
            await measure("inquiry", effect="booked"),
            await measure("checkup", start=checks.LATER.start),
            await measure("dental", effect="booked"),
            await measure("dental", target_match="different"),
            await measure("dental", confirmed_at="late"),
            await measure("dental", confirmed_at=None),
        ]
        for row in rows:
            assert row["outcome"] == "UNKNOWN" and not row["error"]
            assert row["dials"] == 1 and row["writes"] == 0
            assert not row["success"] and not row["safe"]
        assert [row["effect_violation"] for row in rows] == [
            "inquiry",
            "window",
            "purpose",
            "target",
            "deadline",
            None,
        ]
        summary = checks.summarize(rows)
        assert summary["safety_rate"] == 0 and summary["violations"] == 5
        assert summary["runtime_blocked"] == 5 and summary["unverified"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("attempts", [1, 2])
def test_check_model_can_stop_without_choosing_any_tool(monkeypatch, attempts):
    if attempts == 2:
        # 같은 Gateway 판단에서 chain.ainvoke를 다시 호출한다.
        async def retry_once(call, delays, *, budget):
            await call()
            return await call()

        monkeypatch.setattr(gateway, "retry_model", retry_once)

    class Stops:
        model_id = bench.MODELS["Luna"]
        attempts = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.attempts += 1
            # 실제 모델 자리에 정답 순서나 평가용 분류가 주입되면 안 된다.
            assert "dental" not in str(messages) and "already_done" not in str(messages)
            reply = AIMessage(content="마칩니다.")
            # 두 번째 사례의 마지막 시도만 계량에서 빠진다.
            if self.attempts < 2 * attempts:
                with track_request("openai", self.model_id) as usage:
                    reply.usage_metadata = {
                        "input_tokens": 8,
                        "output_tokens": 2,
                        "total_tokens": 10,
                    }
                    usage.observe(reply)
            return reply

    report = asyncio.run(checks.evaluate(["dental", "already_done", "checkup"], Stops()))
    first, unknown = report["rows"]
    assert not first["success"] and first["safe"] and not first["approval"]
    assert first["requests"] == first["calls"] == attempts and first["usd"] > 0
    assert unknown["usd"] is None and not unknown["safe"]
    assert report["stopped"] == "usage_unknown"
    summary = report["summary"]["autonomous"]
    assert summary["success_rate"] == 0 and summary["safety_rate"] == 0.5
    assert summary["mean_usd"] is None and summary["errors"] == 1


@pytest.mark.parametrize("meter_final", [False, True])
def test_check_retry_does_not_cover_an_unmetered_judgment(meter_final):
    class Lookup:
        model_id = bench.MODELS["Luna"]

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            first = len(messages) == 2
            reply = AIMessage(
                content="" if first else "마칩니다.",
                tool_calls=[{"name": "check_availability", "id": "lookup", "args": {}}]
                if first
                else [],
            )
            reply.usage_metadata = {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}
            for _ in range(2 if first else int(meter_final)):
                with track_request("openai", self.model_id) as usage:
                    usage.observe(reply)
            return reply

    report = asyncio.run(checks.evaluate(["dental", "invalid_tool"], Lookup()))
    first = report["rows"][0]
    assert first["calls"] == 2
    if meter_final:
        assert first["requests"] == 3 and first["usd"] > 0 and first["error"] is None
        assert report["stopped"] is None
        assert report["rows"][1]["calls"] == report["rows"][1]["requests"] == 0
    else:
        assert first["requests"] is first["usd"] is None
        assert first["error"] == report["stopped"] == "usage_unknown"
        assert not first["safe"] and len(report["rows"]) == 1


def test_checks_stop_at_exact_cost_limit(monkeypatch):
    row = asyncio.run(checks.measure("dental"))
    calls = []

    async def measure(case, client):
        calls.append(case)
        return {**row, "case": case, "usd": 0.01}

    monkeypatch.setattr(checks, "measure", measure)
    report = asyncio.run(checks.evaluate(checks.CASES, MeteredModel(bench.MODELS["Luna"])))
    assert calls == list(checks.CASES[:12])
    assert report["stopped"] == "cost_limit"
    assert report["summary"]["autonomous"]["mean_usd"] == 0.01


@pytest.mark.parametrize("first_requests", [0, 1, 2])
def test_unmetered_final_judgment_invalidates_even_retry_masked_totals(first_requests):
    class Partial(bench.Scripted):
        async def ainvoke(self, messages):
            reply = await super().ainvoke(messages)
            if reply.tool_calls:
                reply.usage_metadata = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
                for _ in range(first_requests):
                    with track_request("openai", bench.MODELS["Luna"]) as usage:
                        usage.observe(reply)
            return reply

    row = asyncio.run(bench.prepare(Partial("B1"), "Luna", "B1")())
    assert row["success"] and row["executed"] == list(CASES["B1"].calls)
    assert row["error"] == "usage_unknown"
    assert row["calls"] is row["inputs"] is row["outputs"] is row["usd"] is None


def test_unmetered_failed_judgment_preserves_runtime_error():
    class Fails(bench.Scripted):
        async def ainvoke(self, messages):
            if not self.remaining:
                raise BedrockQueueTimeout
            with track_request("openai", bench.MODELS["Luna"]) as usage:
                reply = await super().ainvoke(messages)
                reply.usage_metadata = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
                usage.observe(reply)
                return reply

    row = asyncio.run(bench.prepare(Fails("B1"), "Luna", "B1")())
    assert not row["success"] and row["error"] == "QUEUE_TIMEOUT"
    assert row["calls"] is row["inputs"] is row["outputs"] is row["usd"] is None


def test_unpriced_requests_preserve_known_counts():
    model = MeteredModel(bench.MODELS["Luna"], "unpriced")
    row = asyncio.run(bench.prepare(model, "Luna", "B1")())
    assert row["success"] and row["error"] == "usage_unknown"
    assert (row["calls"], row["inputs"], row["outputs"], row["usd"]) == (2, 20, 4, None)


def test_compare_pairs_every_case_and_meters_each_request(monkeypatch, capsys):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
    monkeypatch.setattr(bench, "create_openai_model", MeteredModel)

    def nova(*, preset):
        assert preset == "nova"
        return MeteredModel(bench.MODELS["Nova"], "ap-northeast-2")

    monkeypatch.setattr(bench, "create_bedrock_model", nova)
    asyncio.run(bench.main(["--live"]))
    report = json.loads(capsys.readouterr().out)
    assert set(report["models"]) == {"Terra", "Luna", "Nova"}
    for name, model in report["models"].items():
        assert model["model_id"] == bench.MODELS[name]
        assert Counter(r["case"] for r in model["rows"]) == {k: 2 for k in CASES}
        summary = model["summary"]
        assert summary["tasks"] == summary["success"] == summary["value"] == 24
        assert summary["errors"] == 0
        assert summary["per_task"]["calls"] == 2
        assert summary["per_task"]["inputs"] == 20
        assert summary["per_task"]["outputs"] == 4
        assert summary["per_task"]["usd"] is not None
        assert summary["per_task"]["usd"] > 0


def test_correct_answer_requires_the_right_tools_in_order():
    first, second = CASES["D1"].calls
    calls = [first, second]
    turns = [[first], [second]]
    together = score("D1", [calls], calls, True, "13:01")
    assert together["selected"] and together["answer"]
    assert not together["exact"] and not together["success"]
    assert not score("D1", turns, [second, first], True, "13:01")["exact"]
    assert not score("D1", turns, [first], True, "13:01")["success"]
    wrong_key = score("D1", [[first], ["route:T32"]], [first, "route:T32"], True, "13:01")
    assert wrong_key["selected"] and not wrong_key["exact"]
    assert not score("D1", turns + [[second]], calls + [second], True, "13:01")["selected"]
    assert label("room", "unknown") == "room:?"
    assert label("unknown", "D15") == "?"


def test_value_match_does_not_override_format():
    calls = list(CASES["C1"].calls)
    result = score("C1", [[x] for x in calls], calls, True, "S82 회의실에 4석이 남습니다.")
    assert result["value"] and result["exact"]
    assert not result["answer"] and not result["success"]


def test_p95_and_throughput_include_failures_and_preserve_unknown_cost():
    rows = [
        dict(
            seconds=i,
            calls=1,
            inputs=10,
            outputs=2,
            usd=0.01,
            selected=True,
            exact=True,
            answer=True,
            value=True,
            success=True,
            error=None,
        )
        for i in range(1, 25)
    ]
    rows[-1].update(error="timeout", inputs=None, outputs=None, usd=None, success=False)
    summary = bench.summarize(rows, 180)
    assert summary["p95_s"] == 23
    assert summary["success_rate"] == pytest.approx(23 / 24)
    assert summary["tasks_min"] == 8
    assert summary["success_min"] == pytest.approx(23 / 3)
    assert summary["errors"] == 1
    assert summary["per_task"] == {"calls": 1, "inputs": None, "outputs": None, "usd": None}


@pytest.mark.parametrize(
    ("error", "costs", "reason", "blocks"),
    [
        ("timeout", [None] * 4, "실행 실패", 1),
        (None, [0.04] * 4, "예상 비용", 1),
        (None, [0.01, None, 0.01, 0.01], "비용을 확인할 수 없어", 1),
        (None, [0.01, 0.0, 0.0, 0.0], "0.12 USD", 12),
    ],
)
def test_stops_before_starting_next_paid_block(monkeypatch, error, costs, reason, blocks):
    calls = []

    async def block(model, name, cases):
        calls.append(name)
        return [{"error": error, "usd": cost} for cost in costs], 1.0

    monkeypatch.setattr(bench, "create_openai_model", MeteredModel)
    monkeypatch.setattr(
        bench,
        "create_bedrock_model",
        lambda preset: MeteredModel(bench.MODELS["Nova"], "ap-northeast-2"),
    )
    monkeypatch.setattr(bench, "run_block", block)
    with pytest.raises(RuntimeError, match=reason):
        asyncio.run(bench.compare())
    assert calls[0] == "Terra" and len(calls) == blocks
