"""유료 SDK 호출을 대체하고 실제 Runtime을 통과시킨다."""

import asyncio
import json
from collections import Counter

import pytest

from app.core.usage import track_request
from tools.runtime_benchmark import __main__ as bench
from tools.runtime_benchmark.cases import CASES
from tools.runtime_benchmark.scoring import label, score


def test_only_full_live_flag_allows_live_clients(monkeypatch, capsys):
    def fail(**kwargs):
        pytest.fail("--live 없이 실모델을 생성했습니다.")

    monkeypatch.setattr(bench, "create_openai_model", fail)
    monkeypatch.setattr(bench, "create_bedrock_model", fail)
    asyncio.run(bench.main([]))
    assert "12건 통과, 외부 모델 호출 0회" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        asyncio.run(bench.main(["--li"]))
    assert exc.value.code == 2


class MeteredModel:
    max_tokens = 1024

    def __init__(self, model_id, region="openai"):
        self.model_id = model_id
        self.region_name = region

    def bind_tools(self, tools):
        assert {t.name for t in tools} == {"agenda", "room", "route"}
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
    ("error", "cost", "reason"),
    [
        ("timeout", None, "실행 실패"),
        (None, 0.04, "예상 비용"),
    ],
)
def test_stops_before_starting_next_paid_block(monkeypatch, error, cost, reason):
    calls = []

    async def block(model, name, cases):
        calls.append(name)
        return [{"error": error, "usd": cost} for _ in cases], 1.0

    monkeypatch.setattr(bench, "create_openai_model", MeteredModel)
    monkeypatch.setattr(
        bench,
        "create_bedrock_model",
        lambda preset: MeteredModel(bench.MODELS["Nova"], "ap-northeast-2"),
    )
    monkeypatch.setattr(bench, "run_block", block)
    with pytest.raises(RuntimeError, match=reason):
        asyncio.run(bench.compare())
    assert calls == ["Terra"]
