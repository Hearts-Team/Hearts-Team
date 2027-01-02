"""PR 글에서 지목된 팀원과 Door를 읽는다.

직접 실행하면 PR 본문에 Door가 있는지, 새 마이그레이션을 서버 DB에 적용했다고 적었는지 검사한다.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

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
APPLIED = re.compile(r"^[^\w\n]*서버 DB[^\w\n]+(.+) 적용함[^\w\n]*$", re.MULTILINE)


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
    """지목된 팀원을 Slack에서 불러 답을 받을 PR인가."""
    return door(body) == "one-way"


def applied(body):
    """서버 DB에 적용했다고 적은 마이그레이션."""
    return {name for line in APPLIED.findall(prose(body)) for name in re.findall(r"\w+", line)}


def new_migrations():
    """PR이 더하는 마이그레이션. PR 검사의 HEAD는 base를 첫 부모로 둔 머지 커밋이다."""
    command = ["git", "diff", "--name-only", "--no-renames", "--diff-filter=A", "HEAD^1", "HEAD"]
    added = subprocess.run(
        [*command, "--", "migrations/versions/*.py"], check=True, capture_output=True, text=True
    ).stdout
    return {Path(path).stem for path in added.splitlines()}


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
        pr = json.load(file)["pull_request"]
    body = pr["body"]
    if door(body) is None:
        sys.exit(
            "PR 본문에 '**Door:** one-way' 또는 '**Door:** two-way'를 적어 주세요. "
            "기준은 .agents/skills/pr/SKILL.md의 Merge Danger에 있습니다."
        )
    # dev에 머지하면 바로 배포된다. 서버 DB에 없는 표를 요구하면 그 뒤의 모든 배포가 멈춘다.
    if pr["base"]["ref"] == "dev" and (missing := new_migrations() - applied(body)):
        names = ", ".join(sorted(missing))
        sys.exit(
            f"서버 DB에 먼저 적용한 뒤 PR 본문에 '**서버 DB:** {names} 적용함'을 적어 주세요. "
            "순서는 migrations/README.md에 있습니다."
        )
    print(door(body))


if __name__ == "__main__":
    main()
