"""PR에서 지목된 팀원만 Slack에서 부르는지 확인한다."""

import pytest

from tools.notify_mentions import message

TITLE = "<https://x/63|PR #63> feat: &lt;a&gt; &amp; b (유종건)\n"
JINHOON = "<@U0CUHJ63ZJN>"
HYUNGWANG = "<@U0CU2C73U6B>"


def pr_event(body, sender="jonggeonyu", action="opened", **extra):
    pr = {"number": 63, "title": "feat: <a> & b", "html_url": "https://x/63", "body": body}
    return {"action": action, "sender": {"login": sender}, "pull_request": pr, **extra}


def test_only_lines_that_name_a_teammate_are_sent():
    text = message(pr_event("## Summary\n\n내용\n\n- @YoonJinhoon `from`을 <주소>만 넘길까요?\n"))
    assert text == TITLE + f"• {JINHOON} `from`을 &lt;주소&gt;만 넘길까요?"


def test_comment_links_to_the_comment():
    event = {
        "action": "created",
        "sender": {"login": "YoonJinhoon"},
        "issue": {"number": 63, "title": "t", "html_url": "https://x/63"},
        "comment": {"body": "@jonggeonyu 주소만 넘겨요", "html_url": "https://x/63#c1"},
    }
    assert message(event) == "<https://x/63#c1|PR #63> t (윤진훈)\n• <@U0D058DEFUG> 주소만 넘겨요"


def test_github_markup_is_rewritten_for_slack():
    text = message(pr_event("**@kimhyungwang (runtime)** [문서](https://x/d?a=1&b=2) <!channel>"))
    link = "<https://x/d?a=1&amp;b=2|문서>"
    assert text == TITLE + f"• {HYUNGWANG} (runtime) {link} &lt;!channel&gt;"


def test_teammate_named_late_in_a_long_line_is_called():
    text = message(pr_event("가" * 400 + " @YoonJinhoon 확인"))
    assert text == TITLE + "• " + "가" * 400 + f" {JINHOON} 확인"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(pr_event("@YoonJinhoon 확인", sender="stranger"), id="팀원이 아닌 계정"),
        pytest.param(pr_event("@jonggeonyu"), id="자기 자신"),
        pytest.param(pr_event(None), id="빈 본문"),
        pytest.param(
            pr_event("a@heldeneye.com `@heldeneye` @heldeneye-bot"), id="지목이 아닌 글자"
        ),
        pytest.param(
            pr_event("@YoonJinhoon", action="edited", changes={"title": {"from": "old"}}),
            id="제목만 수정",
        ),
        pytest.param(
            pr_event(
                "@YoonJinhoon 고침", action="edited", changes={"body": {"from": "@YoonJinhoon"}}
            ),
            id="이미 부른 사람",
        ),
        pytest.param(
            pr_event("@YoonJinhoon", action="submitted", review={"body": None, "html_url": "r"}),
            id="본문 없는 리뷰",
        ),
    ],
)
def test_nobody_is_called(event):
    assert message(event) is None


def test_edit_calls_only_the_newly_named_teammate():
    before = "- @YoonJinhoon 확인"
    text = message(
        pr_event(
            before + "\n- @kimhyungwang 확인",
            action="edited",
            changes={"body": {"from": before}},
        )
    )
    assert text == TITLE + f"• {HYUNGWANG} 확인"
