"""가상 짝으로 효율 비교 명령의 판정과 공개 범위를 확인한다."""

import json

import pytest

from tools.memory_lab.__main__ import main


def _bill(scale):
    return {"setup": scale, "migration": scale, "model": 7 * scale, "other": scale}


def _run(key, scale, *, requests=3, retries=1, tokens=(80, 20)):
    inputs, outputs = tokens
    return {
        "run_key": key,
        "total_requests": requests,
        "retries": retries,
        "input_tokens": inputs * scale,
        "output_tokens": outputs * scale,
    }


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
        product_fields = {
            "agent_calls": 1,
            "browser_calls": 0,
            "memory_calls": 1,
            "cache_read_tokens": 40 * scale,
            "estimated_cost_usd": 999,
        }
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
                    bedrock=[_run(f"private-run-{key}", scale) | product_fields],
                    billed_nano_usd=_bill(scale),
                    wall_us=scale * 1000,
                )
                for key in plan["product"]
            },
            "maintenance": {
                key: dict(judged, person_minutes=work.copy()) for key in plan["maintenance"]
            },
        }

    return plan, side("before", 10), side("after", 1)


@pytest.fixture
def development():
    plan = {
        "conditions_hash": "b" * 64,
        "before": "private-base",
        "after": "private-candidate",
        "seed": 37,
        "sample_validated": True,
        "development": {f"private-task{i}": f"private-cluster{i}" for i in range(20)},
    }

    def side(label, scale, retries):
        tasks = {}
        for index, key in enumerate(plan["development"], start=1):
            first, second = f"{key}-first", f"{key}-second"
            tasks[key] = {
                "quality": "pass",
                "safe": True,
                "complete": True,
                "wall_us": index * scale,
                "billed_nano_usd": _bill(scale),
                "request_ledger": {first: 3, second: 3 + retries},
                "runs": [
                    _run(first, scale),
                    _run(second, scale, requests=3 + retries, retries=retries, tokens=(12, 8)),
                ],
            }
        return {
            "conditions_hash": plan["conditions_hash"],
            "revision": plan[label],
            "development": tasks,
        }

    return plan, side("before", 10, 2), side("after", 1, 1)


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


def test_development_boundary_uses_whole_tasks_and_all_attempts(tmp_path, capsys, development):
    after = development[2]
    after["development"] = dict(reversed(after["development"].items()))
    report = compare(tmp_path, capsys, development, code=0)
    assert report["scope"] == "development" and report["verdict"] == "met"
    assert "product" not in report and "maintenance" not in report
    group = report["development"]
    assert group["planned"] == group["paired"] == group["clusters"] == 20
    assert group["total_requests"] == {"before": 160, "after": 140}
    assert group["retries"] == {"before": 60, "after": 40}
    metrics = group["metrics"]
    assert set(metrics) == {"tokens", "wall_p95_us", "billed_usd"}
    assert metrics["tokens"]["after"] == 2400
    assert metrics["wall_p95_us"]["after"] == 19
    assert metrics["billed_usd"]["after"] == "0.000000200"
    for metric in metrics.values():
        assert metric["ratio"] == 0.1 and metric["ci95"] == [0.1, 0.1]


def test_group_sets_must_be_complete_and_match(tmp_path, capsys, evidence, development):
    plan, before, after = development
    compare(tmp_path, capsys, (plan, before, evidence[2]), code=2)
    compare(tmp_path, capsys, (plan, before, dict(after, product={}, maintenance={})), code=2)
    compare(tmp_path, capsys, (dict(plan, private_extra={}), before, after), code=2)
    del before["development"]
    compare(tmp_path, capsys, development, code=2)
    del evidence[0]["maintenance"]
    compare(tmp_path, capsys, evidence, code=2)


def test_development_rejects_product_rows(tmp_path, capsys, development):
    row = development[2]["development"]["private-task0"]
    row["bedrock"] = row.pop("runs")
    compare(tmp_path, capsys, development, code=2)


@pytest.mark.parametrize("field", ["agent_calls", "cache_read_tokens", "estimated_cost_usd"])
def test_development_rejects_product_run_fields(tmp_path, capsys, development, field):
    development[2]["development"]["private-task0"]["runs"][0][field] = 0
    compare(tmp_path, capsys, development, code=2)


def test_development_rejects_reused_run_even_with_matching_ledger(tmp_path, capsys, development):
    tasks = development[1]["development"]
    row = tasks["private-task1"]
    duplicate = tasks["private-task0"]["runs"][0]["run_key"]
    old = row["runs"][0]["run_key"]
    row["runs"][0]["run_key"] = duplicate
    row["request_ledger"][duplicate] = row["request_ledger"].pop(old)
    compare(tmp_path, capsys, development, code=2)


def test_development_requires_all_transmitted_attempts(tmp_path, capsys, development):
    row = development[2]["development"]["private-task0"]
    row["request_ledger"]["private-failed-run"] = 1
    report = compare(tmp_path, capsys, development)
    assert report["verdict"] == "inconclusive"
    for metric in report["development"]["metrics"].values():
        assert "unreconciled_requests" in metric["reasons"]


def test_development_unknown_retries_and_estimate_are_not_zero(tmp_path, capsys, development):
    row = development[2]["development"]["private-task0"]
    del row["runs"][1]["retries"]
    del row["wall_us"]
    del row["billed_nano_usd"]["model"]
    row["estimated_cost_usd"] = 0
    group = compare(tmp_path, capsys, development)["development"]
    assert group["retries"]["after"] is None
    for field in ("tokens", "wall_p95_us", "billed_usd"):
        metric = group["metrics"][field]
        assert metric["after"] is None and metric["verdict"] == "inconclusive"


def test_development_checks_safety_even_on_incomplete_tasks(tmp_path, capsys, development):
    row = development[2]["development"]["private-task0"]
    row["complete"] = False
    report = compare(tmp_path, capsys, development)
    assert report["verdict"] == "inconclusive"
    assert report["development"]["paired"] == 19
    row["safe"] = False
    assert compare(tmp_path, capsys, development)["verdict"] == "rejected"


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


def test_no_requests_cannot_hide_recorded_transmissions(tmp_path, capsys, evidence):
    for key, row in evidence[2]["product"].items():
        row.update(bedrock=[], request_ledger={f"private-lost-{key}": 1}, no_requests=True)
        row["billed_nano_usd"]["model"] = 0
    product = compare(tmp_path, capsys, evidence)["product"]
    assert product["total_requests"]["after"] is None
    assert product["metrics"]["tokens"]["after"] is None
    assert product["metrics"]["tokens"]["verdict"] == "inconclusive"


@pytest.mark.parametrize("no_requests", [False, True])
def test_zero_tokens_for_transmitted_requests_are_unmeasured(
    tmp_path, capsys, evidence, no_requests
):
    for row in evidence[2]["product"].values():
        row["bedrock"][0].update(input_tokens=0, output_tokens=0, cache_read_tokens=0)
        row["billed_nano_usd"]["model"] = 0
        row["no_requests"] = no_requests
    report = compare(tmp_path, capsys, evidence)
    assert report["verdict"] == "inconclusive"
    product = report["product"]
    assert product["total_requests"]["after"] == (None if no_requests else 60)
    metrics = product["metrics"]
    assert metrics["tokens"]["after"] is None
    assert metrics["tokens"]["verdict"] == "inconclusive"
    assert metrics["wall_p95_us"]["verdict"] == metrics["billed_usd"]["verdict"] == "met"


def test_development_zero_token_attempt_is_unmeasured(tmp_path, capsys, development):
    row = development[2]["development"]["private-task0"]
    row["runs"][0].update(input_tokens=0, output_tokens=0)
    group = compare(tmp_path, capsys, development)["development"]
    assert group["total_requests"]["after"] == 140 and group["retries"]["after"] == 40
    metrics = group["metrics"]
    assert metrics["tokens"]["after"] is None
    assert metrics["tokens"]["verdict"] == "inconclusive"
    assert metrics["wall_p95_us"]["verdict"] == metrics["billed_usd"]["verdict"] == "met"


@pytest.mark.parametrize(
    ("read", "write"), [(40, 40), (80, 0), (0, 80), (80, None), (None, 80), (None, None)]
)
def test_cache_within_input_is_not_added_again(tmp_path, capsys, evidence, read, write):
    for row in evidence[2]["product"].values():
        row["bedrock"][0].update(cache_read_tokens=read, cache_write_tokens=write)
    tokens = compare(tmp_path, capsys, evidence, code=0)["product"]["metrics"]["tokens"]
    assert tokens["after"] == 2000 and tokens["verdict"] == "met"


@pytest.mark.parametrize(("index", "label", "scale"), [(1, "before", 10), (2, "after", 1)])
@pytest.mark.parametrize(("read", "write"), [(81, None), (None, 81), (40, 41)])
def test_cache_above_input_only_invalidates_tokens(
    tmp_path, capsys, evidence, index, label, scale, read, write
):
    evidence[index]["product"]["p0"]["bedrock"][0].update(
        cache_read_tokens=read and read * scale, cache_write_tokens=write and write * scale
    )
    report = compare(tmp_path, capsys, evidence)
    assert report["verdict"] == "inconclusive"
    product = report["product"]
    assert product["total_requests"] == {"before": 60, "after": 60}
    assert product["retries"] == {"before": 20, "after": 20}
    metrics = product["metrics"]
    assert metrics["tokens"][label] is None
    assert metrics["tokens"]["verdict"] == "inconclusive"
    assert metrics["tokens"]["reasons"] == ["missing_measurement"]
    assert metrics["wall_p95_us"]["verdict"] == metrics["billed_usd"]["verdict"] == "met"


@pytest.mark.parametrize("field", ["cache_read_tokens", "cache_write_tokens"])
@pytest.mark.parametrize("value", [-1, True, 1.0, "1", 2**63])
def test_invalid_cache_count_is_a_malformed_file(tmp_path, capsys, evidence, field, value):
    row = evidence[2]["product"]["p0"]
    row["bedrock"][0][field] = value
    compare(tmp_path, capsys, evidence, code=2)
    # 다른 측정값을 몰라도 잘못된 형식을 숨기지 않는다.
    row["bedrock"][0]["retries"] = None
    compare(tmp_path, capsys, evidence, code=2)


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
