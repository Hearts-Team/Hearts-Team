"""PR 본문에서 Door와 합의를 읽는 규칙을 확인한다."""

import pytest

from tools.pr_body import door, mentioned, needs_answer


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("**Door:** one-way", "one-way"),
        ("**Door** — Two-way  \n**Blast Radius** — Runtime", "two-way"),
        ("- **Door:** `two-way`\r\n", "two-way"),
        ("**Door:** <one-way or two-way>", None),
        ("**Door:** one-way or two-way", None),
        ("```markdown\n**Door:** one-way\n```\n\n**Door:** two-way", "two-way"),
        ("one-way 문은 되돌릴 수 없습니다.", None),
        (None, None),
    ],
)
def test_door(body, expected):
    assert door(body) == expected


@pytest.mark.parametrize(
    ("agreement", "expected"),
    [
        ("", True),
        ("합의:", True),
        ("합의: <언제, 무엇을>", True),
        ("아직 합의: 없음", True),
        ("합의: 12/28 회의, 기억의 OpenAI 전송 허용", False),
        ("**합의:** 12/28 회의, 기억의 OpenAI 전송 허용", False),
    ],
)
def test_one_way_waits_until_the_agreement_is_written(agreement, expected):
    assert needs_answer(f"**Door:** one-way\n\n{agreement}\n\n**Blast Radius:** Memory") is expected


def test_names_inside_a_code_block_are_examples():
    assert mentioned("```\n@YoonJinhoon 예시\n```\n@heldeneye 확인") == {"heldeneye"}
