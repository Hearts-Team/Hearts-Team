"""PR의 검사 결과를 머지 후 어느 범위까지 사용할 수 있는지 확인한다."""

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
    names = ("CI plan", "check", "Memory DB", "Runtime DB", "Playground UI", "Gitleaks", "Docker")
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

    def plan():
        return reuse(REPO, "dev", MERGED, BASE, responses.__getitem__)

    return plan, pr, jobs, merged


def test_same_tree_reuses_checks_but_history_and_image_need_separate_proof():
    plan, _, jobs, merged = pr_run()
    expected = {
        "run_id": "12",
        "attempt": "2",
        "tested": TESTED,
        "same_range": "true",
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


def test_unrelated_or_incomplete_pr_cannot_skip_checks():
    plan, pr, jobs, _ = pr_run()
    pr["head"]["repo"]["full_name"] = "fork/project"
    assert plan() == {}
    pr["head"]["repo"]["full_name"] = REPO
    pr["number"] = 8
    assert plan() == {}
    pr["number"] = 7
    jobs["Runtime DB"]["conclusion"] = "skipped"
    assert plan() == {}
    jobs["Runtime DB"].update(conclusion="success", run_attempt=1)
    assert plan() == {}
