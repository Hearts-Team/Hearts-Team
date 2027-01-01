"""원본 기록이 빠지거나 어긋날 때 확인한 수치로 바뀌지 않는지 본다."""

import json
from hashlib import sha256
from uuid import UUID

import pytest

from app.core.logging import SCHEMA
from tools.ci_reuse import CHECKS, SELECTIVE_CHECKS
from tools.work_log.inputs import agent, product, pull_request

RUN, OTHER, CALL, CALL2, SEGMENT, SEGMENT2 = (str(UUID(int=n)) for n in range(1, 7))
SECRET = "synthetic-secret"


def summary(event="task_completed", **usage):
    return {
        "run_id": RUN,
        "event_type": event,
        "duration_ms": 1.49,
        "failure": SECRET,
        "bedrock": {
            "agent_calls": 2,
            "browser_calls": 0,
            "memory_calls": 0,
            "retries": 1,
            "total_requests": 3,
            "input_tokens": 30,
            "output_tokens": 6,
            "estimated_cost_usd": 9e-9,
            **usage,
        },
    }


def llm(call=CALL, attempt=1, **fields):
    return {
        "schema": SCHEMA,
        "run_id": RUN,
        "segment_id": SEGMENT,
        "stage": "llm",
        "status": "completed",
        "call_id": call,
        "attempt": attempt,
        "input_tokens": 10,
        "output_tokens": 2,
        "cost_nano_usd": 3,
        **fields,
    }


def task(status="completed"):
    return {"schema": SCHEMA, "run_id": RUN, "stage": "task", "status": status}


def sent():
    return [llm(status="failed"), llm(attempt=2), llm(CALL2), task()]


def test_product_counts_each_transmission_once_and_hides_the_source():
    logs = [
        *sent(),
        llm(attempt=2, segment_id=SEGMENT2),
        llm(run_id=OTHER),
        llm(attempt=0, status="deferred", input_tokens=None, output_tokens=None),
    ]
    event = product(summary(), logs, 7)
    assert event == {
        "kind": "run",
        "run": 7,
        "total_requests": 3,
        "retries": 1,
        "input_tokens": 30,
        "output_tokens": 6,
        "ledger_requests": 3,
        "estimated_nano_usd": 9,
        "duration_us": 1490,
        "source_hash": sha256(RUN.encode()).hexdigest(),
        "outcome": "completed",
    }
    assert not any(value in json.dumps(event) for value in (RUN, CALL, SEGMENT, SECRET))


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_unsuccessful_run_keeps_its_usage_and_outcome(status):
    event = product(summary(f"task_{status}"), [*sent()[:-1], task(status)], 1)
    assert (event["outcome"], event["ledger_requests"], event["input_tokens"]) == (status, 3, 30)


@pytest.mark.parametrize(
    ("logs", "ledger"),
    [
        (sent()[1:], None),  # 두 번째 시도만 있고 첫 시도가 없다.
        (sent()[:-1], None),  # 종료 기록이 없다.
        ([*sent()[:-1], task("failed")], None),
        ([llm(), task()], 1),
        ([], None),
    ],
)
def test_partial_logs_do_not_confirm_totals(logs, ledger):
    event = product(summary(), logs, 1)
    assert (event["total_requests"], event["ledger_requests"]) == (3, ledger)
    for name in ("retries", "input_tokens", "output_tokens", "estimated_nano_usd"):
        assert event[name] is None


@pytest.mark.parametrize(
    ("reported", "logs", "ledger"),
    [
        (2, sent()[:-1], 3),  # 종료 기록이 없다.
        (2, [llm(attempt=2), llm(CALL2), llm(OTHER), task()], 4),  # 첫 시도가 없다.
        (1, [llm(attempt=2), task()], 2),
        (1, [llm(attempt=2)], 2),
        (2, [llm(attempt=2), task()], None),  # 건수는 맞지만 첫 시도를 확인하지 못했다.
    ],
)
def test_partial_logs_keep_a_proven_request_excess(reported, logs, ledger):
    source = summary(agent_calls=1, retries=reported - 1, total_requests=reported)
    event = product(source, logs, 1)
    assert (event["total_requests"], event["ledger_requests"]) == (reported, ledger)
    for name in ("retries", "input_tokens", "output_tokens", "estimated_nano_usd"):
        assert event[name] is None


@pytest.mark.parametrize(
    ("inputs", "outputs", "cost", "expected"),
    [
        (0, 0, 0, (None, None, None)),
        (10, 0, 3, (30, 0, 9)),
        (0, 2, 3, (0, 6, 9)),
        (10, 2, 0, (30, 6, 0)),  # 사용량을 측정한 0원은 남긴다.
    ],
)
def test_product_treats_only_two_sided_zero_usage_as_unmeasured(inputs, outputs, cost, expected):
    row = {"input_tokens": inputs, "output_tokens": outputs, "cost_nano_usd": cost}
    logs = [llm(**row), llm(attempt=2, **row), llm(CALL2, **row), task()]
    source = summary(
        input_tokens=3 * inputs, output_tokens=3 * outputs, estimated_cost_usd=3 * cost / 10**9
    )
    event = product(source, logs, 1)
    assert (event["input_tokens"], event["output_tokens"], event["estimated_nano_usd"]) == expected
    assert (event["ledger_requests"], event["retries"]) == (3, 1)


def test_zero_cost_is_unknown_when_the_summary_has_no_usage():
    row = {"input_tokens": 0, "output_tokens": 0, "cost_nano_usd": 0}
    logs = [llm(**row), llm(attempt=2, **row), llm(CALL2, **row), task()]
    source = summary(input_tokens=None, output_tokens=None, estimated_cost_usd=None)
    assert product(source, logs, 1)["estimated_nano_usd"] is None


@pytest.mark.parametrize(
    ("usage", "row", "unknown"),
    [
        ({"input_tokens": 31}, {}, {"input_tokens"}),
        ({"agent_calls": 3, "retries": 0}, {}, {"retries"}),
        ({"agent_calls": 3}, {}, {"retries"}),
        ({"cache_read_tokens": 20, "cache_write_tokens": 10}, {}, set()),
        ({"cache_read_tokens": 20, "cache_write_tokens": 11}, {}, {"input_tokens"}),
        ({"cache_read_tokens": 31}, {}, {"input_tokens"}),
        ({"estimated_cost_usd": 8e-9}, {}, {"estimated_nano_usd"}),
        ({}, {"input_tokens": None}, {"input_tokens"}),
        ({"estimated_cost_usd": None}, {"cost_nano_usd": None}, {"estimated_nano_usd"}),
    ],
)
def test_unknown_or_mismatched_totals_stay_unknown(usage, row, unknown):
    logs = [llm(status="failed"), llm(attempt=2), llm(CALL2, **row), task()]
    event = product(summary(**usage), logs, 1)
    assert {name for name, value in event.items() if value is None} == unknown


@pytest.mark.parametrize(
    ("logs", "ledger"),
    [
        (sent(), 3),  # 로그가 온전해도 요약이 없으면 총 건수를 확인하지 못한다.
        (sent()[:-1], 3),
        ([llm(attempt=2), task()], 2),  # 두 번째 시도만 남아도 전송은 두 번 이상이다.
        ([llm(input_tokens=0, output_tokens=0, cost_nano_usd=0), task()], 1),
    ],
)
def test_missing_product_summary_keeps_only_the_observed_minimum(logs, ledger):
    event = product(summary() | {"bedrock": None}, logs, 1)
    assert event["ledger_requests"] == ledger
    assert {name for name, value in event.items() if value is None} == {
        "total_requests",
        "retries",
        "input_tokens",
        "output_tokens",
        "estimated_nano_usd",
    }


@pytest.mark.parametrize(
    ("bedrock", "logs"),
    [
        (None, [task()]),
        (None, [llm(attempt=0, status="deferred"), task()]),
        (summary(agent_calls=0, retries=0, total_requests=0)["bedrock"], [task()]),
        # 0건이라는 요약과 관측한 전송이 어긋나면 어느 쪽으로도 고치지 않는다.
        (summary(agent_calls=0, retries=0, total_requests=0)["bedrock"], sent()),
    ],
)
def test_product_rejects_runs_without_a_positive_request_count(bedrock, logs):
    with pytest.raises(ValueError, match="no_requests"):
        product(summary() | {"bedrock": bedrock}, logs, 1)


def test_only_memory_calls_may_be_missing_from_the_product_summary():
    source = summary()
    del source["bedrock"]["memory_calls"]
    assert product(source, sent(), 1)["retries"] == 1
    del source["bedrock"]["browser_calls"]
    with pytest.raises(ValueError):
        product(source, sent(), 1)


@pytest.mark.parametrize(
    ("source", "logs"),
    [
        (summary("model_completed"), sent()),
        (summary() | {"run_id": SECRET}, sent()),
        (summary() | {"duration_ms": float("nan")}, sent()),
        (summary(total_requests=True), sent()),
        (summary(cache_read_tokens=-1), sent()),
        (summary(cache_write_tokens=True), sent()),
        (summary(), [llm(input_tokens=2**62, attempt=n) for n in (1, 2)] + [llm(CALL2), task()]),
        (summary(), [*sent(), llm(input_tokens=11)]),
        (summary(), [llm(input_tokens=-1)]),
        (summary(), [llm(attempt=True)]),
        (summary(), [llm(attempt=2**63 - 1), llm(CALL2)]),  # 합계만 범위를 넘는다.
        (summary(), [llm(call=SECRET)]),
        (summary(), [llm(status=SECRET)]),
        (summary(), [llm(schema=SECRET)]),
        (summary(), [SECRET]),
    ],
)
def test_product_rejects_invalid_or_conflicting_input_without_echo(source, logs):
    with pytest.raises(ValueError) as error:
        product(source, logs, 1)
    assert not any(value in str(error.value) for value in (SECRET, RUN, CALL))


def usage(**fields):
    return {
        "total_requests": 2,
        "retries": 1,
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 30,
        "cache_write_tokens": 5,
        "cache_in_input": True,
        "estimated_nano_usd": None,
        "duration_us": None,
        "ledger_requests": 2,
        **fields,
    }


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, 100),
        ({"cache_in_input": False}, 135),
        ({"cache_in_input": False, "cache_write_tokens": None}, None),
        ({"cache_write_tokens": None}, 100),
        ({"cache_read_tokens": 101, "cache_write_tokens": None}, None),
    ],
)
def test_agent_adds_cache_tokens_exactly_once(fields, expected):
    assert agent(usage(**fields), 1)["input_tokens"] == expected


@pytest.mark.parametrize(
    ("inputs", "outputs", "cache", "cost", "expected"),
    [
        (0, 0, 0, 0, (None, None, None)),
        (0, 0, 0, 5, (None, None, 5)),
        (100, 0, 0, 0, (100, 0, 0)),
        (0, 20, 0, 0, (0, 20, 0)),
        (0, 0, 30, 0, (30, 0, 0)),  # 따로 보고한 캐시도 입력이다.
    ],
)
def test_agent_treats_only_two_sided_zero_usage_as_unmeasured(
    inputs, outputs, cache, cost, expected
):
    source = usage(
        input_tokens=inputs,
        output_tokens=outputs,
        cache_read_tokens=cache,
        cache_write_tokens=0,
        cache_in_input=False,
        estimated_nano_usd=cost,
    )
    event = agent(source, 1)
    assert (event["input_tokens"], event["output_tokens"], event["estimated_nano_usd"]) == expected


def test_agent_keeps_unknown_values_and_ledger_mismatch():
    source = usage(retries=2)
    del source["ledger_requests"]
    event = agent(source, 1)
    assert {name for name, value in event.items() if value is None} == {
        "retries",
        "ledger_requests",
        "estimated_nano_usd",
        "duration_us",
    }
    assert agent(usage(ledger_requests=1), 1)["ledger_requests"] == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"total_requests": 0},
        {"retries": True},
        {"output_tokens": 1.0},
        {"input_tokens": 2**63},
        {"input_tokens": 2**63 - 1, "cache_in_input": False},  # 합계만 범위를 넘는다.
        {"cache_in_input": None},
        {SECRET: 1},
    ],
)
def test_agent_rejects_invalid_fields_without_echo(fields):
    with pytest.raises(ValueError) as error:
        agent(usage(**fields), 1)
    assert SECRET not in str(error.value)


def check(name, conclusion="SUCCESS", workflow="Backend CI"):
    return {
        "name": name,
        "workflowName": workflow,
        "status": "COMPLETED" if conclusion else "QUEUED",
        "conclusion": conclusion,
        "detailsUrl": SECRET,
    }


def door(conclusion="SUCCESS"):
    return check("Door", conclusion, "PR body")


def pr(*checks):
    return {
        "number": 7,
        "headRefOid": "a" * 40,
        "changedFiles": 2,
        "additions": 10,
        "deletions": 0,
        "statusCheckRollup": list(checks),
        "author": {"login": SECRET},
    }


BACKEND = [check(name) for name in sorted(CHECKS)]


@pytest.mark.parametrize(
    ("checks", "ci"),
    [
        ([*BACKEND, door()], "pass"),
        ([*BACKEND, door(), {"context": "other", "state": "FAILURE"}], "pass"),
        ([*BACKEND, door(), check("Deploy dev", "SKIPPED")], "pass"),  # 필수 검사가 아니다.
        ([*BACKEND, door(), check("Memory DB", "SKIPPED")], "pass"),  # 선택 잡 건너뜀은 허용한다.
        ([*BACKEND, door(), check("Memory DB", "SUCCESS")], "pass"),
        ([*BACKEND, door(), check("Memory DB", "FAILURE")], "fail"),
        ([*BACKEND, door(), check("Memory DB", "CANCELLED")], "fail"),
        ([*BACKEND, door(), check("Memory DB", "FAILURE"), check("Memory DB", "SUCCESS")], "fail"),
        ([*BACKEND, door(), check("Memory DB", "FAILURE"), check("Memory DB", "SKIPPED")], "fail"),
        ([*BACKEND, door(), check("Memory DB", "TIMED_OUT")], "fail"),
        ([*BACKEND, door(), check("Memory DB", "STARTUP_FAILURE")], "fail"),
        ([*BACKEND, door(), check("Memory DB", "ACTION_REQUIRED")], "fail"),
        (
            [
                *BACKEND,
                door(),
                {
                    "name": "Memory DB",
                    "workflowName": "Backend CI",
                    "status": "IN_PROGRESS",
                    "conclusion": None,
                },
            ],
            "pending",
        ),
        ([*BACKEND, door(), check("Memory DB", "")], "pending"),
        ([*BACKEND, door(), check("Memory DB", "NEW_STATE")], "pending"),
        (BACKEND, "pending"),
        ([*BACKEND[1:], door()], "pending"),
        ([*BACKEND, check("Door")], "pending"),  # 다른 워크플로의 같은 이름
        ([*BACKEND, door("SKIPPED")], "pending"),
        ([*BACKEND, door("NEW_STATE")], "pending"),
        ([door("FAILURE")], "fail"),  # 실패가 빠진 검사보다 먼저다.
        ([*BACKEND, door("CANCELLED")], "fail"),
        ([*BACKEND, door("FAILURE"), door()], "fail"),  # 재실행이 통과해도 실패는 남는다.
        ([*BACKEND, door(), door("FAILURE")], "fail"),
        ([*BACKEND, door("FAILURE"), door("")], "fail"),  # 재실행이 대기 중이다.
        ([*BACKEND, door(), door()], "pass"),
        ([*BACKEND, door(), door("")], "pending"),
        ([], "pending"),
    ],
)
def test_pull_request_passes_only_with_every_required_check(checks, ci):
    assert pull_request(pr(*checks))["ci"] == ci


@pytest.mark.parametrize("name", sorted(SELECTIVE_CHECKS.values()))
def test_every_selective_check_skipped_passes_and_failure_fails(name):
    assert pull_request(pr(*BACKEND, door(), check(name, "SKIPPED")))["ci"] == "pass"
    assert pull_request(pr(*BACKEND, door(), check(name, "FAILURE")))["ci"] == "fail"


def test_pull_request_keeps_only_counts_and_head():
    assert pull_request(pr(*BACKEND, door())) == {
        "kind": "pr",
        "pr": 7,
        "head": "a" * 40,
        "changed_files": 2,
        "additions": 10,
        "deletions": 0,
        "ci": "pass",
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"headRefOid": SECRET},
        {"number": 0},
        {"additions": None},
        {"changedFiles": True},
        {"statusCheckRollup": SECRET},
        {"statusCheckRollup": [SECRET]},
    ],
)
def test_pull_request_rejects_invalid_fields_without_echo(fields):
    with pytest.raises(ValueError) as error:
        pull_request(pr() | fields)
    assert SECRET not in str(error.value)
