"""GitHub API 대역으로 PR 검사부터 배포 요청까지의 쓰기 횟수와 대상을 확인한다."""

import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools import auto_merge_dev as merge
from tools.one_way import RESULTS

HEAD, BASE, TESTED, MERGED = (char * 40 for char in "abcd")
WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def run_info(filename, run_id):
    return {
        "id": run_id,
        "run_attempt": 2,
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "path": f".github/workflows/{filename}",
        "head_repository": {"full_name": merge.REPO},
        "head_branch": "feature/test",
        "head_sha": HEAD,
    }


def passed(name, proof=""):
    return {
        "name": name,
        "run_attempt": 2,
        "conclusion": "success",
        "steps": [{"name": proof, "conclusion": "success"}],
    }


class GitHub:
    def __init__(self):
        self.ci = run_info("ci.yml", 1)
        self.body = run_info("pr-body.yml", 2)
        self.jobs = {
            name: passed(name) for name in (*merge.CHECKS, *merge.SELECTIVE_CHECKS.values())
        }
        self.jobs["CI plan"] = passed("CI plan", f"PR #7 into dev at {TESTED}")
        self.door = passed("Door", f"PR #7 into dev at {HEAD}")
        self.commit = {
            "oid": HEAD,
            "status": {"context": {"state": "SUCCESS", "description": RESULTS["two-way"]}},
            "statusCheckRollup": {"state": "SUCCESS"},
        }
        self.pr = {
            "state": "OPEN",
            "isDraft": False,
            "author": {"databaseId": 164273330},
            "baseRefName": "dev",
            "baseRefOid": BASE,
            "headRepository": {"nameWithOwner": merge.REPO},
            "headRefName": "feature/test",
            "headRefOid": HEAD,
            "body": "**Door:** two-way",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": None,
            "reviewRequests": {"totalCount": 0},
            "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "commits": {"nodes": [{"commit": self.commit}]},
        }
        self.writes = []
        self.merged = {"merged": True, "sha": MERGED}
        self.lost_reply = None

    def api(self, path, *args):
        if path == "graphql":
            assert "number=7" in args
            return {"data": {"repository": {"pullRequest": self.pr}}}
        for run in (self.ci, self.body):
            filename = run["path"].split("/")[-1]
            if (
                path
                == f"actions/workflows/{filename}/runs?event=pull_request&head_sha={HEAD}&per_page=1"
            ):
                return {"workflow_runs": [run]}
        if path == "actions/runs/1/attempts/2/jobs?per_page=100":
            return {"jobs": list(self.jobs.values())}
        if path == "actions/runs/2/attempts/2/jobs?per_page=100":
            return {"jobs": [self.door]}
        if path == f"git/commits/{TESTED}":
            return {"parents": [{"sha": BASE}, {"sha": HEAD}]}
        self.writes.append((path, *args))
        if path == "pulls/7/merge":
            self.pr["state"] = "MERGED"
        if path == self.lost_reply:
            raise TimeoutError
        assert path in ("pulls/7/merge", "actions/workflows/ci.yml/dispatches")
        return self.merged if path == "pulls/7/merge" else None


@pytest.mark.parametrize("first", ["ci", "body"])
def test_either_check_can_finish_last_and_duplicate_events_do_not_redeploy(first):
    gh = GitHub()
    merge.auto_merge(getattr(gh, first), gh.api)
    merge.auto_merge(gh.body, gh.api)
    assert gh.writes == [
        ("pulls/7/merge", "-X", "PUT", "-f", f"sha={HEAD}", "-f", "merge_method=merge"),
        (
            "actions/workflows/ci.yml/dispatches",
            "-X",
            "POST",
            "-f",
            "ref=dev",
            "-f",
            f"inputs[auto_merge_sha]={MERGED}",
        ),
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"author": {"databaseId": 1}},
        {"author": None},
        {"state": "CLOSED"},
        {"isDraft": True},
        {"baseRefName": "main"},
        {"baseRefOid": MERGED},
        {"headRefOid": MERGED},
        {"headRepository": {"nameWithOwner": "fork/repo"}},
        {"headRepository": {"nameWithOwner": "Hearts-Team/Hearts-Team"}},
        {"headRepository": None},
        {"headRefName": "other"},
        {"body": "**Door:** one-way"},
        {"body": ""},
        {"mergeStateStatus": "BEHIND"},
        {"mergeStateStatus": "DIRTY"},
        {"reviewDecision": "CHANGES_REQUESTED"},
        {"reviewRequests": {"totalCount": 1}},
        {
            "latestOpinionatedReviews": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"state": "CHANGES_REQUESTED"}],
            }
        },
        {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [{"isResolved": False}]}},
    ],
)
def test_ineligible_pr_never_writes_even_if_author_of_event_is_allowed(change):
    gh = GitHub()
    gh.pr.update(change)
    merge.auto_merge({**gh.ci, "actor": {"id": 164273330}}, gh.api)
    assert not gh.writes


@pytest.mark.parametrize(
    "change",
    [
        {"event": "push"},
        {"path": ".github/workflows/other.yml"},
        {"run_attempt": 1},
        {"id": 99},
        {"conclusion": "failure"},
        {"head_repository": {"full_name": "fork/repo"}},
        {"head_repository": {"full_name": "Hearts-Team/Hearts-Team"}},
        {"head_repository": {"full_name": "kimhyungwang/Iris-Server"}},
    ],
)
def test_wrong_source_or_old_attempt_cannot_merge(change):
    gh = GitHub()
    merge.auto_merge({**gh.ci, **change}, gh.api)
    assert not gh.writes


@pytest.mark.parametrize(
    "name",
    sorted(merge.CHECKS | {"CI plan", "Door"}),
)
def test_every_required_job_must_pass_in_the_same_attempt(name):
    gh = GitHub()
    job = gh.door if name == "Door" else gh.jobs[name]
    for outcome in ("failure", "skipped", "cancelled", None):
        job["conclusion"] = outcome
        merge.auto_merge(gh.ci, gh.api)
    job.update(conclusion="success", run_attempt=1)
    merge.auto_merge(gh.ci, gh.api)
    assert not gh.writes


def test_pre_sharding_pr_missing_new_shards_cannot_auto_merge():
    new_shards = {
        "Check core",
        "Check runtime",
        "Runtime Queue DB",
        "Browser Agent UI",
        "Browser Orders UI",
    }
    assert {"check", "Check core", "Check runtime", "Gitleaks", "Docker"} == merge.CHECKS
    assert len(merge.SELECTIVE_CHECKS) == 7
    gh = GitHub()
    for name in new_shards:
        gh.jobs.pop(name)
    merge.auto_merge(gh.ci, gh.api)
    assert not gh.writes


def test_same_head_different_pr_or_base_and_other_failed_checks_are_not_reused():
    gh = GitHub()
    gh.door["steps"][0]["name"] = f"PR #8 into dev at {HEAD}"
    merge.auto_merge(gh.ci, gh.api)
    gh.door = passed("Door", f"PR #7 into dev at {HEAD}")
    gh.jobs["CI plan"]["steps"][0]["name"] = f"PR #7 into main at {TESTED}"
    merge.auto_merge(gh.ci, gh.api)
    gh.jobs["CI plan"] = passed("CI plan", f"PR #7 into dev at {TESTED}")
    gh.commit["statusCheckRollup"]["state"] = "FAILURE"
    merge.auto_merge(gh.ci, gh.api)
    assert not gh.writes


@pytest.mark.parametrize("verdict", ["one-way", "unknown", None])
def test_advisory_success_is_not_enough_for_auto_merge(monkeypatch, verdict):
    gh = GitHub()
    monkeypatch.setattr(merge.time, "sleep", lambda _: None)
    if verdict:
        gh.commit["status"]["context"]["description"] = RESULTS[verdict]
    else:
        gh.commit["status"] = None
    merge.auto_merge(gh.ci, gh.api)
    assert not gh.writes


def test_recheck_the_pr_and_the_ci_after_waiting(monkeypatch):
    gh = GitHub()
    gh.commit["statusCheckRollup"]["state"] = "PENDING"

    def finish(_):
        gh.commit["statusCheckRollup"]["state"] = "SUCCESS"
        gh.body["status"] = "in_progress"

    monkeypatch.setattr(merge.time, "sleep", finish)
    merge.auto_merge(gh.ci, gh.api)
    assert not gh.writes

    # 대기 중 선택 잡 하나가 실패나 진행 중으로 바뀌면 재검사에서 자동 머지를 중단한다.
    for bad in ("failure", None):
        gh2 = GitHub()
        gh2.commit["statusCheckRollup"]["state"] = "PENDING"

        def turn_bad(_, outcome=bad, target=gh2):
            target.commit["statusCheckRollup"]["state"] = "SUCCESS"
            target.jobs["Memory DB"]["conclusion"] = outcome

        monkeypatch.setattr(merge.time, "sleep", turn_bad)
        merge.auto_merge(gh2.ci, gh2.api)
        assert not gh2.writes


@pytest.mark.parametrize("new_review", [True, False])
def test_late_verdict_rechecks_reviews_after_the_last_ci_read(monkeypatch, new_review):
    gh = GitHub()
    verdict = gh.commit.pop("status")
    gh.commit["status"] = None
    waited = 0

    def wait(seconds):
        nonlocal waited
        waited += seconds
        if waited >= 600:
            gh.commit["status"] = verdict

    def api(path, *args):
        if path == f"git/commits/{TESTED}" and waited and new_review:
            gh.pr["reviewRequests"]["totalCount"] = 1
        return gh.api(path, *args)

    monkeypatch.setattr(merge.time, "sleep", wait)
    merge.auto_merge(gh.ci, api)
    assert waited >= 600
    assert len(gh.writes) == (0 if new_review else 2)


def test_rejected_merge_never_dispatches():
    gh = GitHub()
    gh.merged = {"merged": False}
    with pytest.raises(RuntimeError):
        merge.auto_merge(gh.ci, gh.api)
    assert len(gh.writes) == 1


@pytest.mark.parametrize("name", sorted(merge.SELECTIVE_CHECKS.values()))
def test_selective_job_skipped_allows_auto_merge_but_bad_stale_or_missing_blocks_it(name):
    gh = GitHub()
    gh.jobs[name] = {
        "name": name,
        "run_attempt": 2,
        "conclusion": "skipped",
        "steps": [],
    }
    merge.auto_merge(gh.ci, gh.api)
    assert len(gh.writes) == 2

    # 워크플로 conclusion이 success로 보이더라도 개별 선택 잡의 비정상 결론·구 회차·누락은 모두 차단한다.
    for bad in ("failure", "cancelled", "timed_out", None):
        blocked = GitHub()
        blocked.jobs[name]["conclusion"] = bad
        merge.auto_merge(blocked.ci, blocked.api)
        assert not blocked.writes

    stale = GitHub()
    stale.jobs[name].update(conclusion="success", run_attempt=1)
    merge.auto_merge(stale.ci, stale.api)
    assert not stale.writes

    missing = GitHub()
    missing.jobs.pop(name)
    merge.auto_merge(missing.ci, missing.api)
    assert not missing.writes


def test_all_seven_selective_jobs_skipped_simultaneously_allows_auto_merge():
    gh = GitHub()
    for name in merge.SELECTIVE_CHECKS.values():
        gh.jobs[name] = {
            "name": name,
            "run_attempt": 2,
            "conclusion": "skipped",
            "steps": [],
        }
    merge.auto_merge(gh.ci, gh.api)
    assert len(gh.writes) == 2


@pytest.mark.parametrize("name", ["Booking Phone DB", "Playground UI", "Browser Orders UI"])
@pytest.mark.parametrize("bad", ["failure", None])
def test_merge_only_job_degrading_while_waiting_blocks_auto_merge(monkeypatch, name, bad):
    gh = GitHub()
    gh.jobs[name]["conclusion"] = "skipped"
    gh.commit["statusCheckRollup"] = {"state": "PENDING"}
    waited = 0

    def wait(seconds):
        nonlocal waited
        waited += seconds
        if waited >= 15:
            gh.commit["statusCheckRollup"] = {"state": "SUCCESS"}
            gh.jobs[name]["conclusion"] = bad

    monkeypatch.setattr(merge.time, "sleep", wait)
    merge.auto_merge(gh.ci, gh.api)
    assert waited >= 15
    assert not gh.writes


@pytest.mark.parametrize("path", ["pulls/7/merge", "actions/workflows/ci.yml/dispatches"])
def test_ambiguous_write_is_not_repeated_after_restart(path):
    gh = GitHub()
    gh.lost_reply = path
    with pytest.raises(TimeoutError):
        merge.auto_merge(gh.ci, gh.api)
    merge.auto_merge(gh.ci, gh.api)
    assert [call[0] for call in gh.writes].count(path) == 1
    assert gh.writes[-1][0] == path


def test_automation_uses_default_branch_and_stale_dispatch_stops_before_deploy():
    def workflow(name):
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))

    auto = workflow("auto-merge-dev.yml")
    # PyYAML의 YAML 1.1 해석에서 on 키는 True이다.
    assert auto[True] == {
        "workflow_run": {"workflows": ["Backend CI", "PR body"], "types": ["completed"]}
    }
    job = auto["jobs"]["merge"]
    assert job["concurrency"]["cancel-in-progress"] is False
    assert job["steps"][0]["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    assert job["permissions"]["actions"] == job["permissions"]["contents"] == "write"
    assert "ready_for_review" in workflow("pr-body.yml")[True]["pull_request"]["types"]
    ci = workflow("ci.yml")
    assert not ci[True]["workflow_dispatch"]["inputs"]["auto_merge_sha"]["required"]
    guard = ci["jobs"]["plan"]["steps"][0]
    assert guard["if"] == "github.event_name == 'workflow_dispatch' && inputs.auto_merge_sha != ''"
    assert guard["env"]["EXPECTED_SHA"] == "${{ inputs.auto_merge_sha }}"
    assert guard["run"] == 'test "$GITHUB_SHA" = "$EXPECTED_SHA"'
    reuse_step = next(step for step in ci["jobs"]["plan"]["steps"] if step.get("id") == "reuse")
    assert ci["jobs"]["plan"]["steps"].index(guard) < ci["jobs"]["plan"]["steps"].index(reuse_step)
    assert " ".join(reuse_step["if"].split()) == (
        "(github.event_name == 'push' && !github.event.forced && !github.event.created) || "
        "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/dev' && "
        "inputs.auto_merge_sha != '')"
    )
    backup_step = next(step for step in ci["jobs"]["deploy"]["steps"] if step.get("id") == "backup")
    assert backup_step["env"]["AUTO_MERGE_SHA"] == "${{ inputs.auto_merge_sha }}"
    assert "event=push&status=success" in backup_step["run"]
    assert '$GITHUB_EVENT_NAME" == workflow_dispatch && -n "$AUTO_MERGE_SHA"' in backup_step["run"]
    gitleaks_scan = ci["jobs"]["gitleaks"]["steps"][-1]
    assert gitleaks_scan["env"]["BASE_SHA"] == (
        "${{ github.event.pull_request.base.sha || github.event.before }}"
    )
    assert "needs.plan.result == 'success'" in ci["jobs"]["deploy"]["if"]


def test_repo_name_matches_iris_server_across_workflow_query_api_and_main(tmp_path, monkeypatch):
    assert merge.REPO == "Hearts-Team/Iris-Server"
    assert 'repository(owner: "Hearts-Team", name: "Iris-Server")' in merge.PR_QUERY
    assert "Hearts-Team/Hearts-Team" not in merge.PR_QUERY
    assert 'name: "Hearts-Team"' not in merge.PR_QUERY

    auto = yaml.safe_load((WORKFLOWS / "auto-merge-dev.yml").read_text(encoding="utf-8"))
    merge_if = " ".join(auto["jobs"]["merge"]["if"].split())
    assert "github.repository == 'Hearts-Team/Iris-Server'" in merge_if
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in merge_if
    assert "Hearts-Team/Hearts-Team" not in merge_if

    # _latest_jobs도 구 저장소명·포크 실행을 차단한다.
    for bad_repo in ("Hearts-Team/Hearts-Team", "fork/repo"):
        gh = GitHub()
        stale_run = {**gh.ci, "head_repository": {"full_name": bad_repo}}

        def bad_api(path, *args, run=stale_run, base=gh):
            if path.startswith("actions/workflows/ci.yml/runs?"):
                return {"workflow_runs": [run]}
            return base.api(path, *args)

        merge.auto_merge(gh.ci, bad_api)
        assert not gh.writes

    # api()는 REST 호출에 repos/Hearts-Team/Iris-Server/를 붙이고 graphql은 그대로 전달한다.
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(stdout='{"ok": true}')

    monkeypatch.setattr(merge.subprocess, "run", fake_run)
    assert merge.api("pulls/7/merge", "-X", "PUT") == {"ok": True}
    assert merge.api("graphql", "-f", f"query={merge.PR_QUERY}", "-F", "number=7") == {"ok": True}
    assert calls[0] == [
        "gh",
        "api",
        "repos/Hearts-Team/Iris-Server/pulls/7/merge",
        "-X",
        "PUT",
    ]
    assert calls[1][:4] == ["gh", "api", "graphql", "-f"]
    assert 'repository(owner: "Hearts-Team", name: "Iris-Server")' in calls[1][4]

    # __main__ 진입점도 GITHUB_EVENT_PATH의 workflow_run을 읽어 Hearts-Team/Iris-Server로 실행한다.
    gh = GitHub()
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps({"workflow_run": gh.ci}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_file))
    rest_prefix = "repos/Hearts-Team/Iris-Server/"
    main_calls = []

    def main_fake_run(cmd, **_kwargs):
        main_calls.append(cmd)
        endpoint = cmd[2]
        if endpoint == "graphql":
            data = gh.api("graphql", *cmd[3:])
        else:
            assert endpoint.startswith(rest_prefix)
            data = gh.api(endpoint.removeprefix(rest_prefix), *cmd[3:])
        return SimpleNamespace(stdout="" if data is None else json.dumps(data))

    monkeypatch.setattr(merge.subprocess, "run", main_fake_run)
    runpy.run_path(str(Path(merge.__file__)), run_name="__main__")
    assert any(cmd[2] == "repos/Hearts-Team/Iris-Server/pulls/7/merge" for cmd in main_calls)
    assert any(
        cmd[2] == "repos/Hearts-Team/Iris-Server/actions/workflows/ci.yml/dispatches"
        for cmd in main_calls
    )
    assert len(gh.writes) == 2
