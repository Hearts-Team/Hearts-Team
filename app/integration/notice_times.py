"""모델이 알림에서 읽은 시각을, 근거로 든 표현과 다시 대조한다. 모델은 부르지 않는다."""

import calendar
import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

# 시간대가 없는 표현은 한국 시각으로 읽는다.
SEOUL = ZoneInfo("Asia/Seoul")

# 이보다 먼 시각은 연도를 잘못 짐작한 것으로 본다. 오늘 지난 시각을 내년으로 답한 것도 걸러진다.
FARTHEST = timedelta(days=300)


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
    # 0001년 같은 값은 시간대를 바꾸다 오류가 난다.
    if at is None or not 2000 <= at.year <= 2100:
        return None
    said = [word for word in words if word.strip()]
    if not said or not all(_quoted(word, text) for word in said):
        return None
    phrase, local = " ".join(said), at.astimezone(SEOUL)
    # 연도가 적혀 있으면 짐작한 것이 아니다.
    known = _FULL_DATE.search(phrase) or _COMPACT.search(phrase)
    if at < received - timedelta(days=1) or (at > received + FARTHEST and not known):
        return None
    if not deadline:
        # "2시~4시"에 시작하는 일은 4시에 시작하지 않는다.
        phrase = _UNTIL.sub(lambda f: f[1] if re.search("[:시]", f[1]) else f"{f[1]}시", phrase)
    today = received.astimezone(SEOUL).date()
    days = _days(phrase, today) | _left(phrase, today)
    if deadline:
        days |= _period_ends(phrase, today)
    clocks = _clocks(phrase)
    clock, day = (local.hour, local.minute), local.date()
    # "31일 24시"와 "31일 자정까지"는 달력으로는 다음 날 0시다.
    ends_day = bool(_DAY_END.search(phrase if clocks else text))
    if deadline and ends_day and clock == (0, 0) and day in days:
        # 모델이 31일 0시라고 답했다. 0시라고 따로 적혀 있거나 "30일~31일 자정"처럼 30일의 끝일 수도 있으면
        # 늦추지 않는다. 다만 이미 지난 때를 마감이라고 알려 오지는 않는다.
        before = day - timedelta(days=1) in days and at > received
        if not before and not _ZERO.search(phrase if clocks else text):
            return at + timedelta(days=1)
    if clocks:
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
    if clock in _clocks(text) or re.search(r"오전|오후|아침|점심|낮|퇴근|저녁|밤|새벽", phrase):
        return at
    return datetime.combine(day, time(23, 59), SEOUL)


def may_mean(at: datetime, text: str, received: datetime, *, hour: bool) -> bool:
    """글이 이 때의 일을 말할 수 있는가. 날짜나 시각이 적혀 있는데 맞지 않을 때만 아니라고 한다."""
    local = at.astimezone(SEOUL)
    days = _days(text, received.astimezone(SEOUL).date())
    clocks = _clocks(text) if hour else set()
    return (not days or local.date() in days) and (
        not clocks or (local.hour, local.minute) in clocks
    )


def names_time(at: datetime, text: str, received: datetime) -> bool:
    """글에 이 날짜와 시각이 모두 적혀 있는가."""
    local = at.astimezone(SEOUL)
    days = _days(text, received.astimezone(SEOUL).date())
    return local.date() in days and (local.hour, local.minute) in _clocks(text)


def names_another(at: datetime, text: str, received: datetime) -> bool:
    """글에 이 때와 다른 날짜나 시각도 적혀 있는가. "3시"는 오전과 오후 가운데 어느 쪽이어도 같게 본다."""
    local = at.astimezone(SEOUL)
    days = {(day.month, day.day) for day in _days(text, received.astimezone(SEOUL).date())}
    clocks = {(hour % 12, minute) for hour, minute in _clocks(text)}
    return bool(days - {(local.month, local.day)} or clocks - {(local.hour % 12, local.minute)})


def states_day(deadline: datetime, text: str, received: datetime) -> bool:
    """글에 이 마감의 날짜가 적혀 있는가. 시각은 보지 않는다."""
    local, today = deadline.astimezone(SEOUL), received.astimezone(SEOUL).date()
    days = _days(text, today) | _left(text, today) | _period_ends(text, today)
    # 0시 마감은 전날로 적혀 있을 수 있다.
    return not days.isdisjoint({local.date(), (local - timedelta(minutes=1)).date()})


def _quoted(word: str, text: str) -> bool:
    """글에 그대로 있는가. "11월 30일"에서 "1월 30일"을 옮긴 것처럼 수를 자른 것은 아니다."""
    word = "".join(word.split())
    before = r"(?<!\d)" if word[0].isdigit() else ""
    after = r"(?!\d)" if word[-1].isdigit() else ""
    # 띄어쓰기가 달라도 찾되, "12/30 14:00"의 두 수를 붙여 읽지 않게 글은 그대로 둔다.
    return bool(re.search(before + r"\s*".join(map(re.escape, word)) + after, text))


_DAY_END = re.compile(r"자정|24\s*시(?!간)|24:00|밤\s*12\s*시")
_ZERO = re.compile(r"(?<!\d)0{1,2}(?:\s*시|:00)")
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
    # "3시 2층"의 2나 "15시 12/30"의 12는 분이 아니다. '분'이 있거나 "15시30"처럼 붙여 쓴 것만 읽는다.
    r"(?:\s*시(?!간)(?:\s*(\d{1,2})\s*분|(\d{2})(?!\d|\s*[월일시:~/.-])|\s*(반))?|:(\d{2}))"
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
    for part, digits, minutes, attached, half, colon in _CLOCK.findall(phrase):
        hour, minute = int(digits), 30 if half else int(minutes or attached or colon or 0)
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
_LAST_DAY = r"(?:의\s*)?마지막\s*날"
_MONTH_END = re.compile(rf"(?<!\d)(\d{{1,2}})\s*월\s*(?:말일?|{_LAST_DAY})")
_AFTER = re.compile(r"(?<!\d)(\d{1,2})\s*일\s*(?:이내|후|뒤)")
# "3일 남았습니다"는 남은 날이고 "31일 남산한의원"은 날짜다. "30일 남은 좌석"은 어느 쪽인지 몰라 둘 다로 읽는다.
_REMAINS = r"(?:밖에\s*(?:안\s*)?)?남(?:[았음습으네]|아\s*있|겨\s*두|지\s*않|(?![가-힣]))"
_DAY = re.compile(rf"(?<!\d)(\d{{1,2}})\s*일(?!\s*(?:간|이내|전|후|뒤|동안|{_REMAINS}))")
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
    if re.search(rf"월말|말일|(?:이달|이번\s*달|다음\s*달)\s*(?:말|안|까지|{_LAST_DAY})", phrase):
        found |= {_last(*month) for month in months}
    if re.search(r"연말|올해", phrase):
        found.add(date(today.year, 12, 31))
    if not found:
        wanted = {"월화수목금토일".index(a or b) for a, b in _WEEKDAY.findall(phrase)}
        ahead = (today + timedelta(days=n) for n in range(8))
        found = {day for day in ahead if day.weekday() in wanted}
    return found


# "하루 남았습니다", "D-1", "마감 3일 전입니다". "하루 전까지"는 남은 날이 아니라 조건이다.
_NATIVE = {"하루": 1, "이틀": 2, "사흘": 3, "나흘": 4, "일주일": 7, "열흘": 10}
_LEFT = re.compile(
    rf"(?:({'|'.join(_NATIVE)})|(?<!\d)(\d{{1,2}})\s*일)"
    rf"\s*(?:{_REMAINS}|(?:밖에\s*안\s*)?남은|앞으로|전(?=\s*(?:입니다|이에요|$|[^\w\s])))"
)
_D_DAY = re.compile(r"(?<![a-z\d])d\s*[-–]\s*(?:(\d{1,3})(?!\d|[-:./]\d)|day)", re.I)


def _left(phrase: str, today: date) -> set[date]:
    """며칠 남았다고 말한 날. 세는 방법이 보낸 곳마다 달라, 일정과 이름으로 이을 때는 쓰지 않는다."""
    counts = [_NATIVE.get(word) or int(digits) for word, digits in _LEFT.findall(phrase)]
    counts += [int(digits or 0) for digits in _D_DAY.findall(phrase)]
    return {today + timedelta(days=n) for n in counts}


_IN_MONTH = re.compile(r"(?<!\d)(\d{1,2})\s*월\s*(?:까지|(?:안|내|중)(?:에|으로|까지)|중(?!\w))")
_THIS_YEAR = re.compile(
    rf"연내|금년(?!도)|금년도\s*(?:말|{_LAST_DAY})|(?:올해|당해)\s*(?:안|내|중)"
)
_YEAR_END = re.compile(r"(20\d\d)\s*년\s*(?:말|까지|(?:안|내|중)에)")


def _period_ends(phrase: str, today: date) -> set[date]:
    """'12월까지'나 '연내'처럼 기간만 말한 마감의 마지막 날. 예약한 날은 이렇게 말하지 않는다."""
    years = (today.year, today.year + 1)
    months = [int(month) for month in _IN_MONTH.findall(phrase)]
    found = {_last(year, month) for month in months if 1 <= month <= 12 for year in years}
    found |= {date(int(year), 12, 31) for year in _YEAR_END.findall(phrase)}
    if _THIS_YEAR.search(phrase):
        found.add(date(today.year, 12, 31))
    if re.search(r"(?<!다음)(?<!다음\s)주말", phrase):
        sunday = today + timedelta(days=6 - today.weekday())
        found |= {sunday - timedelta(days=1), sunday}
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
