"""관측을 읽어 질의마다 실제 의존 순서로 잇는다. 제품과 모델을 부르지 않는다.

입력과 어긋나는 관측은 Violation으로 거부한다. 빠졌거나 애매한 연결은 추측하지 않고 남겨 둔다.
"""

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from app.contracts import Scope
from tools.memory_lab.adapters import origin
from tools.memory_lab.schema import (
    EVENTS,
    QUERIES,
    Effect,
    EventRow,
    Manifest,
    QueryRow,
    Time,
    TraceRow,
    Violation,
    iter_rows,
    read_manifest,
    validate_run,
)

TRACE = "observed/trace.jsonl"
SPOKEN = re.compile(r" \(\d{4}-\d{2}-\d{2} .요일에 한 말\)$")


class _Extra(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class Memo(_Extra):
    """저장, 조회, 모델 요청, Context에 나온 기억 하나."""

    number: int | None = None
    key: str | None = None
    event_id: UUID | None = None
    text: str | None = None
    source: str | None = None
    about_user: bool | None = None
    expires_at: Time | None = None

    @property
    def event(self) -> UUID | None:
        if self.event_id is None and self.source is not None:
            return (found := origin(self.source)) and UUID(found)
        return self.event_id


class Moment(_Extra):
    type: Literal["attempt", "applied", "external_edit", "reread", "approval", "unknown_result"]
    operation_id: str | None = None
    at: Time


class Decision(_Extra):
    kind: str
    args: dict[str, JsonValue]


class Extra(_Extra):
    """단계별 추가 키. 없거나 null이면 관측하지 못한 것이다."""

    cursor: str | None = None
    resend: bool | None = None
    stored: list[Memo] | None = None
    deleted: list[str] | None = None
    scope: str | None = None
    rows: list[Memo] | None = None
    # 선별 모델이 고르지 않아도 제품이 넘기는 본인 기억. selected에도 들어 있다.
    always: list[UUID] | None = None
    selected: list[UUID] | None = None
    count: int | None = None
    memories: list[Memo] | None = None
    decision: Decision | None = None
    text: str | None = None
    applied: list[Effect] | None = None
    timeline: list[Moment] | None = None


@dataclass(frozen=True, eq=False)
class Seen:
    """관측 한 줄. seq는 재생한 접두 구간의 끝이다."""

    line: int
    row: TraceRow
    extra: Extra
    seq: int
    attempt: int

    @property
    def clear(self) -> bool:
        """보낸 기억을 하나도 빠짐없이 원본에 이을 수 있는지."""
        memories = self.extra.memories
        if memories is None or self.row.detail.reason == "unknown_source":
            return False
        if self.extra.count not in (None, len(memories)):
            return False
        if any(m.event is None or m.text is None for m in memories):
            return False
        if self.row.stage == "context" or self.row.detail.phase == "answer":
            return True
        numbers = {m.number for m in memories}
        return (
            None not in numbers and len(numbers) == len(memories) and all(m.key for m in memories)
        )


class Arrival(NamedTuple):
    seq: int
    event_id: UUID


@dataclass(frozen=True)
class View:
    """질의 하나와 그 질의에 영향을 준 같은 Scope의 도착과 관측."""

    query: QueryRow
    arrivals: list[Arrival]
    said: dict[UUID, str]
    before: list[Seen]
    rows: list[Seen]


@dataclass(frozen=True)
class Observation:
    manifest: Manifest
    views: list[View]
    rows: list[Seen]


def quotes(text: str, original: str) -> bool:
    """저장한 글이 원문의 부분을 순서대로 옮긴 것인지. 제품이 붙인 날짜와 생략 표시는 뺀다."""
    body, end = SPOKEN.sub("", text), 0
    if body in original:
        return True
    for part in body.split(" … "):
        start = original.find(part, end)
        if start < 0:
            return False
        end = start + len(part)
    return True


class _Case:
    def __init__(self) -> None:
        self.events: list[EventRow] = []
        self.first: dict[UUID, tuple[int, Scope]] = {}
        self.said: dict[UUID, str] = {}

    def add(self, row: EventRow) -> None:
        self.events.append(row)
        self.first.setdefault(row.event.event_id, (row.seq, row.event.scope))
        if row.event.source == "conversation":
            self.said[row.event.event_id] = str(row.event.payload["text"])

    def check(self, row: TraceRow, extra: Extra, query: QueryRow | None) -> str | None:
        """입력과 어긋나면 규칙 이름을 돌려준다."""
        detail = row.detail
        ids = set(row.ids)
        seq = detail.through_seq
        if query is None:
            if row.stage not in ("collect", "store", "model"):
                return "missing_query"
            if not seq or seq > len(self.events):
                return "unknown_seq"
            arrived = self.events[seq - 1]
            event, scope, at = arrived.event.event_id, arrived.event.scope, arrived.arrived_at
            if row.stage != "model" and ids - {event}:
                return "event_mismatch"
            if extra.resend is not None and extra.resend != (self.first[event][0] < seq):
                return "resend_mismatch"
        else:
            scope, at = query.scope, query.at
            if seq != query.through_seq and (seq is not None or row.status != "not_run"):
                return "prefix_mismatch"
            seq = query.through_seq
        if (detail.at is None and row.status != "not_run") or (detail.at and detail.at < at):
            return "time_mismatch"
        if row.stage == "model" and detail.phase is None:
            return "missing_phase"
        if extra.scope is not None and extra.scope != _namespace(scope):
            return "scope_mismatch"
        memos = [*(extra.stored or []), *(extra.rows or []), *(extra.memories or [])]
        named = {memo.event for memo in memos} - {None}
        for found in {*row.ids, *(extra.selected or []), *(extra.always or []), *named}:
            if found not in self.first:
                return "unknown_event"
            if self.first[found][0] > seq:
                return "future_event"
            if self.first[found][1] != scope:
                return "scope_mismatch"
        linked = extra.rows if row.stage == "retrieve" else extra.memories
        if detail.reason == "unknown_source":
            linked = None
        # 권한이 없어 돌려주지 않은 기억은 ID만 남는다.
        if linked is not None and (linked or row.status == "ok") and named != ids:
            return "ids_mismatch"
        selected = set(extra.selected or [])
        if not selected.issubset(ids):
            return "selected_not_read"
        if extra.always:
            always = set(extra.always)
            if not always.issubset(ids):
                return "always_not_read"
            if extra.selected is not None and not always.issubset(selected):
                return "always_not_selected"
        if any(self._forged(memo) for memo in memos):
            return "source_mismatch"
        return None

    def _forged(self, memo: Memo) -> bool:
        """적힌 원본에는 없고 다른 사건에 있는 말이다."""
        own = self.said.get(memo.event) if memo.event else None
        if own is None or memo.text is None or quotes(memo.text, own):
            return False
        return any(quotes(memo.text, other) for other in self.said.values())


def _namespace(scope: Scope) -> str:
    account = scope.account_id or "none"
    return f"memories.{scope.user_id}.{scope.assistant_id}.{account}"


def _read(path: Path, cases: dict[str, _Case], queries: dict[tuple, QueryRow]) -> Iterator[Seen]:
    once = set()
    for line, row in enumerate(iter_rows(path, TraceRow), 1):

        def broken(rule: str, line: int = line) -> Violation:
            return Violation(path.name, line, rule)

        if (case := cases.get(row.case_id)) is None:
            raise broken("unknown_case")
        query = queries.get((row.case_id, row.query_id))
        if row.query_id is not None and query is None:
            raise broken("unknown_query")
        try:
            extra = Extra.model_validate_json(row.detail.model_dump_json())
        except ValidationError:
            raise broken("invalid_detail") from None
        if rule := case.check(row, extra, query):
            raise broken(rule)
        seq = query.through_seq if query else row.detail.through_seq
        attempt = row.detail.attempt or 1
        # 같은 시도의 결과가 둘이면 어느 쪽을 채점할지 정할 수 없다.
        site: Any = (row.case_id, row.query_id, row.stage, seq, attempt)
        if row.stage == "model":
            site = row.detail.call_id and (row.case_id, row.detail.call_id)
        if site is not None and (row.stage == "model" or row.status == "ok"):
            if site in once:
                raise broken("duplicate_row")
            once.add(site)
        yield Seen(line, row, extra, seq or 0, attempt)


def _check_keys(rows: list[Seen]) -> None:
    """저장 키는 어디서나 같은 원본을 가리켜야 한다. 행 순서와 무관하게 모두 읽은 뒤 본다."""
    owners: dict[tuple[str, str], UUID] = {}
    for seen in sorted(rows, key=lambda seen: seen.row.stage != "store"):
        extra = seen.extra
        for memo in [*(extra.stored or []), *(extra.rows or []), *(extra.memories or [])]:
            if memo.key and memo.event:
                if owners.setdefault((seen.row.case_id, memo.key), memo.event) != memo.event:
                    raise Violation("trace.jsonl", seen.line, "key_mismatch")


def observe(data: Path, run: Path) -> Observation:
    validate_run(data)
    manifest = read_manifest(run / "observed")
    if manifest.hashes != read_manifest(data).hashes:
        raise Violation("observed/manifest.json", 1, "hash_mismatch")
    if manifest.variant is None:
        raise Violation("observed/manifest.json", 1, "missing_variant")

    cases: defaultdict[str, _Case] = defaultdict(_Case)
    for event in iter_rows(data / EVENTS, EventRow):
        cases[event.case_id].add(event)
    queries = {(q.case_id, q.query_id): q for q in iter_rows(data / QUERIES, QueryRow)}
    for case_id, _ in queries:
        cases[case_id]  # 사건이 없는 사례에도 질의할 수 있다.
    rows = list(_read(run / TRACE, dict(cases), queries))
    _check_keys(rows)

    grouped: defaultdict[tuple[str, str | None], list[Seen]] = defaultdict(list)
    for seen in rows:
        grouped[seen.row.case_id, seen.row.query_id].append(seen)
    views = []
    for (case_id, query_id), query in queries.items():
        case = cases[case_id]
        arrivals = [
            Arrival(row.seq, row.event.event_id)
            for row in case.events[: query.through_seq]
            if row.event.scope == query.scope
        ]
        seqs = {arrival.seq for arrival in arrivals}
        before = [seen for seen in grouped[case_id, None] if seen.seq in seqs]
        # 모델은 이번 말을 저장하기 전의 기억을 읽는다.
        before.sort(key=lambda seen: (seen.seq, seen.attempt, seen.row.stage == "store"))
        views.append(View(query, arrivals, case.said, before, grouped[case_id, query_id]))
    return Observation(manifest, views, rows)
