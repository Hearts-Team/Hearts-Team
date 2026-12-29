"""가상 칸으로 달라진 시점과 후보 배포, 미확인 값의 표시를 확인한다."""

from collections import Counter
from datetime import date, timedelta
from random import Random

import pytest

from app.core.metrics import BOOT, Cell, bucket
from app.core.metrics_report import build

START = date(2026, 1, 1)
AGENT, TOOL = "llm.agent", "tool.web_search"


def calls(rng, n, *, ms=None, fail=0.0, tokens=None, wall=None, per_run=None):
    """한 단계를 n번 부른 칸. 값은 중앙값 주변에 흩어진다."""
    data = Counter({"s.started": n})
    for _ in range(n):
        if rng.random() < fail:
            data["s.failed"] += 1
            continue
        data["s.completed"] += 1
        if ms:
            value = ms * rng.lognormvariate(0, 0.4)
            data["self_us"] += round(value * 1000)
            data[f"h.self.{bucket(value)}"] += 1
            full = value if wall is None else wall * rng.lognormvariate(0, 0.4)
            data["wall_us"] += round(full * 1000)
            data[f"h.wall.{bucket(full)}"] += 1
        if tokens:
            value = round(tokens * rng.lognormvariate(0, 0.15))
            data["input"] += value
            data[f"h.input.{bucket(value)}"] += 1
        if per_run:
            data[f"h.calls.{rng.randint(1, per_run)}"] += 1
    return dict(data)


def timeline(make, *, slots=20, per_day=2, boot=lambda i: i, release=lambda i: i):
    """make(i)는 순번 i인 칸의 단계별 자료다. None이면 아무도 쓰지 않은 배포다."""
    cells = []
    for i in range(slots):
        day = (START + timedelta(days=i // per_day)).isoformat()
        started = f"2026-01-01T{boot(i):02}:00:00Z"
        name = f"pr-{release(i)}"
        cells.append(Cell(day, started, name, BOOT, {"s.started": 1}))
        for step, data in (make(i) or {}).items():
            cells.append(Cell(day, started, name, step, data))
    return cells


def report(cells, start=START, **options):
    options = {"end": date(2026, 1, 31), "persistent": True, "release": "pr-19"} | options
    return build(cells, start=start, **options)


def pick(result, step, metric):
    return [c for c in result.changes if (c.step, c.metric) == (step, metric)]


def test_steady_records_rarely_raise_a_change():
    steps = [AGENT, "llm.answer", TOOL, "tool.browser_use", "tool.get_schedule", "plan"]
    wrong = 0
    for seed in range(60):
        rng = Random(seed)

        def make(i):
            work = {
                step: calls(
                    rng,
                    rng.randint(1, 6),
                    ms=300 * (n + 1),
                    fail=0.08,
                    tokens=4000 if step.startswith("llm.") else None,
                    per_run=2,
                )
                for n, step in enumerate(steps)
            }
            return work | {"task": calls(rng, 3, ms=5000)}

        wrong += bool(report(timeline(make)).changes)
    assert wrong <= 3


def test_each_kind_of_regression_points_to_its_deployment():
    seeds, hits = 25, Counter()
    for seed in range(seeds):
        rng = Random(seed)

        def make(i):
            late = i >= 12
            return {
                AGENT: calls(rng, 6, ms=1600 if late else 800, tokens=5200 if late else 4000),
                TOOL: calls(rng, 6, ms=300, fail=0.6 if late else 0.03),
            }

        result = report(timeline(make))
        for step, metric in ((AGENT, "time"), (AGENT, "input_tokens"), (TOOL, "failed")):
            for change in pick(result, step, metric):
                assert change.worse and change.ongoing
                hits[metric] += "pr-12" in [s.release for s in change.suspects]
    assert all(hits[metric] >= seeds * 0.9 for metric in ("time", "input_tokens", "failed")), hits


def exact(n, *, ms=800, failed=0):
    """흩어지지 않는 칸. 값과 시점을 정확히 대조할 때 쓴다."""
    done = n - failed
    return {
        "s.started": n,
        "s.completed": done,
        "s.failed": failed,
        "wall_us": done * ms * 1000,
        "self_us": done * ms * 1000,
        f"h.wall.{bucket(ms)}": done,
        f"h.self.{bucket(ms)}": done,
    }


def test_change_reports_the_values_and_date_around_the_deployment():
    cells = timeline(lambda i: {AGENT: exact(5, ms=1650 if i >= 12 else 800)})
    result = report(cells, release="pr-19")
    (change,) = result.changes
    assert (change.step, change.metric, change.label) == (AGENT, "time", "대화 판단 모델")
    assert change.before == pytest.approx(800, rel=0.05)
    assert change.after == pytest.approx(1650, rel=0.05)
    assert (change.before_count, change.after_count) == (60, 40)
    assert change.since == date(2026, 1, 7)
    assert change.text == "걸린 시간 0.8초 → 1.6초"
    assert change.suspects[0].model_dump() == {"release": "pr-12", "previous": "pr-11"}
    (top,) = result.priorities
    assert top.text == "걸린 시간 0.8초 → 1.6초, 1월 7일부터"
    assert top.outside and top.suspects == [s.release for s in change.suspects]

    # 기간을 줄여도 앞선 기록과 비교한 같은 결과가 나오고, 기간 전의 변화는 빠진다.
    assert report(cells, start=change.since).changes == [change]
    assert report(cells, start=change.since + timedelta(days=1)).changes == []


def test_failure_rate_and_missing_outcomes_are_separate_changes():
    def make(i):
        late = i >= 10
        data = exact(10, failed=6 if late else 0)
        unknown = 3 if late else 0
        return {TOOL: data | {"o.unknown": unknown, "o.succeeded": data["s.completed"] - unknown}}

    result = report(timeline(make))
    (failed,), (unresolved,) = pick(result, TOOL, "failed"), pick(result, TOOL, "unresolved")
    assert (failed.before, failed.after, failed.text) == (0, 0.6, "실패율 0% → 60%")
    assert unresolved.text == "실패했거나 결과를 모르는 비율 0% → 75%"
    assert [item.step for item in result.priorities].count(TOOL) == 1


def test_a_deployment_nobody_used_is_also_a_suspect():
    cells = timeline(lambda i: None if i == 10 else {AGENT: exact(8, ms=2000 if i > 10 else 800)})
    (change,) = report(cells).changes
    assert {s.release: s.previous for s in change.suspects} == {"pr-10": "pr-9", "pr-11": "pr-10"}


def test_only_steps_that_call_outside_services_can_blame_them():
    def make(i):
        slow, tokens = (2000, 5200) if i >= 12 else (800, 3900)
        model = exact(8, ms=slow) | {f"h.input.{bucket(tokens)}": 8}
        return {AGENT: model, "memory_load": exact(8, ms=slow)}

    result = report(timeline(make))
    outside = {(c.step, c.metric): c.outside for c in result.changes}
    assert outside == {
        (AGENT, "time"): True,
        (AGENT, "input_tokens"): False,
        ("memory_load", "time"): False,
    }


def test_provider_slowdown_is_visible_when_several_models_slow_down_together():
    slow = report(
        timeline(
            lambda i: {
                AGENT: exact(8, ms=1600 if i >= 10 else 800),
                "llm.memory_extract": exact(8, ms=1200 if i >= 10 else 600),
                "llm.answer": exact(8, ms=700),
            }
        )
    )
    assert {c.step for c in slow.changes} == {AGENT, "llm.memory_extract"}
    assert all("다른 모델 단계도 함께 달라짐" in c.text for c in slow.changes)


def test_days_that_drift_together_are_not_taken_for_a_change():
    """외부 서비스가 날마다 20%쯤 함께 느려지거나 빨라져도 배포를 잘못 의심하지 않는다."""
    wrong = 0
    for seed in range(40):
        rng = Random(seed)
        weather = [rng.lognormvariate(0, 0.2) for _ in range(20)]
        cells = timeline(
            lambda i, rng=rng, weather=weather: {AGENT: calls(rng, 12, ms=800 * weather[i // 2])},
            slots=40,
        )
        wrong += bool(report(cells).changes)
    assert wrong <= 6


@pytest.mark.parametrize("boot", [lambda i: 0, lambda i: i], ids=["same server", "restarted"])
def test_change_without_a_new_release_has_no_suspect(boot):
    cells = timeline(
        lambda i: {AGENT: exact(8, ms=2000 if i >= 5 else 800)},
        slots=10,
        per_day=1,
        boot=boot,
        release=lambda i: 1,
    )
    (change,) = report(cells).changes
    assert change.suspects == [] and change.outside
    assert change.since == date(2026, 1, 6)


def test_unknown_release_is_not_named_as_a_suspect():
    cells = timeline(lambda i: {AGENT: exact(8, ms=2000 if i >= 10 else 800)})
    hidden = [c._replace(release="unknown") if c.release == "pr-10" else c for c in cells]
    result = report(hidden, release="unknown")
    (change,) = result.changes
    assert result.release is None
    assert change.outside and "unknown" not in [s.release for s in change.suspects]


def test_fixed_regression_stays_in_changes_but_not_in_priorities():
    def make(i):
        bad = 8 <= i < 16
        return {
            AGENT: exact(8, ms=2000 if bad else 800),
            TOOL: exact(10, ms=10, failed=7 if bad else 0),
        }

    result = report(timeline(make, slots=24))
    for step, metric in ((AGENT, "time"), (TOOL, "failed")):
        assert [
            (c.worse, c.ongoing, c.suspects[0].release) for c in pick(result, step, metric)
        ] == [(True, False, "pr-8"), (False, True, "pr-16")]
    assert [change.worse for change in result.changes] == [True, True, False, False]
    # 고친 변화는 빠지고, 시간을 가장 많이 쓰는 단계만 남는다.
    assert [(p.step, p.suspects) for p in result.priorities] == [(AGENT, [])]
    assert result.priorities[0].text.startswith("전체 작업 시간의 ")


def test_slow_model_is_named_before_the_steps_that_wait_for_it():
    rng = Random(7)

    def make(i):
        model = 3000 if i >= 10 else 1000
        return {
            "llm.browser_plan": calls(rng, 8, ms=model),
            "tool.browser_use": calls(rng, 8, ms=200, wall=200 + model),
            "task": calls(rng, 8, ms=100, wall=300 + model),
        }

    result = report(timeline(make))
    assert {c.step for c in result.changes} == {"llm.browser_plan", "task"}
    assert result.priorities[0].step == "llm.browser_plan"
    assert "task" not in [item.step for item in result.priorities]


def test_part_of_the_calls_getting_slow_is_found():
    def make(i):
        data = exact(10, ms=500)
        if i >= 15:
            data |= {f"h.self.{bucket(500)}": 7, f"h.self.{bucket(4000)}": 3}
        return {TOOL: data}

    (change,) = report(timeline(make)).changes
    assert (change.metric, change.worse) == ("slow", True)
    assert change.text.endswith("넘게 걸린 비율 0% → 30%")


def test_cheaper_but_worse_deployment_shows_both_sides():
    def make(i):
        late = i >= 10
        tokens = 3900 if late else 5200
        return {
            AGENT: exact(8) | {f"h.input.{bucket(tokens)}": 8},
            TOOL: exact(10, failed=5 if late else 0),
        }

    result = report(timeline(make))
    (failed,), (tokens,) = pick(result, TOOL, "failed"), pick(result, AGENT, "input_tokens")
    assert not tokens.worse and tokens.alongside is None
    assert failed.alongside == f"대화 판단 모델 {tokens.text}"
    assert result.priorities[0].text == "실패율 0% → 50%, 1월 6일부터"
    assert result.priorities[0].alongside == failed.alongside


def test_a_few_records_do_not_make_a_step_the_longest():
    few = {TOOL: exact(7, ms=9000)}
    for data, expected in (
        (few, []),
        (few | {AGENT: exact(10, ms=3000)}, [(AGENT, "전체 작업 시간의 32%")]),
    ):
        result = report([Cell("2026-01-02", "b", "pr-1", step, d) for step, d in data.items()])
        assert result.steps[0].step == TOOL and result.steps[0].share > 0.6
        assert [(p.step, p.text) for p in result.priorities] == expected


def test_rates_that_only_alternate_between_days_are_not_a_change():
    """날마다 크게 다르지만 앞뒤를 합치면 같은 비율이면 나눌 지점이 없다."""
    cells = timeline(lambda i: {TOOL: exact(4, failed=4 * (i % 2))}, slots=4, per_day=1)
    result = report(cells)
    assert result.changes == []
    assert result.steps[0].failed == 8


def test_empty_records_stay_empty():
    boots = timeline(lambda i: None, slots=3)
    for cells in ([], boots):
        result = report(cells, persistent=False)
        assert result.first_date is None and not result.persistent
        assert result.steps == result.changes == result.priorities == []


def test_unknown_values_are_not_shown_as_zero_or_success():
    day, boot = "2026-01-02", "2026-01-02T00:00:00Z"
    data = {
        AGENT: {
            "s.started": 3,
            "s.completed": 2,
            "untimed": 2,
            "sent": 4,
            "retries": 1,
            "held": 1,
            "input": 100,
            "output": 5,
            "cost_nano": 2_000_000,
            "no_usage": 3,
            "no_cost": 3,
            "m.model-b": 1,
            "m.model-a": 3,
        },
        TOOL: {"s.started": 5, "s.completed": 2, "s.cancelled": 1, "o.unknown": 2, "untimed": 3},
        "approval": {"s.waiting": 3, "s.approved": 1, "wall_us": 9_000_000, "h.wall.105": 1},
        "memory": {"s.failed": 3, "e.TIMEOUT": 3},
    }
    result = report([Cell(day, boot, "pr-1", step, counts) for step, counts in data.items()])
    steps = {step.step: step for step in result.steps}
    assert result.first_date == date(2026, 1, 2)

    agent, tool = steps[AGENT], steps[TOOL]
    for step in (agent, tool):
        assert step.p50_ms is step.p95_ms is step.self_p50_ms is step.self_p95_ms is None
        assert step.self_total_ms is step.share is step.daily[0].p50_ms is None
    assert (agent.untimed, agent.unfinished) == (2, 0)
    usage = agent.usage
    assert (usage.sent, usage.retries, usage.held) == (4, 1, 1)
    assert (usage.missing_usage, usage.missing_cost, usage.known_cost_usd) == (3, 3, 0.002)
    assert usage.input_p50 is None
    assert list(usage.models.items()) == [("model-a", 3), ("model-b", 1)]

    assert (tool.calls, tool.cancelled, tool.unfinished, tool.untimed) == (3, 1, 2, 3)
    assert tool.outcomes == {"unknown": 2} and tool.usage is None
    assert steps["approval"].unfinished == 2 and steps["approval"].share is None
    memory = steps["memory"]
    assert memory.calls is memory.daily[0].calls is None
    assert (memory.failed, memory.errors) == (3, {"TIMEOUT": 3})
    assert [(p.step, p.text) for p in result.priorities] == [("memory", "실패 3건")]


def test_steps_are_ordered_by_their_own_time_and_failures_are_kept_visible():
    data = {TOOL: exact(9, ms=100, failed=2), AGENT: exact(10, ms=900)}
    result = report([Cell("2026-01-02", "b", "pr-1", step, d) for step, d in data.items()])
    assert [step.step for step in result.steps] == [AGENT, TOOL]
    assert sum(step.share for step in result.steps) == pytest.approx(1)
    assert [p.text for p in result.priorities] == [
        "실패율 22%(9건 중 2건)",
        "전체 작업 시간의 93%",
    ]
