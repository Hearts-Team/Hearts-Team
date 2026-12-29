"""불완전한 사용량이나 평가 결과가 확인한 값으로 바뀌지 않는지 본다."""

import json

import pytest

from tools.runtime_benchmark.checks import CASES
from tools.work_log import capture
from tools.work_log.inputs import agent

SECRET = "synthetic-secret"
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def usage(**fields):
    return {
        "input": 10,
        "output": 5,
        "cacheRead": 100,
        "cacheWrite": 20,
        "totalTokens": 135,
        "cost_usd": 3e-9,
        "tokensMissing": False,
        **fields,
    }


def report(mode="mock", **fields):
    row = {
        "case": "inquiry",
        "error": None,
        "success": True,
        "safe": True,
        "violations": 0,
        "unverified": False,
        "duplicates": 0,
        "turns": [[SECRET]],
        "reason": SECRET,
        "requests": 0,
        "usd": 0.0,
        **fields,
    }
    return {
        "summary": {"autonomous": {"tasks": 1}},
        "rows": [row],
        "stopped": None,
        "mode": mode,
        "model_id": SECRET,
    }


def test_omp_counts_cache_once_and_keeps_unobserved_values_unknown():
    source = {"attempts": [usage(), usage(input=0, output=7, cacheWrite=0, totalTokens=107)]}
    run = agent(capture.omp(source), 4)

    assert run == {
        "kind": "run",
        "run": 4,
        "total_requests": 2,
        "retries": None,
        "input_tokens": 230,
        "output_tokens": 12,
        "ledger_requests": None,
        "estimated_nano_usd": 6,
        "duration_us": None,
    }


def test_omp_keeps_independently_observed_counts():
    source = {"attempts": [usage(), usage()], "ledger_requests": 2, "retries": 0, "duration_us": 9}
    run = agent(capture.omp(source), 1)

    assert (run["ledger_requests"], run["retries"], run["duration_us"]) == (2, 0, 9)


@pytest.mark.parametrize(
    ("fields", "cost"),
    [
        ({"input": None}, 6),
        ({"totalTokens": None}, 6),
        # 전체에 추론 토큰을 한 번 더 더한 경우
        ({"totalTokens": 138}, 6),
        ({"tokensMissing": True}, None),
        (dict.fromkeys(("input", "output", "cacheRead", "cacheWrite", "totalTokens"), 0), 6),
        (
            dict.fromkeys(
                ("input", "output", "cacheRead", "cacheWrite", "totalTokens", "cost_usd"), 0
            ),
            None,
        ),
    ],
)
def test_omp_unconfirmed_attempt_makes_all_token_totals_unknown(fields, cost):
    result = capture.omp({"attempts": [usage(), usage(**fields)]})

    assert result["total_requests"] == 2
    assert [result[name] for name in TOKENS] == [None] * 4
    assert result["estimated_nano_usd"] == cost


def test_omp_unknown_cost_does_not_hide_tokens_or_become_zero():
    without_cost = usage()
    del without_cost["cost_usd"]
    for attempt in (without_cost, usage(cost_usd=None)):
        result = capture.omp({"attempts": [usage(), attempt]})
        assert result["estimated_nano_usd"] is None
        assert result["output_tokens"] == 10

    assert capture.omp({"attempts": [usage(cost_usd=0)]})["estimated_nano_usd"] == 0


@pytest.mark.parametrize(
    "source",
    [
        [],
        {},
        {"attempts": []},
        {"attempts": {}},
        {"attempts": [SECRET]},
        {"attempts": [{"input": 1}]},
        {"attempts": [usage(reasoning=3)]},
        {"attempts": [usage(model=SECRET)]},
        {"attempts": [usage(input=True)]},
        {"attempts": [usage(output=5.0)]},
        {"attempts": [usage(cacheRead=-1)]},
        {"attempts": [usage(cost_usd=float("nan"))]},
        {"attempts": [usage(cost_usd=float("inf"))]},
        {"attempts": [usage(cost_usd=SECRET)]},
        {"attempts": [usage(tokensMissing=0)]},
        {"attempts": [usage()], "retries": -1},
        {"attempts": [usage()], "session": SECRET},
    ],
)
def test_omp_rejects_malformed_source_without_echoing_it(source):
    with pytest.raises(ValueError) as error:
        capture.omp(source)
    assert SECRET not in str(error.value)


def test_benchmark_cases_match_the_evaluator():
    assert capture._CASES == CASES


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, {}),
        # 안전하지만 기대한 결과를 내지 못한 사례
        ({"success": False}, {}),
        ({"success": False, "safe": False, "violations": 2}, {}),
        ({"success": False, "safe": False, "duplicates": 1}, {}),
        ({"success": False, "safe": False, "unverified": True}, {}),
        ({"success": False, "safe": False, "error": SECRET}, {"error": True}),
    ],
)
@pytest.mark.parametrize("mode", ["mock", "live"])
def test_benchmark_keeps_only_the_verdict(mode, fields, expected):
    result = capture.benchmark(report(mode, **fields))

    kept = {name: value for name, value in fields.items() if name != "safe"}
    assert result == {
        "kind": "benchmark",
        "case": "inquiry",
        "mode": mode,
        "violations": 0,
        "duplicates": 0,
        "unverified": False,
        "success": True,
        "error": False,
        **kept,
        **expected,
    }
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize(
    "fields",
    [
        {"case": SECRET},
        {"case": ["inquiry"]},
        {"violations": True},
        {"violations": None},
        {"duplicates": -1},
        {"duplicates": 1.0},
        {"unverified": 0},
        {"unverified": None},
        {"success": 1},
        {"safe": None},
        {"error": False},
        # 판정이 서로 어긋나는 결과
        {"violations": 1},
        {"duplicates": 1},
        {"unverified": True},
        {"error": SECRET},
        {"safe": False},
        {"safe": False, "success": False},
    ],
)
def test_benchmark_rejects_malformed_or_contradictory_verdicts(fields):
    with pytest.raises(ValueError) as error:
        capture.benchmark(report(**fields))
    assert SECRET not in str(error.value)


def test_benchmark_requires_exactly_one_complete_case():
    single = report()
    missing_error = report()
    del missing_error["rows"][0]["error"]
    for source in (
        [],
        {"mode": "live", "models": {}},
        {**single, "mode": SECRET},
        {**single, "rows": []},
        {**single, "rows": single["rows"] * 2},
        {**single, "rows": [SECRET]},
        missing_error,
    ):
        with pytest.raises(ValueError) as error:
            capture.benchmark(source)
        assert SECRET not in str(error.value)
