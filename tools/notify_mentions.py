"""작성자가 one-way로 적은 PR에서 지목된 팀원을 Slack에서 부른다.

.github/workflows/mentions.yml이 실행한다. 나머지 요청은 tools/pr_inbox.py가 각자의 에이전트에게 보여준다.
"""

import json
import os
import re
import urllib.request

from tools.pr_body import MENTION, TEAM, lines_naming, mentioned, needs_answer

LINK = re.compile(r"\[([^\]@|]+)\]\((https?://[^\s)|]+)\)")


def message(event):
    """알릴 사람이 있으면 Slack 메시지를, 없으면 None을 돌려준다."""
    sender = event["sender"]["login"].lower()
    if sender not in TEAM:
        return None
    pr = event.get("pull_request") or event["issue"]
    if not needs_answer(pr["body"]):
        return None
    if event["action"] == "edited" and "body" not in event["changes"]:
        return None  # 제목이나 대상 브랜치만 바꿨다.
    comment = event.get("comment") or event.get("review")
    source = comment or pr
    text = source["body"] or ""
    targets = mentioned(text) - {sender}
    # 본문을 고쳤을 때는 아직 부르지 않은 사람만 부른다. 고치기 전에 two-way였다면 아무도 부르지 않았다.
    before = event.get("changes", {}).get("body", {}).get("from")
    if needs_answer(before):
        targets -= mentioned(before)
    if not targets:
        return None

    def call(match):
        login = match[1].lower()
        name, slack_id = TEAM[login]
        return f"<@{slack_id}>" if login in targets else name

    lines = [MENTION.sub(call, slack_text(line)) for line in lines_naming(text, targets)]
    head = f"<{source['html_url']}|PR #{pr['number']}> ({TEAM[sender][0]})"
    if not comment:
        head += " 답 필요:"
    return f"{head} {lines[0]}" if len(lines) == 1 else "\n• ".join([head, *lines])


def slack_text(line):
    """Slack 제어 문자를 막고, GitHub 문법 중 Slack에서 그대로 보이는 굵은 글씨와 링크를 바꾼다."""
    line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return LINK.sub(r"<\2|\1>", line.replace("**", ""))


def send(text):
    request = urllib.request.Request(
        os.environ["SLACK_WEBHOOK_URL"],
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=10).close()


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
        text = message(json.load(file))
    if text is None:
        print("Slack으로 부를 팀원이 없습니다.")
        return
    send(text)


if __name__ == "__main__":
    main()
