"""명시적으로 받은 PR 정보와 로컬 커밋 범위에서 수치만 추린다."""

import os
import re
import subprocess
from collections import Counter

from tools.ci_reuse import SHA
from tools.work_log.inputs import (
    _REQUIRED_CHECKS,
    _SELECTIVE_CHECKS,
    _check_state,
    _object,
    _required,
    _selective_state,
    pull_request,
)

_DEPENDENCIES = {
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
    "package.json",
    "package-lock.json",
}


def _rows(source: dict, name: str) -> list[dict]:
    rows = source[name]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("invalid_pr_data")
    return rows


def _files(source: dict, counters: dict) -> None:
    paths = set()
    modules = set()
    dependencies = 0
    for row in _rows(source, "files"):
        path = row.get("path")
        if not isinstance(path, str) or not path or "\0" in path or path in paths:
            raise ValueError("invalid_file")
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("invalid_file")
        paths.add(path)
        if len(parts) > 2 and parts[0] == "app":
            modules.add(parts[1])
        dependencies += parts[-1] in _DEPENDENCIES
    if len(paths) > source["changedFiles"]:
        raise ValueError("invalid_files")
    if len(paths) == source["changedFiles"]:
        counters.update(touched_modules=len(modules), dependency_changes=dependencies)


def _attempts(source: dict, ci: str, counters: dict) -> None:
    # 일반 PR 조회 결과에는 시도 번호가 없다. 최종 통과만으로 첫 시도 통과를 추정하지 않는다.
    attempts = {}
    first_failed = incomplete = False
    for check in source.get("statusCheckRollup") or ():
        workflow, name = check.get("workflowName"), check.get("name")
        if not isinstance(workflow, str) or not isinstance(name, str):
            continue
        key = workflow, name
        if key not in _REQUIRED_CHECKS and key not in _SELECTIVE_CHECKS:
            continue
        if "runAttempt" not in check:
            incomplete = True
            continue
        attempt = _required(check["runAttempt"], 1)
        attempts[key] = max(attempt, attempts.get(key, 0))
        state = _check_state(check) if key in _REQUIRED_CHECKS else _selective_state(check)
        if attempt == 1 and state == "fail":
            first_failed = True
    if first_failed:
        counters.update(first_pass=0, observed_prs=1)
    if not incomplete and _REQUIRED_CHECKS <= attempts.keys():
        reruns = sum(
            max(n for (w, _), n in attempts.items() if w == workflow) - 1
            for workflow in {w for w, _ in attempts}
        )
        counters["reruns"] = _required(reruns)
        if not reruns and ci == "pass":
            counters.update(first_pass=1, observed_prs=1)


def pr(source: dict, head: str) -> dict:
    event = pull_request(source)
    if event["head"] != head:
        raise ValueError("head_mismatch")
    counters = {}
    if "files" in source:
        _files(source, counters)
    if "commits" in source:
        commits = set()
        for row in _rows(source, "commits"):
            oid = row.get("oid")
            if not isinstance(oid, str) or not re.fullmatch(SHA, oid):
                raise ValueError("invalid_commit")
            commits.add(oid)
        if head in commits:
            counters["commits"] = len(commits)
    if "reviews" in source:
        states = Counter()
        for row in _rows(source, "reviews"):
            state = row.get("state")
            if state not in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"):
                raise ValueError("invalid_review")
            states[state] += 1
        counters.update(
            review_changes=states["CHANGES_REQUESTED"], review_approvals=states["APPROVED"]
        )
    if "churn" in source:
        churn = _object(source["churn"])
        if churn.keys() != {"repeated_files"}:
            raise ValueError("invalid_churn")
        counters["repeated_files"] = _required(churn["repeated_files"])
    _attempts(source, event["ci"], counters)
    event["signals"] = {"roles": {}, "stages": {}, "counters": counters}
    return event


def _git(*args: str) -> bytes:
    # 부분 복제에서도 빠진 객체를 외부에서 가져오지 않는다.
    try:
        return subprocess.run(
            ["git", "--no-pager", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError("invalid_git_range") from None


def git_churn(base: str, head: str) -> dict:
    """두 커밋 사이 여러 커밋에서 바뀐 경로를 센다. 병합은 모든 부모와 다른 경로만 센다."""
    if not all(isinstance(sha, str) and re.fullmatch(SHA, sha) for sha in (base, head)):
        raise ValueError("invalid_git_range")
    for sha in (base, head):
        if _git("cat-file", "-t", sha) != b"commit\n":
            raise ValueError("invalid_git_range")
    _git("merge-base", "--is-ancestor", base, head)
    names = _git(
        "log",
        "--format=",
        "--no-show-signature",
        "--no-notes",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--diff-merges=combined",
        f"{base}..{head}",
        "--",
    )
    counts = Counter(path for path in names.split(b"\0") if path)
    return {"repeated_files": sum(n > 1 for n in counts.values())}
