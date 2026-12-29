"""알림의 글을 모델에 보내기 전에, 보낼 필요가 없는 글을 거르고 필요 없는 것을 지운다."""

import re
import unicodedata

# 앱은 1,000자까지 보낸다. '…'나 '㈜'처럼 여러 글자로 풀리는 기호가 있어 그보다 넉넉하게 둔다.
MAX_PLAIN = 2000

_BULLET = re.compile("[①-⒛⓪-⓿❶-➓]")
# 통신사가 맨 앞에 붙이는 표시. 광고 표시는 그 뒤에 온다.
_RELAYED = re.compile(r"^\s*\[[^\]]{1,10}발신\]\s*")
_AD = re.compile(r"[(\[]\s*광고\s*[)\]]")
_AUTH = re.compile(
    r"인증|본인\s*확인|(?:보안|로그인|승인)\s*(?:코드|번호)|확인\s*번호|(?<![a-z])otp(?![a-z])"
    r"|(?:verification|security|login|access)\s+code|passcode",
    re.I,
)
# 본인확인이나 예약 확인번호는 진짜 예약 안내에도 적힌다. 이름으로 일정에 이을 때는 인증 값을 보내는 글만 뺀다.
_SENDS_CODE = re.compile(
    r"인증\s*(?:번호|코드|키|문자)|본인\s*인증|(?:보안|로그인|일회용)\s*(?:코드|번호|암호)"
    r"|(?<![a-z])otp(?![a-z])|(?:verification|security|login|access)\s+code|passcode",
    re.I,
)
# 인증 문자에 적히는 값. 번호와 금액을 지운 글에서 찾는다. 날짜, 시각, 연도, 호실은 아니다.
_CODE = re.compile(
    r"(?<!\d)(?<!\d[:/.-])(?!20\d{6}(?!\d)|20[23]\d(?!\d))"
    r"(?:\d{4,8}|\d{3}[- ]\d{3})(?!\d|[:/.-]\d|\s*(?:년|호(?![가-힣])))"
)
_PASSWORD = re.compile(
    r"((?:비밀\s*번호|비번|암호|(?:확인|접속|출입|입장)\s*코드)[\s은는이가:=(\[]*)(?!20\d\d[-./년])[a-z0-9*#]{3,}",
    re.I,
)
# 날짜나 시각, 기한을 말하는 표현이 하나도 없으면 읽을 것이 없다.
_WHEN = re.compile(
    r"\d\s*시|\d:\d\d|20\d{6}|\d\s*[ap]m|\d\s*[월일]|\d\s*[/.-]\s*\d|(?:이번|다음)\s*[주달]"
    r"|오늘|금일|당일|내일|명일|익일|모레|글피|요일|정오|자정|월말|말일|연말|이달|까지|마감|기한",
    re.I,
)

_MAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_LINK = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|kr|io|me|ly|gl|co|to|app|link|shop|site|info|be)"
    r"(?![a-z])(?:/\S*)?",
    re.I,
)
_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+82[\s-]*\d{1,2}|\(?0\d{1,3}\)?)\s*-?\s*\d{3,4}\s*[-\s]\s*\d{4}"
    r"|1[568]\d\d\s*[-\s]\s*\d{4}|\d{4}(?:\s\d{4}){3})(?!\d)"
)
# 전화번호, 계좌번호, 주민등록번호처럼 일곱 자리 넘게 이어진 수. 2030.12.31, 20301231, 12.29-12.31은
# 날짜이고 14:00-15:00은 시각이다.
_DIGITS = re.compile(
    r"(?<!\d)(?<!\d[:.-])"
    r"(?!20\d\d[-.]\d{1,2}[-.]\d{1,2}(?!\d)|20\d{6}(?!\d)|\d{1,2}\.\d{1,2}\.?-\d{1,2}\.\d{1,2}(?!\d))"
    r"\+?\d(?:[-.]?\d){6,}"
)
# "14:00 원장님", "12/31 원서 접수"의 숫자는 금액이 아니다.
_MONEY = re.compile(r"(?<!\d)(?<!\d[:/.,-])(?!20\d{6}(?!\d))\d[\d,]*(?:\s*만)?\s*원(?![장서데])")
# 한국 이름은 대개 세 글자다. '홍길동님', '홍길동 고객님'만 지우고 '원장님' 같은 말은 남긴다.
_NAME = re.compile(
    r"(?<![가-힣\d])(?!오늘|말일|월말|연말|이달|주말|금일|당일|내일|명일|익일|모레|글피|[월화수목금토일]요일|오전|오후|새벽|아침|저녁"
    r"|정오|자정|[가-힣]시에)[가-힣]{3}(?:\s*님|씨(?![가-힣])|\s+(?=(?:고객|회원|환자)님))"
)
# 놓치면 한 번 더 알릴 뿐이지만 잘못 보면 진짜 충돌을 잃는다. "취소하셨다면"이나 "취소 완료 시"처럼 이어지는
# 말은 빼고, "취소되었습니다", "취소 완료", "예약 상태: 취소"처럼 끝맺은 말만 본다.
_CANCELLED = re.compile(
    r"취소(?:가|를)?\s*(?:정상(?:적으로)?\s*)?(?:(?:처리|접수|신청|요청)(?:가|이)?\s*)?"
    r"(?:(?:완료|확정|처리)\s*)?"
    r"(?:(?:되었|됐|되셨|하였|했|하셨|(?:해|하여)\s*드렸)(?:습니다|어요|음(?!에)|으니|사오니)(?!\s*\?)"
    r"|(?:완료|확정|됨)(?=[^\S\n]*(?:$|\n|[^\s\w?]|\d{1,2}\s*[/.월]|안내)))"
    # 취소가 상태의 값이거나 글의 머리말인 표기. "상태: 취소 가능", "[예약취소 안내]"는 아니다.
    r"|(?:상태|현황|결과)\s*[:=]?\s*취소(?=[^\S\n]*(?:$|\n|[^\s\w?/·]))"
    r"|^\s*(?:\[[^\]\n]{1,10}발신\]\s*)?[\[(<]\s*예약\s*취소\s*[\])>]"
    r"|취소(?:된\s*(?:예약|일정|건|상태)\s*(?:입니다|이에요|임(?!\w))"
    r"|하게\s*되었습니다|(?:되어|돼|하게\s*되어)\s*(?:안내|연락|알려)\s*드)"
)
LABELS = re.compile(r"\[(?:주소|번호|금액|이름)\]")


def says_cancelled(text: str) -> bool:
    """무언가 취소됐다고 말하는가. 새 시각도 함께 알리는 글일 수 있어, 이것만으로 버리지는 않는다."""
    return bool(_CANCELLED.search(unicodedata.normalize("NFKC", text)))


def names_a_plan(text: str) -> bool:
    """적힌 이름만 보고 본인 일정의 소식으로 여겨도 되는 글인가.

    광고, 인증 값을 보내는 글, 취소를 알리는 글은 이름이 같아도 그 일정을 지키라는 소식이 아니다. 모델에
    보내지 않을 글보다 좁게 본다. 여기서는 글을 밖으로 보내지 않고, 잘못 빼면 겹친 일정을 놓친다.
    """
    return _clean(text, _SENDS_CODE) is not None and not says_cancelled(text)


def prepare(text: str) -> str | None:
    """모델에 보낼 글을 돌려준다. 보낼 필요가 없으면 None이다.

    인증 값이 든 글, 광고라고 밝힌 글, 때를 말하지 않는 글은 보내지 않는다. 나머지에서도 업무명과 시각을
    읽는 데 필요 없는 것을 지운다. 형식이 정해진 것만 지울 수 있어, 글로 풀어 쓴 개인정보는 남는다.
    """
    cleaned = _clean(text, _AUTH)
    return cleaned if cleaned and _WHEN.search(cleaned) else None


def _clean(text: str, auth: re.Pattern[str]) -> str | None:
    """필요 없는 것을 지운 글. 광고이거나 auth에 맞는 말과 인증 값이 함께 있으면 None이다."""
    # 전각으로 적은 수와 기호도 같은 규칙으로 읽는다. "①2시"의 ①은 그러다 옆의 수에 붙으므로 먼저 지운다.
    plain = unicodedata.normalize("NFKC", _BULLET.sub(" ", text))
    if len(plain) > MAX_PLAIN:
        # "1월 15일"이 "1월 1"로 잘리지 않게, 잘린 자리에 걸친 말은 통째로 버린다.
        plain = plain[:MAX_PLAIN].rsplit(maxsplit=1)[0]
    text = " ".join(_RELAYED.sub("", plain).split())
    if _AD.match(text):
        return None
    for pattern, label in (
        (_MAIL, "[주소]"),
        (_LINK, "[주소]"),
        (_PASSWORD, r"\1[번호]"),
        (_PHONE, "[번호]"),
        (_DIGITS, "[번호]"),
        (_MONEY, "[금액]"),
        (_NAME, "[이름] "),
    ):
        text = pattern.sub(label, text)
    text = " ".join(text.split())
    if auth.search(text) and _CODE.search(text):
        return None
    return text
