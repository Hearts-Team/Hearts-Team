"""가상 git 기록과 GitHub 응답으로 병목 보고서의 계산을 확인한다. 네트워크를 쓰지 않는다."""

import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from tools import team_report
from tools.pr_body import TEAM

NOW = datetime(2026, 3, 31, 3, tzinfo=UTC)
REPO = "team/project"
AUTHOR = "Virtual Writer"
APP = "app/runtime/flow.py"


def ago(days):
    return NOW - timedelta(days=days)


class Project:
    def __init__(self, root):
        self.root = root
        self.git("init", "-q", "-b", "dev")
        self.commit("start", ago(60), {APP: "first = 1\nsecond = 2\nthird = 3\nfourth = 4\n"})

    def git(self, *args, when=NOW):
        env = os.environ | {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": AUTHOR,
            "GIT_AUTHOR_EMAIL": "writer@example.invalid",
            "GIT_COMMITTER_NAME": AUTHOR,
            "GIT_COMMITTER_EMAIL": "writer@example.invalid",
            "GIT_AUTHOR_DATE": when.isoformat(),
            "GIT_COMMITTER_DATE": when.isoformat(),
        }
        done = subprocess.run(
            ["git", *args], cwd=self.root, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, message, when, files, moves=()):
        for old, new in moves:
            (self.root / new).parent.mkdir(parents=True, exist_ok=True)
            self.git("mv", old, new)
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, when=when)

    def merge(self, number, title, when, files, moves=()):
        self.git("checkout", "-q", "-b", f"work-{number}")
        self.commit("work", when - timedelta(hours=1), files, moves)
        self.git("checkout", "-q", "dev")
        subject = f"Merge pull request #{number} from writer/work-{number}"
        self.git("merge", "-q", "--no-ff", f"work-{number}", "-m", subject, "-m", title, when=when)

    def links(self):
        prs, owner, _ = team_report.history("dev")
        by_number = {pr["number"]: pr for pr in prs}
        return team_report.rework(prs, by_number, owner)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return Project(tmp_path)


def pairs(result):
    return {(link["fix"], link["origin"]) for link in result["links"]}


def test_fix_is_linked_to_every_recent_pr_whose_lines_it_changed(project):
    project.merge(
        1, "feat: 하나", ago(20), {APP: "first = 10\nsecond = 2\nthird = 3\nfourth = 4\n"}
    )
    project.merge(
        2, "feat(x): 둘", ago(10), {APP: "first = 10\nsecond = 20\nthird = 3\nfourth = 4\n"}
    )
    project.merge(3, "perf: 셋", ago(8), {APP: "first = 10\nsecond = 20\nthird = 30\nfourth = 4\n"})
    # 네 줄은 각각 14일 밖의 PR, 최근 PR 두 개, PR 밖의 커밋이 마지막으로 바꿨다.
    project.merge(4, "fix(x)!: 넷", ago(5), {APP: "first = 11\nsecond = 21\nfourth = 41\n"})

    result = project.links()
    assert pairs(result) == {(4, 2), (4, 3)}
    assert result["repeated"] == 1  # 두 PR을 고쳐도 수정 PR은 하나다.
    row = result["modules"]["app/runtime"]
    assert row == {
        "merged": 4,
        "fix": 1,
        "quick": 0,
        "repeated": 1,
        "quick_rate": 0,
        "median_hours": 5 * 24,
    }


def test_fourteen_days_is_the_last_moment_that_counts(project):
    project.merge(1, "feat: 하나", ago(20), {APP: "first = 10\n"})
    project.merge(2, "fix: 경계", ago(6), {APP: "first = 11\n"})
    project.merge(3, "fix: 경계 밖", ago(6) + timedelta(days=14, seconds=1), {APP: "first = 12\n"})
    assert pairs(project.links()) == {(2, 1)}


def test_fix_within_48_hours_is_counted_apart_from_14_days(project):
    old = ago(10)
    project.merge(1, "feat: 하나", old, {APP: "first = 10\nsecond = 20\n"})
    project.merge(2, "fix: 47시간", old + timedelta(hours=47), {APP: "first = 11\nsecond = 20\n"})
    project.merge(3, "fix: 49시간", old + timedelta(hours=49), {APP: "first = 11\nsecond = 21\n"})
    result = project.links()
    assert {link["fix"]: link["quick"] for link in result["links"]} == {2: True, 3: False}
    assert (result["quick"], result["repeated"]) == (1, 2)
    row = result["modules"]["app/runtime"]
    assert (row["quick"], row["repeated"], row["quick_rate"]) == (1, 2, 1 / 3)


def test_prs_are_ranked_by_quick_fixes_and_show_their_size(project):
    def core(*values):
        return {"app/core/a.py": "".join(f"v{n} = {v}\n" for n, v in enumerate(values))}

    def memory(*values):
        return {"app/memory/b.py": "".join(f"v{n} = {v}\n" for n, v in enumerate(values))}

    extra = {"tests/test_a.py": "one = 1\n" * 50, "docs/a.md": "one\n" * 50}
    move = [(APP, "app/runtime/moved.py")]
    project.merge(1, "feat: 오래 고침", ago(12), core(1, 1, 1) | extra, move)
    project.merge(2, "fix: 곧", ago(11), core(2, 1, 1))
    project.merge(3, "fix: 나중", ago(9), core(2, 2, 1))
    project.merge(4, "fix: 더 나중", ago(8), core(2, 2, 2))
    project.merge(5, "feat: 곧 고침", ago(7), memory(1, 1))
    project.merge(6, "fix: 곧", ago(6), memory(2, 1))
    project.merge(7, "fix: 곧", ago(5.5), memory(2, 2))

    prs, owner, _ = team_report.history("dev")
    by_number = {pr["number"]: pr for pr in prs}
    links = team_report.rework(prs, by_number, owner)["links"]
    ranked = team_report.most_fixed(links, by_number)
    assert [(r["number"], r["quick"], r["fixes"], r["changed"]) for r in ranked] == [
        (5, [6, 7], [6, 7], 2),
        (1, [2], [2, 3, 4], 3),
    ]


def test_modules_are_ordered_by_quick_fixes_then_rate():
    modules = {
        "app": {"quick": 5, "quick_rate": 0.1},
        "deploy": {"quick": 4, "quick_rate": 1.0},
        "tools": {"quick": 5, "quick_rate": 0.5},
    }
    assert [name for name, _ in team_report.by_quick(modules)] == ["tools", "app", "deploy"]


def test_rename_is_followed_and_move_alone_is_not_rework(project):
    body = "".join(f"value_{n} = {n}\n" for n in range(20))
    project.merge(1, "feat: 새 파일", ago(9), {"app/memory/old.py": body})
    project.merge(2, "fix: 이동", ago(8), {}, [("app/memory/old.py", "app/core/new.py")])
    assert pairs(project.links()) == set()

    changed = body.replace("value_3 = 3\n", "value_3 = 33\n")
    project.merge(
        3,
        "fix: 옮기며 수정",
        ago(7),
        {"app/web/last.py": changed},
        [("app/core/new.py", "app/web/last.py")],
    )
    result = project.links()
    assert result["links"] == [{"fix": 3, "origin": 1, "lines": {"app/core": 1}, "quick": True}]


def test_blank_comment_and_indent_changes_are_not_rework(project):
    project.merge(
        1, "feat: 하나", ago(9), {APP: "# 설명\n\nrun(1)\nkeep = 1  # 이유\ndef go():\n    pass\n"}
    )
    project.merge(
        2,
        "fix: 글만",
        ago(8),
        {APP: "# 다른 설명\nif ready:\n    run(1)\nkeep = 1  # 새 이유\ndef go():\n    pass\n"},
    )
    assert pairs(project.links()) == set()


def test_only_removed_product_lines_of_fix_prs_count(project):
    files = {
        APP: "first = 10\n",
        "tests/test_flow.py": "one = 1\n",
        "docs/flow.md": "one\n",
        "uv.lock": "one\n",
        "app/web/icon.bin": b"\0\1\2",
        "deploy/run.sql": "-- old\nselect 1;\n",
    }
    project.merge(1, "feat: 하나", ago(9), files)
    changed = {
        "app/runtime/new.py": "new = 1\n",
        APP: "first = 10\nadded = 1\n",
        "tests/test_flow.py": "one = 2\n",
        "docs/flow.md": "two\n",
        "uv.lock": "two\n",
        "app/web/icon.bin": b"\0\1\3",
        "deploy/run.sql": "-- new\nselect 1;\n",
    }
    project.merge(2, "fix: 줄을 더함", ago(8), changed)
    project.merge(3, "feat: 수정이 아닌 PR", ago(7), {APP: "first = 12\n"})
    result = project.links()
    assert pairs(result) == set()
    assert set(result["modules"]) == {"app/runtime", "app/web", "deploy"}


def test_commit_belongs_to_the_pr_that_brought_it_even_after_syncing_dev(project):
    project.git("checkout", "-q", "-b", "work-1")
    project.commit("work", ago(12), {"app/a.py": "a = 1\n"})
    project.git("checkout", "-q", "dev")
    project.merge(2, "feat: 먼저 머지", ago(11), {"app/b.py": "b = 1\n"})
    project.git("checkout", "-q", "work-1")
    project.git("merge", "-q", "--no-ff", "dev", "-m", "sync", when=ago(10))
    project.git("checkout", "-q", "dev")
    subject = "Merge pull request #1 from writer/work-1"
    project.git("merge", "-q", "--no-ff", "work-1", "-m", subject, "-m", "feat: 나중", when=ago(9))
    project.merge(3, "fix: 둘 다", ago(8), {"app/a.py": "a = 2\n", "app/b.py": "b = 2\n"})
    result = project.links()
    assert pairs(result) == {(3, 1), (3, 2)}
    assert result["modules"]["app"]["median_hours"] == 3 * 24  # 먼저 머지된 PR부터 잰다.


# CI


def check(name, start, end, result="SUCCESS"):
    def at(seconds):
        return None if seconds is None else (ago(1) + timedelta(seconds=seconds)).isoformat()

    return {"name": name, "startedAt": at(start), "completedAt": at(end), "conclusion": result}


def run(number, checks, conclusion="success", sha=None, attempt=1, total=None):
    suite = {"checkRuns": {"totalCount": total or len(checks), "nodes": checks}}
    return {
        "id": number,
        "sha": sha or f"sha-{number}",
        "attempt": attempt,
        "status": "completed",
        "conclusion": conclusion,
        "created": ago(1),
        "suite": f"suite-{number}",
        "node": suite,
        "jobs": team_report.read_jobs(suite),
    }


def test_critical_job_and_time_it_would_save():
    skipped = check("Deploy", 900, 900, "SKIPPED")
    summary = team_report.ci_summary(
        [
            run(1, [check("check", 10, 100), check("Docker", 10, 160), skipped]),
            run(2, [check("check", 10, 100), check("Docker", 10, 200)]),
            run(3, [check("check", 10, 230), check("Docker", 10, 200)]),
            # 다시 실행했거나 실패한 실행은 기다린 시간에 넣지 않는다.
            run(4, [check("check", 10, 5000)], attempt=2),
            run(5, [check("check", 10, 5000, "FAILURE")], "failure"),
        ]
    )
    assert summary["seconds"] == {"count": 3, "median": 200, "p90": 230}
    docker, tests = summary["jobs"]["Docker"], summary["jobs"]["check"]
    assert (docker["last"], docker["saved_seconds"], docker["median_seconds"]) == (2, 80, 190)
    assert (tests["last"], tests["saved_seconds"]) == (1, 30)
    assert "Deploy" not in summary["jobs"]


def test_retry_cancel_and_unknown_are_kept_apart():
    failed, passed = check("check", 10, 50, "FAILURE"), check("check", 60, 100)
    summary = team_report.ci_summary(
        [
            run(1, [failed, passed], attempt=2),
            run(2, [failed], "failure", sha="same"),
            run(3, [passed], sha="same"),
            run(4, [passed], attempt=2),  # 앞 시도가 보이지 않는다.
            run(5, [failed], "failure"),  # 다시 실행하지 않았다.
            run(6, [check("check", None, None, "CANCELLED")], "cancelled"),
            run(7, [passed], total=3),  # 작업의 일부만 읽었다.
            # 통과한 뒤 실패한 것은 다시 통과한 것이 아니다.
            run(8, [check("check", 60, 99, "FAILURE"), check("check", 10, 50)], "failure", None, 2),
        ]
    )
    job = summary["jobs"]["check"]
    assert (job["retried"], job["failed"], job["executed"]) == (2, 4, 8)
    assert (summary["retry_unknown"], summary["cancelled"], summary["unread"]) == (1, 1, 1)


def test_run_list_is_split_by_time_and_refuses_partial_pages(monkeypatch):
    created = [ago(3) + timedelta(minutes=n) for n in range(1500)]

    def rest(path, jq, **fields):
        low, high = map(datetime.fromisoformat, fields["created"].split(".."))
        found = [{"id": n} for n, when in enumerate(created) if low <= when <= high]
        at = (fields.get("page", 1) - 1) * 100
        return {"total": len(found), "runs": found[:1000][at : at + 100]}

    monkeypatch.setattr(team_report, "rest", rest)
    assert len(team_report.ci_runs(REPO, ago(4), NOW)) == 1500

    monkeypatch.setattr(team_report, "rest", lambda *_, **__: {"total": 3, "runs": [{"id": 1}]})
    with pytest.raises(team_report.ReportError):
        team_report.ci_runs(REPO, ago(4), NOW)


# 전체 보고서


def fake_github(monkeypatch, project, runs):
    """git은 실제로, gh는 가상 응답으로 실행한다. 보낸 gh 명령을 돌려준다."""
    real, sent = team_report.call, []

    def call(*command):
        if command[0] != "gh":
            return real(*command)
        sent.append(" ".join(command))
        if "graphql" not in command:
            created = next(part for part in command if part.startswith("created="))[8:]
            low, high = map(datetime.fromisoformat, created.split(".."))
            fields = ("id", "sha", "attempt", "status", "conclusion", "created", "suite")
            page = [{key: r[key] for key in fields} for r in runs if low <= r["created"] <= high]
            return 0, json.dumps({"total": len(page), "runs": page}, default=str), ""
        query = command[-1]
        if "refs/heads/dev" in query:
            data = {"repository": {"ref": {"target": {"oid": project.git("rev-parse", "dev")}}}}
        elif "CheckSuite" in query:
            nodes = {r["suite"]: r["node"] for r in runs}
            data = {"nodes": [nodes[suite] for suite in re.findall(r"suite-\d+", query)]}
        else:
            data = {
                "repository": {
                    f"p{number}": {
                        "number": int(number),
                        "createdAt": ago(20).isoformat(),
                        "mergedAt": (ago(20) + timedelta(hours=int(number))).isoformat(),
                    }
                    for number in re.findall(r"p(\d+):", query)
                }
            }
        return 0, json.dumps({"data": data}), ""

    monkeypatch.setattr(team_report, "call", call)
    return sent


def text_of(report):
    return "\n".join(team_report.render(report))


def test_small_sample_makes_no_ranking(project, monkeypatch):
    project.merge(1, "feat: 하나", ago(9), {APP: "first = 10\n"})
    project.merge(2, "fix: 둘", ago(8), {APP: "first = 11\n"})
    fake_github(monkeypatch, project, [run(1, [check("check", 1, 2), check("Docker", 1, 9)])])
    report = team_report.build(REPO, 14, NOW)
    text = text_of(report)
    first = text.split("## 먼저 볼 것")[1].split("## ")[0]
    assert report["current"]["rework"]["repeated"] == 1
    assert "가장 많은 모듈" not in text and "가장 자주 결정한" not in text
    assert first.count("자료가 부족") == 3
    assert "확인할 후보" not in text


def test_report_ranks_escapes_titles_and_never_shows_people(project, monkeypatch, tmp_path, capsys):
    login, (name, _) = next(iter(TEAM.items()))
    project.merge(1, f"feat: a | <b> [c]({name} @{login}) {name[1:]}", ago(10), {APP: "n = 0\n"})
    for number in range(2, 8):
        project.merge(number, "fix: 다시", ago(10 - number), {APP: f"n = {number}\n"})
    runs = [run(n, [check("check", 1, 60), check("Docker", 1, 90)]) for n in range(5)]
    sent = fake_github(monkeypatch, project, runs)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(team_report, "datetime", Clock)
    saved = tmp_path.parent / f"{tmp_path.name}.json"
    assert team_report.main(["--repo", REPO, "--json", str(saved)]) == 0
    text = capsys.readouterr().out
    assert "수가 가장 많은 모듈: `app/runtime` 6건(머지된 PR 7건 중 86%)" in text
    assert "`Docker` 5번 중 5번. 그때 이 작업만 줄이면 최대 30초" in text
    assert r"feat: a \| \<b\> \[c\]((이름) (이름)) (이름)" in text
    everything = text + saved.read_text(encoding="utf-8")
    for person in (login, name, name[1:], AUTHOR, "writer"):
        assert person not in everything
    assert json.loads(saved.read_text(encoding="utf-8"))["current"]["rework"]["repeated"] == 6
    assert not re.search(r"author|login|actor|user", " ".join(sent), re.IGNORECASE)


def test_github_failure_prints_no_report(project, monkeypatch, capsys):
    real = team_report.call
    monkeypatch.setattr(
        team_report, "call", lambda *c: (1, "", "HTTP 502") if c[0] == "gh" else real(*c)
    )
    assert team_report.main(["--repo", REPO]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "HTTP 502" in output.err


def test_only_a_missing_node_is_unknown_and_other_errors_stop(monkeypatch):
    def answer(kind):
        body = {"data": {"nodes": [None]}, "errors": [{"type": kind}]}
        monkeypatch.setattr(team_report, "call", lambda *_: (1, json.dumps(body), "error"))

    answer("NOT_FOUND")
    assert team_report.graphql("query") == {"nodes": [None]}
    assert team_report.read_jobs(None) is None
    answer("RATE_LIMITED")
    with pytest.raises(team_report.ReportError):
        team_report.graphql("query")


def test_local_history_older_than_github_is_refused(project, monkeypatch):
    missing = {"repository": {"ref": {"target": {"oid": "1" * 40}}}}
    monkeypatch.setattr(team_report, "graphql", lambda _: missing)
    with pytest.raises(team_report.ReportError):
        team_report.dev_tip(REPO)


def test_default_repo_and_env_precedence_and_validation(monkeypatch, capsys):
    seen = []

    def fake_build(repo, days, now):
        seen.append((repo, days))
        return {"repo": repo}

    monkeypatch.setattr(team_report, "build", fake_build)
    monkeypatch.setattr(
        team_report, "render", lambda report: [f"https://github.com/{report['repo']}/pull/1"]
    )

    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert team_report.main([]) == 0
    assert seen[-1] == ("Hearts-Team/Iris-Server", 14)
    assert "https://github.com/Hearts-Team/Iris-Server/pull/1" in capsys.readouterr().out

    monkeypatch.setenv("GITHUB_REPOSITORY", "custom-org/custom-repo")
    assert team_report.main([]) == 0
    assert seen[-1] == ("custom-org/custom-repo", 14)
    assert "https://github.com/custom-org/custom-repo/pull/1" in capsys.readouterr().out

    assert team_report.main(["--repo", "explicit/repo"]) == 0
    assert seen[-1] == ("explicit/repo", 14)
    assert "https://github.com/explicit/repo/pull/1" in capsys.readouterr().out

    before_count = len(seen)
    for bad in ("Hearts-Team", "a/b/c", ""):
        with pytest.raises(SystemExit) as exc:
            team_report.main(["--repo", bad])
        assert exc.value.code == 2
        assert "owner/name 모양이어야 한다." in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_REPOSITORY", "")
    with pytest.raises(SystemExit) as exc:
        team_report.main([])
    assert exc.value.code == 2
    assert "owner/name 모양이어야 한다." in capsys.readouterr().err
    assert len(seen) == before_count
