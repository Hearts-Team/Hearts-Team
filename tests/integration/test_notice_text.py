"""알림의 글에서 보낼 것만 남기기. 모두 가상 자료다."""

import pytest

from app.integration.notice_text import MAX_PLAIN, names_a_plan, prepare, says_cancelled


@pytest.mark.parametrize(
    "text",
    [
        "내일 14:00 원장님 진료",
        "내일 14시 2원장님 진료",
        "12/31 원서접수 마감",
        "내일 오후 3:30 원데이클래스",
        "2026.12.30 원장님 진료",
        "20261230 원장님 진료",
        "신청기간 12.29-12.31",
        "신청기간 04.09-04.12 접수",
        "2026-12-30 14:00-15:00 상담",
        "내일 15:00 2030 모임",
        "오늘은 고객님의 건강검진 예약일입니다",
        "내일은 회원님의 도서 반납일입니다",
        "화요일 회원님 PT 오후 3시",
        "Dr.Kim 치과 내일",
        "내일 14시 방문. 공동현관 비밀번호를 알려 주세요",
        "내일 오후 3시 진료. 모바일 접수 시 인증번호가 필요합니다",
        "2027년 1월 3일 본인확인 필요",
        # 연도와 호실은 인증 값이 아니다.
        "2026 국가건강검진은 12월 31일까지. 본인확인용 신분증 지참",
        "2026학년도 수강신청 12/31 18:00까지. 본인인증 필요",
        "[보건복지부 인증 가상병원] 내일 14:00 예약, 1203호",
        # 숫자나 때를 말하는 말은 이름이 아니다.
        "건강검진은 12월 31일까지 고객님의 가까운 병원에서",
        "1월 3일까지 회원님의 도서를 반납해 주세요",
        "오늘 18시까지 고객님 확인 부탁드립니다",
        "금일은 고객님의 예약일입니다",
        "내일 오전에 고객님 댁으로 방문",
        "내일 세시에 고객님 댁으로 방문",
        "말일은 고객님의 납부일입니다",
        "비밀번호는 2026.12.31까지 변경하세요",
    ],
)
def test_what_is_needed_to_read_the_message_stays(text):
    assert prepare(text) == text


@pytest.mark.parametrize(
    ("private", "label"),
    [
        ("01012345678", "[번호]"),
        ("010-1234-5678", "[번호]"),
        ("010 1234 5678", "[번호]"),
        ("010 - 1234 - 5678", "[번호]"),
        ("010.1234.5678", "[번호]"),
        ("+82 10 1234 5678", "[번호]"),
        ("(02) 123-4567", "[번호]"),
        ("0507 1234 5678", "[번호]"),
        ("1588-1234", "[번호]"),
        ("1588 1234", "[번호]"),
        ("110-234-567890", "[번호]"),
        ("11023456789012", "[번호]"),
        ("300101-1234567", "[번호]"),
        ("1234 5678 9012 3456", "[번호]"),
        ("1,234,000원", "[금액]"),
        ("3만 원", "[금액]"),
        ("a.b@example.com", "[주소]"),
        ("https://example.com/r/1?x=2", "[주소]"),
        ("example.kr/abc", "[주소]"),
    ],
)
def test_private_details_are_removed(private, label):
    # 한국 문자에는 콜론이나 점 바로 뒤에 붙여 쓴 번호가 많다.
    for before in ("내일 ", "내일 문의:", "내일 T."):
        if label == "[주소]" and before.endswith("."):
            continue
        assert prepare(before + private) == before + label


def test_a_bullet_does_not_join_the_number_next_to_it():
    """'①2시'가 12시가 되면 모델이 맞게 읽어도 틀린 시각이 나간다."""
    assert prepare("내일 ①2시 ②4시 중 선택") == "내일 2시 4시 중 선택"
    assert prepare("상담일 ❶12/30 14:00") == "상담일 12/30 14:00"


def test_a_message_does_not_grow():
    """한 글자가 여러 글자로 풀리는 기호로 채워도 처리할 글이 한없이 늘지 않는다."""
    assert len(prepare("내일 " + "㌖" * 997)) <= MAX_PLAIN
    # 자르더라도 날짜의 일부만 남기지 않는다.
    cut = prepare("내일 " + "가" * (MAX_PLAIN - 9) + " 1월 15일")
    assert cut.endswith("가 1월")


def test_a_symbol_that_unfolds_does_not_cut_the_end():
    assert prepare("㈜가상도서관 반납기한 1월 15일") == "(주)가상도서관 반납기한 1월 15일"
    assert prepare("안내… 내일 오후 3시") == "안내... 내일 오후 3시"


def test_the_carrier_mark_is_not_part_of_the_message():
    assert prepare("[Web발신]\n내일 오후 3시  예약") == "내일 오후 3시 예약"


def test_a_visit_that_asks_for_identification_is_still_read():
    """번호와 금액을 먼저 지워 인증 값으로 오해하지 않는다."""
    visit = "내일 14시 진료. 본인확인용 신분증 지참. "
    assert prepare(visit + "문의 010 1234 5678") == visit + "문의 [번호]"
    assert prepare(visit + "문의 1588 1234") == visit + "문의 [번호]"
    assert prepare(visit + "예약금 50000원") == visit + "예약금 [금액]"


def test_names_and_passwords_are_removed():
    assert prepare("홍길동씨 내일 상담") == "[이름] 내일 상담"
    assert prepare("홍길동 고객님, 김가상님과 내일 상담") == "[이름] 고객님, [이름] 과 내일 상담"
    for word in (
        "비밀번호는 ",
        "확인코드 ",
        "출입 코드: ",
        "비밀번호[",
        "비밀번호(",
        "비밀번호 = ",
    ):
        assert prepare(f"내일 15:00 체크인. {word}1234a") == f"내일 15:00 체크인. {word}[번호]"


@pytest.mark.parametrize(
    "text",
    [
        "[Web발신] 인증번호 123456을 오늘 15:00까지 입력하세요",
        "OTP번호 482913을 15:20까지 입력",
        "OTP는 482913입니다. 오늘 15:20까지",
        "본인확인번호 482913 오늘까지",
        "보안코드 4829 오늘 15:00까지",
        "승인번호[482913] 오늘 15:00까지",
        "인증을 위해 482913을 오늘 15:20까지",
        "Your login code is 482913 until 15:20",
        "Your verification code is 482913 until 15:20",
        "passcode 482913 until 15:20",
        # 콜론 뒤에 붙여 쓰거나 마침표로 끝난 값.
        "[가상은행] 인증번호:482913 (15:20까지 입력)",
        "OTP:482913 오늘 15:20까지",
        "본인확인번호:4829 오늘까지",
        "인증번호는 482913. 15:20까지 입력",
        "Your login code is 482913. Expires 15:20",
        "인증번호 482-913 15:20까지",
        "인증번호 482913 호출 오늘까지",
        "G-482913은 가상 인증 코드입니다. 오늘까지",
        "인증번호 ４８２９１３ 오늘까지",
        "（광고） 내일까지 할인",
        "[Web발신]\n(광고) 가상치과 내일 오후 3시까지 할인. 무료수신거부 080-000-0000",
        "[국외발신] (광고) 내일까지",
        "[광고]내일까지",
        "(광고 ) 내일까지",
        "잘 지내? 언제 밥 먹자",
        "문의 02-000-0000",
    ],
)
def test_a_message_that_need_not_be_read_is_not_prepared(text):
    assert prepare(text) is None


def test_only_a_finished_cancellation_counts():
    for text in (
        "예약이 취소되었습니다",
        "예약 취소됐어요",
        "[취소 완료] 도예 수업",
        "취소 처리되었습니다",
        "예약 취소가 완료되었습니다",
        "예약을 취소하셨습니다",
        "요청하신 예약을 취소해 드렸습니다",
        "취소 신청이 완료되었습니다",
        "예약상태: 취소됨",
        "취소되었으니 참고 바랍니다",
        "취소가 확정되었습니다",
        "예약 취소 완료\n도예 수업 1월 10일",
    ):
        assert says_cancelled(text), text
    for text in (
        "취소하시려면 연락 주세요",
        "노쇼 시 예약이 취소됩니다",
        "하루 전까지 취소 가능",
        "취소 완료 시 수수료가 발생합니다",
        "취소되었을 경우 재예약이 어렵습니다",
        "취소되었던 예약이 다시 확정되었습니다",
        "이미 취소하셨다면 무시해 주세요",
        "취소되었거나 변경된 경우 연락 주세요",
        "예약을 취소하셨나요?",
        "예약을 취소하셨어요?",
        "취소했음에도 문자가 올 수 있습니다",
        "취소 완료되면 안내드립니다",
        "취소 완료까지 2일 걸립니다",
        "취소 완료 버튼을 누르세요",
        "예약이 확정되었습니다",
    ):
        assert not says_cancelled(text), text


def test_only_news_about_the_plan_is_tied_to_it_by_name():
    for text in (
        "치과 예약이 있습니다",
        "내일 오후 3시 치과 예약입니다. 문의 02-123-4567",
        "치과 예약: 취소하시려면 전날까지 연락 주세요",
    ):
        assert names_a_plan(text), text
    for text in (
        "(광고) 치과 예약 할인",
        "[Web발신]\n(광고) 내일 치과 예약 할인",
        "치과 예약 확인 인증번호 482913을 입력하세요",
        "치과 예약이 취소되었습니다",
    ):
        assert not names_a_plan(text), text
