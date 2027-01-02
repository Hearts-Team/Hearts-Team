"""PR의 검사 결과를 머지 후 어느 범위까지 사용할 수 있는지 확인한다."""

import json
import subprocess

from tools import ci_reuse
from tools.ci_reuse import reuse

REPO = "team/project"
BASE, HEAD, TESTED, MERGED, TREE = (digit * 40 for digit in "12345")


def pr_run():
    pr = {
        "number": 7,
        "merged_at": "2026-01-01T00:00:00Z",
        "merge_commit_sha": MERGED,
        "base": {"ref": "dev", "repo": {"full_name": REPO}},
        "head": {"sha": HEAD, "repo": {"full_name": REPO}},
    }
    run = {
        "id": 12,
        "run_attempt": 2,
        "path": ".github/workflows/ci.yml",
        "event": "pull_request",
        "head_sha": HEAD,
        "head_repository": {"full_name": REPO},
        "status": "completed",
        "conclusion": "success",
    }
    names = (
        "CI plan",
        "check",
        "Check core",
        "Check runtime",
        "Memory DB",
        "Runtime DB",
        "Runtime Queue DB",
        "Booking Phone DB",
        "Playground UI",
        "Browser Agent UI",
        "Browser Orders UI",
        "Gitleaks",
        "Docker",
    )
    jobs = {
        name: {"name": name, "run_attempt": 2, "conclusion": "success", "steps": []}
        for name in names
    }
    jobs["CI plan"]["steps"] = [{"name": f"PR #7 into dev at {TESTED}", "conclusion": "success"}]
    jobs["Docker"]["steps"] = [
        {"name": f"PR image {'a' * 64} OpenAPI {'b' * 64}", "conclusion": "success"}
    ]
    parents = [{"sha": BASE}, {"sha": HEAD}]
    merged = {"parents": parents, "tree": {"sha": TREE}}
    responses = {
        f"commits/{MERGED}/pulls": [pr],
        f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={HEAD}&per_page=1": {
            "workflow_runs": [run]
        },
        "actions/runs/12/attempts/2/jobs?per_page=100": {"jobs": list(jobs.values())},
        f"git/commits/{TESTED}": {"parents": parents, "tree": {"sha": TREE}},
        f"git/commits/{MERGED}": merged,
    }

    def get(path):
        if path == "actions/runs/12/attempts/2/jobs?per_page=100":
            return {"jobs": list(jobs.values())}
        return responses[path]

    def plan(before=BASE, *, branch="dev", event="push"):
        return reuse(REPO, branch, MERGED, before, get, event=event)

    return plan, pr, run, jobs, merged, responses


ALL_PASSED = {f"{key}_passed": "true" for key in ci_reuse.SELECTIVE_CHECKS}


def test_same_tree_reuses_checks_but_history_and_image_need_separate_proof():
    plan, _, _, jobs, merged, _ = pr_run()
    expected = {
        "run_id": "12",
        "attempt": "2",
        "tested": TESTED,
        "same_range": "true",
        **ALL_PASSED,
        "image_sha": "a" * 64,
        "openapi_sha": "b" * 64,
    }
    assert plan() == expected

    merged["parents"] = [{"sha": BASE}]  # squash
    assert plan() == expected | {"same_range": "false"}
    jobs["Docker"]["steps"].clear()
    assert plan() == expected | {"same_range": "false", "image_sha": "", "openapi_sha": ""}
    merged["tree"]["sha"] = "6" * 40
    assert plan() == {}


def test_skipped_stale_or_missing_selective_jobs_cannot_be_reused_as_passed():
    plan, _, _, jobs, _, _ = pr_run()
    for key, name in ci_reuse.SELECTIVE_CHECKS.items():
        jobs[name]["conclusion"] = "skipped"
        assert plan()[f"{key}_passed"] == "false"
        # 동일 회차에서 선택 잡이 비정상 결론(실패·취소·진행 중)이면 전체 재사용을 거부한다.
        for bad in ("failure", "cancelled", None):
            jobs[name]["conclusion"] = bad
            assert plan() == {}
        jobs[name].update(conclusion="success", run_attempt=1)
        assert plan()[f"{key}_passed"] == "false"
        jobs[name].update(conclusion="success", run_attempt=2)
        saved = jobs.pop(name)
        assert plan()[f"{key}_passed"] == "false"
        jobs[name] = saved

    # 모든 7개 선택 잡이 PR에서 건너뛰었더라도 핵심 5개와 이미지는 재사용하고, 7개는 모두 false로 남긴다.
    for name in ci_reuse.SELECTIVE_CHECKS.values():
        jobs[name]["conclusion"] = "skipped"
    partial = plan()
    assert partial["run_id"] == "12"
    for key in ci_reuse.SELECTIVE_CHECKS:
        assert partial[f"{key}_passed"] == "false"

    # main 브랜치 push에서도 부분 재사용 시 미증명 선택 잡은 false로 반환한다.
    pr_main_plan, pr_main, _, jobs_main, _, _ = pr_run()
    pr_main["base"]["ref"] = "main"
    jobs_main["CI plan"]["steps"] = [
        {"name": f"PR #7 into main at {TESTED}", "conclusion": "success"}
    ]
    jobs_main["Booking Phone DB"]["conclusion"] = "skipped"
    jobs_main["Playground UI"]["conclusion"] = "skipped"
    jobs_main["Browser Orders UI"]["conclusion"] = "skipped"
    main_partial = pr_main_plan(branch="main", event="push")
    assert main_partial["run_id"] == "12"
    assert main_partial["booking_phone_passed"] == "false"
    assert main_partial["playground_ui_passed"] == "false"
    assert main_partial["browser_orders_ui_passed"] == "false"
    assert main_partial["memory_db_passed"] == "true"


def test_failed_booking_phone_db_or_ambiguous_prs_reject_reuse_and_cli_fails_safe(
    tmp_path, monkeypatch
):
    plan, pr, run, jobs, _, responses = pr_run()
    jobs["Booking Phone DB"]["conclusion"] = "failure"
    run["conclusion"] = "failure"
    assert plan() == {}

    run["conclusion"] = "success"
    jobs["Booking Phone DB"]["conclusion"] = "success"
    responses[f"commits/{MERGED}/pulls"] = []
    assert plan() == {}
    responses[f"commits/{MERGED}/pulls"] = [pr, dict(pr, number=8)]
    assert plan() == {}

    output_file = tmp_path / "output.txt"
    summary_file = tmp_path / "summary.txt"
    output_file.write_text("", encoding="utf-8")

    for exc in (
        subprocess.CalledProcessError(1, ["gh", "api"]),
        subprocess.TimeoutExpired(["gh", "api"], 15),
        json.JSONDecodeError("bad", "", 0),
    ):
        output_file.write_text("", encoding="utf-8")
        summary_file.write_text("", encoding="utf-8")

        def boom(*_args, err=exc, **_kwargs):
            raise err

        monkeypatch.setattr(ci_reuse, "github", boom)
        monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
        monkeypatch.setenv("GITHUB_REF_NAME", "dev")
        monkeypatch.setenv("GITHUB_SHA", MERGED)
        monkeypatch.setenv("BEFORE", BASE)
        monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
        monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
        ci_reuse.main()
        assert output_file.read_text(encoding="utf-8") == ""
        assert "전체 검사를 실행합니다." in summary_file.read_text(encoding="utf-8")


def test_unrelated_or_incomplete_pr_cannot_skip_checks():
    plan, pr, _, jobs, _, _ = pr_run()
    pr["head"]["repo"]["full_name"] = "fork/project"
    assert plan() == {}
    pr["head"]["repo"] = None
    assert plan() == {}
    pr["head"]["repo"] = {"full_name": REPO}
    pr["number"] = 8
    assert plan() == {}
    pr["number"] = 7
    # 핵심 상시 잡과 CI plan 중 하나라도 누락·건너뜀·이전 회차이면 재사용하지 않는다.
    for core_job in sorted(ci_reuse.CHECKS | {"CI plan"}):
        jobs[core_job]["conclusion"] = "skipped"
        assert plan() == {}
        jobs[core_job].update(conclusion="success", run_attempt=1)
        assert plan() == {}
        jobs[core_job].update(conclusion="success", run_attempt=2)
        saved = jobs.pop(core_job)
        assert plan() == {}
        jobs[core_job] = saved

    # 전환기(분할 전 PR이 머지되는 경우): 새 5개 샤드가 모두 없으면 Check core/runtime 부재로 fail-closed({})한다.
    for shard in (
        "Check core",
        "Check runtime",
        "Runtime Queue DB",
        "Browser Agent UI",
        "Browser Orders UI",
    ):
        jobs.pop(shard)
    assert plan() == {}
    assert plan("", event="workflow_dispatch") == {}


def test_push_requires_matching_before_for_gitleaks_reuse():
    plan, _, _, _, _, _ = pr_run()
    expected = {
        "run_id": "12",
        "attempt": "2",
        "tested": TESTED,
        "same_range": "false",
        **ALL_PASSED,
        "image_sha": "a" * 64,
        "openapi_sha": "b" * 64,
    }
    assert plan("") == expected
    assert plan("not-a-sha") == expected
    assert plan("9" * 40) == expected


def test_auto_merge_dispatch_reuses_all_checks_only_for_exact_dev_merge(monkeypatch, tmp_path):
    plan, _, _, jobs, merged, responses = pr_run()
    expected = {
        "run_id": "12",
        "attempt": "2",
        "tested": TESTED,
        "same_range": "true",
        **ALL_PASSED,
        "image_sha": "a" * 64,
        "openapi_sha": "b" * 64,
    }
    assert plan("", event="workflow_dispatch") == expected
    assert plan("", branch="main", event="workflow_dispatch") == {}
    assert plan("", event="pull_request") == {}

    jobs["Booking Phone DB"]["conclusion"] = "skipped"
    jobs["Memory DB"]["conclusion"] = "skipped"
    jobs["Playground UI"]["conclusion"] = "skipped"
    jobs["Browser Orders UI"]["conclusion"] = "skipped"
    assert plan("", event="workflow_dispatch") == expected | {
        "booking_phone_passed": "false",
        "memory_db_passed": "false",
        "playground_ui_passed": "false",
        "browser_orders_ui_passed": "false",
    }
    jobs["Booking Phone DB"]["conclusion"] = "success"
    jobs["Memory DB"]["conclusion"] = "success"
    jobs["Playground UI"]["conclusion"] = "success"
    jobs["Browser Orders UI"]["conclusion"] = "success"

    # 스쿼시, 부모 선행, 옥토퍼스 머지, 부모 순서 불일치는 Gitleaks 재사용 불가.
    for bad_parents in (
        [{"sha": BASE}],
        [{"sha": "9" * 40}, {"sha": HEAD}],
        [{"sha": BASE}, {"sha": HEAD}, {"sha": "9" * 40}],
        [{"sha": HEAD}, {"sha": BASE}],
    ):
        merged["parents"] = bad_parents
        assert plan("", event="workflow_dispatch") == expected | {"same_range": "false"}
    merged["parents"] = [{"sha": BASE}, {"sha": HEAD}]

    output = tmp_path / "out"
    summary = tmp_path / "summary"
    lookups = []

    def lookup(path):
        lookups.append(path)
        return responses[path]

    monkeypatch.setattr(ci_reuse, "github", lookup)
    monkeypatch.setenv("PATH", str(tmp_path))  # 대역이 빠져도 실제 gh를 호출하지 않는다.
    monkeypatch.delenv("BEFORE", raising=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/dev")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_REF_NAME", "dev")
    monkeypatch.setenv("GITHUB_SHA", MERGED)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    ci_reuse.main()
    assert not output.exists()
    assert not lookups

    monkeypatch.setenv("GITHUB_REF", "refs/heads/dev")
    ci_reuse.main()
    assert set(lookups) == responses.keys()
    lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert lines == expected
    assert "https://github.com/team/project/actions/runs/12/attempts/2" in summary.read_text(
        encoding="utf-8"
    )
