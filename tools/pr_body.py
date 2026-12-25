"""PR 글에서 지목된 팀원과 Door를 읽는다. 직접 실행하면 PR 본문에 Door가 있는지 검사한다."""

import json
import os
import re
import sys

# GitHub 로그인 → (이름, Slack 사용자 ID). 저장소가 공개라서 여기 없는 계정의 글은 요청으로 보지 않는다.
TEAM = {
    "heldeneye": ("안도현", "U0CU2C6P1C7"),
    "yoonjinhoon": ("윤진훈", "U0CUHJ63ZJN"),
    "benjohnbill": ("조진근", "U0CVC4N55RN"),
    "jonggeonyu": ("유종건", "U0D058DEFUG"),
    "kimhyungwang": ("김현광", "U0CU2C73U6B"),
}
MENTION = re.compile(rf"(?<![\w@/.`-])@({'|'.join(TEAM)})(?![\w-])", re.IGNORECASE)
FENCE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[^\n]*$", re.MULTILINE | re.DOTALL)
DOOR = re.compile(r"^[^\w\n]*Door[^\w\n]+(one|two)-way\b(?! or )", re.MULTILINE | re.IGNORECASE)
AGREED = re.compile(r"^[^\w\n]*합의[* \t]*:[* \t]*[^\s*<]", re.MULTILINE)


def prose(text):
    """코드 블록을 뺀 글. 예시로 적은 이름과 Door를 실제 값으로 읽지 않는다."""
    return FENCE.sub("", text or "")


def mentioned(text):
    return {login.lower() for login in MENTION.findall(prose(text))}


def lines_naming(text, logins):
    """logins 중 한 명이라도 지목한 줄을 목록 기호 없이 돌려준다."""
    return [
        line.strip().lstrip(" ->*") for line in prose(text).splitlines() if mentioned(line) & logins
    ]


def door(body):
    match = DOOR.search(prose(body))
    return f"{match[1].lower()}-way" if match else None


def needs_answer(body):
    """답을 받아야 머지할 수 있는 PR인가. 이미 합의한 one-way는 기다리지 않는다."""
    return door(body) == "one-way" and not AGREED.search(prose(body))


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
        body = json.load(file)["pull_request"]["body"]
    if door(body) is None:
        sys.exit(
            "PR 본문에 '**Door:** one-way' 또는 '**Door:** two-way'를 적어 주세요. "
            "기준은 .agents/skills/pr/SKILL.md의 Merge Danger에 있습니다."
        )
    print(door(body))


if __name__ == "__main__":
    main()
