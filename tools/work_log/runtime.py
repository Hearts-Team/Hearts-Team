"""제품 실행 로그에서 역할, 단계, 재개 횟수만 뽑아 실행 기록에 붙인다.

전송 수와 사용량 판정은 inputs.product를 그대로 쓴다. 원문과 식별자는 결과와 오류에 넣지 않는다.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from operator import itemgetter
from typing import NamedTuple
from uuid import UUID

from tools.memory_lab.efficiency import _count
from tools.work_log.inputs import (
    _agreed,
    _input_with_cache,
    _measured,
    _object,
    _required,
    _scaled,
    _total,
    _uuid,
    product,
)
from tools.work_log.signals import PRODUCT_ROLES, PRODUCT_STAGES

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FAILED = {"failed", "throttled", "queue_timeout", "deferred"}
_ENDED = _FAILED | {"completed", "cancelled", "interrupted", "stopped"}
_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


class _Fact(NamedTuple):
    stage: str
    status: str
    call: UUID | None
    attempt: int
    role: str
    inputs: int | None
    outputs: int | None
    wait_us: int | None
    sdk_us: int | None
    duration_us: int | None
    unverified: bool
    at_us: int | None
    parent: UUID | None


class _Entry(NamedTuple):
    # 구간과 순번은 함께 있거나 함께 없다.
    position: tuple[UUID, int] | None
    fact: _Fact


def _role(value) -> str:
    if value is not None and not isinstance(value, str):
        raise ValueError("invalid_role")
    return value if value in PRODUCT_ROLES else "other"


def _optional_uuid(value) -> UUID | None:
    return None if value is None else _uuid(value)


def _time_us(value) -> int | None:
    if value is None:
        return None
    try:
        return (datetime.fromisoformat(value) - _EPOCH) // timedelta(microseconds=1)
    except (TypeError, ValueError):
        # 시간대가 없는 시각도 뺄셈에서 TypeError가 난다.
        raise ValueError("invalid_time") from None


def _fact(row: dict) -> _Fact:
    llm = row["stage"] == "llm"
    return _Fact(
        stage=row["stage"],
        status=row["status"],
        call=_optional_uuid(row.get("call_id")),
        attempt=_required(row.get("attempt")) if llm else 0,
        role=_role(row.get("role")),
        inputs=_count(row.get("input_tokens")),
        outputs=_count(row.get("output_tokens")),
        wait_us=_scaled(row.get("wait_ms"), 1000),
        sdk_us=_scaled(row.get("sdk_ms"), 1000),
        duration_us=_scaled(row.get("duration_ms"), 1000),
        unverified=row.get("tool_outcome") == "unknown",
        # 같은 전송이 다른 구간에 다시 기록되면 기록 시각은 다를 수 있다.
        at_us=None if llm else _time_us(row.get("at")),
        parent=None if llm else _optional_uuid(row.get("parent_call_id")),
    )


class _Observed:
    """중복을 뺀 수치만 보관한다. 로그 순서는 결과에 영향을 주지 않는다."""

    def __init__(self):
        self.entries: list[_Entry] = []
        self.duplicates = 0
        self._facts: dict[tuple, _Fact] = {}
        self._call_roles: dict[UUID, str | None] = {}
        self._identified = True

    def add(self, row: dict) -> None:
        if row["stage"] not in PRODUCT_STAGES:
            # 이 도구가 모르는 단계는 결과에 옮기지 않고 단계 합계만 미확인으로 남긴다.
            self._identified = False
            return
        fact = _fact(row)
        if fact.stage == "llm" and fact.call is not None:
            # 한 호출의 재시도는 역할이 같다. 빠졌거나 모르는 이름도 원래 값으로 비교한다.
            role = row.get("role")
            if self._call_roles.setdefault(fact.call, role) != role:
                raise ValueError("conflicting_role")
        segment, sequence = row.get("segment_id"), row.get("sequence")
        position = None
        keys = []
        if segment is None or sequence is None:
            self._identified = False
        else:
            position = _uuid(segment), _required(sequence, 1)
            keys.append(("row", *position))
        if fact.attempt:
            keys.append(("send", fact.call, fact.attempt))
        if not keys:
            # 중복인지 가릴 수 없는 행은 횟수로 세지 않는다.
            return

        duplicate = False
        for key in keys:
            known = self._facts.setdefault(key, fact)
            if known is not fact:
                if known != fact:
                    raise ValueError("conflicting_log")
                duplicate = True
        if duplicate:
            self.duplicates += 1
        else:
            self.entries.append(_Entry(position, fact))

    def positions(self) -> list[tuple[int, UUID]]:
        """중복 전송으로 빠진 행까지 포함해 관측한 모든 순번과 구간을 순서대로 돌려준다."""
        return sorted((key[2], key[1]) for key in self._facts if key[0] == "row")

    def complete(self, outcome: str) -> bool:
        """순번이 1부터 빠짐도 반복도 없고 종료 기록까지 있어야 전체 로그로 본다."""
        sequences = [sequence for sequence, _ in self.positions()]
        return (
            self._identified
            and len(sequences) == len(set(sequences)) == max(sequences, default=0)
            and any((e.fact.stage, e.fact.status) == ("task", outcome) for e in self.entries)
        )


def _watch(rows: Iterable[dict], summary: dict, observed: _Observed) -> Iterator[dict]:
    run_id = _uuid(summary.get("run_id"))
    for row in rows:
        yield row
        # product가 형식을 확인하고 다음 행을 요청한 뒤에 읽는다.
        if _uuid(row["run_id"]) == run_id:
            observed.add(row)


def _reported_roles(summary: dict) -> dict[str, dict] | None:
    rows = (summary.get("bedrock") or {}).get("roles")
    if rows is None:
        return None
    if not isinstance(rows, list):
        raise ValueError("invalid_roles")
    groups = defaultdict(list)
    for row in rows:
        groups[_role(_object(row).get("role"))].append(row)
    return {
        role: {
            name: _total([_count(row.get(name)) for row in group])
            for name in ("requests", "retries", *_TOKENS)
        }
        for role, group in groups.items()
    }


def _role_usage(sends: list[_Fact], reported: dict | None) -> dict:
    """요약에 역할별 합계가 있으면 로그와 같은 값만 쓴다. 캐시는 요약에만 있다."""
    calls = len({send.call for send in sends})
    retries = len(sends) - calls
    inputs = _total([send.inputs for send in sends])
    outputs = _total([send.outputs for send in sends])
    cache = None, None
    if reported is not None:
        if reported.get("requests") == len(sends):
            retries = _agreed(reported["retries"], retries)
            inputs = _agreed(reported["input_tokens"], inputs)
            outputs = _agreed(reported["output_tokens"], outputs)
            cache = reported["cache_read_tokens"], reported["cache_write_tokens"]
        else:
            retries = inputs = outputs = None
    inputs, outputs, _ = _measured(_input_with_cache(inputs, cache), outputs, None)
    if inputs is None:
        # 확인하지 못한 입력의 일부만 확인한 값으로 남기지 않는다.
        cache = None, None
    return {
        "retries": retries,
        **dict(zip(_TOKENS, (inputs, outputs, *cache), strict=True)),
        "wait_us": _total([send.wait_us for send in sends]),
        "sdk_us": _total([send.sdk_us for send in sends]),
    }


def _roles(facts: list[_Fact], summary: dict, reconciled: bool) -> dict:
    groups = defaultdict(list)
    for fact in facts:
        if fact.attempt:
            groups[fact.role].append(fact)
    reported = _reported_roles(summary)
    roles = {}
    for role, sends in sorted(groups.items()):
        last = {}
        for send in sends:
            last[send.call] = max(send.attempt, last.get(send.call, 0))
        # 앞선 시도의 로그가 빠져도 시도 번호만큼은 전송했다.
        requests = _count(sum(last.values()))
        usage = dict.fromkeys(("retries", *_TOKENS, "wait_us", "sdk_us"))
        if reconciled and requests == len(sends):
            usage = _role_usage(sends, None if reported is None else reported.get(role, {}))
        roles[role] = {"requests": requests, **usage}
    return roles


def _stages(facts: list[_Fact], complete: bool) -> dict:
    groups = defaultdict(lambda: defaultdict(list))
    for index, fact in enumerate(facts):
        if fact.stage == "task":
            key = None
        elif fact.call is None or fact.stage in ("llm", "budget"):
            # 전송과 예산 경고는 같은 호출 안에서도 각각 한 번이다.
            key = index
        else:
            key = fact.call
        groups[fact.stage][key].append(fact)

    stages = {}
    for stage, calls in sorted(groups.items()):
        count = failed = 0
        durations = []
        for rows in calls.values():
            ends = [row for row in rows if row.status in _ENDED]
            starts = sum(row.status == "started" for row in rows)
            count += max(starts, len(ends), 1)
            failed += sum(row.status in _FAILED for row in ends)
            durations += [row.duration_us for row in ends]
            if not ends or starts > len(ends):
                durations.append(None)
        # 실행 전체의 시간은 종료 기록 한 줄에 있다. 나머지는 빠진 로그가 없어야 합계다.
        known = complete or stage == "task"
        stages[stage] = {
            "count": count,
            "failed": failed,
            "duration_us": _total(durations) if known else None,
        }
    return stages


def _recovery(observed: _Observed, complete: bool) -> dict:
    """전체 로그에서 구간이 바뀐 곳마다 중단과 복원이 이어질 때만 멈춘 시간을 잰다."""
    stops, starts = [], []
    for entry in observed.entries:
        if entry.fact.stage != "task" or entry.position is None:
            continue
        _, sequence = entry.position
        if entry.fact.status == "suspended":
            stops.append((sequence, entry.fact.at_us))
        elif entry.fact.status == "restored":
            starts.append((sequence - 1, entry.fact.at_us))
    stopped, restored = (Counter(at for at, _ in rows) for rows in (stops, starts))
    # 강제 종료는 중단 기록 없이 복원 기록만 남는다. 같은 지점은 둘 중 많은 쪽만큼 멈췄다.
    counts = {"interruptions": (stopped | restored).total(), "recoveries": len(starts)}
    if not complete or not stops:
        return counts
    positions = observed.positions()
    changes = [at for (at, old), (_, new) in pairwise(positions) if old != new]
    segments = {segment for _, segment in positions}
    # 이미 끝난 구간이 다시 나오면 바뀐 횟수가 구간 수와 맞지 않는다.
    if not sorted(stopped) == sorted(restored) == changes or len(segments) != len(changes) + 1:
        return counts

    latest = elapsed = 0
    for (_, begin), (_, end) in zip(sorted(stops), sorted(starts), strict=True):
        if begin is None or end is None or not latest <= begin <= end:
            return counts
        latest = end
        elapsed += end - begin
    return counts | {"recovery_us": _required(elapsed)}


def _overlap(entries: list[_Entry]) -> dict:
    """모델과 도구 호출이 하나만 돈 시간과 겹친 시간. 다른 호출 안의 호출은 겹침이 아니다."""
    parents: dict[UUID, UUID] = {}
    work: list[tuple[UUID, int, UUID, _Fact]] = []
    for entry in entries:
        fact = entry.fact
        if fact.call is not None and fact.parent is not None:
            parents[fact.call] = fact.parent
        if fact.stage in ("model", "tool"):
            if fact.call is None or entry.position is None:
                return {}
            work.append((*entry.position, fact.call, fact))
    calls = {call for _, _, call, _ in work}

    def nested(call: UUID) -> bool:
        seen = {call}
        parent = parents.get(call)
        while parent is not None and parent not in seen:
            if parent in calls:
                return True
            seen.add(parent)
            parent = parents.get(parent)
        return False

    inner = {call for call in calls if nested(call)}
    segments = defaultdict(list)
    for segment, sequence, call, fact in work:
        if call not in inner and (fact.status == "started" or fact.status in _ENDED):
            segments[segment].append((sequence, fact))
    serial = parallel = 0
    for rows in segments.values():
        active, previous = set(), None
        for _, fact in sorted(rows, key=itemgetter(0)):
            # 시각이 순번과 어긋나거나 시작과 종료가 짝이 맞지 않으면 재지 않는다.
            if fact.at_us is None:
                return {}
            elapsed = 0 if previous is None else fact.at_us - previous
            if elapsed < 0:
                return {}
            if (fact.status == "started") == (fact.call in active):
                return {}
            if len(active) > 1:
                parallel += elapsed
            elif active:
                serial += elapsed
            active ^= {fact.call}
            previous = fact.at_us
        if active:
            return {}
    if not segments:
        return {}
    return {"serial_us": _count(serial), "parallel_us": _count(parallel)}


def _counters(observed: _Observed, facts: list[_Fact], outcome: str, complete: bool) -> dict:
    def calls(stage: str, status: str | None = None) -> int:
        return len({f.call for f in facts if f.stage == stage and status in (None, f.status)})

    counts = {
        "duplicate_logs": observed.duplicates,
        "questions": calls("clarification"),
        "approvals": calls("approval", "approved"),
        "rejections": calls("approval", "rejected"),
        "resumptions": sum((f.stage, f.status) == ("task", "resumed") for f in facts),
        "unverified": sum(f.stage == "tool" and f.status in _ENDED and f.unverified for f in facts),
        "memory_reads": calls("memory_load", "completed"),
        "memory_writes": calls("memory_write", "completed"),
        "failures" if outcome == "failed" else outcome: 1,
        **_recovery(observed, complete),
    }
    # 관측하지 못한 횟수는 0으로 적지 않는다. 시간은 잰 결과가 0이어도 남긴다.
    return {
        **{name: value for name, value in counts.items() if value or name == "recovery_us"},
        **(_overlap(observed.entries) if complete else {}),
    }


def collect(summary: dict, rows: Iterable[dict], run: int) -> dict:
    """로그를 한 번만 읽어 실행 기록과 진단 수치를 함께 만든다."""
    observed = _Observed()
    event = product(summary, _watch(rows, summary, observed), run)
    outcome, total = event["outcome"], event["total_requests"]
    reconciled = total is not None and event["ledger_requests"] == total
    complete = observed.complete(outcome)
    facts = [entry.fact for entry in observed.entries]
    return {
        **event,
        "signals": {
            "roles": _roles(facts, summary, reconciled),
            "stages": _stages(facts, complete),
            "counters": _counters(observed, facts, outcome, complete),
        },
    }
