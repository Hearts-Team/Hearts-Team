"""PR 본문에서 Door, 지목된 팀원, 서버 DB 적용 여부를 읽는 규칙을 확인한다."""

import json
import subprocess

import pytest

from tools.pr_body import applied, door, main, mentioned, needs_answer


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("**Door:** one-way", "one-way"),
        ("**Door** — Two-way  \n**Blast Radius** — Runtime", "two-way"),
        ("- **Door:** `two-way`\r\n", "two-way"),
        ("**Door:** <one-way or two-way>", None),
        ("**Door:** one-way or two-way", None),
        ("```markdown\n**Door:** one-way\n```\n\n**Door:** two-way", "two-way"),
        ("one-way 문은 되돌릴 수 없습니다.", None),
        (None, None),
    ],
)
def test_door(body, expected):
    assert door(body) == expected


def test_written_agreement_does_not_silence_a_one_way_pr():
    assert needs_answer("**Door:** one-way\n\n합의: 12/28 회의, 기억의 OpenAI 전송 허용")


def test_names_inside_a_code_block_are_examples():
    assert mentioned("```\n@YoonJinhoon 예시\n```\n@heldeneye 확인") == {"heldeneye"}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("**서버 DB:** 0005_a 적용함", {"0005_a"}),
        ("- **서버 DB:** `0005_a`, `0006_b` 적용함.\r\n", {"0005_a", "0006_b"}),
        ("**서버 DB:** 0005_a 적용함 예정", set()),
        ("**서버 DB:** 0005_a 적용 전", set()),
        ("```\n**서버 DB:** 0005_a 적용함\n```", set()),
        (None, set()),
    ],
)
def test_applied(body, expected):
    assert applied(body) == expected


@pytest.fixture
def check(monkeypatch, tmp_path):
    """GitHub처럼 base를 첫 부모로 둔 머지 커밋에서 검사한다."""

    def git(*args):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)

    def commit(name):
        path = tmp_path / "migrations" / "versions" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
        git("add", ".")
        git("commit", "-m", name)

    git("init", "-b", "dev")
    commit("0001_old.py")
    git("checkout", "-b", "pr")
    commit("0003_new.py")
    git("checkout", "dev")
    commit("0002_other.py")
    git("merge", "--no-ff", "pr", "-m", "merge")
    monkeypatch.chdir(tmp_path)

    def run(body, base="dev"):
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"pull_request": {"body": body, "base": {"ref": base}}}))
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        main()

    return run


def test_new_migration_needs_the_server_first(check):
    with pytest.raises(SystemExit) as failed:
        check("**Door:** two-way")
    # 먼저 머지된 다른 PR의 마이그레이션은 요구하지 않는다.
    assert "0003_new 적용함" in failed.value.code
    check("**Door:** two-way\n\n**서버 DB:** 0003_new 적용함")
    # 서버에 배포하는 브랜치는 dev뿐이다.
    check("**Door:** two-way", base="main")
