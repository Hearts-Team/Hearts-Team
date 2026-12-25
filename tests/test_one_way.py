"""one-way PR이 다른 팀원의 승인 없이 머지되지 않는지 확인한다. 모델은 부르지 않는다."""

import pytest

from tools.one_way import decide, rule, split, verdict


def pull(door="two-way", author="kimhyungwang"):
    return {"user": {"login": author}, "body": f"**Door:** {door}"}


def review(login, state):
    return {"user": {"login": login}, "state": state}


def judged(result):
    return lambda: (result, "이유")


def broken():
    raise RuntimeError("Bedrock 장애")


@pytest.mark.parametrize(
    ("result", "passes"), [("two-way", True), ("one-way", False), ("unknown", False)]
)
def test_model_verdict_decides_a_two_way_pr(result, passes):
    assert decide(pull(), [], [], judged(result))[0] is passes


def test_author_who_says_one_way_needs_approval_whatever_the_model_says():
    assert not decide(pull("one-way"), [], [], judged("two-way"))[0]


@pytest.mark.parametrize(
    ("reviews", "passes"),
    [
        ([review("YoonJinhoon", "APPROVED")], True),
        ([review("YoonJinhoon", "APPROVED"), review("YoonJinhoon", "COMMENTED")], True),
        ([review("YoonJinhoon", "APPROVED"), review("YoonJinhoon", "CHANGES_REQUESTED")], False),
        ([review("YoonJinhoon", "DISMISSED")], False),
        ([review("kimhyungwang", "APPROVED")], False),
        ([review("stranger", "APPROVED")], False),
        ([{"user": None, "state": "APPROVED"}], False),
    ],
)
def test_only_a_standing_approval_from_another_teammate_counts(reviews, passes):
    assert decide(pull("one-way"), reviews, [], judged("one-way"))[0] is passes


def test_model_failure_does_not_block_a_two_way_pr():
    ok, text = decide(pull(), [], [], broken)
    assert ok and "판정 못 함" in text


def test_model_failure_does_not_let_a_one_way_pr_through():
    assert not decide(pull("one-way"), [], [], broken)[0]


def test_outsider_needs_approval_without_calling_the_model():
    assert not decide(pull(author="stranger"), [], [], broken)[0]


@pytest.mark.parametrize(
    ("author", "reviews", "passes"),
    [
        ("kimhyungwang", [], False),
        ("kimhyungwang", [review("YoonJinhoon", "APPROVED")], False),
        ("kimhyungwang", [review("benjohnbill", "APPROVED")], True),
        ("benjohnbill", [], True),
    ],
)
def test_merge_rule_files_need_the_owner(author, reviews, passes):
    paths = ["app/main.py", ".github/workflows/ci.yml"]
    assert decide(pull(author=author), reviews, paths, judged("two-way"))[0] is passes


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
