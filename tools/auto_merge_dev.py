"""기본 브랜치에서 같은 저장소의 본인 PR만 검사하고, 머지한 커밋의 배포를 요청한다."""

import json
import os
import re
import subprocess
import time

from tools.ci_reuse import CHECKS, SELECTIVE_CHECKS, SHA, successful_step
from tools.pr_body import door

REPO = "Hearts-Team/Hearts-Team"
AUTHOR_ID = 164273330  # kimhyungwang. 워크플로를 실행하거나 재시도한 사람이 아니라 PR 작성자.
PR_QUERY = """
query($number: Int!) {
  repository(owner: "Hearts-Team", name: "Hearts-Team") {
    pullRequest(number: $number) {
      state isDraft body baseRefName baseRefOid headRefOid headRefName
      author { ... on User { databaseId } }
      headRepository { nameWithOwner }
      mergeStateStatus reviewDecision
      reviewRequests(first: 1) { totalCount }
      latestOpinionatedReviews(first: 100) { pageInfo { hasNextPage } nodes { state } }
      reviewThreads(first: 100) { pageInfo { hasNextPage } nodes { isResolved } }
      commits(last: 1) { nodes { commit {
        oid statusCheckRollup { state }
        status { context(name: "One-way") { state description } }
      } } }
    }
  }
}
"""


def api(path, *args):
    endpoint = path if path == "graphql" else f"repos/{REPO}/{path}"
    result = subprocess.run(
        ["gh", "api", endpoint, *args], check=True, stdout=subprocess.PIPE, text=True, timeout=30
    )
    return json.loads(result.stdout) if result.stdout.strip() else None


def _latest_jobs(request, source, filename):
    """같은 head의 최신 실행과 회차의 잡 목록을 반환한다. 먼저 끝난 이전 실행은 머지 근거가 될 수 없다."""
    path = f"actions/workflows/{filename}/runs?event=pull_request&head_sha={source['head_sha']}"
    runs = request(f"{path}&per_page=1")["workflow_runs"]
    if not runs:
        return None
    run = runs[0]
    if (
        run["path"] != f".github/workflows/{filename}"
        or run["head_sha"] != source["head_sha"]
        or run["head_branch"] != source["head_branch"]
        or run["head_repository"]["full_name"] != REPO
        or run["event"] != "pull_request"
        or run["status"] != "completed"
        or run["conclusion"] != "success"
        or (
            run["path"] == source["path"]
            and (run["id"], run["run_attempt"]) != (source["id"], source["run_attempt"])
        )
    ):
        return None
    attempt = run["run_attempt"]
    jobs = request(f"actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")["jobs"]
    return attempt, jobs


def passed_jobs(request, source, filename):
    """같은 head의 최신 실행과 회차에서 성공한 잡만 돌려준다."""
    latest = _latest_jobs(request, source, filename)
    if not latest:
        return {}
    attempt, jobs = latest
    return {
        job["name"]: job
        for job in jobs
        if job["run_attempt"] == attempt and job["conclusion"] == "success"
    }


def decision(pr, source, base):
    """머지 여부와 비동기 상태 갱신을 조금 더 기다릴 경우를 구분한다."""
    if (
        not pr
        or (pr["author"] or {}).get("databaseId") != AUTHOR_ID
        or (pr["headRepository"] or {}).get("nameWithOwner") != REPO
        or pr["state"] != "OPEN"
        or pr["isDraft"]
        or pr["baseRefName"] != "dev"
        or pr["baseRefOid"] != base
        or pr["headRefName"] != source["head_branch"]
        or pr["headRefOid"] != source["head_sha"]
        or door(pr["body"]) != "two-way"
    ):
        return "skip"
    reviews, threads = pr["latestOpinionatedReviews"], pr["reviewThreads"]
    if (
        pr["reviewDecision"] not in (None, "APPROVED")
        or pr["reviewRequests"]["totalCount"] != 0
        or any(page["pageInfo"]["hasNextPage"] for page in (reviews, threads))
        or any(r["state"] == "CHANGES_REQUESTED" for r in reviews["nodes"])
        or any(not t["isResolved"] for t in threads["nodes"])
    ):
        return "manual"
    commit = pr["commits"]["nodes"][0]["commit"]
    if commit["oid"] != source["head_sha"]:
        return "skip"
    # One-way는 판정이 불명확하거나 one-way여도 성공 상태를 남긴다.
    verdict = (commit["status"] or {}).get("context")
    if verdict and (verdict["state"] != "SUCCESS" or verdict["description"] != "two-way로 보임"):
        return "manual"
    if not verdict or pr["mergeStateStatus"] == "UNKNOWN":
        return "wait"
    state = (commit["statusCheckRollup"] or {}).get("state")
    if state in (None, "PENDING", "EXPECTED"):
        return "wait"
    return "merge" if state == "SUCCESS" and pr["mergeStateStatus"] == "CLEAN" else "manual"


def checked_pr(source, request):
    # workflow_run.pull_requests는 비어 있을 수 있어 CI plan이 검사한 PR과 부모를 대조한다.
    latest = _latest_jobs(request, source, "ci.yml")
    if not latest:
        return
    attempt, raw_jobs = latest
    same_attempt = {job["name"]: job for job in raw_jobs if job["run_attempt"] == attempt}
    passed = {name: job for name, job in same_attempt.items() if job["conclusion"] == "success"}
    if not CHECKS.union({"CI plan"}) <= passed.keys():
        return
    # 선택 잡은 모두 같은 회차에 존재하며 success 또는 skipped여야 한다(분할 전 PR·부분 재실행·실패 차단).
    for name in SELECTIVE_CHECKS.values():
        job = same_attempt.get(name)
        if not job or job["conclusion"] not in ("success", "skipped"):
            return
    proof = successful_step(passed["CI plan"], rf"PR #([1-9][0-9]*) into dev at ({SHA})")
    if not proof:
        return
    number, tested = proof.groups()
    head = source["head_sha"]
    body = passed_jobs(request, source, "pr-body.yml")
    if "Door" not in body or not successful_step(body["Door"], rf"PR #{number} into dev at {head}"):
        return
    parents = request(f"git/commits/{tested}")["parents"]
    if len(parents) != 2 or parents[1]["sha"] != head:
        return
    return number, parents[0]["sha"]


def auto_merge(source, request=api):
    head = source["head_sha"]
    if (
        source["path"] not in (".github/workflows/ci.yml", ".github/workflows/pr-body.yml")
        or source["event"] != "pull_request"
        or source["conclusion"] != "success"
        or source["head_repository"]["full_name"] != REPO
        or not re.fullmatch(SHA, head)
    ):
        return
    checked = checked_pr(source, request)
    if not checked:
        print("같은 버전의 Backend CI와 Door 성공을 확인하지 못했습니다.")
        return
    number, base = checked

    def current_decision():
        data = request("graphql", "-f", f"query={PR_QUERY}", "-F", f"number={number}")
        return decision(data["data"]["repository"]["pullRequest"], source, base)

    result = current_decision()
    if result == "wait":
        # One-way 작업 자체의 제한은 10분이다. 두 워크플로의 완료 순서는 보장되지 않는다.
        for _ in range(44):
            time.sleep(15)
            result = current_decision()
            if result != "wait":
                break
        if result == "merge":
            if checked_pr(source, request) != checked:
                print("기다리는 동안 검사 결과가 변경됐습니다.")
                return
            result = current_decision()
    if result != "merge":
        print(f"PR #{number}: 자동 머지 보류 ({result})")
        return

    # head 변경은 GitHub가 거절하고 dev 최신화와 필수 검사는 저장소 규칙이 강제한다.
    merged = request(
        f"pulls/{number}/merge", "-X", "PUT", "-f", f"sha={head}", "-f", "merge_method=merge"
    )
    if not merged["merged"] or not re.fullmatch(SHA, merged["sha"]):
        raise RuntimeError("머지 결과를 확인하지 못해 배포를 요청하지 않습니다.")
    sha = merged["sha"]
    print(f"PR #{number}: {sha} 머지 완료. Backend CI 배포 요청 시작.", flush=True)
    # GITHUB_TOKEN으로 머지한 push는 다른 워크플로를 시작하지 않는다.
    request(
        "actions/workflows/ci.yml/dispatches",
        "-X",
        "POST",
        "-f",
        "ref=dev",
        "-f",
        f"inputs[auto_merge_sha]={sha}",
    )
    print("Backend CI에 배포를 요청했습니다. 배포 완료 여부는 해당 실행을 확인하세요.")


if __name__ == "__main__":
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event:
        auto_merge(json.load(event)["workflow_run"])
