"""PR 글에서 @로 지목된 팀원을 Slack에서 부른다. .github/workflows/mentions.yml이 실행한다."""

import json
import os
import re
import urllib.request

# GitHub 로그인 → (이름, Slack 사용자 ID). 여기 없는 계정이 쓴 글은 알리지 않는다.
TEAM = {
    "heldeneye": ("안도현", "U0CU2C6P1C7"),
    "yoonjinhoon": ("윤진훈", "U0CUHJ63ZJN"),
    "benjohnbill": ("조진근", "U0CVC4N55RN"),
    "jonggeonyu": ("유종건", "U0D058DEFUG"),
    "kimhyungwang": ("김현광", "U0CU2C73U6B"),
}
MENTION = re.compile(rf"(?<![\w@/.`-])@({'|'.join(TEAM)})(?![\w-])", re.IGNORECASE)
LINK = re.compile(r"\[([^\]@|]+)\]\((https?://[^\s)|]+)\)")


def mentioned(text):
    return {login.lower() for login in MENTION.findall(text)}


def message(event):
    """알릴 사람이 있으면 Slack 메시지를, 없으면 None을 돌려준다."""
    sender = event["sender"]["login"].lower()
    if sender not in TEAM:
        return None
    if event["action"] == "edited" and "body" not in event["changes"]:
        return None  # 제목이나 대상 브랜치만 바꿨다.
    pr = event.get("pull_request") or event["issue"]
    source = event.get("comment") or event.get("review") or pr
    text = source["body"] or ""
    # 본문을 고쳤을 때는 새로 지목된 사람만 부른다.
    before = event.get("changes", {}).get("body", {}).get("from") or ""
    targets = mentioned(text) - mentioned(before) - {sender}
    if not targets:
        return None

    def call(match):
        login = match[1].lower()
        name, slack_id = TEAM[login]
        return f"<@{slack_id}>" if login in targets else name

    lines = [
        "• " + MENTION.sub(call, slack_text(line.strip().lstrip(" ->*")[:300]))
        for line in text.splitlines()
        if mentioned(line) & targets
    ]
    title = f"<{source['html_url']}|PR #{pr['number']}> {escape(pr['title'])}"
    return "\n".join([f"{title} ({TEAM[sender][0]})", *lines])


def escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_text(line):
    """GitHub 문법 중 Slack에서 그대로 보이는 굵은 글씨와 링크를 바꾼다."""
    return LINK.sub(r"<\2|\1>", escape(line).replace("**", ""))


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
        text = message(json.load(file))
    if text is None:
        print("알릴 팀원이 없습니다.")
        return
    request = urllib.request.Request(
        os.environ["SLACK_WEBHOOK_URL"],
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=10).close()


if __name__ == "__main__":
    main()
