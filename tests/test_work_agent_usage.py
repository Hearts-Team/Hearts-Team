import json

import pytest

from tools.work_log import signals
from tools.work_log.agent_usage import omp

SECRET = "synthetic-private-field"


def usage(**fields):
    return {
        "input": 10,
        "output": 2,
        "cacheRead": 4,
        "cacheWrite": 1,
        "totalTokens": 17,
        "cost": {"total": 5e-9},
        **fields,
    }


def end(**fields):
    return {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [SECRET],
            "usage": usage(),
            "duration": 1.25,
            "model": SECRET,
            **fields,
        },
    }


def test_only_response_id_deduplicates_not_usage_or_arrival_time():
    first = end(responseId=SECRET)
    rows = [
        {**first, "type": "message_update"},
        end(role="user"),
        first,
        first,
        end(responseId="second"),
        end(),
        end(),
        {"type": "agent_end", "messages": [first]},
    ]
    event = omp(iter(rows), 7, "child")
    signals.validate("development", event)
    assert event["run"] == 7 and event["total_requests"] == 4
    assert event["input_tokens"] == 60 and event["output_tokens"] == 8
    assert event["estimated_nano_usd"] == 20
    assert event["ledger_requests"] is event["retries"] is event["duration_us"] is None
    assert event["signals"]["counters"] == {"duplicate_logs": 1, "response_us": 5000}
    assert event["signals"]["roles"] == {
        "child": {
            "requests": 4,
            "retries": None,
            "input_tokens": 60,
            "output_tokens": 8,
            "cache_read_tokens": 16,
            "cache_write_tokens": 4,
            "wait_us": None,
            "sdk_us": None,
        }
    }
    assert SECRET not in json.dumps(event)


def test_two_provider_retries_and_one_final_response_do_not_prove_usage_or_ledger():
    # HTTP 529, 529, 200이 한 번의 message_end로 전달된 경우다.
    retries = [{"status": 529, "reason": SECRET}, {"status": 529, "reason": SECRET}]
    row = end(responseId=SECRET, providerRetries=retries)
    event = omp([row, row], 1, "main")
    assert event["total_requests"] == 3
    assert event["ledger_requests"] is event["retries"] is None
    assert event["input_tokens"] is event["output_tokens"] is event["estimated_nano_usd"] is None
    role = event["signals"]["roles"]["main"]
    assert role["requests"] == 3 and role["retries"] == 2
    assert role["cache_read_tokens"] is role["cache_write_tokens"] is None
    assert SECRET not in json.dumps(event)
    ledger = {"ledger_requests": 3, "retries": 2, "duration_us": 9000}
    confirmed = omp([row], 1, "main", ledger)
    assert {k: confirmed[k] for k in ledger} == ledger
    assert confirmed["input_tokens"] is None and confirmed["estimated_nano_usd"] is None
    assert confirmed["signals"]["counters"]["response_us"] == 1250
    assert omp([row], 1, "main", dict(ledger, retries=0))["retries"] is None


def test_missing_error_and_cancelled_usage_stays_in_the_denominator():
    error = end(stopReason="error", errorMessage=SECRET)
    del error["message"]["usage"]
    aborted = end(stopReason="aborted", usage=None, duration=None)
    event = omp([error, aborted, end()], 2, "reviewer", {"ledger_requests": 4})
    assert event["total_requests"] == 3 and event["ledger_requests"] == 4
    assert event["input_tokens"] is event["output_tokens"] is event["estimated_nano_usd"] is None
    assert event["signals"]["roles"]["reviewer"]["wait_us"] is None
    assert event["signals"]["counters"] == {"failures": 1, "cancelled": 1}
    assert SECRET not in json.dumps(event)


def test_missing_cache_split_does_not_discard_known_totals_or_claim_zero_cache_cost():
    missing = usage(cacheRead=0, totalTokens=13, cacheReadMissing=True)
    row = end(responseId=SECRET, usage=missing)
    event = omp([row, row, end()], 1, "main")
    role = event["signals"]["roles"]["main"]
    assert event["total_requests"] == 2
    assert event["input_tokens"] == role["input_tokens"] == 26
    assert event["output_tokens"] == role["output_tokens"] == 4
    assert role["cache_write_tokens"] == 2
    assert role["cache_read_tokens"] is event["estimated_nano_usd"] is None

    known = end(responseId=SECRET, usage=dict(missing, cacheReadMissing=False))
    observed = omp([known], 1, "main")
    assert observed["signals"]["roles"]["main"]["cache_read_tokens"] == 0
    assert observed["estimated_nano_usd"] == 5
    with pytest.raises(ValueError, match="conflicting_response"):
        omp([row, known], 1, "main")


@pytest.mark.parametrize("flag", [None, 0, 1, "true", []])
def test_cache_missing_flag_must_be_boolean_even_on_duplicate(flag):
    first = end(responseId=SECRET)
    duplicate = end(responseId=SECRET, usage=usage(cacheReadMissing=flag))
    with pytest.raises(ValueError, match="invalid_bool"):
        omp([first, duplicate], 1, "main")


def test_tokens_missing_and_unavailable_cost_are_independent():
    missing = omp([end(usage=usage(tokensMissing=True))], 1, "main")
    assert missing["input_tokens"] is missing["estimated_nano_usd"] is None
    no_cost = omp([end(usage=usage(cost=None))], 1, "main")
    assert no_cost["input_tokens"] == 15 and no_cost["estimated_nano_usd"] is None


@pytest.mark.parametrize(
    ("rows", "role", "ledger"),
    [
        ([], "main", None),
        ([end(role="user")], "main", None),
        ([end()], SECRET, None),
        ([end()], "other", None),
        ([end()], "main", {"attempts": [SECRET]}),
        ([end()], "main", {"duration_us": True}),
        ([end()], "main", {"ledger_requests": -1}),
        ([end(usage=usage(input=True))], "main", None),
        ([end(usage=usage(cost={"total": SECRET}))], "main", None),
        ([end(responseId=[SECRET])], "main", None),
        ([end(providerRetries=SECRET)], "main", None),
        ([end(duration=False)], "main", None),
        ([end(responseId=SECRET), end(responseId=SECRET, duration=2)], "main", None),
        ([end(responseId=SECRET), end(responseId=SECRET, usage=usage(input=9))], "main", None),
        (
            [end(responseId=SECRET), end(responseId=SECRET, usage=usage(cacheWrite=True))],
            "main",
            None,
        ),
    ],
)
def test_omp_rejects_bad_or_conflicting_input_without_echo(rows, role, ledger):
    with pytest.raises(ValueError) as error:
        omp(rows, 1, role, ledger)
    assert SECRET not in str(error.value)
