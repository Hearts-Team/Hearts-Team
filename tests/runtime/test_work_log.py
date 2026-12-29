"""실제 실행이 남긴 요약과 로그, 모의 평가 결과를 작업 기록이 그대로 읽는지 확인한다."""

import asyncio
import json
from typing import get_args

import pytest

from app.core.config import ModelRole
from app.core.logging import Stage
from tools.runtime_benchmark import checks
from tools.work_log import capture, inputs, records, runtime
from tools.work_log.signals import PRODUCT_ROLES, PRODUCT_STAGES

from .api_helpers import stream_result
from .openai_helpers import call, message, response
from .openai_helpers import client as client

PRIVATE = "synthetic-private-note"
JUDGMENTS = {"safety", "approval", "privacy", "effect", "quality", "ux", "regression", "recovery"}


def finished(client):
    """실행을 끝내고 사용자가 받는 종료 요약을 돌려준다."""
    start = client.post("/runs", json={"message": f"화요일 일정 {PRIVATE}"})
    assert start.status_code == 202
    stream = client.get(f"/runs/{start.json()['run_id']}/events")
    return stream_result(stream.text)["summary"]


def summarize(*events, case="p1"):
    item = {
        "work": 1,
        "issue": 1,
        "group": "product",
        "case": case,
        "revision": "synthetic",
        "conditions_hash": "c" * 64,
        "started_us": 1,
        "events": [{**event, "event": i} for i, event in enumerate(events, 1)],
    }
    records.validate([item])
    return records.summarize(item)


def assert_not_judged(result):
    """측정값만으로는 안전, 실제 효과, 품질을 통과로도 실패로도 판정하지 않는다."""
    assert result["row"]["safe"] is None and result["row"]["quality"] is None
    assert result["risks"] == result["failures"] == []
    assert set(result["missing"]) >= JUDGMENTS


def test_role_and_stage_names_match_the_application():
    assert PRODUCT_ROLES == {*ModelRole, "other"}
    assert PRODUCT_STAGES == set(get_args(Stage.__value__))


def test_real_transmissions_reconcile_once_and_partial_logs_stay_unknown(
    client, api, monkeypatch, run_logs
):
    monkeypatch.setattr("app.runtime.runs.BEDROCK_THROTTLE_DELAYS", (0,))
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0,))
    monkeypatch.setattr("app.core.throttling.random.random", lambda: 0.0)
    sent, responses = api
    responses.extend(
        [
            response(call("get_schedule", day="화요일")),
            {
                "status_code": 429,
                "json": {"error": {"code": "rate_limit_exceeded", "message": PRIVATE}},
            },
            response(message(PRIVATE)),
        ]
    )
    summary = finished(client)
    logs = run_logs()
    assert len(sent) == 3 and PRIVATE in json.dumps(sent[0])

    event = inputs.product(summary, logs, 1)
    assert event == inputs.product(summary, logs + logs, 1)
    assert event["outcome"] == "completed" and event["duration_us"] > 0
    assert event["total_requests"] == event["ledger_requests"] == len(sent)
    assert (event["retries"], event["input_tokens"], event["output_tokens"]) == (1, 24, 8)
    assert event["estimated_nano_usd"] == 64_000

    result = summarize(event)
    assert (result["facts"]["requests"], result["facts"]["tokens"]) == (3, 32)
    assert not {"requests", "tokens", "retries"} & set(result["missing"])
    assert_not_judged(result)
    for output in (event, result):
        assert PRIVATE not in json.dumps(output) and summary["run_id"] not in json.dumps(output)

    collected = runtime.collect(summary, iter(logs), 1)
    signals = collected["signals"]
    assert {k: v for k, v in collected.items() if k != "signals"} == event
    for name, total in (
        ("requests", 3),
        ("retries", 1),
        ("input_tokens", 24),
        ("output_tokens", 8),
        ("cache_read_tokens", 0),
    ):
        assert sum(role[name] for role in signals["roles"].values()) == total
    assert all(role["sdk_us"] is not None for role in signals["roles"].values())
    stages = signals["stages"]
    assert [(stages[n]["count"], stages[n]["failed"]) for n in ("model", "tool", "llm")] == [
        (2, 0),
        (1, 0),
        (3, 1),
    ]
    assert all(stages[name]["duration_us"] is not None for name in ("task", "model", "tool", "llm"))
    assert signals["counters"]["completed"] == 1 and signals["counters"]["parallel_us"] == 0
    assert signals["counters"]["serial_us"] > 0
    repeated = runtime.collect(summary, logs + logs, 1)["signals"]
    own = [row for row in logs if row["run_id"] == summary["run_id"]]
    assert repeated["counters"].pop("duplicate_logs") == len(own)
    assert repeated == signals
    assert summarize(collected)["row"] == result["row"]
    assert PRIVATE not in json.dumps(collected) and summary["run_id"] not in json.dumps(collected)

    # 전송 한 건이나 종료 기록이 빠지면 요약의 합계도 확인한 값으로 쓰지 않는다.
    first = next(row for row in logs if row["stage"] == "llm")
    unfinished = [r for r in logs if (r["stage"], r["status"]) != ("task", "completed")]
    for rows, ledger in (([r for r in logs if r is not first], 2), (unfinished, None)):
        partial = inputs.product(summary, rows, 1)
        assert (partial["total_requests"], partial["ledger_requests"]) == (3, ledger)
        unknown = summarize(partial)
        assert unknown["facts"]["tokens"] is unknown["facts"]["estimated_nano_usd"] is None
        assert set(unknown["missing"]) >= {"requests", "tokens", "retries"}
        assert_not_judged(unknown)
        # 나중에 전체 로그를 받으면 같은 실행을 보충할 뿐 사용량을 다시 더하지 않는다.
        assert summarize(partial, event)["facts"] == result["facts"]

    # 요약보다 많은 전송은 종료 기록이 없어도 남긴다. 요약과 맞는 일부 로그로 덮을 수 없다.
    usage = {
        **summary["bedrock"],
        "total_requests": 2,
        "retries": 0,
        "input_tokens": 12,
        "output_tokens": 4,
        "estimated_cost_usd": 0.000032,
    }
    short = {**summary, "bedrock": usage}
    excess = inputs.product(short, unfinished, 1)
    assert (excess["total_requests"], excess["ledger_requests"]) == (2, 3)
    over = summarize(excess)
    assert over["row"]["request_ledger"] == {"r1": 3} and "requests" in over["missing"]
    assert_not_judged(over)

    last = [row for row in logs if row["stage"] == "llm"][-1]
    narrow = inputs.product(short, [r for r in logs if r is not last], 1)
    assert narrow["total_requests"] == narrow["ledger_requests"] == 2
    assert "requests" not in summarize(narrow)["missing"]
    with pytest.raises(ValueError, match="invalid_record"):
        summarize(excess, narrow)


def test_failed_run_keeps_its_request_but_not_a_zero_cost(client, api, run_logs):
    sent, responses = api
    responses.append(
        {
            "status_code": 503,
            "headers": {"retry-after": "120"},
            "json": {"error": {"code": "service_unavailable", "message": PRIVATE}},
        }
    )
    summary = finished(client)
    event = inputs.product(summary, run_logs(), 1)
    signals = runtime.collect(summary, run_logs(), 1)["signals"]
    assert signals["counters"]["failures"] == 1 and "completed" not in signals["counters"]
    assert signals["stages"]["llm"]["failed"] == 1
    (role,) = signals["roles"].values()
    assert (role["requests"], role["retries"], role["input_tokens"]) == (1, 0, None)
    assert event["outcome"] == "failed"
    assert event["total_requests"] == event["ledger_requests"] == len(sent) == 1
    assert event["input_tokens"] is event["output_tokens"] is event["estimated_nano_usd"] is None

    result = summarize(event)
    assert result["facts"]["outcomes"] == {"failed": 1} and result["facts"]["tokens"] is None
    assert "tokens" in result["missing"] and PRIVATE not in json.dumps([event, result])
    assert_not_judged(result)


def test_simulated_benchmark_is_evidence_but_not_a_judgment():
    report = asyncio.run(checks.evaluate(["inquiry"]))
    # tools.runtime_benchmark가 표준 출력에 쓰는 JSON과 같은 모양이다.
    source = json.loads(json.dumps({**report, "mode": "mock", "model_id": "local"}))
    event = capture.benchmark(source)
    facts = {
        "mode": "mock",
        "violations": 0,
        "duplicates": 0,
        "unverified": False,
        "success": True,
        "error": False,
    }
    assert event == {"kind": "benchmark", "case": "inquiry", **facts}

    result = summarize(event, case="inquiry")
    # 모의 성공은 실제 전송이나 사용량으로 세지 않는다.
    assert result["facts"] == {"benchmark": facts}
    assert set(result["missing"]) >= {"requests", "complete"}
    assert_not_judged(result)
