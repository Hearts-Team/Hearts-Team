"""PR의 one-way 판정과 커밋 상태에 남길 글을 확인한다."""

from tools.one_way import describe, judged, rule, split, verdict


def test_verdict_fits_in_a_commit_status_and_keeps_the_reason():
    assert describe("one-way", "기억을 보냄") == "one-way로 보임: 기억을 보냄"
    assert len(describe("unknown", "가" * 300)) == 140
    assert describe("two-way", "") == "two-way로 보임"


def test_a_commit_is_judged_only_once():
    assert judged([{"context": "other"}, {"context": "One-way"}])
    assert not judged([{"context": "other"}])


def test_yes_wins_over_unknown():
    answers = {"external_transfer": {"answer": "unknown"}, "data_loss": {"answer": "yes"}}
    assert verdict(answers) == "one-way"


def test_tests_and_data_are_left_out_but_named():
    def part(path):
        return f"diff --git a/{path} b/{path}\n+x\n"

    kept, skipped = split(part("app/main.py") + part("tests/test_a.py") + part("uv.lock"))
    assert kept == part("app/main.py")
    assert skipped == ["tests/test_a.py", "uv.lock"]


def test_model_reads_the_rule_from_the_skill():
    assert "External transfer:" in rule() and "Data loss:" in rule()
