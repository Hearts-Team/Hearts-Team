"""기능이 공개한 동의 표현으로 읽기 범위를 대조한다. 알 수 없는 구문은 허용하지 않는다."""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Literal

from app.contracts import Task

from .read_plan import Match


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text))


class ReadTerms:
    """단순 조회용 어휘. 부정·인용·선후 조건은 해당 기능의 별도 검증기가 필요하다."""

    def __init__(
        self,
        names: Mapping[str, Sequence[str]],
        *,
        modifiers: Sequence[str] = (),
        ambiguous: Sequence[str] = (),
    ):
        self._words: dict[str, str | None] = {}
        for name, phrases in [*names.items(), (None, modifiers)]:
            for phrase in (name, *phrases) if name is not None else phrases:
                key = _compact(phrase)
                if not key or self._words.setdefault(key, name) != name:
                    raise ValueError("빈 표현이나 뜻이 겹치는 표현은 등록할 수 없습니다.")
        self._pattern = re.compile(
            "|".join(map(re.escape, sorted(self._words, key=len, reverse=True)))
        )
        self._ambiguous = {_compact(text) for text in ambiguous}
        self._names = frozenset(names)

    def _labels(self, text: str) -> set[str] | None:
        text = _compact(text)
        found = set()
        pos = 0
        while pos < len(text):
            word = self._pattern.match(text, pos)
            if not word or word.end() == pos:
                return None
            if label := self._words[word.group()]:
                found.add(label)
            pos = word.end()
        return found

    def match(self, name: str):
        if name not in self._names:
            raise ValueError("등록되지 않은 조회 항목입니다.")

        def check(task: Task, fragment: str) -> Match:
            if task.constraints:
                return "denied"
            if _compact(task.goal) in self._ambiguous:
                return "ask"
            labels = self._labels(fragment)
            return "required" if labels and name in labels else "denied"

        return check

    def coverage(self, task: Task, labels: tuple[str, ...]) -> Literal["complete", "unclear"]:
        if not labels or task.constraints:
            return "unclear"
        if _compact(task.goal) in self._ambiguous:
            return "complete" if set(labels) <= self._names else "unclear"
        return "complete" if set(labels) == self._labels(task.goal) else "unclear"
