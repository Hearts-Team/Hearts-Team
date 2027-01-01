"""병합된 PR에서 검사한 트리와 이번 머지 커밋의 트리가 같은지 확인한다."""

import json
import os
import re
import subprocess

# 모든 PR에서 항상 실행되어 통과해야 하는 핵심 상시 검사.
CHECKS = {
    "check",
    "Check core",
    "Check runtime",
    "Gitleaks",
    "Docker",
}
# PR에서 경로별로 선택 실행(4개)하거나 상시 건너뛰는(Booking Phone DB, Playground UI, Browser Orders UI) 잡.
# 머지 후(dev/main)에는 PR 동일 회차 통과 증명이 없는 잡을 보충 실행한다.
SELECTIVE_CHECKS = {
    "memory_db": "Memory DB",
    "runtime_db": "Runtime DB",
    "runtime_queue_db": "Runtime Queue DB",
    "booking_phone": "Booking Phone DB",
    "playground_ui": "Playground UI",
    "browser_agent_ui": "Browser Agent UI",
    "browser_orders_ui": "Browser Orders UI",
}
BOOKING_PHONE = SELECTIVE_CHECKS["booking_phone"]
SHA = r"[0-9a-f]{40}"


def github(path):
    result = subprocess.run(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return json.loads(result.stdout)


def successful_step(job, pattern):
    for step in job["steps"]:
        match = re.fullmatch(pattern, step["name"])
        if match and step["conclusion"] == "success":
            return match
    return None


def reuse(repo, branch, sha, before, get=None, *, event="push"):
    """근거가 불완전하면 빈 결과를 반환해 기존 CI를 모두 실행한다."""
    if event == "workflow_dispatch":
        if branch != "dev":
            return {}
    elif event != "push":
        return {}
    if get is None:
        get = github
    prs = [
        pr
        for pr in get(f"commits/{sha}/pulls")
        if pr["merged_at"] and pr["merge_commit_sha"] == sha and pr["base"]["ref"] == branch
    ]
    if len(prs) != 1:
        return {}
    pr = prs[0]
    head = pr["head"]["sha"]
    if (
        (pr["head"]["repo"] or {}).get("full_name") != repo
        or (pr["base"]["repo"] or {}).get("full_name") != repo
        or not re.fullmatch(SHA, head)
    ):
        return {}

    # 성공한 실행만 검색하면 그 뒤에 실패하거나 취소된 실행을 놓칠 수 있다.
    runs = get(f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=1")
    if not runs["workflow_runs"]:
        return {}
    run = runs["workflow_runs"][0]
    if (
        run["path"] != ".github/workflows/ci.yml"
        or run["event"] != "pull_request"
        or run["head_sha"] != head
        or run["head_repository"]["full_name"] != repo
        or run["status"] != "completed"
        or run["conclusion"] != "success"
    ):
        return {}

    run_id, attempt = int(run["id"]), int(run["run_attempt"])
    jobs = get(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")["jobs"]
    selective_names = set(SELECTIVE_CHECKS.values())
    # 동일 회차의 선택 잡 중 비정상 결론(실패·취소·진행 중)이 섞여 있으면 재사용하지 않는다.
    for job in jobs:
        if (
            job["name"] in selective_names
            and job["run_attempt"] == attempt
            and job["conclusion"] not in ("success", "skipped")
        ):
            return {}
    passed = {
        job["name"]: job
        for job in jobs
        if job["conclusion"] == "success" and job["run_attempt"] == attempt
    }
    if not CHECKS.union({"CI plan"}) <= passed.keys():
        return {}

    # Actions의 head_sha는 PR 브랜치 끝을 가리킨다. checkout한 임시 머지 SHA는 별도다.
    checkout = successful_step(passed["CI plan"], rf"PR #{pr['number']} into {branch} at ({SHA})")
    if not checkout:
        return {}
    tested = checkout[1]
    candidate = get(f"git/commits/{tested}")
    merged = get(f"git/commits/{sha}")
    parents = [parent["sha"] for parent in candidate["parents"]]
    tree = candidate["tree"]["sha"]
    if (
        len(parents) != 2
        or parents[1] != head
        or not re.fullmatch(SHA, tree)
        or tree != merged["tree"]["sha"]
    ):
        return {}

    # Gitleaks는 최종 파일뿐 아니라 push에 포함된 각 커밋을 검사한다.
    merged_parents = [p["sha"] for p in merged["parents"]]
    if event == "workflow_dispatch":
        # 자동 머지 workflow_dispatch에는 github.event.before가 없다.
        # dev의 2-parent 머지 커밋이 PR CI가 검사한 두 부모([base, head])와 일치할 때만 재사용한다.
        same_range = parents == merged_parents and all(re.fullmatch(SHA, p) for p in parents)
    else:
        same_range = bool(re.fullmatch(SHA, before)) and parents == [before, head] == merged_parents
    image = successful_step(passed["Docker"], r"PR image ([0-9a-f]{64}) OpenAPI ([0-9a-f]{64})")
    return {
        "run_id": str(run_id),
        "attempt": str(attempt),
        "tested": tested,
        "same_range": "true" if same_range else "false",
        **{
            f"{key}_passed": "true" if name in passed else "false"
            for key, name in SELECTIVE_CHECKS.items()
        },
        "image_sha": image[1] if image else "",
        "openapi_sha": image[2] if image else "",
    }


def main():
    env = os.environ
    event = env.get("GITHUB_EVENT_NAME", "push")
    try:
        if event == "workflow_dispatch" and env.get("GITHUB_REF") != "refs/heads/dev":
            plan = {}
        else:
            plan = reuse(
                env["GITHUB_REPOSITORY"],
                env["GITHUB_REF_NAME"],
                env["GITHUB_SHA"],
                env.get("BEFORE", ""),
                event=event,
            )
    except (
        OSError,
        subprocess.SubprocessError,
        KeyError,
        TypeError,
        ValueError,
        IndexError,
    ) as exc:
        print(f"::warning::PR CI 조회 실패 ({type(exc).__name__}). 전체 검사를 실행합니다.")
        plan = {}

    if plan:
        url = (
            f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/"
            f"{plan['run_id']}/attempts/{plan['attempt']}"
        )
        summary = f"같은 트리를 검사한 [PR CI]({url}) 결과를 사용합니다."
        with open(env["GITHUB_OUTPUT"], "a") as out:
            for key, value in plan.items():
                print(f"{key}={value}", file=out)
    else:
        summary = "동일한 PR 검사 결과를 확인할 수 없어 전체 검사를 실행합니다."
    print(summary)
    with open(env["GITHUB_STEP_SUMMARY"], "a") as out:
        print(summary, file=out)


if __name__ == "__main__":
    main()
