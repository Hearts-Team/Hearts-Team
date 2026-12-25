"""작성자가 one-way로 적은 PR에서 지목된 팀원만, PR마다 한 번만 Slack에서 부르는지 확인한다."""

import json
import subprocess

import pytest

from tools import notify_mentions
from tools.notify_mentions import targets

JINHOON = "<@U0CUHJ63ZJN>"
HYUNGWANG = "<@U0CU2C73U6B>"
ONE_WAY = "\n\n**Door:** one-way\n"
TWO_WAY = "\n\n**Door:** two-way\n"


def pr_event(body, sender="jonggeonyu", action="opened", door=ONE_WAY, **extra):
    pr = {"number": 63, "html_url": "https://x/63", "body": (body or "") + door}
    return {"action": action, "sender": {"login": sender}, "pull_request": pr, **extra}


def comment_event(body, door=ONE_WAY):
    return {
        "action": "created",
        "sender": {"login": "jonggeonyu"},
        "issue": {"number": 63, "html_url": "https://x/63", "body": door},
        "comment": {"body": body, "html_url": "https://x/63#c1"},
    }


@pytest.fixture
def run(monkeypatch, tmp_path):
    """이벤트를 차례로 실행하고 Slack에 보낸 글을 돌려준다. GitHub의 ref는 집합으로 흉내 낸다."""
    refs, sent = set(), []

    def fake_run(command, **_):
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 0, "abc\n", "")
        ref = command[4]
        if ref in refs:
            return subprocess.CompletedProcess(command, 1, "", "Reference already exists")
        refs.add(ref)
        return subprocess.CompletedProcess(command, 0, "{}", "")

    monkeypatch.setattr(notify_mentions.subprocess, "run", fake_run)
    monkeypatch.setattr(notify_mentions, "send", sent.append)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")

    def execute(*events):
        for event in events:
            path = tmp_path / "event.json"
            path.write_text(json.dumps(event), encoding="utf-8")
            monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
            notify_mentions.main()
        return sent

    return execute


def test_message_is_only_the_pr_number_and_the_people():
    body = "## Summary\n\n긴 설명\n\n- @YoonJinhoon 보낼까요?\n- @kimhyungwang 지울까요? <!channel>"
    event = pr_event(body)
    text = notify_mentions.message(event, targets(event))
    assert text == f"<https://x/63|PR #63> {HYUNGWANG} {JINHOON}"


def test_a_person_is_called_once_per_pr_whatever_happens_next(run):
    named = "- @YoonJinhoon 확인"
    sent = run(
        pr_event(named, door=TWO_WAY),
        pr_event(named, action="edited"),
        pr_event(named + " 고침", action="edited"),
        pr_event(named, action="edited", door=TWO_WAY),
        pr_event(named, action="edited"),
        comment_event("@YoonJinhoon @YoonJinhoon 다시"),
        pr_event("", review={"body": "@yoonjinhoon", "html_url": "https://x/63#r1"}),
    )
    assert sent == [f"<https://x/63|PR #63> {JINHOON}"]


def test_a_newly_named_person_is_called_without_the_earlier_one(run):
    sent = run(pr_event("@YoonJinhoon"), comment_event("@YoonJinhoon @kimhyungwang"))
    assert sent[1:] == [f"<https://x/63#c1|PR #63> {HYUNGWANG}"]


def test_nothing_is_sent_when_the_call_cannot_be_recorded(run, monkeypatch):
    def broken(command, **_):
        return subprocess.CompletedProcess(command, int(command[0] == "gh"), "", "HTTP 500")

    monkeypatch.setattr(notify_mentions.subprocess, "run", broken)
    with pytest.raises(RuntimeError):
        run(pr_event("@YoonJinhoon"))
    assert run() == []


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(pr_event("@YoonJinhoon 확인", door=TWO_WAY), id="two-way 본문"),
        pytest.param(comment_event("@YoonJinhoon", TWO_WAY), id="two-way PR의 댓글"),
        pytest.param(pr_event("@YoonJinhoon 확인", sender="stranger"), id="팀원이 아닌 계정"),
        pytest.param(pr_event("@jonggeonyu"), id="자기 자신"),
        pytest.param(pr_event(None), id="지목 없음"),
        pytest.param(
            pr_event("a@heldeneye.com `@heldeneye` @heldeneye-bot"), id="지목이 아닌 글자"
        ),
        pytest.param(
            pr_event("@YoonJinhoon", action="submitted", review={"body": None, "html_url": "r"}),
            id="본문 없는 리뷰",
        ),
    ],
)
def test_nobody_is_called(event):
    assert targets(event) == []
