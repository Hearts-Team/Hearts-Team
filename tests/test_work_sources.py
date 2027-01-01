import json
import os
import subprocess

import pytest

from tools.ci_reuse import CHECKS
from tools.work_log import sources
from tools.work_log.inputs import pull_request

_HEAD = "a" * 40
_SECRET = "not-for-the-ledger"


def _pr(**fields):
    return {
        "number": 7,
        "headRefOid": _HEAD,
        "changedFiles": 4,
        "additions": 12,
        "deletions": 5,
        "author": {"login": _SECRET},
        **fields,
    }


def _check(name, workflow="Backend CI", **fields):
    return {
        "name": name,
        "workflowName": workflow,
        "status": "COMPLETED",
        "conclusion": "SUCCESS",
        **fields,
    }


def test_pr_projects_only_observed_counts_and_never_retains_paths_or_reviews():
    source = _pr(
        files=[
            {"path": f"app/runtime/{_SECRET}.py"},
            {"path": "app/runtime/other.py"},
            {"path": "app/memory/other.py"},
            {"path": "uv.lock"},
        ],
        reviews=[
            {"state": "CHANGES_REQUESTED", "body": _SECRET},
            {"state": "APPROVED"},
            {"state": "COMMENTED"},
        ],
        commits=[{"oid": "c" * 40, "messageBody": _SECRET}, {"oid": _HEAD}, {"oid": _HEAD}],
        churn={"repeated_files": 2},
    )
    event = sources.pr(source, _HEAD)
    assert event == sources.pr(source, _HEAD)
    assert _SECRET not in json.dumps(event)
    signals = event.pop("signals")
    assert event == pull_request(source)
    assert signals["counters"] == {
        "touched_modules": 2,
        "dependency_changes": 1,
        "commits": 2,
        "review_changes": 1,
        "review_approvals": 1,
        "repeated_files": 2,
    }


def test_truncated_lists_and_success_without_attempt_history_do_not_establish_totals():
    checks = [_check(name) for name in CHECKS] + [_check("Door", "PR body")]
    source = _pr(
        files=[{"path": "app/memory/a.py"}],
        commits=[{"oid": "b" * 40}],
        statusCheckRollup=checks,
    )
    event = sources.pr(source, _HEAD)
    assert event["ci"] == "pass" and not event["signals"]["counters"]
    source["reviews"] = []
    assert sources.pr(source, _HEAD)["signals"]["counters"] == {
        "review_changes": 0,
        "review_approvals": 0,
    }


@pytest.mark.parametrize(
    "conclusion", ["FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"]
)
def test_attempts_count_one_workflow_rerun_and_keep_an_earlier_failure(conclusion):
    checks = [_check(name, runAttempt=1) for name in CHECKS]
    checks.append(_check("Door", "PR body", runAttempt=1))
    source = _pr(statusCheckRollup=checks)
    assert sources.pr(source, _HEAD)["signals"]["counters"] == {
        "first_pass": 1,
        "observed_prs": 1,
        "reruns": 0,
    }
    checks[0]["conclusion"] = conclusion
    checks.extend(_check(name, runAttempt=2) for name in CHECKS)
    event = sources.pr(source, _HEAD)
    assert event["ci"] == "fail"
    assert event["signals"]["counters"] == {"first_pass": 0, "observed_prs": 1, "reruns": 1}


@pytest.mark.parametrize(
    "name", ["Memory DB", "Booking Phone DB", "Playground UI", "Browser Orders UI"]
)
def test_selective_check_skipped_counts_as_first_pass_but_failure_and_rerun_are_recorded(name):
    base_checks = [_check(check_name, runAttempt=1) for check_name in CHECKS] + [
        _check("Door", "PR body", runAttempt=1)
    ]
    skipped_run = _pr(
        statusCheckRollup=[*base_checks, _check(name, conclusion="SKIPPED", runAttempt=1)]
    )
    event = sources.pr(skipped_run, _HEAD)
    assert event["ci"] == "pass"
    assert event["signals"]["counters"] == {"first_pass": 1, "observed_prs": 1, "reruns": 0}

    passed_run = _pr(
        statusCheckRollup=[*base_checks, _check(name, conclusion="SUCCESS", runAttempt=1)]
    )
    passed_event = sources.pr(passed_run, _HEAD)
    assert passed_event["ci"] == "pass"
    assert passed_event["signals"]["counters"] == {"first_pass": 1, "observed_prs": 1, "reruns": 0}

    rerun_after_fail = _pr(
        statusCheckRollup=[
            *base_checks,
            _check(name, conclusion="FAILURE", runAttempt=1),
            _check(name, conclusion="SUCCESS", runAttempt=2),
        ]
    )
    failed = sources.pr(rerun_after_fail, _HEAD)
    assert failed["ci"] == "fail"
    assert failed["signals"]["counters"] == {"first_pass": 0, "observed_prs": 1, "reruns": 1}

    rerun_skipped_after_fail = _pr(
        statusCheckRollup=[
            *base_checks,
            _check(name, conclusion="FAILURE", runAttempt=1),
            _check(name, conclusion="SKIPPED", runAttempt=2),
        ]
    )
    failed_skipped = sources.pr(rerun_skipped_after_fail, _HEAD)
    assert failed_skipped["ci"] == "fail"
    assert failed_skipped["signals"]["counters"] == {
        "first_pass": 0,
        "observed_prs": 1,
        "reruns": 1,
    }

    fail_no_rerun = _pr(
        statusCheckRollup=[
            *base_checks,
            _check(name, conclusion="FAILURE", runAttempt=1),
        ]
    )
    failed_once = sources.pr(fail_no_rerun, _HEAD)
    assert failed_once["ci"] == "fail"
    assert failed_once["signals"]["counters"] == {"first_pass": 0, "observed_prs": 1, "reruns": 0}

    missing_attempt = _pr(statusCheckRollup=[*base_checks, _check(name, conclusion="SKIPPED")])
    incomplete = sources.pr(missing_attempt, _HEAD)
    assert incomplete["ci"] == "pass"
    assert incomplete["signals"]["counters"] == {}


@pytest.mark.parametrize(
    "fields",
    [
        {"headRefOid": "b" * 40},
        {"churn": {"repeated_files": True}},
        {"churn": {"repeated_files": 1, "path": _SECRET}},
        {"files": [{"path": f"../{_SECRET}"}]},
        {"files": [{"path": _SECRET}] * 2},
        {"commits": [{"oid": _SECRET}]},
        {"reviews": [{"state": [_SECRET]}]},
        {"reviews": _SECRET},
        {"statusCheckRollup": [_check("Door", "PR body", runAttempt=True)]},
    ],
)
def test_invalid_pr_inputs_fail_without_echo(fields):
    with pytest.raises(ValueError) as exc:
        sources.pr(_pr(**fields), _HEAD)
    assert _SECRET not in str(exc.value)


@pytest.mark.parametrize("sha", ["a" * 39, "A" * 40, "--help", [], None])
def test_git_rejects_untrusted_revisions_before_starting_git(monkeypatch, sha):
    monkeypatch.setattr(sources, "_git", lambda *args: pytest.fail("unexpected git call"))
    with pytest.raises(ValueError):
        sources.git_churn(_HEAD, sha)


def test_git_counts_distinct_repeated_paths_in_local_ancestry(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
            check=True,
            capture_output=True,
            text=True,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        ).stdout.strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    for i in range(3):
        (tmp_path / f"{_SECRET}\nfile").write_text(str(i))
        (tmp_path / str(i)).write_text("only once")
        git("add", "--all")
        git("commit", "-qm", "change")
    head = git("rev-parse", "HEAD")
    git("config", "diff.external", "false")
    assert sources.git_churn(base, head) == {"repeated_files": 1}
    with pytest.raises(ValueError):
        sources.git_churn(head, base)
    with pytest.raises(ValueError):
        sources.git_churn(base, git("rev-parse", "HEAD^{tree}"))
