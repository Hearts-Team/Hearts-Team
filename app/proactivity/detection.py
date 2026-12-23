"""도움이 필요한 사건 탐지."""

import json
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass

from pydantic import JsonValue

from app.contracts import Event

# LLM 비용을 재기 전까지 쓰는 임시 한도. 단위는 글자 수다.
MAX_VALUE = 4_000
MAX_TEXT = 12_000


@dataclass(frozen=True)
class Notice:
    """어떤 서비스에서 왔는지 몰라도 읽을 수 있는 소식. 원본은 event에 그대로 있다."""

    event: Event
    text: str
    truncated: bool


@dataclass(frozen=True)
class Unreadable:
    """읽지 못한 소식. 조용히 사라지지 않도록 이유와 함께 남긴다."""

    event: Event
    reason: str


def _fields(value: JsonValue, path: str = "") -> Iterator[tuple[str, JsonValue]]:
    """겹친 구조를 (필드 이름, 값)으로 펼친다. 비어 있는 목록이나 객체도 값으로 남긴다."""
    if isinstance(value, dict) and value:
        for key, inner in value.items():
            yield from _fields(inner, f"{path}.{key}" if path else key)
    elif isinstance(value, list) and value:
        for index, inner in enumerate(value):
            yield from _fields(inner, f"{path}[{index}]")
    else:
        yield path, value


def _quote(value: JsonValue) -> str:
    # 값 안의 줄바꿈이 다른 필드처럼 보이지 않게 한 줄로 만든다.
    return json.dumps(value, ensure_ascii=False)


def read(event: Event) -> Notice:
    """내용의 뜻을 해석하지 않고 모든 필드의 이름과 값을 한 줄씩 적는다."""
    lines: list[str] = []
    size = 0
    truncated = False
    for name, value in _fields(event.payload) if event.payload else ():
        if isinstance(value, str) and len(value) > MAX_VALUE:
            line = f"{_quote(value[:MAX_VALUE])} (잘림, 원래 {len(value)}자)"
            truncated = True
        else:
            line = _quote(value)
        line = f"{_quote(name)[1:-1]}: {line}"
        if size + len(line) > MAX_TEXT:
            lines.append("(이후 필드 생략)")
            truncated = True
            break
        lines.append(line)
        size += len(line) + 1
    return Notice(event=event, text="\n".join(lines), truncated=truncated)


def read_all(events: Iterable[Event]) -> tuple[list[Notice], list[Unreadable]]:
    """하나를 읽지 못해도 나머지를 계속 읽는다."""
    notices: list[Notice] = []
    failures: list[Unreadable] = []
    for event in events:
        try:
            notices.append(read(event))
        except Exception as error:
            failures.append(Unreadable(event, type(error).__name__))
    return notices, failures


# 광고를 보낼 때 함께 적는 수신거부 안내. 본문에 흔히 쓰는 표현만 둔다.
OPT_OUT = ("수신거부", "수신 거부", "unsubscribe")


@dataclass(frozen=True)
class Mute:
    """사용자가 보지 않겠다고 정한 소식.

    value가 없으면 그 서비스 전체다. 있으면 어느 필드든 값이 value와 똑같은 소식만이다.
    서비스마다 보낸 사람의 필드 이름이 달라서 이름 대신 값으로 비교한다.
    """

    source: str
    value: str | None = None


@dataclass(frozen=True)
class Skipped:
    """LLM에 넘기지 않은 소식. 잘못 걸렀는지 나중에 확인할 수 있게 이유를 남긴다."""

    notice: Notice
    reason: str


def _declared_ad(event: Event) -> bool:
    """보낸 쪽이 광고라고 밝혔는가. 단어가 들어 있는 것만으로는 판단하지 않는다."""
    texts = [value for _, value in _fields(event.payload) if isinstance(value, str)]
    return any(text.lstrip().startswith("(광고)") for text in texts) and any(
        phrase in text.lower() for text in texts for phrase in OPT_OUT
    )


def skip_reason(notice: Notice, mutes: Collection[Mute] = ()) -> str | None:
    """분명히 필요 없는 소식이면 이유를, 조금이라도 애매하면 None을 돌려준다.

    mutes에는 이 소식을 받은 사용자가 정한 것만 넣는다.
    """
    event = notice.event
    for mute in mutes:
        if mute.source == event.source and (
            mute.value is None or any(v == mute.value for _, v in _fields(event.payload))
        ):
            return "사용자가 끔"
    if _declared_ad(event):
        return "보낸 쪽이 광고라고 밝힘"
    return None


def screen(
    notices: Iterable[Notice], mutes: Collection[Mute] = ()
) -> tuple[list[Notice], list[Skipped]]:
    """LLM에 넘길 소식과 거른 소식으로 나눈다."""
    passed: list[Notice] = []
    skipped: list[Skipped] = []
    for notice in notices:
        reason = skip_reason(notice, mutes)
        if reason is None:
            passed.append(notice)
        else:
            skipped.append(Skipped(notice, reason))
    return passed, skipped
