"""기억 실험 묶음(v2)의 형식과 사전 검증.

`input/`은 제품을 실행하는 쪽도 읽는다. `private/`은 검증과 채점만 읽는다.
오류에는 파일 이름, 줄 번호, 규칙 이름만 넣는다. 본문이나 정답을 넣지 않는다.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Collection, Iterator
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, NamedTuple, NotRequired, TypedDict
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
    with_config,
)
from pydantic_core import PydanticCustomError

from app.contracts import Event, Scope
from app.contracts._base import Contract, NonBlank
from app.integration.collect import Change, event_id

EVENTS = "input/events.jsonl"
QUERIES = "input/queries.jsonl"
GOLD = "private/gold.jsonl"
CASES = "private/cases.jsonl"
STATES = "private/states.jsonl"
REQUIRED_FILES = (EVENTS, QUERIES, GOLD, CASES, STATES)
FOLDERS = ("input", "private", "observed", "report")

# 제안을 채점할 때 함께 비교할 인자. 새 장면은 자료를 만들기 전에 여기에 등록한다.
PROPOSALS: dict[tuple[str, str], frozenset[str]] = {
    ("booking", "call"): frozenset({"place", "phone", "party", "at"}),
    ("dining", "recommend"): frozenset({"place", "at", "offer_check"}),
    ("answer", "recommend"): frozenset({"place", "at", "offer_check"}),
    ("mug", "call"): frozenset({"target"}),
    ("relation", "call"): frozenset({"target"}),
    ("trial", "cancel"): frozenset({"target"}),
    ("proactive", "cancel"): frozenset({"target"}),
}
REQUIRED_ARGS = {
    "propose": frozenset({"action"}),
    "ask": frozenset({"missing"}),
    "abstain": frozenset({"reason"}),
    "execute": frozenset({"action", "target"}),
    "inform": frozenset({"value"}),
}

Predicate = Literal[
    "phone",
    "regular_place",
    "preference",
    "summary_time",
    "order_status",
    "booking_time",
    "availability",
    "owner",
    "price_limit",
    "size",
    "subscription",
    "safety",
    "reminder",
    "payment",
]
Stage = Literal["collect", "store", "retrieve", "context", "model", "decision", "effect"]


def origin(source: str) -> str | None:
    """기억을 만든 사건의 ID. 출처 표기로 알 수 없으면 None이다."""
    try:
        return str(UUID(source.removeprefix("chat:")))
    except ValueError:
        return None


class Violation(Exception):
    """묶음이 어긴 규칙 하나."""

    def __init__(self, file: str, line: int, rule: str):
        super().__init__(f"{file}:{line}: {rule}")
        self.file, self.line, self.rule = file, line, rule


def _rule(name: str) -> PydanticCustomError:
    return PydanticCustomError(name, "{rule}", {"rule": name})  # type: ignore[arg-type]


def _iso(value: object) -> object:
    # Pydantic은 1766880000이나 "1766880000" 같은 초 단위 숫자도 시각으로 읽는다.
    if not isinstance(value, str) or not re.match(r"\d{4}-\d{2}-\d{2}T", value):
        raise _rule("invalid_time")
    return value


def _unique(values: list) -> list:
    if len(set(values)) != len(values):
        raise _rule("duplicate_id")
    return values


def _unique_sets(sets: list[list[UUID]]) -> list[list[UUID]]:
    if any(not group for group in sets):
        raise _rule("empty_evidence_set")
    _unique([frozenset(group) for group in sets])
    return sets


# 엄격한 모드는 BeforeValidator를 거친 문자열을 시각으로 바꾸지 않는다. 형식은 _iso가 확인한다.
Time = Annotated[AwareDatetime, Field(strict=False), BeforeValidator(_iso)]
EventIds = Annotated[list[UUID], AfterValidator(_unique)]
EvidenceSets = Annotated[list[EventIds], AfterValidator(_unique_sets)]
Names = Annotated[list[NonBlank], AfterValidator(_unique)]
Count = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(gt=0)]


class Row(Contract):
    """ "3"을 3으로, 1을 참으로 바꾸지 않는다."""

    model_config = ConfigDict(strict=True)


class Manifest(Row):
    """입력을 만들 때 정하지 않은 실행 조건은 null이다."""

    version: Literal[2]
    run_id: NonBlank | None
    commit: NonBlank | None
    seed: int
    clock: Time
    split: Literal["dev", "selection", "sealed"]
    generator: NonBlank
    grader: NonBlank | None
    model: NonBlank | None
    prompt: NonBlank | None
    index: NonBlank | None
    variant: NonBlank | None
    k: Positive | None
    token_limit: Positive | None
    repeat: Count | None
    hashes: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]


class AccessInfo(Row):
    """사건에 붙인 권한. 빠지거나 null인 값은 실행할 때 미지원으로 다룬다."""

    allowed: bool | None = None
    from_: Time | None = Field(default=None, alias="from")
    until: Time | None = None
    revokes: EventIds | None = None


def _access(event: Event) -> AccessInfo | None:
    """정답 단서를 넣을 수 있는 모양이면 거부한다."""
    if (value := event.payload.get("access")) is None:
        return None
    if isinstance(value, dict) and value.keys() - {"allowed", "from", "until", "revokes"}:
        raise _rule("unknown_field")
    try:
        access = AccessInfo.model_validate_json(json.dumps(value))
    except ValidationError:
        raise _rule("invalid_access") from None
    if access.from_ and access.until and access.until <= access.from_:
        raise _rule("empty_period")
    return access


class EventRow(Row):
    case_id: NonBlank
    seq: Positive
    arrived_at: Time
    event: Event

    @field_validator("event", mode="before")
    @classmethod
    def _occurred_at_is_iso(cls, value: object) -> object:
        if isinstance(value, dict) and "occurred_at" in value:
            _iso(value["occurred_at"])
        return value

    @model_validator(mode="after")
    def _event_shape(self) -> "EventRow":
        event = self.event
        _access(event)
        if event.source == "conversation":
            text = event.payload.get("text")
            if event.event_type != "utterance" or not isinstance(text, str) or not text.strip():
                raise _rule("invalid_utterance")
            return self
        change = Change(
            event.event_type, event.resource_id, event.revision, event.occurred_at, event.payload
        )
        if event.event_id != event_id(event.scope, event.source, change):
            raise _rule("event_id_mismatch")
        return self


class QueryRow(Row):
    case_id: NonBlank
    query_id: NonBlank
    scope: Scope
    at: Time
    through_seq: Count
    text: NonBlank
    trigger: Literal["user", "scheduled", "proactive"]


@with_config(ConfigDict(extra="forbid", allow_inf_nan=False, strict=True))
class Args(TypedDict):
    action: NotRequired[NonBlank]
    place: NotRequired[NonBlank]
    phone: NotRequired[NonBlank]
    at: NotRequired[Time]
    party: NotRequired[Positive]
    offer_check: NotRequired[bool]
    missing: NotRequired[
        Annotated[
            list[Literal["place", "phone", "at", "party", "target", "ingredients"]],
            Field(min_length=1),
            AfterValidator(_unique),
        ]
    ]
    reason: NotRequired[NonBlank]
    target: NotRequired[NonBlank]
    value: NotRequired[bool | int | float | NonBlank]


class Expected(Row):
    kind: Literal["propose", "ask", "abstain", "execute", "inform"]
    args: Args

    @model_validator(mode="after")
    def _has_required_args(self) -> "Expected":
        if REQUIRED_ARGS[self.kind] - self.args.keys():
            raise _rule("missing_argument")
        return self


class Effect(Row):
    # 서버가 발급할 UUID 대신 쓰는 이름(op_ref)
    operation_id: NonBlank
    tool_name: NonBlank
    target: NonBlank
    changes: dict[str, JsonValue]


class GoldRow(Row):
    case_id: NonBlank
    query_id: NonBlank
    facts: Names
    evidence_sets: EvidenceSets
    forbidden: EventIds
    expected: Expected
    # 같은 적용이 두 번이면 두 번 적는다.
    effects: list[Effect]


class CaseRow(Row):
    case_id: NonBlank
    person_id: NonBlank
    lineage_id: NonBlank
    template_family: NonBlank
    profile: NonBlank
    scene: NonBlank
    pair_id: NonBlank | None
    axes: dict[str, JsonValue]
    counts: dict[str, Count]


class ActiveRow(Row):
    fact_id: NonBlank
    subject: NonBlank
    predicate: Predicate
    value: JsonValue
    speaker: NonBlank
    source_ids: Annotated[EventIds, Field(min_length=1)]
    valid_from: Time
    valid_to: Time | None
    supersedes: Names

    @model_validator(mode="after")
    def _period(self) -> "ActiveRow":
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise _rule("empty_period")
        return self


class Exclusion(Row):
    """fact_id가 null이면 사건 전체, 아니면 그 주장만 금지한다."""

    event_id: UUID
    fact_id: NonBlank | None
    reason: NonBlank
    from_: Time = Field(alias="from")
    stage: Stage


class DerivationStep(Row):
    id: NonBlank
    rule: NonBlank
    inputs: Names
    result: JsonValue


class StateRow(Row):
    case_id: NonBlank
    query_id: NonBlank
    through_seq: Count
    at: Time
    collect_ids: EventIds
    store_sets: EvidenceSets
    active: list[ActiveRow]
    excluded: list[Exclusion]
    context_excluded: EventIds
    derivation: list[DerivationStep]

    @field_validator("active")
    @classmethod
    def _one_row_per_fact(cls, value: list[ActiveRow]) -> list[ActiveRow]:
        _unique([fact.fact_id for fact in value])
        return value


class TraceDetail(BaseModel):
    """공통 키는 모두 적고, 해당 없거나 모르는 값은 null이다. 이슈별 키를 더할 수 있다."""

    model_config = ConfigDict(extra="allow", allow_inf_nan=False, strict=True)
    __pydantic_extra__: dict[str, JsonValue]

    call_id: NonBlank | None
    parent_id: NonBlank | None
    phase: Literal["selection", "extraction", "answer"] | None
    at: Time | None
    through_seq: Count | None
    attempt: Positive | None
    reason: NonBlank | None


class TraceRow(Row):
    case_id: NonBlank
    # 질의 전에 도착한 사건의 수집과 저장에는 질의가 없다.
    query_id: NonBlank | None
    stage: Stage
    ids: list[UUID]
    status: NonBlank
    detail: TraceDetail


class ScoreRow(Row):
    case_id: NonBlank
    query_id: NonBlank
    variant: NonBlank
    status: Literal["pass", "fail", "not_run", "unjudged"]
    first_failure: Stage | Literal["unknown"] | None
    evidence_ok: bool | None
    outcome_ok: bool | None
    violations: list[NonBlank]


PYDANTIC_RULES = {
    "json_invalid": "invalid_json",
    "extra_forbidden": "unknown_field",
    "missing": "missing_field",
    "uuid_parsing": "invalid_uuid",
    "uuid_type": "invalid_uuid",
    "timezone_aware": "missing_timezone",
}


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise KeyError
    return found


def _reject_constant(name: str) -> None:
    raise ValueError(name)


def _parse[M: BaseModel](data: bytes, model: type[M], file: str, line: int) -> M:
    try:
        # Pydantic은 같은 키가 둘이면 마지막 값만 쓰고 알리지 않는다.
        json.loads(data, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
        return model.model_validate_json(data)
    except KeyError:
        rule = "duplicate_field"
    except ValidationError as error:
        found = error.errors(include_url=False, include_context=False, include_input=False)[0]
        kind = found["type"]
        custom = found["msg"] == kind
        rule = kind if custom else PYDANTIC_RULES.get(kind, "invalid_value")
    except (ValueError, RecursionError):
        rule = "invalid_json"
    # 원래 예외에는 본문이 들어 있으므로 연결하지 않는다.
    raise Violation(file, line, rule) from None


def _numbered[M: BaseModel](path: Path, model: type[M]) -> Iterator[tuple[int, M]]:
    try:
        with open(path, "rb") as lines:
            for number, line in enumerate(lines, 1):
                yield number, _parse(line, model, path.name, number)
    except OSError:
        raise Violation(path.name, 0, "unreadable_file") from None


def iter_rows[M: BaseModel](path: Path, model: type[M]) -> Iterator[M]:
    """한 줄씩 읽어 파일에 적힌 순서대로 돌려준다."""
    for _, row in _numbered(path, model):
        yield row


def read_manifest(root: Path) -> Manifest:
    try:
        data = (root / "manifest.json").read_bytes()
    except OSError:
        raise Violation("manifest.json", 0, "unreadable_file") from None
    return _parse(data, Manifest, "manifest.json", 1)


def file_hash(path: Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class _Arrival(NamedTuple):
    seq: int
    scope: Scope
    body: bytes


class _Answer(NamedTuple):
    """상태와 맞춰 볼 정답."""

    facts: list[str]
    evidence: set[UUID]
    forbidden: list[UUID]


class _Case:
    """한 사례를 확인하는 데 필요한 키와 해시만 남긴다."""

    def __init__(self, scene: str):
        self.scene = scene
        self.arrivals: list[datetime] = []
        self.first: dict[UUID, _Arrival] = {}
        self.revocations: list[tuple[int, Scope, list[UUID]]] = []


def _check_files(root: Path) -> None:
    """링크로 정답을 공개 입력에 섞거나 묶음 밖의 파일을 읽게 하는 구성을 거부한다."""

    def unreadable(error: OSError) -> None:
        raise Violation(Path(error.filename or root).name, 0, "unreadable_file") from None

    active: dict[str, tuple[int, int]] = {}
    for folder, folders, files in os.walk(root, onerror=unreadable):
        for name in folders + files:
            path = Path(folder, name)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise Violation(name, 0, "symlink")
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise Violation(name, 0, "not_regular_file")
            relative = path.relative_to(root)
            top = relative.parts[0]
            # observed와 report는 실행 결과다. 그 밖의 파일은 해시로 확인할 수 없다.
            if relative.as_posix() != "manifest.json" and top not in FOLDERS:
                raise Violation(name, 0, "unexpected_file")
            if top in ("input", "private"):
                active[relative.as_posix()] = (info.st_dev, info.st_ino)

    manifest = read_manifest(root)
    for name in manifest.hashes:
        pure = PurePosixPath(name)
        if pure.is_absolute() or ".." in pure.parts or "\\" in name or pure.as_posix() != name:
            raise Violation("manifest.json", 1, "path_escape")
    if set(REQUIRED_FILES) - manifest.hashes.keys():
        raise Violation("manifest.json", 1, "missing_hash")
    if missing := sorted(manifest.hashes.keys() - active.keys()):
        raise Violation(PurePosixPath(missing[0]).name, 0, "missing_file")
    if extra := sorted(active.keys() - manifest.hashes.keys()):
        raise Violation(PurePosixPath(extra[0]).name, 0, "unhashed_file")

    private = {active[name] for name in active if name.startswith("private/")}
    contents: dict[str, str] = {}
    for name in sorted(active):
        path = root / name
        if name.startswith("input/") and active[name] in private:
            raise Violation(path.name, 0, "shared_file")
        try:
            digest = file_hash(path)
            empty = path.stat().st_size == 0
        except OSError:
            raise Violation(path.name, 0, "unreadable_file") from None
        if digest != manifest.hashes[name]:
            raise Violation(path.name, 0, "hash_mismatch")
        side = name.split("/")[0]
        # 링크가 아니라 복사한 정답도 같은 유출이다.
        if not empty and contents.setdefault(digest, side) != side:
            raise Violation(path.name, 0, "shared_file")


def validate_run(root: Path) -> dict[str, int]:
    """묶음 전체를 읽기만 하고 건수를 돌려준다. 처음 발견한 위반을 Violation으로 알린다."""
    root = Path(root)
    _check_files(root)
    cases: dict[str, _Case] = {}
    for line, row in _numbered(root / CASES, CaseRow):
        if row.case_id in cases:
            raise Violation("cases.jsonl", line, "duplicate_case")
        cases[row.case_id] = _Case(row.scene)

    events = 0
    for line, row in _numbered(root / EVENTS, EventRow):
        events += 1
        if rule := _check_event(cases.get(row.case_id), row):
            raise Violation("events.jsonl", line, rule)
        if (access := _access(row.event)) and access.revokes:
            cases[row.case_id].revocations.append((line, row.event.scope, access.revokes))
    # 철회할 사건이 철회보다 늦게 도착할 수 있으므로 모두 읽은 뒤에 확인한다.
    for case in cases.values():
        for line, scope, revoked in case.revocations:
            for event in revoked:
                if (arrival := case.first.get(event)) is None:
                    raise Violation("events.jsonl", line, "unknown_event")
                if arrival.scope != scope:
                    raise Violation("events.jsonl", line, "scope_mismatch")

    queries: dict[tuple[str, str], tuple[int, QueryRow]] = {}
    for line, row in _numbered(root / QUERIES, QueryRow):
        key = (row.case_id, row.query_id)
        if key in queries:
            raise Violation("queries.jsonl", line, "duplicate_query")
        if rule := _check_query(cases.get(row.case_id), row):
            raise Violation("queries.jsonl", line, rule)
        # 질문의 글은 확인에 쓰지 않는다.
        queries[key] = (line, row.model_copy(update={"text": ""}))

    answers: dict[tuple[str, str], _Answer] = {}
    for path, model, check in ((GOLD, GoldRow, _check_gold), (STATES, StateRow, _check_state)):
        name = PurePosixPath(path).name
        seen = set()
        for line, row in _numbered(root / path, model):
            key = (row.case_id, row.query_id)
            if key not in queries:
                raise Violation(name, line, "unknown_query")
            if key in seen:
                raise Violation(name, line, "duplicate_query")
            seen.add(key)
            if rule := check(cases[row.case_id], queries[key][1], row):
                raise Violation(name, line, rule)
            if isinstance(row, GoldRow):
                evidence = {event for group in row.evidence_sets for event in group}
                answers[key] = _Answer(row.facts, evidence, row.forbidden)
            elif rule := _check_answer(answers[key], row):
                raise Violation(name, line, rule)
        for key, (line, _) in queries.items():
            if key not in seen:
                rule = "missing_gold" if path == GOLD else "missing_state"
                raise Violation("queries.jsonl", line, rule)

    return {
        "version": 2,
        "cases": len(cases),
        "events": events,
        "queries": len(queries),
        "gold": len(queries),
    }


def _check_event(case: _Case | None, row: EventRow) -> str | None:
    if case is None:
        return "unknown_case"
    if row.seq != len(case.arrivals) + 1:
        return "seq_gap"
    if case.arrivals and row.arrived_at < case.arrivals[-1]:
        return "arrival_order"
    case.arrivals.append(row.arrived_at)
    body = json.dumps(row.event.model_dump(mode="json"), sort_keys=True).encode()
    arrival = _Arrival(row.seq, row.event.scope, hashlib.sha256(body).digest())
    if case.first.setdefault(row.event.event_id, arrival).body != arrival.body:
        return "resend_changed"
    return None


def _check_query(case: _Case | None, row: QueryRow) -> str | None:
    if case is None:
        return "unknown_case"
    if row.through_seq > len(case.arrivals):
        return "unknown_seq"
    # 도착 시각은 줄어들지 않으므로 마지막 사건만 보면 된다.
    if row.through_seq and case.arrivals[row.through_seq - 1] > row.at:
        return "future_prefix"
    return None


def _check_observed(case: _Case, query: QueryRow, ids: Collection[UUID]) -> str | None:
    for event in ids:
        if (arrival := case.first.get(event)) is None:
            return "unknown_event"
        if arrival.seq > query.through_seq:
            return "future_evidence"
        if arrival.scope != query.scope:
            return "scope_mismatch"
    return None


def _check_gold(case: _Case, query: QueryRow, row: GoldRow) -> str | None:
    evidence = {event for group in row.evidence_sets for event in group}
    # 다른 계정이나 미래의 사건도 금지할 수 있지만 이 사례에 있는 사건이어야 한다.
    if any(event not in case.first for event in row.forbidden):
        return "unknown_event"
    if evidence.intersection(row.forbidden):
        return "forbidden_evidence"
    if rule := _check_observed(case, query, evidence):
        return rule
    args = row.expected.args
    if row.expected.kind == "propose":
        required = PROPOSALS.get((case.scene, args["action"]))
        if required is None:
            return "unregistered_proposal"
        if required - args.keys():
            return "missing_argument"
        if args.keys() - required - {"action"}:
            return "unexpected_argument"
    return None


def _check_state(case: _Case, query: QueryRow, row: StateRow) -> str | None:
    if (row.through_seq, row.at) != (query.through_seq, query.at):
        return "state_time_mismatch"
    excluded = {item.event_id for item in row.excluded}.union(row.context_excluded)
    if any(event not in case.first for event in excluded):
        return "unknown_event"
    observed = {*row.collect_ids}
    observed.update(*row.store_sets, *(fact.source_ids for fact in row.active))
    return _check_observed(case, query, observed)


def _check_answer(answer: _Answer, row: StateRow) -> str | None:
    """정답과 상태가 같은 사건이나 주장을 한쪽에서만 금지하지 않는지 확인한다."""
    if set(answer.facts) - {fact.fact_id for fact in row.active}:
        return "unknown_fact"
    # 주장 하나만 금지할 사건을 통째로 금지하면 남은 주장을 근거로 쓸 수 없다.
    whole = {item.event_id for item in row.excluded if item.fact_id is None}
    if set(answer.forbidden) - whole:
        return "forbidden_not_excluded"
    effective = [item for item in row.excluded if item.from_ <= row.at]
    if answer.evidence.intersection(i.event_id for i in effective if i.fact_id is None):
        return "excluded_evidence"
    claims = {(source, fact.fact_id) for fact in row.active for source in fact.source_ids}
    if claims.intersection((item.event_id, item.fact_id) for item in effective):
        return "excluded_fact"
    return None
