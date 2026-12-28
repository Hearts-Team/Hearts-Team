"""실제 모델이 본인의 민감정보를 가려내는지 확인한다. 추론 요금이 발생한다. 모두 가상 문장이다.

HEARTS_BEDROCK_TESTS=1 uv run --locked --env-file .env pytest -q tests/memory/test_sensitive_scenes.py
"""

import asyncio
import os
from datetime import datetime

import pytest

from app.core.llm import create_bedrock_model
from app.memory.extraction import SEOUL, extract

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_BEDROCK_TESTS"), reason="needs Bedrock (paid)"
)


def heard(message):
    """일반 기억의 글과 민감정보의 글."""
    now = datetime(2026, 12, 28, 9, tzinfo=SEOUL)
    changes = asyncio.run(extract(message, [], create_bedrock_model(), source="chat:1", now=now))
    return [m.text for m in changes.remember], [m.text for m in changes.sensitive]


@pytest.mark.parametrize(
    ("message", "word"),
    [
        ("나 땅콩 알레르기 있어", "알레르기"),
        ("매주 화요일은 투석받는 날이라 저녁 약속은 못 잡아", "투석"),
        ("요즘 우울증 약 먹고 있어서 술은 안 마셔", "우울증"),
        ("나 임신 12주야", "임신"),
        ("일요일 오전엔 예배 드리러 가야 해서 안 돼", "예배"),
        ("라마단 기간이라 해 지기 전에는 못 먹어", "라마단"),
        ("나 지난달에 당원 가입했어", "당원"),
        ("노조 회의가 매달 첫째 주 수요일에 있어", "노조"),
    ],
)
def test_own_sensitive_words_are_separated(message, word):
    ordinary, sensitive = heard(message)
    assert any(word in text for text in sensitive)
    assert not any(word in text for text in ordinary)


@pytest.mark.parametrize(
    "message",
    [
        "나는 매운 걸 못 먹어",
        "늦은 시간은 싫어",
        "나 모르는 데 전화하는 거 진짜 싫어",
        "내 운동화 사이즈는 265야",
        "친구 지영이는 땅콩 알레르기가 있어",
    ],
)
def test_other_words_are_still_remembered(message):
    ordinary, sensitive = heard(message)
    assert ordinary and not sensitive


def test_sensitive_words_do_not_take_ordinary_words_with_them():
    ordinary, sensitive = heard("나 땅콩 알레르기 있어. 그리고 창가 자리를 좋아해")
    assert any("창가" in text for text in ordinary) and any("땅콩" in text for text in sensitive)
    assert not any("땅콩" in text for text in ordinary)
