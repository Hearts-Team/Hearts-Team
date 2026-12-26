"""도구 선택, 실제 실행, 최종 답 형식과 마지막 값의 일치를 구분한다."""

import re
import unicodedata
from collections import Counter

from .cases import CASES, DATA


def label(name: str, key: object) -> str:
    # 가상 자료에 없는 모델 출력은 기록하지 않는다.
    if name not in DATA:
        return "?"
    if not isinstance(key, str) or key not in DATA[name]:
        return f"{name}:?"
    return f"{name}:{key}"


def last_value(cid: str, text: str) -> str:
    """설명을 붙인 답에서 비교할 마지막 값만 추출한다. 업무 성공 판정에는 쓰지 않는다."""
    text = text.replace("*", "").replace(chr(96), "").rstrip(" .\n")
    if cid in {"A2", "B2", "C1", "D2"}:
        numbers = re.findall(r"(?<![\dA-Za-z.-])(\d{1,6})(?![\d:.])", text)
        value = numbers[-1] if numbers else "?"
        if cid == "C1":
            rooms = re.findall(r"D15|S82|H24", text.upper())
            return (rooms[-1] if rooms else "?") + "/" + value
        return value
    times = re.findall(r"(?<!\d)(오전|오후)?\s*([01]?\d|2[0-3])\s*[:시]\s*([0-5]?\d)(?!\d)", text)
    if not times:
        return "?"
    period, hh, mm = times[-1]
    hour = int(hh)
    if period == "오후" and hour < 12:
        hour += 12
    if period == "오전" and hour == 12:
        hour = 0
    value = f"{hour:02d}:{int(mm):02d}"
    if cid == "A3":
        days = re.findall(r"([월화수목금토일])(?:요일|(?=\s*/))", text)
        return (days[-1] if days else "?") + "/" + value
    return value


def score(
    cid: str, turns: list[list[str]], executed: list[str], completed: bool, answer: str
) -> dict[str, bool]:
    case = CASES[cid]
    proposed = [item for turn in turns for item in turn]

    def names(items):
        return Counter(item.partition(":")[0] for item in items)

    # 모델 응답이 없으면 도구를 생략한 정답으로 세지 않는다.
    selected = bool(turns) and names(proposed) == names(case.calls)
    exact = selected and Counter(proposed) == Counter(executed) == Counter(case.calls)
    if cid.startswith("D"):
        # 첫 조회의 결과를 본 뒤에만 두 번째 인자를 결정할 수 있다.
        exact = exact and [t for t in turns if t] == [[c] for c in case.calls]
        exact = exact and tuple(executed) == case.calls

    text = unicodedata.normalize("NFKC", answer)
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    strict = completed and re.sub(r"\s", "", text) == case.answer
    return {
        "selected": selected,
        "exact": exact,
        "answer": strict,
        "value": completed and last_value(cid, text) == case.answer,
        "success": exact and strict,
    }
