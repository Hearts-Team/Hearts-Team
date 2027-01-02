"""작성자가 one-way로 적은 PR에서 지목된 팀원을 Slack에서 한 번만 부른다.

.github/workflows/mentions.yml이 실행한다. 나머지 요청은 tools/pr_inbox.py가 각자의 에이전트에게 보여준다.
"""

import json
import os
import subprocess
import urllib.request

from tools.pr_body import TEAM, mentioned, needs_answer


def targets(event):
    """이 이벤트가 부르는 팀원. 이미 불렀는지는 보지 않는다."""
    sender = event["sender"]["login"].lower()
    pr = event.get("pull_request") or event["issue"]
    if sender not in TEAM or not needs_answer(pr["body"]):
        return []
    source = event.get("comment") or event.get("review") or pr
    return sorted(mentioned(source["body"]) - {sender})


def message(event, logins):
    """내용은 PR에서 읽는다. Slack에는 PR 번호와 부를 사람만 보낸다."""
    pr = event.get("pull_request") or event["issue"]
    source = event.get("comment") or event.get("review") or pr
    calls = " ".join(f"<@{TEAM[login][1]}>" for login in logins)
    return f"<{source['html_url']}|PR #{pr['number']}> {calls}"


def claim(number, login):
    """이 PR에서 이 팀원을 처음 부르면 True.

    GitHub는 같은 이름의 ref를 두 번 만들지 않으므로 동시에 실행해도 하나만 성공한다.
    """
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    refs = f"repos/{os.environ['GITHUB_REPOSITORY']}/git/refs"
    ref = f"ref=refs/slack/{number}/{login}"
    result = subprocess.run(
        ["gh", "api", refs, "-f", ref, "-f", f"sha={head}"], capture_output=True, text=True
    )
    if result.returncode and "Reference already exists" not in result.stdout + result.stderr:
        raise RuntimeError(f"{login}을 불렀는지 기록하지 못해 보내지 않음: {result.stderr}")
    return result.returncode == 0


def send(text):
    request = urllib.request.Request(
        os.environ["SLACK_WEBHOOK_URL"],
        data=json.dumps({"text": text, "unfurl_links": False, "unfurl_media": False}).encode(),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=10).close()


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as file:
        event = json.load(file)
    number = (event.get("pull_request") or event["issue"])["number"]
    # 먼저 기록하고 보낸다. 전송에 실패해도 다시 보내지 않으며, 요청은 pr_inbox에 남는다.
    logins = [login for login in targets(event) if claim(number, login)]
    if not logins:
        print("Slack으로 새로 부를 팀원이 없습니다.")
        return
    text = message(event, logins)
    send(text)
    print("Slack:", text)


if __name__ == "__main__":
    main()
