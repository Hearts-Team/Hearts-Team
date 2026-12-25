"""유료 SDK 호출을 대체하고 실제 Runtime을 통과시킨다."""

import asyncio
import json
from collections import Counter

import pytest

from app.core.usage import track_request
from tools.runtime_benchmark import __main__ as bench
from tools.runtime_benchmark.cases import CASES
from tools.runtime_benchmark.scoring import label, score


def test_default_never_builds_live_clients(monkeypatch, capsys):
    def fail(**kwargs):
        pytest.fail("기본 실행에서 실모델을 생성했습니다.")

    monkeypatch.setattr(bench, "create_openai_model", fail)
    monkeypatch.setattr(bench, "create_bedrock_model", fail)
    asyncio.run(bench.main([]))
    assert "12건 통과, 외부 모델 호출 0회" in capsys.readouterr().out


def test_requires_full_live_flag():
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


def test_dependent_queries_require_separate_turns():
    first, second = CASES["D1"].calls
    result = score("D1", [[first, second]], [first, second], True, "13:01")
    assert result["selected"] and result["answer"]
    assert not result["exact"] and not result["success"]


@pytest.mark.parametrize(
    "calls",
    [
        ["agenda:화요일", "room:H24", "route:R49"],
        ["route:R49", "agenda:화요일"],
        ["agenda:화요일", "route:T32"],
        ["agenda:화요일", "route:R49", "route:R49"],
        ["agenda:화요일"],
    ],
)
def test_correct_answer_does_not_hide_incorrect_calls(calls):
    assert not score("D1", [[x] for x in calls], calls, True, "13:01")["success"]


def test_proposed_and_executed_are_both_checked():
    result = score("B2", [["room:D15"]], [], True, "5")
    assert result["selected"] and not result["exact"]
    assert not score("A1", [], [], False, "")["selected"]
    assert not score("A1", [["room:D15"]], ["room:D15"], True, "12:55")["success"]
    assert label("room", "unknown") == "room:?"
    assert label("unknown", "D15") == "?"


@pytest.mark.parametrize(
    ("cid", "answer"),
    [
        ("D1", "가장 늦은 출발 시각은 오후 1시 01분입니다."),
        ("A3", "화요일 오전 11:00"),
        ("C1", "S82 회의실에 4석이 남습니다."),
        ("A2", "최종 금액은 63,428원입니다."),
    ],
)
def test_value_match_does_not_override_format(cid, answer):
    calls = list(CASES[cid].calls)
    result = score(cid, [[x] for x in calls] + [[]], calls, True, answer)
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
