"""답을 받아야 머지할 수 있는 PR에서 지목된 팀원만 Slack에서 부르는지 확인한다."""

import pytest

from tools.notify_mentions import message

HEAD = "<https://x/63|PR #63> (유종건) 답 필요:"
JINHOON = "<@U0CUHJ63ZJN>"
HYUNGWANG = "<@U0CU2C73U6B>"
ONE_WAY = "\n\n**Door:** one-way\n"
TWO_WAY = "\n\n**Door:** two-way\n"


def pr_event(body, sender="jonggeonyu", action="opened", door=ONE_WAY, **extra):
    pr = {"number": 63, "html_url": "https://x/63", "body": (body or "") + door}
    return {"action": action, "sender": {"login": sender}, "pull_request": pr, **extra}


def comment_event(door):
    return {
        "action": "created",
        "sender": {"login": "YoonJinhoon"},
        "issue": {"number": 63, "html_url": "https://x/63", "body": door},
        "comment": {"body": "@jonggeonyu 주소만 넘겨요", "html_url": "https://x/63#c1"},
    }


def edited(body, before, **extra):
    return pr_event(body, action="edited", changes={"body": {"from": before}}, **extra)


def test_only_the_line_that_names_a_teammate_is_sent():
    text = message(pr_event("## Summary\n\n내용\n\n- @YoonJinhoon `from`을 <주소>만 넘길까요?"))
    assert text == f"{HEAD} {JINHOON} `from`을 &lt;주소&gt;만 넘길까요?"


def test_each_question_gets_its_own_line():
    text = message(pr_event("- @YoonJinhoon 보낼까요?\n- @kimhyungwang 지울까요?"))
    assert text == f"{HEAD}\n• {JINHOON} 보낼까요?\n• {HYUNGWANG} 지울까요?"


def test_comment_links_to_the_comment():
    text = message(comment_event(ONE_WAY))
    assert text == "<https://x/63#c1|PR #63> (윤진훈) <@U0D058DEFUG> 주소만 넘겨요"


def test_github_markup_is_rewritten_for_slack():
    text = message(pr_event("**@kimhyungwang (runtime)** [문서](https://x/d?a=1&b=2) <!channel>"))
    link = "<https://x/d?a=1&amp;b=2|문서>"
    assert text == f"{HEAD} {HYUNGWANG} (runtime) {link} &lt;!channel&gt;"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(pr_event("@YoonJinhoon 확인", door=TWO_WAY), id="two-way 본문"),
        pytest.param(comment_event(TWO_WAY), id="two-way PR의 댓글"),
        pytest.param(
            pr_event("@YoonJinhoon 확인", door=ONE_WAY + "\n합의: 12/28 회의, 전송 허용\n"),
            id="이미 합의한 one-way",
        ),
        pytest.param(pr_event("@YoonJinhoon 확인", sender="stranger"), id="팀원이 아닌 계정"),
        pytest.param(pr_event("@jonggeonyu"), id="자기 자신"),
        pytest.param(pr_event(None), id="지목 없음"),
        pytest.param(
            pr_event("a@heldeneye.com `@heldeneye` @heldeneye-bot"), id="지목이 아닌 글자"
        ),
        pytest.param(
            pr_event("@YoonJinhoon", action="edited", changes={"title": {"from": "old"}}),
            id="제목만 수정",
        ),
        pytest.param(edited("@YoonJinhoon 고침", "@YoonJinhoon" + ONE_WAY), id="이미 부른 사람"),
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
    text = message(edited(before + "\n- @kimhyungwang 확인", before + ONE_WAY))
    assert text == f"{HEAD} {HYUNGWANG} 확인"


def test_changing_the_door_to_one_way_calls_everyone_named():
    text = message(edited("- @YoonJinhoon 확인", "- @YoonJinhoon 확인" + TWO_WAY))
    assert text == f"{HEAD} {JINHOON} 확인"
