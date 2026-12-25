"""one-way 판정을 커밋 상태로 남기고, 머지 규칙 파일은 조진근의 승인을 요구하는지 확인한다."""

import pytest

from tools.one_way import describe, judged, owner_missing, rule, split, verdict


def pull(author="kimhyungwang"):
    return {"user": {"login": author}}


def review(login, state):
    return {"user": {"login": login}, "state": state}


def test_verdict_fits_in_a_commit_status_and_keeps_the_reason():
    assert describe("one-way", "기억을 보냄") == "one-way로 보임: 기억을 보냄"
    assert len(describe("unknown", "가" * 300)) == 140
    assert describe("two-way", "") == "two-way로 보임"


def test_a_commit_is_judged_only_once():
    assert judged([{"context": "Merge rules"}, {"context": "One-way"}])
    assert not judged([{"context": "Merge rules"}])


@pytest.mark.parametrize(
    ("author", "reviews", "blocked"),
    [
        ("kimhyungwang", [], True),
        ("kimhyungwang", [{"user": None, "state": "APPROVED"}], True),
        ("kimhyungwang", [review("YoonJinhoon", "APPROVED")], True),
        ("kimhyungwang", [review("benjohnbill", "APPROVED")], False),
        (
            "kimhyungwang",
            [review("benjohnbill", "APPROVED"), review("benjohnbill", "COMMENTED")],
            False,
        ),
        ("kimhyungwang", [review("benjohnbill", "DISMISSED")], True),
        ("benjohnbill", [], False),
    ],
)
def test_merge_rule_files_need_the_owner(author, reviews, blocked):
    paths = ["app/main.py", ".github/workflows/ci.yml"]
    assert bool(owner_missing(pull(author), reviews, paths)) is blocked


def test_other_files_do_not_need_the_owner():
    assert owner_missing(pull(), [], ["app/main.py"]) is None


def test_yes_wins_over_unknown():
    answers = {"external_transfer": {"answer": "unknown"}, "data_loss": {"answer": "yes"}}
    assert verdict(answers) == "one-way"


def test_tests_and_data_are_left_out_but_named():
    def part(path):
        return f"diff --git a/{path} b/{path}\n+x\n"

    kept, skipped = split(part("app/main.py") + part("tests/test_a.py") + part("uv.lock"))
    assert kept == part("app/main.py")
    assert skipped == ["tests/test_a.py", "uv.lock"]


def test_model_reads_the_rule_from_the_skill():
    assert "External transfer:" in rule() and "Data loss:" in rule()
