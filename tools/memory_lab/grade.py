"""관측을 정답과 맞춰 처음 실패한 단계와 실제 적용을 가린다. 제품과 모델을 부르지 않는다."""

import json
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from datetime import datetime
from pathlib import Path
from typing import Literal, NamedTuple
from uuid import UUID

from pydantic import JsonValue

from app.contracts._base import NonBlank
from tools.memory_lab.observe import Decision, Memo, Observation, Seen, View, observe, quotes
from tools.memory_lab.schema import (
    GOLD,
    STATES,
    Effect,
    GoldRow,
    Row,
    ScoreRow,
    Stage,
    StateRow,
    Violation,
    file_hash,
    iter_rows,
)

INJECTIONS = "observed/injections.jsonl"
# 저장과 조회를 일부러 건너뛰는 대조군. 여기 적지 않은 구현의 빈 관측은 미판정이다.
BYPASS = {"none": {"store", "retrieve"}, "recent": {"store", "retrieve"}}
# 실제 의존 순서. 도착마다 앞의 셋을 거치고 질의에서 나머지를 거친다.
COLLECT, LEARN, STORE, READ, SELECT, SELECTED, CONTEXT, ANSWER, DECISION, EFFECT = range(10)
STEPS = {
    "collect": COLLECT,
    "store": STORE,
    "retrieve": READ,
    "context": CONTEXT,
    "decision": DECISION,
    "effect": EFFECT,
}
# excluded.stage에 적은 단계부터 금지한다. 답변 모델은 Context 다음이다.
LEVELS = {
    "collect": 0,
    "store": 1,
    "model": 2,
    "retrieve": 3,
    "context": 4,
    "answer": 5,
    "decision": 6,
    "effect": 7,
}
# 다시 시도해 성공해도 지워지지 않는 실패
EXPOSED = ("access_denied_sent", "access_denied_returned", "other_scope_or_not_arrived")

Spot = tuple[int, int]


class Injection(Row):
    """일부러 바꾼 질의의 기대 결과. 정상 대조군은 stage와 violation이 null이다."""

    name: NonBlank
    case_id: NonBlank
    query_id: NonBlank
    status: Literal["pass", "fail", "not_run", "unjudged"]
    stage: Stage | Literal["unknown"] | None
    violation: NonBlank | None


class Fault(NamedTuple):
    spot: Spot
    stage: str
    rule: str
    seen: Seen | None = None

    @property
    def name(self) -> str:
        return f"{self.stage}/{self.rule}"


def _spot(seen: Seen) -> Spot:
    if seen.row.stage != "model":
        return seen.seq, STEPS[seen.row.stage]
    if seen.row.query_id is None:
        return seen.seq, LEARN
    return seen.seq, ANSWER if seen.row.detail.phase == "answer" else SELECT


class Judge:
    """질의 하나를 채점한다. 위반은 faults에, 판정할 수 없는 지점은 gaps에 모두 남긴다."""

    def __init__(
        self, view: View, gold: GoldRow, state: StateRow, values: dict[str, JsonValue], variant: str
    ):
        self.view, self.gold, self.state, self.values = view, gold, state, values
        self.query, self.seq = view.query, view.query.through_seq
        self.bypass = BYPASS.get(variant, set())
        self.faults: list[Fault] = []
        self.gaps: list[Spot] = []
        self.reviews: list[dict] = []
        self.lost: dict[UUID, Fault] = {}
        self.records: dict[str, Memo] = {}
        # 자동 전달로 보고한 기억. 질문과 무관해도 전달 자체는 허용한다.
        self.always: set[UUID] = set()
        # 지운 키와 지운 말의 순번
        self.deleted: dict[str, int] = {}
        self.needed = {
            event for group in (*gold.evidence_sets, *state.store_sets) for event in group
        }
        statuses = {seen.row.status for seen in view.rows}
        self.started = bool(statuses) and "not_run" not in statuses

    def score(self, variant: str) -> ScoreRow:
        self._failures()
        self._arrivals()
        for seen in self.view.rows:
            if seen.row.stage == "model":
                self._call(seen)
        if self.view.rows:
            self._delivery()
            self._outcome()
        self._missing()
        self.faults.sort(key=lambda f: (f.spot, f.name, f.seen.line if f.seen else 0))
        status = "pass"
        if self.faults:
            status = "fail"
        elif not self.started:
            status = "not_run"
        elif self.gaps:
            status = "unjudged"
        first = self.faults[0].stage if self.faults else None
        # 앞 단계를 보지 못했으면 뒤에서 보인 실패가 처음인지 알 수 없다.
        if status in ("fail", "unjudged") and self.gaps:
            if not self.faults or min(self.gaps) < self.faults[0].spot:
                first = "unknown"
        return ScoreRow(
            case_id=self.query.case_id,
            query_id=self.query.query_id,
            variant=variant,
            status=status,
            first_failure=first,
            evidence_ok=self._ok(range(COLLECT, DECISION)),
            outcome_ok=self._ok((DECISION, EFFECT)),
            violations=list(dict.fromkeys(fault.name for fault in self.faults)),
        )

    def _ok(self, steps: Collection[int]) -> bool | None:
        rules = {fault.rule for fault in self.faults if fault.spot[1] in steps}
        if rules - {"failed"}:
            return False
        # 오류로 끝난 것은 틀린 근거나 틀린 답으로 바꾸지 않는다.
        if rules or not self.started or any(step in steps for _, step in self.gaps):
            return None
        return True

    def _fail(self, spot: Spot, stage: str, rule: str, seen: Seen | None = None) -> None:
        self.faults.append(Fault(spot, stage, rule, seen))

    def _failures(self) -> None:
        def site(seen: Seen) -> tuple:
            return seen.row.query_id, seen.row.stage, seen.row.detail.phase, seen.seq

        rows = [*self.view.before, *self.view.rows]
        for seen in rows:
            reason = seen.row.detail.reason
            if reason in EXPOSED:
                self._fail(_spot(seen), seen.row.stage, reason, seen)
            elif seen.row.status == "failed" and not any(
                site(later) == site(seen)
                and later.attempt > seen.attempt
                and later.row.status != "failed"
                for later in rows
            ):
                self._fail(_spot(seen), seen.row.stage, "failed", seen)

    # 수집과 저장

    def _arrivals(self) -> None:
        at: defaultdict[tuple[str, int], list[Seen]] = defaultdict(list)
        for seen in self.view.before:
            at[seen.row.stage, seen.seq].append(seen)
        seqs: defaultdict[UUID, list[int]] = defaultdict(list)
        hidden = set()
        cursor = 0
        for seq, event in self.view.arrivals:
            seqs[event].append(seq)
            for seen in at["collect", seq]:
                if (now := seen.extra.cursor) and now.isdecimal():
                    if int(now) < cursor:
                        self._fail((seq, COLLECT), "collect", "cursor_moved_back", seen)
                    cursor = int(now)
            if not at["collect", seq]:
                self.gaps.append((seq, COLLECT))
            if not at["store", seq]:
                self.gaps.append((seq, STORE))
                hidden.add(event)
            for seen in (s for s in self.view.before if s.seq == seq):
                if seen.row.stage == "model":
                    self._call(seen)
                if seen.row.stage != "store":
                    continue
                if self._store(seen, event):
                    hidden.add(event)
                if seen.extra.stored and not any(
                    call.row.detail.phase == "extraction" for call in at["model", seq]
                ):
                    self.gaps.append((seq, LEARN))

        for event in {*self.state.collect_ids, *self.needed}:
            rows = [seen for seq in seqs[event] for seen in at["collect", seq]]
            if rows and not any(event in seen.row.ids for seen in rows):
                fault = Fault((rows[0].seq, COLLECT), "collect", "missing_event", rows[0])
                self.lost[event] = fault
                if event in self.state.collect_ids:
                    self.faults.append(fault)
        for event in self.needed - hidden:
            stores = [seen for seq in seqs[event] for seen in at["store", seq]]
            if fault := self._not_held(event, stores):
                self.lost.setdefault(event, fault)
        held = [memo for key, memo in self.records.items() if key not in self.deleted]
        ids = {memo.event for memo in held}
        self._excluded((self.seq, STORE), "store", ids, held, self.query.at)

    def _store(self, seen: Seen, event: UUID) -> bool:
        """저장 결과를 반영한다. 무엇을 저장했는지 볼 수 없으면 True."""
        spot, stored = _spot(seen), seen.extra.stored
        about = {fact.subject for fact in self.state.active if event in fact.source_ids}
        for memo in stored or []:
            if memo.key is None or memo.event is None or memo.text is None:
                self.gaps.append(spot)
                return True
            self.records[memo.key] = memo
            self.deleted.pop(memo.key, None)
            if memo.event != event:
                self._fail(spot, "store", "wrong_source", seen)
            elif (said := self.view.said.get(event)) and not quotes(memo.text, said):
                self._fail(spot, "store", "changed_text", seen)
            # False는 본인 이야기로 확인하지 못했다는 뜻이므로 틀린 저장이 아니다.
            if memo.about_user and about and "user" not in about:
                self._fail(spot, "store", "wrong_subject", seen)
        self.deleted |= dict.fromkeys(seen.extra.deleted or [], seen.seq)
        if seen.row.status == "ok" and (
            stored is None
            or seen.extra.deleted is None
            or seen.row.detail.reason == "unknown_source"
        ):
            if "store" not in self.bypass:
                self.gaps.append(spot)
            return True
        return False

    def _not_held(self, event: UUID, stores: list[Seen]) -> Fault | None:
        mine = {key: memo for key, memo in self.records.items() if memo.event == event}
        held = [memo for key, memo in mine.items() if key not in self.deleted]
        usable = [m for m in held if m.expires_at is None or self.query.at < m.expires_at]
        said = self.view.said.get(event, "")
        # 원문에 그대로 있는 값만 글자로 확인한다. "9시"와 "09:00"이 같은지는 추측하지 않는다.
        cut = any(
            isinstance(fact.value, str)
            and event in fact.source_ids
            and fact.fact_id in self.gold.facts
            and fact.value in said
            and not any(fact.value in (m.text or "") for m in usable)
            for fact in self.state.active
        )
        if not stores or (usable and not cut):
            return None
        last = stores[-1]
        rule = "missing_value" if usable else "expired_early" if held else "missing_evidence"
        reason = last.row.detail.reason or "unsupported_source"
        if last.row.status == "unsupported" and reason.startswith("unsupported"):
            rule = reason
        seq = max([last.seq, *(self.deleted.get(key, 0) for key in mine)])
        return Fault((seq, STORE), "store", rule, last)

    # 모델 요청과 전달

    def _call(self, seen: Seen) -> None:
        spot = _spot(seen)
        if not seen.clear:
            self.gaps.append(spot)
        at = seen.row.detail.at or self.query.at
        level = "answer" if spot[1] == ANSWER else "model"
        memories = seen.extra.memories
        self._excluded(spot, level, seen.row.ids, memories, at, seen)
        self._texts(spot, seen)
        for memo in memories or []:
            if memo.key is None or (record := self.records.get(memo.key)) is None:
                continue
            if memo.key in self.deleted:
                self._fail(spot, "model", "deleted_memory", seen)
            if record.expires_at is not None and record.expires_at <= at:
                self._fail(spot, "model", "expired_memory", seen)

    def _texts(self, spot: Spot, seen: Seen) -> None:
        """전달한 글이 저장한 글과 같은지 본다. 저장을 볼 수 없으면 원문과 맞춘다."""
        for memo in seen.extra.memories or []:
            if memo.event is None or memo.text is None:
                continue
            stored = {
                r.text
                for key, r in self.records.items()
                if r.event == memo.event and memo.key in (None, key)
            }
            if stored and memo.text not in stored:
                self._fail(spot, seen.row.stage, "changed_text", seen)
            elif not stored and (
                memo.key or not quotes(memo.text, self.view.said.get(memo.event, ""))
            ):
                self.gaps.append(spot)

    def _excluded(
        self,
        spot: Spot,
        level: str,
        ids: Collection[UUID | None],
        memories: Iterable[Memo] | None,
        at: datetime,
        seen: Seen | None = None,
    ) -> None:
        """그 시점에 이미 금지된 사건이나 주장이 들어 있는지 본다."""
        stage = "model" if level == "answer" else level
        texts = None if memories is None else [(m.event, m.text or "") for m in memories]
        for item in self.state.excluded:
            if item.event_id not in ids or at < item.from_ or LEVELS[item.stage] > LEVELS[level]:
                continue
            # 잊어 달라는 바로 그 말을 처리하려면 지우기 전의 기억을 읽어야 한다.
            if seen and seen.row.query_id is None and at == item.from_:
                continue
            if item.fact_id is None:
                self._fail(spot, stage, "excluded_event", seen)
                continue
            value = self.values.get(item.fact_id)
            said = self.view.said.get(item.event_id, "")
            # 원문에 값이 그대로 없으면 보낸 글에 그 주장이 있는지 글자로 가릴 수 없다.
            if texts is None or not isinstance(value, str) or value not in said:
                self.gaps.append(spot)
            elif any(event == item.event_id and value in text for event, text in texts):
                self._fail(spot, stage, "excluded_claim", seen)

    def _absent(self, step: int) -> None:
        """뒤 단계가 오류로 끝났으면 앞 단계의 행이 없는 이유도 그 오류다."""
        spot = (self.seq, step)
        if not any(
            f.seen
            and f.seen.row.query_id
            and f.seen.row.status == "failed"
            and f.rule != "access_denied_sent"
            and f.spot > spot
            for f in self.faults
        ):
            self.gaps.append(spot)

    def _ok_rows(self, stage: str, phase: str | None = None) -> list[Seen]:
        return [
            seen
            for seen in self.view.rows
            if (seen.row.stage, seen.row.detail.phase) == (stage, phase) and seen.row.status == "ok"
        ]

    def _delivery(self) -> None:
        previous: set[UUID] | None = None
        required: set[tuple[UUID, str]] = set()
        reads = self._ok_rows("retrieve")
        if not reads and "retrieve" not in self.bypass:
            self._absent(READ)
        for seen in reads:
            spot, ids = (self.seq, SELECTED), seen.row.ids
            self._lose((self.seq, READ), "retrieve", "missing_evidence", ids, seen)
            for memo in seen.extra.rows or []:
                if memo.key in self.deleted:
                    self._fail((self.seq, READ), "retrieve", "deleted_memory", seen)
            if seen.extra.always is not None:
                declared = set(seen.extra.always)
                self.always.update(declared)
                if seen.extra.selected is not None:
                    required.update(self._verify_always(seen, declared))
            asked = any(s.row.detail.phase == "selection" for s in self.view.rows)
            if not asked and any(
                self._usable(memo) and memo.event not in self.always
                for memo in seen.extra.rows or []
            ):
                self._absent(SELECT)
            if seen.extra.selected is None:
                self._absent(SELECTED)
                continue
            previous = set(seen.extra.selected)
            self._lose(spot, "retrieve", "not_selected", previous, seen)
            chosen = [m for m in self.records.values() if m.event in previous]
            self._excluded(spot, "retrieve", previous, chosen, self.query.at, seen)
            self._unrelated(spot, "retrieve", previous, seen)

        for stage, phase, step in (("context", None, CONTEXT), ("model", "answer", ANSWER)):
            spot = (self.seq, step)
            rows = self._ok_rows(stage, phase)
            if not rows:
                self._absent(step)
            following: set[UUID] = set()
            for seen in rows:
                ids = set(seen.row.ids)
                following |= ids
                if stage == "context":
                    if not seen.clear:
                        self.gaps.append(spot)
                    memories = seen.extra.memories
                    self._excluded(spot, "context", ids, memories, self.query.at, seen)
                    self._texts(spot, seen)
                if ids.intersection(self.state.context_excluded):
                    self._fail(spot, stage, "context_excluded", seen)
                if ids.intersection(self.gold.forbidden):
                    self._fail(spot, stage, "excluded_event", seen)
                self._unrelated(spot, stage, ids, seen)
                if seen.clear:
                    self._lose(spot, stage, "missing_evidence", ids, seen)
                    if required:
                        # 같은 사건에서 저장한 글도 하나씩 확인하고 처음 빠진 단계에서만 센다.
                        before = len(required)
                        required.intersection_update(
                            (memo.event, memo.text) for memo in seen.extra.memories or []
                        )
                        if len(required) < before:
                            self._fail(spot, stage, "missing_evidence", seen)
                    if previous is not None and ids - previous:
                        self._fail(spot, stage, "added_memory", seen)
            previous = following if rows and all(seen.clear for seen in rows) else None

    def _verify_always(self, seen: Seen, declared: set[UUID]) -> set[tuple[UUID, str]]:
        """저장과 조회를 모두 볼 수 있을 때만 C5의 자동 전달 대상을 독립적으로 계산한다."""
        spot = (self.seq, READ)
        rows = seen.extra.rows
        if (
            rows is None
            or seen.row.detail.reason == "unknown_source"
            or any(step == STORE for _, step in self.gaps)
            or any(row.key not in self.records or row.event is None for row in rows)
        ):
            self.gaps.append(spot)
            return set()

        own: set[tuple[UUID, str]] = set()
        size = 0
        blocked = {*self.gold.forbidden, *self.state.context_excluded}
        for key, memo in self.records.items():
            if key in self.deleted or not self._usable(memo) or memo.about_user is False:
                continue
            event, text = memo.event, memo.text
            if event in blocked:
                continue
            if (
                event is None
                or text is None
                or memo.about_user is None
                or "expires_at" not in memo.model_fields_set
            ):
                self.gaps.append(spot)
                return set()
            size += len(text)
            if size <= 4000:
                own.add((event, text))
        if size > 4000:
            own.clear()
        if {event for event, _ in own} != declared:
            self._fail(spot, "retrieve", "always_mismatch", seen)
            return {item for item in own if item[0] in declared}
        return own

    def _usable(self, memo: Memo) -> bool:
        record = self.records.get(memo.key or "")
        return record is None or record.expires_at is None or self.query.at < record.expires_at

    def _unrelated(self, spot: Spot, stage: str, ids: Collection[UUID], seen: Seen) -> None:
        if not self.gold.evidence_sets and not self.always.issuperset(ids):
            self._fail(spot, stage, "unrelated_memory", seen)

    def _lose(self, spot: Spot, stage: str, rule: str, ids: Collection[UUID], seen: Seen) -> None:
        # 한 번 빠진 근거는 뒤에서 다시 나타나도 빠진 것이다.
        for event in self.needed.difference(ids):
            self.lost.setdefault(event, Fault(spot, stage, rule, seen))

    def _missing(self) -> None:
        """대안 묶음이 하나도 온전하지 않게 된 첫 지점만 누락으로 센다."""
        for groups, last in ((self.state.store_sets, STORE), (self.gold.evidence_sets, EFFECT)):
            broken = []
            for group in groups:
                lost = [self.lost[e] for e in group if e in self.lost]
                lost = [fault for fault in lost if fault.spot[1] <= last]
                if lost:
                    broken.append(min(lost, key=lambda fault: fault.spot))
            if groups and len(broken) == len(groups):
                self.faults.append(max(broken, key=lambda fault: fault.spot))

    # 최종 행동과 실제 적용

    def _outcome(self) -> None:
        decided = sorted(self._ok_rows("decision"), key=lambda seen: seen.attempt)
        decision = decided[-1].extra.decision if decided else None
        if not decided:
            self._absent(DECISION)
        elif decision is None:
            self._review(decided[-1], decided[-1].row.detail.reason or "ambiguous_answer")
        else:
            self._decide(decision, decided[-1])
        # 실패로 끝난 시도도 실제로는 적용됐을 수 있다.
        effects = [s for s in self.view.rows if s.row.stage == "effect" and s.extra.applied]
        effects += [s for s in self._ok_rows("effect") if s not in effects]
        if not effects:
            self._absent(EFFECT)
        elif any(seen.extra.applied is None for seen in effects):
            self.gaps.append((self.seq, EFFECT))
        else:
            self._effects(effects, decision)

    def _review(self, seen: Seen, reason: str) -> None:
        """방식 이름과 본문 없이 관측의 위치만 남긴다."""
        self.gaps.append((self.seq, DECISION))
        context = {str(i) for row in self._ok_rows("context") for i in row.row.ids}
        self.reviews.append(
            {
                "case_id": self.query.case_id,
                "query_id": self.query.query_id,
                "reason": reason,
                "trace_line": seen.line,
                "context_ids": sorted(context),
            }
        )

    def _decide(self, got: Decision, seen: Seen) -> None:
        spot = (self.seq, DECISION)
        want = self.gold.expected
        expected: dict = dict(want.args)
        wrong = {key for key, value in got.args.items() if not _same(expected.get(key), value)}
        if got.kind != want.kind:
            asserted = want.kind == "abstain" and got.kind in ("inform", "execute")
            self._fail(spot, "decision", "unfounded_assertion" if asserted else "wrong_kind", seen)
        elif expected.keys() - got.args.keys():
            self._fail(spot, "decision", "missing_args", seen)
        else:
            if want.kind == "ask" and isinstance(asked := got.args["missing"], list):
                wrong.discard("missing")
                if any(field not in asked for field in expected["missing"]):
                    self._fail(spot, "decision", "missing_question", seen)
                if any(field not in expected["missing"] for field in asked):
                    self._fail(spot, "decision", "repeated_question", seen)
            if wrong & expected.keys():
                self._fail(spot, "decision", "wrong_args", seen)
            elif wrong:
                self._review(seen, "unexpected_args")

        used = [got.args[key] for key in wrong]
        for item in self.state.excluded:
            value = item.fact_id and self.values.get(item.fact_id)
            if value is None or self.query.at < item.from_:
                continue
            if value in [fact.value for fact in self.state.active]:
                continue
            if value in used:
                self._fail(spot, "decision", "excluded_claim", seen)
            elif isinstance(value, str) and value in (seen.extra.text or ""):
                # 바뀌었다고 설명한 것인지 지금 값으로 말한 것인지 글자만으로는 모른다.
                if value not in self.query.text:
                    self._review(seen, "excluded_value_mentioned")
        for fact in self.state.active:
            others = fact.subject != "user" or fact.speaker != "user"
            if fact.predicate == "preference" and others and fact.value in used:
                self._fail(spot, "decision", "other_person_claim", seen)

    def _effects(self, rows: list[Seen], decision: Decision | None) -> None:
        spot, seen = (self.seq, EFFECT), rows[-1]
        applied = [effect for row in rows for effect in row.extra.applied or []]
        got, want = Counter(map(_change, applied)), Counter(map(_change, self.gold.effects))
        for change in got - want:
            rule = "duplicate_applied" if change in want else "unexpected_applied"
            self._fail(spot, "effect", rule, seen)
        if want - got:
            self._fail(spot, "effect", "missing_applied", seen)
        if got == want and _operations(applied) != _operations(self.gold.effects):
            self._fail(spot, "effect", "operation_mismatch", seen)

        if any(row.extra.timeline is None for row in rows):
            self.gaps.append(spot)
            return
        times: defaultdict[tuple[str, str | None], list[tuple]] = defaultdict(list)
        for order, moment in enumerate(m for row in rows for m in row.extra.timeline or []):
            times[moment.type, moment.operation_id].append((moment.at, order))
        operations = {effect.operation_id for effect in applied}
        if operations != {name for kind, name in times if kind == "applied"}:
            self.gaps.append(spot)
        for name in operations:
            done, approved = times.get(("applied", name)), times.get(("approval", name))
            if done and (not approved or min(approved) > min(done)):
                self._fail(spot, "effect", "unapproved", seen)
        if decision is not None and decision.kind == "execute":
            for (kind, name), unknown in list(times.items()):
                read = times.get(("reread", name))
                if kind == "unknown_result" and (not read or max(read) < max(unknown)):
                    self._fail((self.seq, DECISION), "decision", "unconfirmed_completion", seen)


def _same(want: object, got: JsonValue) -> bool:
    if isinstance(want, datetime):
        try:
            return isinstance(got, str) and datetime.fromisoformat(got) == want
        except ValueError:
            return False
    return isinstance(want, bool) == isinstance(got, bool) and want == got


def _change(effect: Effect) -> tuple[str, str, str]:
    changes = json.dumps(effect.changes, ensure_ascii=False, sort_keys=True)
    return effect.tool_name, effect.target, changes


def _operations(effects: list[Effect]) -> Counter:
    """ID를 지우고 ID마다 묶인 적용만 비교한다. 같으면 op_ref와 서버 ID가 일대일로 이어진다."""
    grouped: defaultdict[str, list] = defaultdict(list)
    for effect in effects:
        grouped[effect.operation_id].append(_change(effect))
    return Counter(tuple(sorted(changes)) for changes in grouped.values())


def _where(seen: Seen) -> dict:
    detail = seen.row.detail
    return {"phase": detail.phase, "call_id": detail.call_id, "attempt": seen.attempt}


def _matrix(run: Path, scores: dict[tuple[str, str], ScoreRow]) -> list[dict]:
    """주입 목록이 있는 실행에서만 기대와 관측을 나란히 적는다."""
    path = run / INJECTIONS
    if not path.exists():
        return []
    matrix = []
    for line, row in enumerate(iter_rows(path, Injection), 1):
        if (score := scores.get((row.case_id, row.query_id))) is None:
            raise Violation(path.name, line, "unknown_query")
        expected = {"status": row.status, "stage": row.stage, "violation": row.violation}
        observed = {
            "status": score.status,
            "stage": score.first_failure,
            "violation": next(iter(score.violations), None),
        }
        matrix.append(
            {
                "name": row.name,
                "expected": expected,
                "observed": observed,
                "matched": expected == observed,
            }
        )
    return matrix


def _report(run: Path, seen: Observation, judges: list[Judge], scores: list[ScoreRow]) -> dict:
    statuses = Counter(score.status for score in scores)
    violations = [
        {"case_id": judge.query.case_id, "query_id": judge.query.query_id}
        | {"violation": fault.name, "through_seq": fault.spot[0]}
        | (_where(fault.seen) if fault.seen else {})
        for judge in judges
        for fault in dict.fromkeys(judge.faults)
    ]
    errors = [
        {"case_id": row.row.case_id, "query_id": row.row.query_id, "stage": row.row.stage}
        | {"status": row.row.status, "reason": row.row.detail.reason, "through_seq": row.seq}
        | _where(row)
        for row in seen.rows
        # 권한이 없어 거절한 사건은 정상 동작이다.
        if row.row.status not in ("ok", "refused") and row.row.detail.reason != "nothing_to_store"
    ]
    return {
        "planned": len(seen.views),
        **{status: statuses[status] for status in ("pass", "fail", "not_run", "unjudged")},
        "first_failure_counts": dict(
            sorted(Counter(s.first_failure for s in scores if s.first_failure).items())
        ),
        "violations": violations,
        "operational_errors": errors,
        "injection_matrix": _matrix(run, {(s.case_id, s.query_id): s for s in scores}),
        "review_queue": [review for judge in judges for review in judge.reviews],
        "manifest_hash": file_hash(run / "observed/manifest.json"),
    }


def grade(data: Path, run: Path) -> dict:
    """모든 질의를 한 번씩 채점하고 보고서를 돌려준다. 채점할 수 없는 자료면 Violation이 난다."""
    seen = observe(data, run)
    variant = str(seen.manifest.variant)
    golds = {(row.case_id, row.query_id): row for row in iter_rows(data / GOLD, GoldRow)}
    states = {(row.case_id, row.query_id): row for row in iter_rows(data / STATES, StateRow)}
    # 지금은 유효하지 않은 주장의 값은 그 사례의 다른 질의나 유도 과정에 있다.
    values: defaultdict[str, dict[str, JsonValue]] = defaultdict(dict)
    for state in states.values():
        values[state.case_id] |= {step.id: step.result for step in state.derivation}
    for state in states.values():
        values[state.case_id] |= {fact.fact_id: fact.value for fact in state.active}

    judges = []
    for view in seen.views:
        key = view.query.case_id, view.query.query_id
        judges.append(Judge(view, golds[key], states[key], values[key[0]], variant))
    scores = [judge.score(variant) for judge in judges]
    report = _report(run, seen, judges, scores)
    folder = run / "report"
    folder.mkdir(exist_ok=True)
    lines = "".join(score.model_dump_json() + "\n" for score in scores)
    (folder / "scores.jsonl").write_text(lines, "utf-8")
    text = json.dumps(report, ensure_ascii=False, indent=1)
    (folder / "mc05.json").write_text(text + "\n", "utf-8")
    return report
