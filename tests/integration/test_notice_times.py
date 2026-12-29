"""모델이 읽은 시각을 알림의 표현과 대조하기. 모두 가상 자료다."""

from datetime import datetime, timedelta

import pytest

from app.integration.notice_times import confirm, may_mean

# 2026년 12월 29일 화요일 오전 10시. 연말이라 연도를 틀리기 쉽다.
RECEIVED = datetime.fromisoformat("2026-12-29T10:00:00+09:00")


def at(value):
    return datetime.fromisoformat(f"{value}:00+09:00")


def start(text, answer, words=None):
    return confirm(at(answer), words or [text], text, RECEIVED)


def due(text, answer, words=None):
    return confirm(at(answer), words or [text], text, RECEIVED, deadline=True)


# 적힌 표현과 그것이 뜻하는 시각. 날짜, 시, 분이 하나라도 다른 답은 받지 않아야 한다.
STARTS = [
    ("내일 오후 3시", "2026-12-30T15:00"),
    ("내일 오후 세 시", "2026-12-30T15:00"),
    ("내일 오후 열두시 반", "2026-12-30T12:30"),
    ("내일 3PM", "2026-12-30T15:00"),
    ("내일 10:30 a.m.", "2026-12-30T10:30"),
    ("모레 14:00", "2026-12-31T14:00"),
    ("글피 오전 9시", "2027-01-01T09:00"),
    ("12월 30일 14시", "2026-12-30T14:00"),
    ("12월 30일(수) 오후 2시 30분", "2026-12-30T14:30"),
    ("12/30 15시30", "2026-12-30T15:30"),
    ("26.12.30(수) 14:00", "2026-12-30T14:00"),
    ("'26. 12. 30.(수) 14:00", "2026-12-30T14:00"),
    ("2026-12-30 14:00", "2026-12-30T14:00"),
    ("20261230 14:00", "2026-12-30T14:00"),
    ("1월 3일 오전 9시", "2027-01-03T09:00"),
    ("1월4일 2시 반", "2027-01-04T14:30"),
    ("31일 오후 1시", "2026-12-31T13:00"),
    ("금요일 10시", "2027-01-01T10:00"),
    ("이번 주 금요일 10시", "2027-01-01T10:00"),
    ("다음 주 화요일 10시", "2027-01-05T10:00"),
    ("다음 달 30일 10시", "2027-01-30T10:00"),
    ("3일 뒤 오후 2시", "2027-01-01T14:00"),
    ("내일 0시", "2026-12-30T00:00"),
    ("내일 정오", "2026-12-30T12:00"),
    ("내일 낮 12시", "2026-12-30T12:00"),
    ("내일 낮 2시", "2026-12-30T14:00"),
    ("내일 저녁 7시", "2026-12-30T19:00"),
    ("내일 밤 9시", "2026-12-30T21:00"),
    ("내일 새벽 5시", "2026-12-30T05:00"),
    ("내일 오후 0시 30분", "2026-12-30T12:30"),
    ("내일 오후 2~4시", "2026-12-30T14:00"),
    ("오후 3시, 12월 30일", "2026-12-30T15:00"),
    ("15시 12/30(수)", "2026-12-30T15:00"),
    ("15시12/30", "2026-12-30T15:00"),
    ("12/30 18시 4명", "2026-12-30T18:00"),
    ("내일 오후 3시 2층 회의실", "2026-12-30T15:00"),
    ("2027.11.30 14:00", "2027-11-30T14:00"),
    ("12/30 14:00-15:00", "2026-12-30T14:00"),
]


@pytest.mark.parametrize(("text", "meant"), STARTS)
def test_only_the_written_day_hour_and_minute_are_accepted(text, meant):
    assert start(text, meant) == at(meant)
    for wrong in (
        timedelta(days=1),
        timedelta(days=-1),
        timedelta(days=7),
        timedelta(hours=1),
        timedelta(hours=-1),
        timedelta(minutes=5),
    ):
        answer = (at(meant) + wrong).strftime("%Y-%m-%dT%H:%M")
        assert start(text, answer) is None, answer


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        # 오전과 오후가 분명하면 12시간 틀린 답을 받지 않는다.
        ("내일 오후 3시", "2026-12-30T03:00"),
        ("내일 저녁 7시", "2026-12-30T07:00"),
        ("내일 밤 9시", "2026-12-30T09:00"),
        ("내일 낮 2시", "2026-12-30T02:00"),
        ("내일 낮 12시", "2026-12-30T00:00"),
        ("내일 오전 9시", "2026-12-30T21:00"),
        # 연도를 틀리면 지난 일이 되어 조용히 사라지거나 한 해 뒤에 알린다.
        ("1월 3일 오전 9시", "2026-01-03T09:00"),
        ("12월 29일 오전 9시", "2027-12-29T09:00"),
        # 때가 아닌 수.
        ("내일 3시간 교육", "2026-12-30T15:00"),
        ("3일간 오후 2시 공사", "2027-01-03T14:00"),
        # 어느 달인지 밝혔다.
        ("다음 달 30일 10시", "2026-12-30T10:00"),
        ("이달 30일 10시", "2027-01-30T10:00"),
    ],
)
def test_a_different_meaning_is_not_accepted(text, answer):
    assert start(text, answer) is None


@pytest.mark.parametrize(
    ("words", "answer"),
    [
        (["오후 3시"], "2026-12-30T15:00"),  # 며칠인지 근거가 없다
        (["내일"], "2026-12-30T15:00"),  # 몇 시인지 근거가 없다
        (["모레 오후 3시"], "2026-12-31T15:00"),  # 글에 없는 표현이다
        ([], "2026-12-30T15:00"),
        ([" "], "2026-12-30T15:00"),
    ],
)
def test_the_answer_needs_words_from_the_message(words, answer):
    assert confirm(at(answer), words, "내일 오후 3시 예약", RECEIVED) is None


def test_part_of_a_number_is_not_a_quote():
    text = "11월 30일이 아니라 내일 13:00"
    assert start(text, "2027-01-30T13:00", ["1월 30일", "13:00"]) is None
    assert start(text, "2026-12-30T15:00", ["내일", "3:00"]) is None
    assert start("1/12 10:00", "2027-01-01T10:00", ["1/1", "10:00"]) is None
    # 띄어 쓴 두 수를 따로 옮긴 것은 자른 것이 아니다. 띄어쓰기를 바꿔 옮겨도 된다.
    assert start("12/30 14:00 상담", "2026-12-30T14:00", ["12/30", "14:00"])
    assert start("12월30일 오후 2시", "2026-12-30T14:00", ["12월 30일", "오후2시"])
    # 뒤에 이어지는 시각의 수는 앞 표현을 자른 것이 아니다.
    assert start("12월 30일(수) 18시", "2026-12-30T18:00", ["12월 30일(수)", "18시"])


# 날짜만 적힌 마감은 그날의 끝이다. 모델이 몇 시라고 답했는지와는 관계없다.
@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("12월 31일까지", "2026-12-31"),
        ("26.12.31까지", "2026-12-31"),
        ("2026.12.28~12.31", "2026-12-31"),
        ("2026.12.28~31", "2026-12-31"),
        ("2026년 12월 28일 ~ 12월 31일까지", "2026-12-31"),
        ("12/30(수)~12/31(목)", "2026-12-31"),
        ("12.29-12.31", "2026-12-31"),
        ("12/29~31", "2026-12-31"),
        ("1월 5일~9일", "2027-01-09"),
        ("3월 5일(금) ~ 9일(화)", "2027-03-09"),
        ("오늘부터 31일까지", "2026-12-31"),
        ("3일 이내", "2027-01-01"),
        ("이번 주까지", "2027-01-03"),
        ("말일까지", "2026-12-31"),
        ("이달 말까지", "2026-12-31"),
        ("다음 달 말까지", "2027-01-31"),
        ("2월 말일까지", "2027-02-28"),
        ("2027년 12월 31일까지", "2027-12-31"),
        ("연말까지", "2026-12-31"),
    ],
)
def test_a_day_without_an_hour_is_due_at_its_end(text, day):
    for answer in (f"{day}T23:59", f"{day}T00:00", f"{day}T18:00"):
        assert due(text, answer) == at(f"{day}T23:59")
    later = (at(f"{day}T18:00") + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    assert due(text, later) is None


@pytest.mark.parametrize(
    ("text", "words", "answer"),
    [
        ("내일 오후 세 시까지 내세요", None, "2026-12-30T15:00"),
        ("오늘 5PM까지 회신", None, "2026-12-29T17:00"),
        ("오늘 18시까지", None, "2026-12-29T18:00"),
        # 근거에서 시각을 빼고 옮겨도 글에 있으면 쓴다.
        ("12월 31일(목) 18시까지 납부", ["12월 31일(목)"], "2026-12-31T18:00"),
        # 대략 적힌 때는 모델의 답을 따른다.
        ("내일 오전까지 제출", None, "2026-12-30T12:00"),
        ("내일 점심 전까지 회신", None, "2026-12-30T12:00"),
        ("오늘 퇴근 전까지 제출", None, "2026-12-29T18:00"),
        ("18시, 12/31까지", ["18시", "12/31"], "2026-12-31T18:00"),
    ],
)
def test_a_deadline_is_never_moved_later(text, words, answer):
    assert due(text, answer, words) == at(answer)


def test_midnight_at_the_end_of_a_day():
    for text in ("12월 31일 자정까지", "12월 31일 24시까지", "12월 31일 밤 12시까지"):
        assert due(text, "2027-01-01T00:00") == at("2027-01-01T00:00")
        assert due(text, "2026-12-31T23:59") == at("2026-12-31T23:59")
        assert due(text, "2027-01-02T00:00") is None
    # 날짜만 적힌 마감을 다음 날 0시로 답해도 그날의 끝이다.
    assert due("12월 31일까지", "2027-01-01T00:00") == at("2026-12-31T23:59")
    # 0시에 시작하는 일은 전날 밤이 아니다.
    assert start("1월 1일 00:00", "2027-01-02T00:00") is None


@pytest.mark.parametrize(
    ("text", "same"),
    [
        # 때를 말하지 않으면 이름만으로 잇는다.
        ("도예 수업이 변경되었습니다", True),
        ("내일 도예 수업", True),
        ("12월 30일 오후 3시 도예 수업", True),
        ("모레 도예 수업", False),
        ("1월 5일 오후 3시 도예 수업", False),
        ("내일 도예 수업이 오후 4시로 바뀌었습니다", False),
    ],
)
def test_a_plan_with_the_same_name_can_be_another_visit(text, same):
    assert may_mean(at("2026-12-30T15:00"), text, RECEIVED, hour=True) is same


def test_an_hour_in_the_message_does_not_rule_out_a_deadline():
    text = "건강검진은 12월 31일까지. 접수 시간 09:00~17:00"
    assert may_mean(at("2026-12-31T23:59"), text, RECEIVED, hour=False)
    assert not may_mean(at("2027-01-31T23:59"), text, RECEIVED, hour=False)


@pytest.mark.parametrize("answer", ["9999-12-31T23:59:59+00:00", "0001-01-01T00:00:00+09:00"])
def test_an_impossible_year_is_dropped_without_an_error(answer):
    for deadline in (False, True):
        guess = datetime.fromisoformat(answer)
        assert confirm(guess, ["내일까지"], "내일까지", RECEIVED, deadline=deadline) is None
