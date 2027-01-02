"""Conservative matches for public searches. Ambiguity belongs to the planner."""

import re
from datetime import date

# Require word boundaries on both sides, including the end of a Korean particle.
_END = r"(?:으로|로|만|을|를|인|에|이고|하고|으로만)?(?!\w)"
_SORT = {
    "asc": r"낮은\s*가격\s*순|가격\s*낮은\s*순|(?:가장\s*|제일\s*)?(?:싼|저렴한)\s*순|최저가\s*순|가격\s*오름차순|price\s*low\s*to\s*high",
    "desc": r"높은\s*가격\s*순|가격\s*높은\s*순|비싼\s*순|최고가\s*순|가격\s*내림차순|price\s*high\s*to\s*low",
}
_STOCK = r"재고\s*(?:있음|있는(?:\s*(?:것|거|상품))?)|품절\s*(?:상품\s*)?제외|in\s+stock"
_NEGATIVE = re.compile(
    r"없이|제외|말고|빼|하지|지\s*[마말]|해제|아닌|아니|없음|없는|또는|혹은|포함|배송비|할인|쿠폰|"
    r"대신|싫|취소|않|그만|(?<!\w)안\s|\b(no|not|without|or|off|except|don't)\b",
    re.I,
)
_DAY = re.compile(
    r"(?<!\d)(?:(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일|(\d{4})-(\d\d)-(\d\d))(?![\dT])"
)


def _mentions(phrase: str, text: str) -> bool:
    return bool(re.search(rf"(?<!\w)(?:{phrase}){_END}", text, re.I))


def query(goal: str, host: str, names: tuple[str, ...]) -> str | None:
    """Take a quoted term or one token immediately before 검색 on a named site."""
    sites = "|".join(map(re.escape, (host, *names)))
    match = re.fullmatch(
        rf"""(?:https://)?(?:{sites})/?\s*에서\s+(?:"([^"]+)"|'([^']+)'|“([^”]+)”|([\w.+-]+))"""
        r"(?:을|를)?\s+검색(?:해\s*(?:줘|주세요)|하기)?(?:[,.!? ]+.*)?",
        goal.strip(),
        re.I,
    )
    if not match or goal.count("검색") != 1:
        return None
    # A bare token ending in a particle can itself be a word (e.g. 노을).
    if match[4] and match[4].endswith(("을", "를")):
        return None
    term = next(s for s in match.groups() if s is not None)
    if re.search(
        r"비밀|인증|주소|전화|주민|카드번호|토큰|이메일|패스워드|(?:이랑|하고|거나|만)$", term
    ):
        return None
    return term


def uncertain(text: str) -> bool:
    # 품절 제외 is one positive stock filter. A second negation still vetoes it.
    rest = re.sub(rf"(?<!\w)(?:{_STOCK}){_END}", " ", text, flags=re.I)
    return bool(_NEGATIVE.search(rest)) or sum(_mentions(p, text) for p in _SORT.values()) > 1


def stock_requested(text: str, label: str) -> bool:
    return (_mentions(_STOCK, text) or _mentions("available", text)) and bool(
        re.fullmatch(_STOCK + "|available", label, re.I)
    )


def matches_sort(text: str, label: str) -> bool:
    for phrase in _SORT.values():
        if re.fullmatch(phrase, label, re.I):
            return _mentions(phrase, text)
    # 가격순 alone doesn't specify whether low or high prices come first.
    if label == "가격순" and any(_mentions(p, text) for p in _SORT.values()):
        return False
    return len(label) >= 2 and _mentions(re.escape(label), text)


def dates(text: str, fields: list[str]) -> dict[str, str]:
    """Only use full dates. A range needs an explicit separator and start/end fields."""
    matches = list(_DAY.finditer(text))
    if len(matches) != len(fields) or not fields:
        return {}
    try:
        days = [date(*(int(x) for x in m.groups() if x)) for m in matches]
    except ValueError:
        return {}
    if len(fields) == 1:
        return {fields[0]: days[0].isoformat()}
    if (
        set(fields) == {"date:start_date", "date:end_date"}
        and days[0] <= days[1]
        and text[matches[0].end() : matches[1].start()].strip() in {"~", "부터", "-", "–"}
    ):
        return {"date:start_date": days[0].isoformat(), "date:end_date": days[1].isoformat()}
    return {}
