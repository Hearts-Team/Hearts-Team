"""알림의 글에서 지울 것을 지우고, 글에 적힌 날짜와 시각을 읽는다. 모델은 부르지 않는다."""

import calendar
import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

# 시간대가 없는 표현은 한국 시각으로 읽는다.
SEOUL = ZoneInfo("Asia/Seoul")

# 이보다 먼 시각은 연도를 잘못 짐작한 것으로 본다. 오늘 지난 시각을 내년으로 답한 것도 걸러진다.
FARTHEST = timedelta(days=300)

# 통신사가 맨 앞에 붙이는 표시. 광고 표시는 그 뒤에 온다.
_RELAYED = re.compile(r"^\s*\[[^\]]{1,10}발신\]\s*")
_AD = re.compile(r"[(\[]\s*광고\s*[)\]]")
_AUTH = re.compile(
    r"인증|본인\s*확인|(?:보안|로그인|승인)\s*(?:코드|번호)|확인\s*번호|(?<![a-z])otp(?![a-z])"
    r"|(?:verification|security|login|access)\s+code|passcode",
    re.I,
)
# 인증 문자에 적히는 값. 날짜, 시각, 연도는 아니다.
_CODE = re.compile(r"(?<![\d:/.-])(?!20\d{6}(?!\d))\d{4,8}(?![\d:/.-]|\s*년)")
_PASSWORD = re.compile(
    r"((?:비밀\s*번호|비번|암호|(?:확인|접속|출입|입장)\s*코드)\s*[은는이가:]*\s*)[a-z0-9*#]{3,}",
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
    r"(?<![가-힣])(?!오늘|내일|모레|[월화수목금토일]요일)[가-힣]{3}"
    r"(?:\s*님|\s+(?=(?:고객|회원|환자)님))"
)
LABELS = re.compile(r"\[(?:주소|번호|금액|이름)\]")


def prepare(text: str) -> str | None:
    """모델에 보낼 글을 돌려준다. 보낼 필요가 없으면 None이다.

    인증 값이 든 글, 광고라고 밝힌 글, 때를 말하지 않는 글은 보내지 않는다. 나머지에서도 업무명과 시각을
    읽는 데 필요 없는 것을 지운다. 형식이 정해진 것만 지울 수 있어, 글로 풀어 쓴 개인정보는 남는다.
    """
    text = " ".join(_RELAYED.sub("", text).split())
    if _AD.match(text) or (_AUTH.search(text) and _CODE.search(text)):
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
    return text if _WHEN.search(text) else None


def confirm(
    at: datetime | None,
    words: list[str],
    text: str,
    received: datetime,
    *,
    deadline: bool = False,
) -> datetime | None:
    """모델이 답한 시각을 근거로 든 표현과 대조한다. 표현이 글에 없거나 시각과 맞지 않으면 None이다.

    마감은 날짜만 적혀 있어도 받고 그날의 끝으로 본다.
    """
    said = [word for word in words if word.strip()]
    if at is None or not said or not all(_quoted(word, text) for word in said):
        return None
    if not -timedelta(days=1) <= at - received <= FARTHEST:
        return None
    phrase, local = " ".join(said), at.astimezone(SEOUL)
    if not deadline:
        # "2시~4시"에 시작하는 일은 4시에 시작하지 않는다.
        phrase = _UNTIL.sub(lambda f: f[1] if re.search("[:시]", f[1]) else f"{f[1]}시", phrase)
    days = _days(phrase, received.astimezone(SEOUL).date())
    clocks = _clocks(phrase)
    clock, day = (local.hour, local.minute), local.date()
    if clocks:
        # "31일 24시"와 "31일 자정까지"는 달력으로는 다음 날 0시다.
        ends_day = bool(re.search(r"자정|24\s*시|24:00|밤\s*12\s*시", phrase))
        if ends_day and clock == (0, 0) and day not in days:
            day -= timedelta(days=1)
        elif clock not in clocks and not (ends_day and deadline and clock == (23, 59)):
            return None
        return at if day in days else None
    if not deadline:
        return None
    if day not in days and clock == (0, 0):
        day -= timedelta(days=1)
    if day not in days:
        return None
    # 근거에서 시각을 빼고 옮겼거나 "내일 오전까지"처럼 대략 적혀 있으면, 늦춰서 알리지 않는다.
    if clock in _clocks(text) or re.search(r"오전|오후|아침|낮|저녁|밤|새벽", phrase):
        return at
    return datetime.combine(day, time(23, 59), SEOUL)


def _quoted(word: str, text: str) -> bool:
    """글에 그대로 있는가. "11월 30일"에서 "1월 30일"을 옮긴 것처럼 수를 자른 것은 아니다."""
    word = "".join(word.split())
    before = r"(?<!\d)" if word[0].isdigit() else ""
    after = r"(?!\d)" if word[-1].isdigit() else ""
    # 띄어쓰기가 달라도 찾되, "12/30 14:00"의 두 수를 붙여 읽지 않게 글은 그대로 둔다.
    return bool(re.search(before + r"\s*".join(map(re.escape, word)) + after, text))


_KOREAN_HOURS = (
    "열두",
    "열한",
    "한",
    "두",
    "세",
    "네",
    "다섯",
    "여섯",
    "일곱",
    "여덟",
    "아홉",
    "열",
)
_KOREAN_HOUR = re.compile(rf"(?<![가-힣])({'|'.join(_KOREAN_HOURS)})\s*시(?!간)")
_PART = "오전|오후|새벽|아침|낮|저녁|밤"
_HOUR_RANGE = re.compile(rf"({_PART})?\s*(?<!\d)(\d{{1,2}})\s*[~∼–-]\s*(\d{{1,2}})\s*시(?!간)")
_AT = r"(?::\d{2}|\s*시(?:\s*\d{1,2}\s*분|\s*반)?)"
_UNTIL = re.compile(
    rf"(?<![\d/.-])(\d{{1,2}}{_AT}?)\s*[~∼–-]\s*(?:{_PART})?\s*\d{{1,2}}{_AT}(?!간)"
)
_ENGLISH = re.compile(r"(?<!\d)(\d{1,2})(:\d{2})?\s*([ap])\.?m(?![a-z])", re.I)
_CLOCK = re.compile(
    rf"({_PART})?\s*(?<![\d:])(\d{{1,2}})"
    r"(?:\s*시(?!간)(?:\s*(\d{1,2})(?!\d|\s*[시:~-])(?:\s*분)?|\s*(반))?|:(\d{2}))"
)


def _clocks(phrase: str) -> set[tuple[int, int]]:
    """적힌 표현이 뜻할 수 있는 (시, 분) 모두. '3시'처럼 오전인지 모르면 둘 다 담는다."""
    hours = dict(zip(_KOREAN_HOURS, (12, 11, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10), strict=True))
    phrase = _KOREAN_HOUR.sub(lambda found: f"{hours[found[1]]}시", phrase)
    phrase = _ENGLISH.sub(
        lambda f: f"{'오전' if f[3] in 'aA' else '오후'} {f[1]}{f[2] or '시'}", phrase
    )
    phrase = _HOUR_RANGE.sub(lambda f: f"{f[1] or ''} {f[2]}시 {f[1] or ''} {f[3]}시", phrase)
    found = {(12, 0)} if "정오" in phrase else set()
    if "자정" in phrase:
        found.add((0, 0))
    for part, digits, minutes, half, colon in _CLOCK.findall(phrase):
        hour, minute = int(digits), 30 if half else int(minutes or colon or 0)
        if hour <= 24 and minute <= 59:
            found.update((h, minute) for h in _hours(part, hour))
    return found


def _hours(part: str, hour: int) -> Iterable[int]:
    if hour > 12:
        return (hour % 24,)
    early, late = hour % 12, hour % 12 + 12
    if part in ("오전", "새벽", "아침"):
        return (early,)
    if part in ("오후", "저녁", "낮"):
        # "낮 11시"만 오전이다.
        return (early,) if part == "낮" and hour in (10, 11) else (late,)
    if part == "밤":
        return (late,) if 6 <= hour < 12 else (early,)
    return (early,) if hour == 0 else (early, late)


_TAIL = r"(?:\s*일)?(?:\s*\([^)]*\))?(?:\s*[~∼–-]\s*(\d{1,2})(?!\d|\s*[월시:./-]))?"
_FULL_DATE = re.compile(
    r"(?<![\d:./-])((?:20)?[2-9]\d)\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})(?!\d|\s*[시:])"
    + _TAIL
)
_COMPACT = re.compile(r"(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)()")
_MONTH_DAY = re.compile(
    r"(?<!\d)(\d{1,2})\s*(?:월|[-./])\s*(\d{1,2})(?!\d|\s*(?:[시:%]|개월))" + _TAIL
)
_MONTH_END = re.compile(r"(?<!\d)(\d{1,2})\s*월\s*말일?")
_AFTER = re.compile(r"(?<!\d)(\d{1,2})\s*일\s*(?:이내|후|뒤)")
_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*일(?!\s*(?:간|이내|전|후|뒤|동안))")
_WEEK = re.compile(r"(이번|다음)\s*주(?:\s*([월화수목금토일])요일)?")
_WEEKDAY = re.compile(r"([월화수목금토일])요일|\(\s*([월화수목금토일])\s*\)")
_RELATIVE = {
    "오늘": 0, "금일": 0, "당일": 0, "내일": 1, "명일": 1, "익일": 1, "모레": 2, "글피": 3,
}  # fmt: skip


def _days(phrase: str, today: date) -> set[date]:
    """적힌 표현이 뜻할 수 있는 날짜 모두. 기간이면 양 끝을 담는다. 어느 쪽인지는 모델이 고른다."""
    found: set[date] = set()
    for pattern in (_COMPACT, _FULL_DATE):
        for year, month, first, last in pattern.findall(phrase):
            years = (int(year) + (0 if len(year) == 4 else 2000),)
            found |= _dates(years, int(month), (first, last))
        phrase = pattern.sub(" ", phrase)
    years = (today.year, today.year + 1)
    for month, first, last in _MONTH_DAY.findall(phrase):
        found |= _dates(years, int(month), (first, last))
    phrase = _MONTH_DAY.sub(" ", phrase)
    for month in _MONTH_END.findall(phrase):
        found |= {_last(year, int(month)) for year in years if 1 <= int(month) <= 12}
    phrase = _MONTH_END.sub(" ", phrase)
    found |= {today + timedelta(days=n) for word, n in _RELATIVE.items() if word in phrase}
    found |= {today + timedelta(days=int(n)) for n in _AFTER.findall(phrase)}
    monday = today - timedelta(days=today.weekday())
    for week, weekday in _WEEK.findall(phrase):
        start = monday + timedelta(days=7 if week == "다음" else 0)
        wanted = ["월화수목금토일".index(weekday)] if weekday else range(7)
        found |= {start + timedelta(days=n) for n in wanted}
    months = list(_months(phrase, today))
    for day in _DAY.findall(phrase):
        for year, month in months:
            found |= _dates((year,), month, (day,))
    if re.search(r"월말|말일|(?:이달|이번\s*달|다음\s*달)(?:\s*말|\s*안|\s*까지)", phrase):
        found |= {_last(*month) for month in months}
    if re.search(r"연말|올해", phrase):
        found.add(date(today.year, 12, 31))
    if not found:
        wanted = {"월화수목금토일".index(a or b) for a, b in _WEEKDAY.findall(phrase)}
        ahead = (today + timedelta(days=n) for n in range(8))
        found = {day for day in ahead if day.weekday() in wanted}
    return found


def _months(phrase: str, today: date) -> Iterator[tuple[int, int]]:
    """달을 밝히지 않은 날짜는 이번 달이나 다음 달이다."""
    following = today.replace(day=1) + timedelta(days=32)
    if not re.search(r"다음\s*달", phrase):
        yield today.year, today.month
    if not re.search(r"이달|이번\s*달", phrase):
        yield following.year, following.month


def _last(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _dates(years: Iterable[int], month: int, days: Iterable[str]) -> set[date]:
    found = set()
    for year in years:
        for day in filter(None, days):
            try:
                found.add(date(year, month, int(day)))
            except ValueError:
                continue
    return found
