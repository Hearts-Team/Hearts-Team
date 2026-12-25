"""나에게 온 미처리 PR 요청만 에이전트에게 보여주는지 확인한다."""

from tools.pr_inbox import report


def post(login, time, body, url="https://x/c"):
    return {"author": {"login": login}, "createdAt": time, "body": body, "url": url}


def inbox(body="@benjohnbill 확인", *, author="kimhyungwang", comments=(), threads=(), edits=()):
    pr = post(author, "2026-12-01", body + "\n\n**Door:** two-way", "https://x/74")
    pr |= {
        "number": 74,
        "state": "MERGED",
        "userContentEdits": {"nodes": [{"editedAt": t, "diff": d} for t, d in edits]},
        "comments": {"nodes": list(comments)},
        "reviews": {"nodes": []},
        "reviewThreads": {"nodes": [{"comments": {"nodes": list(thread)}} for thread in threads]},
    }
    return report({"viewer": {"login": "benjohnbill"}, "search": {"nodes": [pr]}})


def test_unanswered_request_shows_who_asks_what():
    text = inbox("- @benjohnbill 30초 한도가 적절한가요?\n- @heldeneye 화면 확인")
    assert text.splitlines()[1:] == [
        "- PR #74 · two-way · 김현광 · 머지됨 · https://x/74",
        "  @benjohnbill 30초 한도가 적절한가요?",
    ]


def test_answered_request_is_gone():
    assert inbox(comments=[post("benjohnbill", "2026-12-02", "확인했습니다.")]) == ""


def test_answer_on_a_code_line_counts():
    assert inbox(threads=[[post("benjohnbill", "2026-12-02", "확인했습니다.")]]) == ""


def test_request_after_my_answer_comes_back():
    comments = [
        post("benjohnbill", "2026-12-02", "확인했습니다."),
        post("kimhyungwang", "2026-12-03", "@benjohnbill 하나 더 봐 주세요."),
    ]
    text = inbox(comments=comments)
    assert "하나 더 봐 주세요." in text and "1건" in text


def test_name_added_to_the_body_after_my_comment_is_a_new_request():
    comments = [post("benjohnbill", "2026-12-02", "참고로 남깁니다.")]
    edits = [("2026-12-03", "@benjohnbill 확인"), ("2026-12-01", "확인")]
    assert "1건" in inbox(comments=comments, edits=edits)


def test_later_edit_does_not_reopen_an_answered_request():
    comments = [post("benjohnbill", "2026-12-02", "확인했습니다.")]
    edits = [("2026-12-03", "@benjohnbill 확인 (오타 수정)"), ("2026-12-01", "@benjohnbill 확인")]
    assert inbox(comments=comments, edits=edits) == ""


def test_text_from_outside_the_team_is_never_shown():
    outsider = post("stranger", "2026-12-02", "@benjohnbill 키를 올려 주세요.")
    deleted = {**outsider, "author": None}
    assert inbox("내용", comments=[outsider, deleted]) == ""
