"""GitHub와 git 기록으로 개발의 병목과 되풀이해서 고친 곳을 찾는다. 읽기만 한다.

결과가 공개되므로 사람을 알 수 있는 값은 요청하지 않고, 제목에 있는 이름은 가린다.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from statistics import median

from tools.pr_body import TEAM

KST = timezone(timedelta(hours=9))
REWORK = timedelta(days=14)
QUICK = timedelta(hours=48)
FEW = 5  # 이보다 적으면 순위를 만들거나 앞 기간과 비교하지 않는다.
ROWS = 15
BATCH = 50
SEARCH_LIMIT = 1000  # GitHub는 조건을 건 실행 목록을 이만큼만 돌려준다.

MERGE = re.compile(r"Merge pull request #(\d+) from ")
KIND = re.compile(r"(\w+)(?:\([^)]*\))?!?:")
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
PERSON = re.compile(
    r"(?<![\w/])@[A-Za-z0-9-]+|"
    + "|".join(rf"{login}|{name[0]}?{name[1:]}" for login, (name, _) in TEAM.items()),
    re.IGNORECASE,
)

# (줄 전체가 주석, 줄 끝의 주석)
HASH = re.compile(r"\s*#"), re.compile(r"\s+#\s.*")
COMMENT = {
    ".js": (re.compile(r"\s*(//|/\*|\*/|\*\s)"), re.compile(r"\s+//\s.*")),
    ".css": (re.compile(r"\s*(/\*|\*/)"), re.compile(r"\s+/\*.*\*/\s*$")),
    ".html": (re.compile(r"\s*(<!--|//|/\*|\*/)"), re.compile(r"\s+<!--.*-->\s*$")),
    ".sql": (re.compile(r"\s*--"), re.compile(r"\s+--\s.*")),
}

RUNS = (
    "{total: .total_count, runs: [.workflow_runs[] | {id, sha: .head_sha, attempt: .run_attempt, "
    "status, conclusion, created: .created_at, suite: .check_suite_node_id}]}"
)
CHECKS = """{ nodes(ids: %s) { ... on CheckSuite {
  checkRuns(first: 100, filterBy: {checkType: ALL}) {
    totalCount nodes { name startedAt completedAt conclusion }
  }
} } }"""


class ReportError(Exception):
    """자료를 다 읽지 못했다. 일부만으로 보고서를 만들지 않는다."""


def call(*command):
    result = subprocess.run(command, capture_output=True, timeout=120)
    # 줄바꿈을 바꾸면 git이 센 줄 수와 달라지므로 text=True를 쓰지 않는다.
    return result.returncode, *(
        raw.decode("utf-8", "replace") for raw in (result.stdout, result.stderr)
    )


def git(*args):
    code, out, error = call("git", "-c", "core.quotepath=off", *args)
    if code:
        raise ReportError(f"git {args[0]} 실패: {error.strip()}")
    return out


def rest(path, jq, **fields):
    options = [part for key, value in fields.items() for part in ("-f", f"{key}={value}")]
    code, out, error = call("gh", "api", "-X", "GET", path, "--jq", jq, *options)
    if code:
        raise ReportError(f"GitHub 조회 실패: {error.strip()}")
    return json.loads(out)


def graphql(query):
    code, out, error = call("gh", "api", "graphql", "-f", f"query={query}")
    body = json.loads(out) if out.startswith("{") else {}
    errors = body.get("errors", [])
    # 없는 항목 하나 때문에도 gh는 실패로 끝난다. 그때 나머지 값은 온전하고 없는 값은 null이다.
    if errors and body.get("data") and all(e.get("type") == "NOT_FOUND" for e in errors):
        return body["data"]
    if code or errors or not body.get("data"):
        raise ReportError(f"GitHub 조회 실패: {error.strip() or errors}")
    return body["data"]


def moment(text):
    return datetime.fromisoformat(text)


def chunks(items):
    return (items[at : at + BATCH] for at in range(0, len(items), BATCH))


# git 기록


def module(path):
    file = PurePosixPath(path)
    top, *rest_of = file.parts
    if file.suffix in {".md", ".lock"} or file.name.endswith(("-lock.json", "-lock.yaml")):
        return None
    if top == "app":
        return f"app/{rest_of[0]}" if len(rest_of) > 1 else "app"
    return top if top in {"deploy", "tools", ".github", "migrations"} else None


def dev_tip(repo):
    """GitHub의 dev 끝. 오래된 로컬 기록으로 최근 기간을 계산하지 않는다."""
    owner, name = repo.split("/")
    data = graphql(
        f"{{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
        '{ ref(qualifiedName: "refs/heads/dev") { target { oid } } } }'
    )
    if not data["repository"] or not data["repository"]["ref"]:
        raise ReportError(f"{repo}의 dev를 찾지 못했다.")
    tip = data["repository"]["ref"]["target"]["oid"]
    if call("git", "cat-file", "-e", f"{tip}^{{commit}}")[0]:
        raise ReportError("로컬 기록에 최신 dev가 없다. git fetch origin dev를 먼저 실행한다.")
    if git("rev-parse", "--is-shallow-repository").strip() != "false":
        raise ReportError("git 기록이 일부만 있다. git fetch --unshallow를 먼저 실행한다.")
    return tip


def history(tip):
    """dev에 들어간 순서대로 (머지된 PR, 커밋 → PR 번호, 첫 커밋 시각)."""
    log = git(
        *("log", "--first-parent", "-m", "--no-renames", "--name-only"),
        *("--format=%x1e%H%x1f%P%x1f%cI%x1f%s%x1f%b%x1f", tip),
    )
    parents = {}
    for line in git("log", "--format=%H %P", tip).splitlines():
        sha, *above = line.split()
        parents[sha] = above

    prs, owner, first = [], {}, None
    for record in reversed(log.split("\x1e")[1:]):
        sha, above, when, subject, body, files = record.split("\x1f")
        merged = moment(when)
        first = first or merged
        match = MERGE.match(subject)
        number = int(match[1]) if match and len(above.split()) > 1 else None
        # 앞에서 들어온 커밋은 이미 표시돼 있으므로 이번에 처음 들어온 커밋만 남는다.
        queue = [sha]
        while queue:
            commit = queue.pop()
            if commit not in owner:
                owner[commit] = number
                queue += parents[commit]
        if number:
            title = PERSON.sub("(이름)", body.strip().split("\n")[0].strip())
            kind = KIND.match(title)
            prs.append(
                {
                    "number": number,
                    "title": title or "(제목 없음)",
                    "kind": kind[1].lower() if kind else "",
                    "sha": sha,
                    "base": above.split()[0],
                    "merged": merged,
                    "modules": sorted(
                        {name for path in files.split("\n") if path and (name := module(path))}
                    ),
                }
            )
    return prs, owner, first


def code(line, path):
    """주석과 공백을 뺀 내용. 글자가 없는 줄(괄호만 있는 줄 등)은 빈 문자열이다."""
    whole, tail = COMMENT.get(PurePosixPath(path).suffix, HASH)
    text = "" if whole.match(line) else " ".join(tail.sub("", line).split())
    return text if re.search(r"\w", text) else ""


def changed_lines(diff):
    """지우거나 바꾼 줄을 {이전 경로: [이전 줄 번호]}로 돌려준다."""
    found, path = defaultdict(list), None
    lines = iter(diff.split("\n"))
    for line in lines:
        if line.startswith("--- "):
            path = None if line == "--- /dev/null" else line[6:].rstrip("\t")
        elif match := HUNK.match(line):
            start, old, new = int(match[1]), int(match[2] or 1), int(match[3] or 1)
            removed, added = [], []
            # 지운 줄이 "-- "로 시작하면 파일 머리와 모양이 같으므로 줄 수로 읽는다.
            while len(removed) < old or len(added) < new:
                line = next(lines)
                if line[0] == "-":
                    removed.append(line[1:])
                elif line[0] == "+":
                    added.append(line[1:])
            if path and module(path):
                kept = {code(text, path) for text in added}  # 코드는 그대로고 주석만 바뀐 줄
                found[path] += [
                    start + at
                    for at, text in enumerate(removed)
                    if (body := code(text, path)) and body not in kept
                ]
    return {path: numbers for path, numbers in found.items() if numbers}


def fixed_prs(pr, owner):
    """이 PR이 고친 줄을 마지막으로 바꾼 PR. {PR 번호: {모듈: 줄 수}}"""
    diff = git(
        *("diff", "-U0", "-w", "-M", "--no-color", "--no-ext-diff", "--no-textconv"),
        *("--src-prefix=a/", "--dst-prefix=b/", pr["base"], pr["sha"]),
    )
    found = defaultdict(Counter)
    for path, numbers in changed_lines(diff).items():
        ranges = [f"-L{number},{number}" for number in numbers]
        # -s는 작성자를 출력하지 않는다.
        blame = git("blame", "-s", "-l", "-w", "--root", *ranges, pr["base"], "--", path)
        rows = blame.split("\n")[:-1]
        if len(rows) != len(numbers):
            raise ReportError(f"git blame의 줄 수가 다르다: {path}")
        for row in rows:
            if (number := owner[row[:40]]) and number != pr["number"]:
                found[number][module(path)] += 1
    return found


def rework(prs, by_number, owner):
    """한 기간의 모듈별 수치와 되풀이한 수정 목록. quick은 머지 직후(48시간 안) 수정이다."""
    modules = defaultdict(lambda: {"merged": 0, "fix": 0, "quick": 0, "hours": []})
    links = []
    for pr in prs:
        for name in pr["modules"]:
            modules[name]["merged"] += 1
            modules[name]["fix"] += pr["kind"] == "fix"
        if pr["kind"] != "fix":
            continue
        first, quick = {}, set()
        for number, lines in fixed_prs(pr, owner).items():
            elapsed = pr["merged"] - by_number[number]["merged"]
            if elapsed > REWORK:
                continue
            link = {"fix": pr["number"], "origin": number, "lines": dict(lines)}
            links.append(link | {"quick": elapsed <= QUICK})
            if elapsed <= QUICK:
                quick |= lines.keys()
            for name in lines:
                first[name] = max(first.get(name, 0), elapsed.total_seconds() / 3600)
        for name, hours in first.items():
            modules[name]["hours"].append(hours)
            modules[name]["quick"] += name in quick
    return {
        "merged": len(prs),
        "fix": sum(pr["kind"] == "fix" for pr in prs),
        "quick": len({link["fix"] for link in links if link["quick"]}),
        "repeated": len({link["fix"] for link in links}),
        "modules": {
            name: {
                "merged": value["merged"],
                "fix": value["fix"],
                "quick": value["quick"],
                "repeated": len(value["hours"]),
                "quick_rate": value["quick"] / value["merged"],
                "median_hours": median(value["hours"]) if value["hours"] else None,
            }
            for name, value in sorted(modules.items())
        },
        "links": links,
    }


def changed_size(pr):
    """PR이 더하고 지운 줄 수. 재작업을 세는 파일만 넣는다."""
    fields = iter(git("diff", "--numstat", "-z", "-M", pr["base"], pr["sha"]).split("\0")[:-1])
    size = 0
    for field in fields:
        added, removed, path = field.split("\t", 2)
        if not path:  # 이름을 바꾼 파일은 이전 경로와 새 경로가 뒤에 따로 온다.
            next(fields)
            path = next(fields)
        if added != "-" and module(path):
            size += int(added) + int(removed)
    return size


def most_fixed(links, by_number):
    quick, fixes = defaultdict(list), defaultdict(list)
    for link in links:
        fixes[link["origin"]].append(link["fix"])
        if link["quick"]:
            quick[link["origin"]].append(link["fix"])
    ranked = sorted(quick, key=lambda n: (-len(quick[n]), -len(fixes[n]), n))
    return [
        {
            "number": number,
            "title": by_number[number]["title"],
            "quick": quick[number],
            "fixes": fixes[number],
            "changed": changed_size(by_number[number]),
        }
        for number in ranked[:5]
    ]


# CI


def ci_runs(repo, start, end):
    path = f"repos/{repo}/actions/workflows/ci.yml/runs"
    fields = {
        "event": "pull_request",
        "per_page": 100,
        "created": f"{start.isoformat()}..{end.isoformat()}",
    }
    page = rest(path, RUNS, **fields)
    total, runs = page["total"], page["runs"]
    if total >= SEARCH_LIMIT:
        if end - start < timedelta(minutes=1):
            raise ReportError("CI 실행이 너무 많아 목록을 나누어 읽지 못했다.")
        middle = start + timedelta(seconds=(end - start) // timedelta(seconds=2))
        return ci_runs(repo, start, middle) + ci_runs(repo, middle + timedelta(seconds=1), end)
    for number in range(2, math.ceil(total / 100) + 1):
        runs += rest(path, RUNS, **fields, page=number)["runs"]
    if len({run["id"] for run in runs}) != total:
        raise ReportError(f"CI 실행 {total}건 중 {len(runs)}건만 읽었다.")
    return runs


def read_jobs(suite):
    """모든 시도의 작업. 하나라도 결과나 시각을 모르면 None."""
    checks = suite and suite.get("checkRuns")
    if not checks or checks["totalCount"] != len(checks["nodes"]):
        return None
    jobs = []
    for node in checks["nodes"]:
        result = node["conclusion"]
        if result == "SKIPPED":
            continue
        timed = node["startedAt"] and node["completedAt"]
        # 시작 전에 취소한 작업에는 시각이 없다.
        if not result or not (timed or result == "CANCELLED"):
            return None
        start, end = (node[key] and moment(node[key]) for key in ("startedAt", "completedAt"))
        jobs.append({"name": node["name"], "start": start, "end": end, "result": result})
    return jobs or None


def ci_history(repo, start, end):
    runs = [run for run in ci_runs(repo, start, end) if run["status"] == "completed"]
    for part in chunks(runs):
        nodes = graphql(CHECKS % json.dumps([run["suite"] for run in part]))["nodes"]
        for run, node in zip(part, nodes, strict=True):
            run["jobs"] = read_jobs(node)
            run["created"] = moment(run["created"])
    return runs


def spread(values):
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median": median(ordered) if ordered else None,
        "p90": ordered[math.ceil(len(ordered) * 0.9) - 1] if ordered else None,
    }


def retried(runs):
    """코드가 같은 실행에서 실패한 뒤 통과한 작업과, 앞 시도를 볼 수 없는 커밋 수."""
    passed, unknown = Counter(), 0
    commits = defaultdict(list)
    for run in runs:
        commits[run["sha"]].append(run)
    for group in commits.values():
        failed, succeeded = {}, {}
        for job in (job for run in group for job in run["jobs"] or []):
            if job["result"] in {"FAILURE", "TIMED_OUT"}:
                failed[job["name"]] = min(job["end"], failed.get(job["name"], job["end"]))
            elif job["result"] == "SUCCESS":
                succeeded[job["name"]] = max(job["end"], succeeded.get(job["name"], job["end"]))
        names = [n for n, end in failed.items() if n in succeeded and succeeded[n] > end]
        passed.update(names)
        again = len(group) > 1 or group[0]["attempt"] > 1
        hidden = any(
            not run["jobs"]
            or max(Counter(job["name"] for job in run["jobs"]).values()) < run["attempt"]
            for run in group
        )
        unknown += again and hidden and not names
    return passed, unknown


def ci_summary(runs):
    totals, times, saved = [], defaultdict(list), defaultdict(list)
    executed, failed = Counter(), Counter()
    for run in runs:
        jobs = run["jobs"] or []
        for job in jobs:
            bad = job["result"] in {"FAILURE", "TIMED_OUT"}
            executed[job["name"]] += bad or job["result"] == "SUCCESS"
            failed[job["name"]] += bad
        if not jobs or run["conclusion"] != "success" or run["attempt"] != 1:
            continue
        ordered = sorted((job for job in jobs if job["end"]), key=lambda job: job["end"])
        last = ordered[-1]
        totals.append((last["end"] - run["created"]).total_seconds())
        for job in ordered:
            times[job["name"]].append((job["end"] - job["start"]).total_seconds())
        if len(ordered) > 1:
            saved[last["name"]].append((last["end"] - ordered[-2]["end"]).total_seconds())
    passed, unknown = retried(runs)
    return {
        "runs": len(runs),
        "unread": sum(run["jobs"] is None for run in runs),
        "cancelled": sum(run["conclusion"] == "cancelled" for run in runs),
        "seconds": spread(totals),
        "retry_unknown": unknown,
        "jobs": {
            name: {
                "median_seconds": median(times[name]) if times[name] else None,
                "timed": len(times[name]),
                "last": len(saved[name]),
                "saved_seconds": median(saved[name]) if saved[name] else None,
                "executed": executed[name],
                "failed": failed[name],
                "retried": passed[name],
            }
            for name in sorted(executed)
        },
    }


# PR


def add_opened(repo, prs):
    owner, name = repo.split("/")
    for part in chunks(prs):
        fields = " ".join(
            f"p{pr['number']}: pullRequest(number: {pr['number']}) {{ number createdAt mergedAt }}"
            for pr in part
        )
        data = graphql(
            f"{{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }} }}"
        )["repository"]
        for pr in part:
            found = data[f"p{pr['number']}"]
            if not found or not found["mergedAt"]:
                raise ReportError(f"PR #{pr['number']}의 시각을 읽지 못했다.")
            opened = moment(found["createdAt"])
            pr["hours"] = (moment(found["mergedAt"]) - opened).total_seconds() / 3600


def pr_summary(prs):
    groups = defaultdict(list)
    for pr in prs:
        for name in pr["modules"] or ["그 밖"]:
            groups[name].append(pr["hours"])
    return {
        "hours": spread([pr["hours"] for pr in prs]),
        "modules": {name: spread(hours) for name, hours in sorted(groups.items())},
    }


def build(repo, days, now):
    now = now.astimezone(KST).replace(microsecond=0)
    start = now.replace(hour=0, minute=0, second=0) - timedelta(days=days - 1)
    before = start - timedelta(days=days)

    tip = dev_tip(repo)
    prs, owner, first = history(tip)
    assert first  # dev_tip이 확인한 커밋에서 읽으므로 적어도 한 건이 있다.
    by_number = {pr["number"]: pr for pr in prs}
    recent = [pr for pr in prs if before <= pr["merged"] <= now]
    add_opened(repo, recent)
    runs = ci_history(repo, before, now)

    periods = {}
    for name, low, high in (("current", start, now), ("previous", before, start)):
        # 경계 시각은 이번 기간에만 넣는다.
        inside = [pr for pr in recent if low <= pr["merged"] < high or pr["merged"] == high == now]
        ran = [r for r in runs if low <= r["created"] < high or r["created"] == high == now]
        periods[name] = {
            "start": low.date().isoformat(),
            "end": (high if high == now else high - timedelta(days=1)).date().isoformat(),
            "rework": rework(inside, by_number, owner),
            "ci": ci_summary(ran),
            "prs": pr_summary(inside),
        }
    return {
        "repo": repo,
        "commit": tip,
        "days": days,
        "history_start": first.astimezone(KST).date().isoformat(),
        # 앞 기간의 일부에만 기록이 있으면 건수를 비교할 수 없다.
        "comparable": first <= before,
        **periods,
        "most_fixed": most_fixed(periods["current"]["rework"]["links"], by_number),
    }


# 출력


def duration(seconds):
    if seconds is None:
        return "-"
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds}초"
    if seconds < 3600:
        big, small, head, tail = 60, 1, "분", "초"
    elif seconds < 86400:
        big, small, head, tail = 3600, 60, "시간", "분"
    else:
        big, small, head, tail = 86400, 3600, "일", "시간"
    rest_of = seconds % big // small
    return f"{seconds // big}{head}" + (f" {rest_of}{tail}" if rest_of else "")


def hours(value):
    return duration(None if value is None else value * 3600)


def percent(part, whole):
    return f"{part / whole:.0%}" if whole else "-"


def escape(text):
    return re.sub(r"([\\`*_{}\[\]<>|~&#$])", r"\\\1", text)


def table(head, rows):
    yield "| " + " | ".join(head) + " |"
    yield "|" + " --- |" * len(head)
    for row in rows:
        yield "| " + " | ".join(map(str, row)) + " |"


def top(values):
    """값이 가장 큰 이름들. 같은 값이면 모두 돌려준다."""
    best = max(values.values(), default=0)
    return [name for name, value in values.items() if value == best and best], best


def by_quick(modules):
    """머지 직후 수정이 많은 순서. 건수가 같으면 머지된 PR 중 비율이 높은 모듈이 먼저다."""
    return sorted(modules.items(), key=lambda x: (-x[1]["quick"], -x[1]["quick_rate"], x[0]))


def worse(report):
    """앞 기간보다 크게 나빠진 항목 두 개까지. 비교할 자료가 없으면 None."""
    now, old = report["current"], report["previous"]
    compared, found = False, []

    def times(label, new, past, count, past_count, scale, least):
        nonlocal compared
        if min(count, past_count) < FEW:
            return
        compared = True
        if new >= past * 1.5 and (new - past) * scale >= least:
            text = f"{label} {duration(past * scale)} → {duration(new * scale)}"
            found.append((new / past if past else math.inf, text))

    def rates(label, part, whole, past_part, past_whole, least):
        nonlocal compared
        if min(whole, past_whole) < FEW:
            return
        compared = True
        new, past = part / whole, past_part / past_whole
        if new >= past * 1.5 and new - past >= least:
            found.append((new / past if past else math.inf, f"{label} {past:.0%} → {new:.0%}"))

    a, b = now["ci"]["seconds"], old["ci"]["seconds"]
    times("CI 전체 시간", a["median"], b["median"], a["count"], b["count"], 1, 60)
    for name, a in now["ci"]["jobs"].items():
        if b := old["ci"]["jobs"].get(name):
            label = f"CI `{name}`"
            args = a["median_seconds"], b["median_seconds"], a["timed"], b["timed"]
            times(f"{label} 시간", *args, 1, 60)
            rates(f"{label} 실패율", a["failed"], a["executed"], b["failed"], b["executed"], 0.1)
    a, b = now["prs"]["hours"], old["prs"]["hours"]
    times("PR 머지까지", a["median"], b["median"], a["count"], b["count"], 3600, 1800)
    if report["comparable"]:
        for name, a in now["rework"]["modules"].items():
            if b := old["rework"]["modules"].get(name):
                args = a["quick"], a["merged"], b["quick"], b["merged"]
                rates(f"`{name}` PR 중 머지 직후 수정", *args, 0.2)
    found.sort(key=lambda item: -item[0])
    return [text for _, text in found[:2]] if compared else None


def highlights(report):
    now = report["current"]
    work, ci = now["rework"], now["ci"]

    if work["quick"] < FEW:
        yield f"머지 직후 수정: 자료가 부족하다({work['quick']}건). 순위를 만들지 않았다."
    else:
        name, row = by_quick(work["modules"])[0]
        yield (
            f"머지된 지 48시간 안에 다시 고친 수가 가장 많은 모듈: `{name}` {row['quick']}건"
            f"(머지된 PR {row['merged']}건 중 {row['quick_rate']:.0%})"
        )

    if ci["seconds"]["count"] < FEW:
        yield f"CI에서 기다린 시간: 자료가 부족하다(성공한 첫 시도 {ci['seconds']['count']}건)."
    else:
        names, best = top({name: row["last"] for name, row in ci["jobs"].items()})
        for name in names[:2]:
            yield (
                f"CI 전체 시간을 가장 자주 결정한 작업: `{name}` "
                f"{ci['seconds']['count']}번 중 {best}번. "
                f"그때 이 작업만 줄이면 최대 {duration(ci['jobs'][name]['saved_seconds'])} 빨라진다"
                f"(중앙값, 전체 {duration(ci['seconds']['median'])})."
            )

    flaky = {name: row["retried"] for name, row in ci["jobs"].items() if row["retried"]}
    unknown = f" 다시 실행했지만 앞 결과를 볼 수 없는 커밋 {ci['retry_unknown']}건은 미확인이다."
    unknown = unknown if ci["retry_unknown"] else ""
    if not ci["runs"]:
        yield "불안정한 검사 후보: CI 실행이 없어 확인하지 못했다."
    elif flaky:
        found = ", ".join(f"`{n}` {c}건" for n, c in sorted(flaky.items(), key=lambda x: -x[1])[:3])
        yield f"불안정한 검사 후보(같은 커밋에서 실패한 뒤 통과): {found}.{unknown}"
    else:
        yield f"불안정한 검사 후보: 같은 커밋에서 실패한 뒤 통과한 작업을 찾지 못했다.{unknown}"

    changes = worse(report)
    if changes is None:
        yield "앞 기간과 비교: 자료가 부족해 비교하지 않았다."
    elif changes:
        yield f"앞 기간보다 크게 나빠진 항목: {', '.join(changes)}"
    else:
        yield "앞 기간보다 크게 나빠진 항목은 없다."


def render(report):
    now, old = report["current"], report["previous"]
    work, ci, prs = now["rework"], now["ci"], now["prs"]
    old_work, old_ci, old_prs = old["rework"], old["ci"], old["prs"]

    def link(number):
        return f"[#{number}](https://github.com/{report['repo']}/pull/{number})"

    def count(value, past):
        return f"{value} ({value - past:+d})" if report["comparable"] else value

    yield "# Hearts 개발 병목"
    yield ""
    yield (
        f"{now['start']} ~ {now['end']}, 한국 날짜 {report['days']}일. "
        f"앞 기간은 {old['start']} ~ {old['end']}이다."
    )
    if not report["comparable"]:
        yield (
            f"dev 기록이 {report['history_start']}에 시작해 앞 기간 전체를 덮지 않으므로 "
            "건수의 차이는 적지 않았다."
        )
    yield ""
    yield "## 먼저 볼 것"
    yield ""
    for line in highlights(report):
        yield f"- {line}"

    yield ""
    yield "## 되풀이해서 고친 곳"
    yield ""
    yield (
        f"머지된 PR {count(work['merged'], old_work['merged'])}건, "
        f"그중 `fix` {count(work['fix'], old_work['fix'])}건, "
        f"머지된 지 48시간 안에 다시 고친 `fix` {count(work['quick'], old_work['quick'])}건, "
        f"14일 안에 다시 고친 `fix` {count(work['repeated'], old_work['repeated'])}건."
    )
    yield ""
    enough = work["quick"] >= FEW
    # 자료가 적으면 이름 순서로 두어 순위처럼 보이지 않게 한다.
    rows = by_quick(work["modules"]) if enough else sorted(work["modules"].items())
    empty = {"merged": 0, "fix": 0, "quick": 0, "repeated": 0, "median_hours": None}
    past = old_work["modules"]
    yield from table(
        [
            *("모듈", "머지된 PR", "fix", "48시간 안에 다시 고침", "14일 안에 다시 고침"),
            *("머지된 PR 중 비율(48시간)", "수정까지 걸린 시간", "앞 기간(비율, 시간)"),
        ],
        (
            [
                f"`{name}`",
                *(count(row[key], before[key]) for key in ("merged", "fix", "quick", "repeated")),
                percent(row["quick"], row["merged"]),
                hours(row["median_hours"]),
                f"{percent(before['quick'], before['merged'])}, {hours(before['median_hours'])}",
            ]
            for name, row, before in (
                (name, row, past.get(name, empty)) for name, row in rows[:ROWS]
            )
        ),
    )
    if len(rows) > ROWS:
        yield f"\n외 모듈 {len(rows) - ROWS}개는 줄였다."
    yield ""
    if enough:
        yield (
            "머지된 지 48시간 안에 `fix`가 많이 고친 PR이다. **확인할 후보**이지 잘못한 변경이라는 "
            "뜻이 아니다. 줄을 옮기거나 함께 고친 것일 수 있고, 많이 바꾼 PR일수록 고칠 줄도 많다."
        )
        yield ""
        yield from table(
            ["PR", "제목", "바꾼 줄", "48시간 안의 fix", "14일 안의 fix", "48시간 안에 고친 PR"],
            (
                [
                    link(row["number"]),
                    escape(row["title"]),
                    row["changed"],
                    len(row["quick"]),
                    len(row["fixes"]),
                    ", ".join(map(link, row["quick"][:10]))
                    + (f" 외 {len(row['quick']) - 10}건" if len(row["quick"]) > 10 else ""),
                ]
                for row in report["most_fixed"]
            ),
        )
    else:
        yield "자료가 부족해 많이 고친 PR의 순위를 만들지 않았다."

    yield ""
    yield "## CI에서 기다린 시간"
    yield ""
    yield (
        f"실행 {ci['runs']}건(앞 기간 {old_ci['runs']}건), 취소 {ci['cancelled']}건, "
        f"작업 시각을 읽지 못한 실행 {ci['unread']}건, 다시 실행한 결과 미확인 "
        f"{ci['retry_unknown']}건."
    )
    yield (
        f"성공한 첫 시도 {ci['seconds']['count']}건의 전체 시간은 중앙값 "
        f"{duration(ci['seconds']['median'])}(앞 기간 {duration(old_ci['seconds']['median'])}), "
        f"90번째 백분위 {duration(ci['seconds']['p90'])}"
        f"(앞 기간 {duration(old_ci['seconds']['p90'])})이다."
    )
    yield ""
    enough = ci["seconds"]["count"] >= FEW
    rows = sorted(ci["jobs"].items(), key=lambda x: (-x[1]["last"] if enough else 0, x[0]))
    yield from table(
        [
            *("작업", "시간 중앙값", "앞 기간", "마지막에 끝난 횟수", "없었다면 줄었을 시간"),
            *("실패", "실패율", "앞 기간 실패율", "같은 커밋에서 다시 통과"),
        ],
        (
            [
                f"`{name}`",
                duration(row["median_seconds"]),
                duration(old_ci["jobs"].get(name, {}).get("median_seconds")),
                row["last"],
                duration(row["saved_seconds"]),
                f"{row['failed']}/{row['executed']}",
                percent(row["failed"], row["executed"]),
                percent(
                    old_ci["jobs"].get(name, row)["failed"],
                    old_ci["jobs"].get(name, {"executed": 0})["executed"],
                ),
                row["retried"],
            ]
            for name, row in rows[:ROWS]
        ),
    )

    yield ""
    yield "## PR이 머지되기까지"
    yield ""
    enough = prs["hours"]["count"] >= FEW
    rows = sorted(
        prs["modules"].items(),
        # 몇 건뿐인 모듈이 맨 위에 오지 않게 자료가 충분한 모듈을 먼저 둔다.
        key=lambda x: (x[1]["count"] < FEW, -x[1]["median"] if enough else 0, x[0]),
    )
    yield from table(
        ["모듈", "PR", "중앙값", "90번째 백분위", "앞 기간 PR", "앞 기간 중앙값"],
        (
            [
                name if name in {"전체", "그 밖"} else f"`{name}`",
                row["count"],
                hours(row["median"]),
                hours(row["p90"]),
                before["count"],
                hours(before["median"]),
            ]
            for name, row, before in (
                ("전체", prs["hours"], old_prs["hours"]),
                *(
                    (name, row, old_prs["modules"].get(name, spread([])))
                    for name, row in rows[:ROWS]
                ),
            )
        ),
    )

    yield ""
    yield "## 계산 방법과 한계"
    yield ""
    yield (
        "- 다시 고침은 머지된 지 48시간 또는 14일 안의 PR이 마지막으로 바꾼 줄을 지우거나 바꾼 "
        "`fix` PR의 수이며, 48시간 건수는 14일 건수에 들어 있다. 들여쓰기, 빈 줄, 주석, 괄호만 "
        "있는 줄과 테스트, 문서, 잠금 파일은 뺐다. 줄을 더하기만 한 수정은 찾지 못한다."
    )
    yield (
        "- 새로 만든 코드는 최근 줄이 많아 다시 고침이 높게 나온다. 특히 14일 건수는 저장소가 "
        "생긴 지 얼마 안 됐을 때 대부분의 `fix`를 포함한다. 이 수치만으로 원인을 알 수는 없다."
    )
    yield (
        "- 수정까지 걸린 시간은 14일 안에 다시 고친 `fix`마다 고친 PR 중 가장 먼저 머지된 것부터 "
        "잰 시간의 중앙값이라 48시간보다 길 수 있다. 여러 모듈을 바꾼 PR은 각 모듈에 한 번씩 센다."
    )
    yield (
        "- CI 전체 시간은 실행을 만든 때부터 마지막 작업이 끝날 때까지이며 러너를 기다린 시간을 "
        "포함한다. 줄었을 시간은 마지막 두 작업이 끝난 시각의 차이이므로 두 작업을 함께 줄이면 "
        "더 빨라질 수 있다."
    )
    yield (
        "- 실패율은 취소와 건너뜀을 뺀 작업 실행을 기준으로 한다. 같은 커밋이라도 새 실행이면 "
        "그 사이 dev가 달라졌을 수 있으므로 다시 통과한 작업은 불안정한 검사의 후보다."
    )
    yield (
        "- PR 시간은 만든 때부터 머지까지이며 초안으로 둔 시간과 밤을 포함한다. "
        "오늘은 지금까지의 기록만 있고, 사람별 수치는 만들지 않는다."
    )


def day_count(text):
    value = int(text)
    if not 1 <= value <= 90:
        raise argparse.ArgumentTypeError("1부터 90까지 쓸 수 있다.")
    return value


def repository(text):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", text):
        raise argparse.ArgumentTypeError("owner/name 모양이어야 한다.")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=day_count, default=14)
    parser.add_argument(
        "--repo",
        type=repository,
        default=os.environ.get("GITHUB_REPOSITORY", "Hearts-Team/Iris-Server"),
    )
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")  # Windows 기본 인코딩은 한글을 못 쓸 수 있다.
    try:
        report = build(args.repo, args.days, datetime.now(UTC))
        text = "\n".join(render(report))
        if args.json:
            args.json.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
    except (ReportError, OSError, subprocess.SubprocessError) as error:
        print(f"보고서를 만들지 못했다. {error}", file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
