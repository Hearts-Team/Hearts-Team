"""가상 짝으로 효율 비교 명령의 판정과 공개 범위를 확인한다."""

import json

import pytest

from tools.memory_lab.__main__ import main


@pytest.fixture
def evidence():
    plan = {
        "conditions_hash": "a" * 64,
        "before": "private-base",
        "after": "private-candidate",
        "seed": 37,
        "sample_validated": True,
        "product": {f"p{i}": f"private-person{i}" for i in range(20)},
        "maintenance": {f"m{i}": f"private-team{i}" for i in range(20)},
    }
    judged = {"quality": "pass", "safe": True, "complete": True}

    def side(label, scale):
        run = {
            "total_requests": 3,
            "retries": 1,
            "agent_calls": 1,
            "browser_calls": 0,
            "memory_calls": 1,
            "input_tokens": 80 * scale,
            "output_tokens": 20 * scale,
            "cache_read_tokens": 40 * scale,
            "estimated_cost_usd": 999,
        }
        bill = {"setup": scale, "migration": scale, "model": 7 * scale, "other": scale}
        work = dict.fromkeys(
            ("setup", "migration", "implementation", "review", "rework", "recovery", "operations"),
            scale,
        )
        return {
            "conditions_hash": plan["conditions_hash"],
            "revision": plan[label],
            "product": {
                key: dict(
                    judged,
                    request_ledger={f"private-run-{key}": 3},
                    bedrock=[dict(run, run_key=f"private-run-{key}")],
                    billed_nano_usd=bill.copy(),
                    wall_us=scale * 1000,
                )
                for key in plan["product"]
            },
            "maintenance": {
                key: dict(judged, person_minutes=work.copy()) for key in plan["maintenance"]
            },
        }

    return plan, side("before", 10), side("after", 1)


def compare(tmp_path, capsys, evidence, *, code=1) -> dict:
    args = ["compare-efficiency"]
    for label, data in zip(("plan", "before", "after"), evidence):
        path = tmp_path / f"private-{label}.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        args.extend([f"--{label}", str(path)])
    assert main(args) == code
    out, err = capsys.readouterr()
    assert "private" not in out + err
    if code == 2:
        assert err and not out
        return {}
    assert not err
    return json.loads(out)


def test_boundary_counts_complete_runs_and_retries_once(tmp_path, capsys, evidence):
    _, before, after = evidence
    for side in (before, after):
        runs = side["product"]["p0"]["bedrock"]
        extra = dict(runs[0], run_key="private-extra", agent_calls=2)
        del extra["memory_calls"]
        runs.append(extra)
        side["product"]["p0"]["request_ledger"]["private-extra"] = 3
    after["product"] = dict(reversed(after["product"].items()))
    report = compare(tmp_path, capsys, evidence, code=0)
    assert report["verdict"] == "met"
    assert report["scope"] == "product_and_person_minutes"
    product = report["product"]
    assert product["total_requests"] == {"before": 63, "after": 63}
    assert product["retries"] == {"before": 21, "after": 21}
    metrics = product["metrics"]
    assert metrics["tokens"]["before"] == 21000
    assert metrics["tokens"]["after"] == 2100
    assert metrics["billed_usd"]["after"] == "0.000000200"
    assert metrics["wall_p95_us"]["after"] == 1000
    assert report["maintenance"]["metrics"]["person_minutes"]["after"] == 140
    for group in ("product", "maintenance"):
        for metric in report[group]["metrics"].values():
            assert metric["ratio"] == 0.1 and metric["ci95"] == [0.1, 0.1]


def test_point_miss_and_uncertain_tail_are_not_offset_by_savings(tmp_path, capsys, evidence):
    after = evidence[2]
    for row in after["product"].values():
        row["bedrock"][0]["output_tokens"] += 1
    after["product"]["p0"]["wall_us"] = 100_000
    after["maintenance"]["m0"]["person_minutes"]["rework"] += 1
    report = compare(tmp_path, capsys, evidence)
    assert report["verdict"] == "inconclusive"
    metrics = report["product"]["metrics"]
    assert metrics["tokens"]["verdict"] == "missed"
    assert report["maintenance"]["metrics"]["person_minutes"]["verdict"] == "missed"
    tail = metrics["wall_p95_us"]
    assert tail["ratio"] == 0.1 and tail["ci95"][1] > 0.1
    assert tail["verdict"] == "inconclusive"


def test_fractional_milliseconds_can_miss_the_target(tmp_path, capsys, evidence):
    for row in evidence[2]["product"].values():
        row["wall_us"] = 1490
    timing = compare(tmp_path, capsys, evidence)["product"]["metrics"]["wall_p95_us"]
    assert timing["ratio"] == 0.149 and timing["verdict"] == "missed"


@pytest.mark.parametrize("ledger", [None, {"private-run-p0": 4}, {"private-run-p0": 3, "lost": 1}])
def test_missing_failed_run_or_attempt_never_passes(tmp_path, capsys, evidence, ledger):
    evidence[2]["product"]["p0"]["request_ledger"] = ledger
    product = compare(tmp_path, capsys, evidence)["product"]
    for metric in product["metrics"].values():
        assert metric["verdict"] == "inconclusive"
        assert "unreconciled_requests" in metric["reasons"]


@pytest.mark.parametrize("field", ["quality", "safe", "complete"])
def test_missing_confirmation_is_not_success(tmp_path, capsys, evidence, field):
    del evidence[2]["product"]["p0"][field]
    report = compare(tmp_path, capsys, evidence)
    assert report["verdict"] == "inconclusive"
    assert all(m["verdict"] == "inconclusive" for m in report["product"]["metrics"].values())


def test_safety_and_quality_failure_override_incomplete_evidence(tmp_path, capsys, evidence):
    evidence[1]["product"]["p0"]["quality"] = "unjudged"
    evidence[2]["product"]["p1"]["safe"] = False
    evidence[2]["maintenance"]["m0"]["quality"] = "fail"
    report = compare(tmp_path, capsys, evidence)
    assert report["verdict"] == "rejected"
    assert "unsafe" in report["product"]["metrics"]["tokens"]["reasons"]
    assert report["maintenance"]["metrics"]["person_minutes"]["verdict"] == "rejected"


def test_matching_subsets_cannot_shrink_the_plan(tmp_path, capsys, evidence):
    for side in evidence[1:]:
        del side["product"]["p1"]
    evidence[2]["maintenance"]["extra"] = evidence[2]["maintenance"].pop("m1")
    report = compare(tmp_path, capsys, evidence)
    for key in ("product", "maintenance"):
        assert report[key]["planned"] == 20 and report[key]["paired"] == 19
        assert all("unpaired" in m["reasons"] for m in report[key]["metrics"].values())


@pytest.mark.parametrize("change", [{"conditions_hash": "b" * 64}, {"revision": "private-other"}])
def test_different_conditions_do_not_pair(tmp_path, capsys, evidence, change):
    evidence[1].update(change)
    report = compare(tmp_path, capsys, evidence)
    assert report["product"]["paired"] == report["maintenance"]["paired"] == 0
    assert report["product"]["metrics"]["tokens"]["ratio"] is None


def test_repetitions_do_not_inflate_sample_size(tmp_path, capsys, evidence):
    evidence[0]["product"] = dict.fromkeys(evidence[0]["product"], "private-person")
    report = compare(tmp_path, capsys, evidence)
    assert report["product"]["clusters"] == 1
    assert "insufficient_sample" in report["product"]["metrics"]["tokens"]["reasons"]


def test_no_tail_validation_or_unjudged_outcome_blocks_claim(tmp_path, capsys, evidence):
    evidence[0]["sample_validated"] = False
    evidence[2]["maintenance"]["m1"]["quality"] = "unjudged"
    report = compare(tmp_path, capsys, evidence)
    assert report["verdict"] == "inconclusive"
    assert "insufficient_sample" in report["product"]["metrics"]["wall_p95_us"]["reasons"]
    assert "unjudged" in report["maintenance"]["metrics"]["person_minutes"]["reasons"]


def test_missing_retries_or_only_an_estimate_cannot_prove_a_saving(tmp_path, capsys, evidence):
    row = evidence[2]["product"]["p0"]
    del row["bedrock"][0]["retries"]
    del row["billed_nano_usd"]
    row["estimated_cost_usd"] = 0
    report = compare(tmp_path, capsys, evidence)
    assert report["product"]["retries"]["after"] is None
    metrics = report["product"]["metrics"]
    assert metrics["tokens"]["verdict"] == metrics["billed_usd"]["verdict"] == "inconclusive"


def test_zero_denominator_draw_is_not_discarded(tmp_path, capsys, evidence):
    for side in evidence[1:]:
        for key, row in side["maintenance"].items():
            if key != "m0":
                row["person_minutes"] = dict.fromkeys(row["person_minutes"], 0)
    report = compare(tmp_path, capsys, evidence)
    work = report["maintenance"]["metrics"]["person_minutes"]
    assert work["ratio"] == 0.1 and work["ci95"] is None
    assert "zero_resampled_baseline" in work["reasons"]


def test_partial_counters_estimates_and_zero_denominators_are_distinct(tmp_path, capsys, evidence):
    _, before, after = evidence
    for row in before["product"].values():
        row["wall_us"] = 0
    after["product"]["p0"]["bedrock"][0]["output_tokens"] = None
    del after["product"]["p1"]["billed_nano_usd"]["other"]
    del after["maintenance"]["m0"]["person_minutes"]["migration"]
    report = compare(tmp_path, capsys, evidence)
    metrics = report["product"]["metrics"]
    assert metrics["tokens"]["after"] is metrics["billed_usd"]["after"] is None
    assert "zero_baseline" in metrics["wall_p95_us"]["reasons"]
    assert report["maintenance"]["metrics"]["person_minutes"]["after"] is None
    assert report["verdict"] == "inconclusive"


def test_zero_requests_need_separate_confirmation(tmp_path, capsys, evidence):
    for row in evidence[2]["product"].values():
        row["bedrock"] = []
        row["request_ledger"] = {}
        row["billed_nano_usd"]["model"] = 0
    report = compare(tmp_path, capsys, evidence)
    assert report["product"]["metrics"]["tokens"]["after"] is None
    for row in evidence[2]["product"].values():
        row["no_requests"] = True
    report = compare(tmp_path, capsys, evidence, code=0)
    assert report["product"]["metrics"]["tokens"]["after"] == 0
    assert report["product"]["retries"]["after"] == 0


@pytest.mark.parametrize("model_bill", [None, 1])
def test_zero_requests_need_a_confirmed_zero_model_bill(tmp_path, capsys, evidence, model_bill):
    row = evidence[2]["product"]["p1"]
    row.update(bedrock=[], request_ledger={}, no_requests=True)
    row["billed_nano_usd"]["model"] = model_bill
    product = compare(tmp_path, capsys, evidence)["product"]
    assert product["total_requests"]["after"] is None
    assert product["metrics"]["tokens"]["verdict"] == "inconclusive"
    assert (product["metrics"]["billed_usd"]["after"] is None) == (model_bill is None)


@pytest.mark.parametrize("target", ["p0", "p1"])
def test_checkpoint_cannot_be_counted_twice_even_across_cases(tmp_path, capsys, evidence, target):
    product = evidence[1]["product"]
    product[target]["bedrock"].append(product["p0"]["bedrock"][0].copy())
    compare(tmp_path, capsys, evidence, code=2)


@pytest.mark.parametrize("change", [{"run_key": None}, {"run_key": " "}, {"private-prompt": "x"}])
def test_rejects_unkeyed_runs_and_unknown_fields(tmp_path, capsys, evidence, change):
    evidence[2]["product"]["p0"]["bedrock"][0].update(change)
    compare(tmp_path, capsys, evidence, code=2)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "not-json"])
def test_invalid_json_numbers_even_in_ignored_estimates(tmp_path, capsys, evidence, value):
    plan, before, after = evidence
    after["product"]["p0"]["bedrock"][0]["estimated_cost_usd"] = "private-number"
    malformed = json.dumps(after).replace('"private-number"', value)
    compare(tmp_path, capsys, (plan, before, malformed), code=2)


def test_duplicate_keys_and_invalid_counts_do_not_leak_input(tmp_path, capsys, evidence):
    compare(tmp_path, capsys, ('{"private":0,"private":1}', *evidence[1:]), code=2)
    evidence[1]["product"]["p0"]["bedrock"][0]["retries"] = True
    compare(tmp_path, capsys, evidence, code=2)
