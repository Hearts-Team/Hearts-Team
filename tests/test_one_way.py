"""one-way PR을 Slack으로 한 번만 알리고, 머지 규칙 파일은 조진근의 승인을 요구하는지 확인한다."""

import pytest

from tools.one_way import notice, owner_missing, rule, split, verdict

HEAD = "<https://x/79|PR #79> (김현광) <@U0CU2C73U6B>"


def pull(door="two-way", author="kimhyungwang", text="", labels=()):
    return {
        "number": 79,
        "html_url": "https://x/79",
        "user": {"login": author},
        "body": f"{text}\n\n**Door:** {door}",
        "labels": [{"name": name} for name in labels],
    }


def review(login, state):
    return {"user": {"login": login}, "state": state}


def judged(result):
    return lambda: (result, "기억을 <OpenAI>로 보냄")


def not_called():
    raise AssertionError("모델을 부르면 안 된다")


def test_two_way_pr_that_looks_one_way_calls_the_author_with_the_reason():
    text = notice(pull(), judged("one-way"))
    assert text == f"{HEAD} one-way로 보임: 기억을 &lt;OpenAI&gt;로 보냄"


def test_named_teammates_are_called_too():
    text = notice(pull(text="@YoonJinhoon @kimhyungwang 확인"), judged("one-way"))
    assert text.startswith(f"{HEAD} <@U0CUHJ63ZJN> one-way로 보임")


def test_unknown_is_announced_but_two_way_is_not():
    assert "알 수 없음" in notice(pull(), judged("unknown"))
    assert notice(pull(), judged("two-way")) is None


def test_declared_one_way_is_announced_here_only_when_nobody_is_named():
    assert notice(pull("one-way", text="@YoonJinhoon 보낼까요?"), not_called) is None
    assert notice(pull("one-way"), not_called) == f"{HEAD} one-way인데 지목된 팀원이 없음"


@pytest.mark.parametrize("pr", [pull(labels=["one-way"]), pull(author="stranger")])
def test_announced_prs_and_outsiders_do_not_reach_the_model(pr):
    assert notice(pr, not_called) is None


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
    assert bool(owner_missing(pull(author=author), reviews, paths)) is blocked


def test_other_files_do_not_need_the_owner():
    assert owner_missing(pull("one-way"), [], ["app/main.py"]) is None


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
