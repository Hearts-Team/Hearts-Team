"""나를 지목했지만 내가 아직 답하지 않은 PR을 보여준다. 에이전트의 세션 시작 hook이 실행한다."""

import json
import subprocess
import sys

from tools.pr_body import TEAM, door, lines_naming, mentioned

QUERY = """
query($search: String!) {
  viewer { login }
  search(query: $search, type: ISSUE, first: 30) {
    nodes { ... on PullRequest {
      number state url body createdAt author { login }
      userContentEdits(first: 20) { nodes { editedAt diff } }
      comments(last: 50) { nodes { url body createdAt author { login } } }
      reviews(last: 50) { nodes { url body createdAt: submittedAt author { login } } }
      reviewThreads(last: 50) { nodes {
        comments(last: 20) { nodes { url body createdAt author { login } } }
      } }
    } }
  }
}
"""
SEARCH = "repo:{owner}/{repo} is:pr mentions:@me sort:updated-desc"
STATE = {"OPEN": "열림", "MERGED": "머지됨", "CLOSED": "닫힘"}
LIMIT = 10


def login_of(post):
    return ((post["author"] or {}).get("login") or "").lower()  # 탈퇴한 계정은 author가 없다.


def named_at(pr, me):
    """본문이 나를 지목하기 시작한 시각. 나중에 본문을 고쳐 나를 추가했을 수 있다."""
    since = None
    for edit in pr["userContentEdits"]["nodes"]:  # 최신순이며 diff는 고친 뒤의 본문 전체다.
        if me not in mentioned(edit["diff"]):
            return since or pr["createdAt"]
        since = edit["editedAt"]
    return pr["createdAt"]


def pending(pr, me):
    """내가 마지막으로 남긴 글보다 뒤에 온 요청을 (글, 나를 지목한 줄)로 돌려준다."""
    posts = [
        *pr["comments"]["nodes"],
        *pr["reviews"]["nodes"],
        *(post for thread in pr["reviewThreads"]["nodes"] for post in thread["comments"]["nodes"]),
    ]
    # 아직 제출하지 않은 리뷰에는 시각이 없다.
    posts = [post for post in posts if post["createdAt"]]
    answered = max((post["createdAt"] for post in posts if login_of(post) == me), default="")
    if me in mentioned(pr["body"]):
        posts.append({**pr, "createdAt": named_at(pr, me)})
    return [
        (post, line)
        for post in sorted(posts, key=lambda post: post["createdAt"])
        if post["createdAt"] > answered and login_of(post) in TEAM.keys() - {me}
        for line in lines_naming(post["body"], {me})
    ]


def report(data):
    me = data["viewer"]["login"].lower()
    if me not in TEAM:
        return ""
    items = [
        f"- PR #{pr['number']} · {door(pr['body']) or 'Door 없음'} · "
        f"{TEAM[login_of(post)][0]} · {STATE[pr['state']]} · {post['url']}\n  {line[:300]}"
        for pr in data["search"]["nodes"]
        for post, line in pending(pr, me)
    ]
    if not items:
        return ""
    more = [f"- 외 {len(items) - LIMIT}건"] if len(items) > LIMIT else []
    head = f"나에게 온 미처리 PR 요청 {len(items)}건. .agents/skills/pr-reply/SKILL.md에 따라 처리한다."
    return "\n".join([head, *items[:LIMIT], *more])


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # Windows 기본 인코딩은 한글과 이모지를 못 쓸 수 있다.
    command = ["gh", "api", "graphql", "-f", f"query={QUERY}", "-F", f"search={SEARCH}"]
    try:
        result = subprocess.run(
            command, capture_output=True, encoding="utf-8", timeout=15, check=True
        )
    except (OSError, subprocess.SubprocessError) as error:
        reason = (getattr(error, "stderr", None) or str(error)).strip().splitlines()[0]
        print(
            f"나에게 온 PR 요청을 확인하지 못했다. 요청이 없다는 뜻이 아니다. 사용자에게 알린다: {reason}"
        )
        return
    if text := report(json.loads(result.stdout)["data"]):
        print(text)


if __name__ == "__main__":
    main()
