"""로그가 겹치거나 빠져도 진단 수치가 부풀거나 확인한 값으로 바뀌지 않는지 본다."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.core.logging import SCHEMA
from tools.work_log import signals
from tools.work_log.inputs import product
from tools.work_log.runtime import collect

RUN, OTHER, SEND, MODEL, TOOL, TOOL2, MEMORY, ASK, SEGMENT, SEGMENT2 = (
    str(UUID(int=n)) for n in range(1, 11)
)
SECRET = "synthetic-secret"
START = datetime(2026, 1, 1, tzinfo=UTC)


def row(sequence, stage, status, ms=0, **fields):
    return {
        "schema": SCHEMA,
        "at": (START + timedelta(milliseconds=ms)).isoformat(),
        "run_id": RUN,
        "segment_id": SEGMENT,
        "sequence": sequence,
        "stage": stage,
        "status": status,
        **fields,
    }


def llm(sequence, attempt=1, status="completed", **fields):
    usage = {"input_tokens": 10, "output_tokens": 2, "wait_ms": 3, "sdk_ms": 4, "duration_ms": 7}
    fields = {"call_id": SEND, "role": "agent", **usage, **fields}
    return row(sequence, "llm", status, attempt=attempt, **fields)


def summary(requests=2, event="task_completed", **usage):
    counts = {
        "requests": requests,
        "retries": requests - 1,
        "input_tokens": 10,
        "output_tokens": 2,
        "cache_read_tokens": 4,
        "cache_write_tokens": 0,
    }
    return {
        "run_id": RUN,
        "event_type": event,
        "duration_ms": 30,
        "failure": SECRET,
        "bedrock": {
            "agent_calls": 1,
            "browser_calls": 0,
            "retries": requests - 1,
            "total_requests": requests,
            "input_tokens": 10,
            "output_tokens": 2,
            "roles": [{"role": "agent", "model_id": SECRET, **counts}],
            **usage,
        },
    }


def logs():
    zero = {"input_tokens": 0, "output_tokens": 0, "wait_ms": 2, "sdk_ms": 1, "duration_ms": 3}
    return [
        row(1, "task", "started"),
        row(2, "model", "started", 0, call_id=MODEL),
        llm(3, status="throttled", **zero),
        llm(4, attempt=2),
        row(5, "model", "completed", 12, call_id=MODEL, duration_ms=12),
        row(6, "tool", "started", 12, call_id=TOOL),
        row(7, "tool", "started", 13, call_id=TOOL2),
        row(8, "tool", "completed", 15, call_id=TOOL, duration_ms=3, tool_outcome="succeeded"),
        row(9, "tool", "failed", 17, call_id=TOOL2, duration_ms=4, tool_outcome="unknown"),
        row(10, "memory_load", "started", 17, call_id=MEMORY),
        row(11, "memory_load", "completed", 18, call_id=MEMORY, duration_ms=1),
        row(12, "task", "completed", 30, duration_ms=30),
    ]


def counters(rows, source=None):
    return collect(source or summary(), iter(rows), 1)["signals"]["counters"]


def test_complete_log_gives_role_stage_and_overlap_totals_in_any_order():
    event = collect(summary(), iter(logs()), 1)
    assert event["signals"] == {
        "roles": {
            "agent": {
                "requests": 2,
                "retries": 1,
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_read_tokens": 4,
                "cache_write_tokens": 0,
                "wait_us": 5000,
                "sdk_us": 5000,
            }
        },
        "stages": {
            "task": {"count": 1, "failed": 0, "duration_us": 30_000},
            "model": {"count": 1, "failed": 0, "duration_us": 12_000},
            "llm": {"count": 2, "failed": 1, "duration_us": 10_000},
            "tool": {"count": 2, "failed": 1, "duration_us": 7000},
            "memory_load": {"count": 1, "failed": 0, "duration_us": 1000},
        },
        "counters": {
            "completed": 1,
            "memory_reads": 1,
            "unverified": 1,
            "serial_us": 15_000,
            "parallel_us": 2000,
        },
    }
    signals.validate("product", event)
    assert {k: v for k, v in event.items() if k != "signals"} == product(summary(), logs(), 1)
    assert event == collect(summary(), reversed(logs()), 1)
    assert event == collect(summary(), [*logs(), row(1, "tool", "failed", run_id=OTHER)], 1)
    assert not any(value in json.dumps(event) for value in (RUN, SEND, SEGMENT, SECRET, "2026"))


def test_repeated_rows_are_reported_but_never_added():
    once, twice = (collect(summary(), rows, 1) for rows in (logs(), logs() + logs()))
    assert twice["signals"]["counters"].pop("duplicate_logs") == len(logs())
    assert twice == once

    # 재시작한 구간에 같은 전송이 다시 기록돼도 전송 수와 사용량은 그대로다.
    again = {**logs()[3], "segment_id": SEGMENT2, "sequence": 13, "at": START.isoformat()}
    event = collect(summary(), [*logs(), again], 1)
    assert event["signals"]["roles"] == once["signals"]["roles"]
    assert event["signals"]["stages"]["llm"]["count"] == 2
    assert event["signals"]["counters"]["duplicate_logs"] == 1


def test_missing_rows_leave_totals_unknown():
    # 첫 시도가 빠져도 두 번 보낸 사실은 남고 사용량은 모른다.
    event = collect(summary(), [r for r in logs() if r["sequence"] != 3], 1)
    agent = event["signals"]["roles"]["agent"]
    assert agent.pop("requests") == 2 and set(agent.values()) == {None}

    event = collect(summary(), [r for r in logs() if r["sequence"] != 8], 1)
    assert event["signals"]["roles"]["agent"]["input_tokens"] == 10
    stages = event["signals"]["stages"]
    assert stages["tool"] == {"count": 2, "failed": 1, "duration_us": None}
    assert stages["model"]["duration_us"] is None and stages["task"]["duration_us"] == 30_000
    assert not {"serial_us", "parallel_us"} & event["signals"]["counters"].keys()


def test_rows_without_an_identity_are_not_counted():
    rows = [r for r in logs() if r["sequence"] != 9]
    lost = {k: v for k, v in logs()[8].items() if k != "sequence"}
    event = collect(summary(), [*rows, lost, lost], 1)
    assert event["signals"]["stages"]["tool"] == {"count": 2, "failed": 0, "duration_us": None}
    assert "duplicate_logs" not in event["signals"]["counters"]


def test_calls_inside_a_tool_are_not_parallel_work():
    rows = [
        row(1, "task", "started"),
        row(2, "tool", "started", 0, call_id=TOOL),
        row(3, "plan", "started", 1, call_id=MEMORY, parent_call_id=TOOL),
        row(4, "model", "started", 2, call_id=MODEL, parent_call_id=MEMORY),
        llm(5),
        row(6, "model", "completed", 8, call_id=MODEL, parent_call_id=MEMORY, duration_ms=6),
        row(7, "plan", "completed", 9, call_id=MEMORY, parent_call_id=TOOL, duration_ms=8),
        row(8, "tool", "completed", 10, call_id=TOOL, duration_ms=10),
        row(9, "task", "completed", 11, duration_ms=11),
    ]
    counts = counters(rows, summary(1))
    assert (counts["serial_us"], counts["parallel_us"]) == (10_000, 0)
    # 시계가 되돌아간 구간은 재지 않는다.
    rows[7] = row(8, "tool", "completed", -1, call_id=TOOL, duration_ms=10)
    assert "serial_us" not in counters(rows, summary(1))


def restarted():
    later = {"segment_id": SEGMENT2}
    return [
        row(1, "task", "started"),
        llm(2),
        row(3, "clarification", "waiting", 5, call_id=ASK),
        row(4, "clarification", "answered", 6, call_id=ASK),
        row(5, "task", "resumed", 6),
        row(6, "approval", "waiting", 9, call_id=TOOL),
        row(7, "task", "suspended", 10),
        row(8, "task", "restored", 25, **later),
        row(9, "approval", "approved", 26, call_id=TOOL, **later),
        row(10, "task", "resumed", 26, **later),
        row(11, "task", "completed", 30, duration_ms=30, **later),
    ]


def test_restart_counts_decisions_once_and_times_only_a_paired_stop():
    expected = {
        "completed": 1,
        "questions": 1,
        "approvals": 1,
        "resumptions": 2,
        "interruptions": 1,
        "recoveries": 1,
    }
    event = collect(summary(1), reversed(restarted()), 1)
    assert event["signals"]["counters"] == {**expected, "recovery_us": 15_000}
    assert event["signals"]["stages"]["approval"] == {
        "count": 1,
        "failed": 0,
        "duration_us": None,
    }
    assert event["signals"]["stages"]["task"]["count"] == 1
    signals.validate("product", event)

    # 강제 종료는 멈춘 시각을 모른다. 중단은 세지만 시간은 추측하지 않는다.
    crashed = [r for r in restarted() if r["status"] != "suspended"]
    assert counters(crashed, summary(1)) == expected
    # 같은 종료 지점에서 두 번 복원했으면 어느 구간이 멈춘 시간인지 모른다.
    twice = [*restarted(), row(8, "task", "restored", 40, segment_id=OTHER)]
    assert counters(twice, summary(1)) == {**expected, "interruptions": 2, "recoveries": 2}


def test_recovery_time_needs_every_stop_and_restore_to_pair():
    last = {"segment_id": OTHER}
    rows = [
        *restarted()[:-1],
        row(11, "task", "suspended", 30, segment_id=SEGMENT2),
        row(12, "task", "restored", 40, **last),
        row(13, "task", "completed", 41, duration_ms=41, **last),
    ]

    def recovery(rows):
        counts = counters(rows, summary(1))
        return tuple(counts.get(n) for n in ("interruptions", "recoveries", "recovery_us"))

    assert recovery(rows) == (2, 2, 25_000)
    # 한쪽 짝만 온전해도 그 시간을 전체 합계로 쓰지 않는다.
    assert recovery([r for r in rows if r["sequence"] != 8]) == (2, 1, None)
    lone = row(4, "task", "suspended", 3, segment_id=OTHER)
    assert recovery([*restarted(), lone]) == (2, 1, None)
    # 첫 중단과 복원이 함께 빠지면 어떤 기록이 남았든 두 번째 시간만 합계로 쓰지 않는다.
    for lost in ({7, 8}, {1, 5, 7, 8}, set(range(1, 9))):
        assert recovery([r for r in rows if r["sequence"] not in lost]) == (1, 1, None)
    # 순번이 모두 있어도 중단 기록 없이 구간이 바뀌면 믿지 않는다.
    moved = [r | {"segment_id": MODEL} if r["sequence"] == 3 else r for r in rows]
    assert recovery(moved) == (2, 2, None)
    # 두 번째 중단이 첫 복원보다 앞선 시각이면 시계를 믿을 수 없다.
    early = row(11, "task", "suspended", 20, segment_id=SEGMENT2)
    assert recovery([early if r["sequence"] == 11 else r for r in rows]) == (2, 2, None)

    instant = row(8, "task", "restored", 10, segment_id=SEGMENT2)
    same = [instant if r["sequence"] == 8 else r for r in restarted()]
    assert recovery(same) == (1, 1, 0)


@pytest.mark.parametrize(("outcome", "name"), [("failed", "failures"), ("cancelled", "cancelled")])
def test_rejection_and_unsuccessful_outcome_are_not_completion(outcome, name):
    rows = [
        row(1, "task", "started"),
        llm(2),
        row(3, "approval", "rejected", call_id=TOOL),
        row(4, "task", outcome, duration_ms=5),
    ]
    assert counters(rows, summary(1, f"task_{outcome}")) == {"rejections": 1, name: 1}


@pytest.mark.parametrize(
    ("roles", "known"),
    [
        (None, True),  # 예전 요약에는 역할별 합계가 없다. 로그 합계는 확인했고 캐시만 모른다.
        ([], False),
        ([{"role": "agent", "requests": 3}], False),
    ],
)
def test_role_usage_needs_agreement_when_the_summary_reports_roles(roles, known):
    agent = collect(summary(roles=roles), logs(), 1)["signals"]["roles"]["agent"]
    assert (agent["input_tokens"], agent["retries"]) == ((10, 1) if known else (None, None))
    assert agent["cache_read_tokens"] is agent["cache_write_tokens"] is None
    assert (agent["requests"], agent["wait_us"]) == (2, 5000)


@pytest.mark.parametrize(
    ("first", "second"),
    [("agent", "answer"), ("agent", None), (None, "agent"), (None, "other"), (None, SECRET)],
)
def test_one_call_cannot_change_its_role_between_attempts(first, second):
    rows = logs()
    for index, role in ((2, first), (3, second)):
        if role is None:
            del rows[index]["role"]
        else:
            rows[index]["role"] = role
    for source in (rows, rows[::-1]):
        with pytest.raises(ValueError, match="^conflicting_role$"):
            collect(summary(), source, 1)


def test_unknown_names_never_reach_the_result():
    rows = [r | {"role": SECRET} if r["stage"] == "llm" else r for r in logs()]
    event = collect(summary(roles=None), [*rows, row(13, SECRET, "started")], 1)
    assert set(event["signals"]["roles"]) == {"other"}
    assert event["signals"]["stages"]["tool"]["duration_us"] is None
    assert SECRET not in json.dumps(event)


@pytest.mark.parametrize(
    ("source", "extra"),
    [
        (summary(), {**logs()[8], "duration_ms": 5}),  # 같은 순번의 다른 내용
        (summary(), {**logs()[3], "sequence": 13, "wait_ms": 9}),  # 같은 전송의 다른 대기 시간
        (summary(), row(True, "tool", "started")),
        (summary(), row(13, "tool", "started", segment_id=SECRET)),
        (summary(), row(13, "tool", "started", call_id=SECRET)),
        (summary(), row(13, "tool", "completed", duration_ms=float("nan"))),
        (summary(), row(13, "tool", "completed", duration_ms=True)),
        (summary(), row(13, "tool", "started") | {"at": SECRET}),
        (summary(), row(13, "tool", "started") | {"at": "2026-01-01T00:00:00"}),
        (summary(), row(13, "tool", "started", role=[SECRET])),
        (summary(roles=SECRET), logs()[0]),
        (summary(roles=[{"role": "agent", "requests": True}]), logs()[0]),
    ],
)
def test_conflicts_and_bad_values_are_rejected_without_echo(source, extra):
    with pytest.raises(ValueError) as error:
        collect(source, [*logs(), extra], 1)
    assert not any(value in str(error.value) for value in (SECRET, RUN, SEND, "2026"))
