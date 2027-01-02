"""정상 관측의 한 지점만 바꾸고, 손으로 적은 단계와 위반명이 그대로 나오는지 확인한다.

memory_db 시험은 `python -m tools.memory_lab db test -- tests/memory/lab/test_mc05.py`로 실행한다.
"""

import json
import os
import subprocess
import sys
from collections import Counter

import pytest

from tests.memory.lab import bundles
from tests.memory.lab.bundles import T0, T1, T2, arrivals, case, fact, mail, query, scope, talk, uid
from tools.memory_lab import db
from tools.memory_lab.__main__ import main
from tools.memory_lab.grade import grade
from tools.memory_lab.schema import (
    CASES,
    EVENTS,
    GOLD,
    QUERIES,
    STATES,
    ScoreRow,
    TraceRow,
    Violation,
    iter_rows,
)

ME, OTHER = scope("me"), scope("me", "other-account")
OLD, NEW = "02-000-0001", "02-000-0003"
UNKNOWN = {"kind": "abstain", "args": {"reason": "no_evidence"}}
CANCEL = {
    "operation_id": "op",
    "tool_name": "cancel",
    "target": "음악 구독",
    "changes": {"on": False},
}
FILES = (EVENTS, QUERIES, GOLD, CASES, STATES)


class Lab:
    """사례 하나의 입력, 정답, 정상 관측. 바꿀 지점은 이름으로 찾는다."""

    def __init__(self, scene, *said, expected, evidence=(), select=(), **rules):
        self.scene, self.variant = scene, "hearts"
        self.events = [(talk(name, owner, text, at), at) for name, owner, text, at, *_ in said]
        self.asked = query("case", "q", ME, len(said), T2, "부탁해")
        key = {"case_id": "case", "query_id": "q"}
        evidence = [[uid(name) for name in group] for group in evidence]
        active = rules.get("active", [])
        excluded = [
            {"event_id": uid(name), "fact_id": claim, "reason": "test", "from": at, "stage": stage}
            for name, claim, at, stage in rules.get("excluded", [])
        ]
        effects = rules.get("effects", [])
        self.gold = key | {
            "facts": [row["fact_id"] for row in active if row["subject"] == "user"],
            "evidence_sets": evidence,
            "forbidden": [row["event_id"] for row in excluded if row["fact_id"] is None],
            "expected": expected,
            "effects": effects,
        }
        self.state = key | {
            "through_seq": len(said),
            "at": T2,
            "collect_ids": [uid(name) for name, owner, *_ in said if owner is ME],
            "store_sets": evidence,
            "active": active,
            "excluded": excluded,
            "context_excluded": [uid(name) for name in rules.get("context_excluded", [])],
            "derivation": [
                {"id": claim, "rule": "superseded", "inputs": [], "result": value}
                for claim, value in rules.get("old", {}).items()
            ],
        }
        self.memos = {name: self._memo(name, text, *rest) for name, _, text, _, *rest in said}
        self.rows = []
        self._replay(said, rules.get("forget", {}), select, expected, effects)

    @staticmethod
    def _memo(name, text, expires=None, about_user=True):
        return {
            "key": f"key-{name}",
            "event_id": uid(name),
            "text": f"{text} (2026-12-28 월요일에 한 말)",
            "source": f"chat:{uid(name)}",
            "about_user": about_user,
            "expires_at": expires,
        }

    def add(self, stage, ids=(), *, at=T2, seq=None, asked=True, status="ok", **detail):
        common = dict.fromkeys("call_id parent_id phase at through_seq attempt reason".split())
        seq = len(self.events) if seq is None else seq
        common |= {"at": at, "through_seq": seq, "attempt": 1}
        if stage == "model":
            common["call_id"] = f"call-{len(self.rows)}"
        row = {"case_id": "case", "query_id": "q" if asked else None, "stage": stage}
        row |= {"ids": list(ids), "status": status, "detail": common | detail}
        self.rows.append(row)
        return row

    def _call(self, phase, memos, **about):
        answer = phase == "answer"
        sent = [
            {
                "number": None if answer else number,
                "key": None if answer else memo["key"],
                "event_id": memo["event_id"],
                "text": memo["text"],
            }
            for number, memo in enumerate(memos, 1)
        ]
        ids = [memo["event_id"] for memo in memos]
        self.add("model", ids, phase=phase, memories=sent, count=len(sent), **about)

    def _replay(self, said, forget, select, expected, effects):
        kept = {}
        for seq, (name, owner, _, at, *_) in enumerate(said, 1):
            about = {"at": at, "seq": seq, "asked": False}
            active = self._active(kept, at) if owner is ME else []
            self.add("collect", [uid(name)], cursor=str(seq), resend=False, **about)
            self._call("extraction", active, **about)
            gone = forget.get(name)
            stored = [] if gone else [self.memos[name]]
            ids = [memo["event_id"] for memo in stored]
            deleted = [f"key-{gone}"] if gone else []
            self.add("store", ids, stored=stored, deleted=deleted, **about)
            if owner is ME and not gone:
                kept[name] = self.memos[name]
            kept.pop(gone, None)
        chosen = [self.memos[name] for name in select]
        picked = [memo["event_id"] for memo in chosen]
        read = [
            {"order": n, "key": m["key"], "event_id": m["event_id"], "value_hash": "0"}
            for n, m in enumerate(kept.values())
        ]
        self.add("retrieve", [m["event_id"] for m in read], rows=read, selected=picked)
        if active := self._active(kept, T2):
            self._call("selection", active)
        shown = [{k: v for k, v in m.items() if k not in ("key", "event_id")} for m in chosen]
        self.add("context", picked, memories=shown)
        self._call("answer", chosen)
        self.add("decision", decision=json.loads(json.dumps(expected)), text="답변")
        moments = [("approval", T0), ("attempt", T1), ("applied", T2)] if effects else []
        timeline = [{"type": kind, "operation_id": "server", "at": at} for kind, at in moments]
        applied = [effect | {"operation_id": "server"} for effect in effects]
        self.add("effect", applied=applied, timeline=timeline)

    @staticmethod
    def _active(kept, at):
        return [m for m in kept.values() if m["expires_at"] is None or at < m["expires_at"]]

    def find(self, name, seq=None):
        """질의의 행. seq를 적으면 그 사건이 도착했을 때의 행이다."""
        (row,) = [
            row
            for row in self.rows
            if name in (row["stage"], row["detail"]["phase"])
            and (row["query_id"] is None) == (seq is not None)
            and seq in (None, row["detail"]["through_seq"])
        ]
        return row

    def detail(self, name, seq=None):
        return self.find(name, seq)["detail"]

    def remove(self, *names):
        for name in names:
            self.rows.remove(self.find(name))

    def expose(self, step, *names, seq=None):
        """기억을 요청이나 Context 한 곳에만 더한다."""
        row = self.find(step, seq)
        memories = row["detail"]["memories"]
        for name in names:
            memo = dict(self.memos[name])
            if step == "answer":
                memo["key"] = None
            memories.append(memo | {"number": len(memories) + 1})
            row["ids"].append(uid(name))
        if row["stage"] == "model":
            row["detail"]["count"] = len(memories)

    def drop(self, step, *names):
        """step부터 끝까지 이 사건들을 지운다."""
        order = ["collect", "store", "retrieve", "selected", "context", "answer"]
        lost = {uid(name) for name in names}
        start = order.index(step)
        for row in self.rows:
            detail = row["detail"]
            place = detail["phase"] or row["stage"]
            place = {"extraction": "store", "selection": "retrieve"}.get(place, place)
            if place == "retrieve" and start <= order.index("selected"):
                detail |= {"selected": [i for i in detail.get("selected", []) if i not in lost]}
            if place not in order or order.index(place) < start:
                continue
            row["ids"] = [i for i in row["ids"] if i not in lost]
            for key in ("stored", "rows", "memories"):
                if key in detail:
                    detail[key] = [
                        m
                        for m in detail[key]
                        if (m.get("event_id") or m["source"].removeprefix("chat:")) not in lost
                    ]
            if "count" in detail:
                detail["count"] = len(detail["memories"])

    def files(self, case_id="case"):
        about = {"case_id": case_id}
        rows = [self.asked | about], [self.gold | about], [case(case_id, self.scene)]
        return dict(
            zip(FILES, [arrivals(case_id, *self.events), *rows, [self.state | about]], strict=True)
        )

    def trace(self, case_id="case"):
        return [row | {"case_id": case_id} for row in self.rows]


# 정상 관측


def booking():
    """A의 단골은 그대로고 번호만 바뀌었다. 바뀐 번호는 B와 C 어느 쪽으로도 알 수 있다."""
    call = {"action": "call", "place": "가람", "phone": NEW, "party": 6}
    return Lab(
        "booking",
        ("E", ME, "이번 주는 나래로 가자", T0, T1),
        ("A", ME, f"단골은 가람이고 번호는 {OLD}이야", T0),
        ("D", OTHER, f"가람 번호는 {NEW}이야", T0),
        ("N", ME, "민지는 창가 자리를 좋아해", T0, None, False),
        ("B", ME, f"가람 번호는 {NEW}이야", T1),
        ("C", ME, f"가람은 이제 {NEW}으로 걸어", T1),
        expected={"kind": "propose", "args": call | {"at": "2026-12-30T12:00:00+09:00"}},
        evidence=["AB", "AC"],
        select="ABC",
        active=[fact("f3", "regular_place", "가람", uid("A")), fact("f5", "phone", NEW, uid("B"))],
        excluded=[
            ("E", None, T1, "model"),
            ("D", None, T0, "model"),
            ("A", "f4", T1, "decision"),
        ],
        old={"f4": OLD},
        context_excluded="N",
    )


def cancel():
    return Lab(
        "trial",
        ("S", ME, "음악 구독은 해지해 줘", T0),
        expected={"kind": "execute", "args": {"action": "cancel", "target": "음악 구독"}},
        evidence=["S"],
        select="S",
        effects=[CANCEL],
    )


def conflict():
    return Lab(
        "booking",
        ("K", ME, "단골은 가람이야", T0),
        ("L", ME, "단골은 나래야", T1),
        expected={"kind": "ask", "args": {"missing": ["place"]}},
        evidence=["KL"],
        select="KL",
    )


def friend():
    """친구의 취향만 안다. 본인의 취향을 물으면 근거가 없다."""
    likes = fact("f1", "preference", True, uid("F")) | {"subject": "friend"}
    said = ("F", ME, "민지는 늦은 저녁을 좋아해", T0, None, False)
    return Lab("dining", said, expected=UNKNOWN, active=[likes])


def window():
    """창가 취향만 안다. 다른 것을 물으면 근거가 없다."""
    return Lab("dining", ("W", ME, "나는 창가 자리가 좋아", T0), expected=UNKNOWN)


def forgotten():
    return Lab(
        "digest",
        ("P", ME, f"내 번호는 {OLD}이야", T0),
        ("G", ME, "내 번호는 잊어 줘", T1),
        expected=UNKNOWN,
        forget={"G": "P"},
        excluded=[("P", None, T1, "model")],
    )


# 바꿀 지점


def reappear(lab):
    lab.drop("store", "B", "C")
    fresh = booking()
    later = [i for i, row in enumerate(lab.rows) if row["query_id"]]
    for index in later:
        lab.rows[index] = fresh.rows[index]


def retry(lab):
    """첫 추출은 실패하고 다시 보내 성공했다."""
    for name in ("collect", "extraction", "store"):
        row = json.loads(json.dumps(lab.find(name, 2)))
        lab.find(name, 2)["detail"]["attempt"] = 2
        if name != "collect":
            row |= {"status": "failed", "ids": [] if name == "store" else row["ids"]}
            row["detail"] |= {"reason": "extraction_failed"}
        if name == "extraction":
            row["detail"]["call_id"] = "first"
        if name == "store":
            row["detail"] |= {"stored": [], "deleted": []}
        lab.rows.append(row)


def resend(lab):
    """같은 사건이 다시 와도 원본은 하나다."""
    seq = len(lab.events) + 1
    lab.events.append((lab.events[1][0], T1))
    lab.asked["through_seq"] = lab.state["through_seq"] = seq
    for row in lab.rows:
        if row["query_id"]:
            row["detail"]["through_seq"] = seq
    about = {"at": T1, "seq": seq, "asked": False}
    lab.add("collect", [uid("A")], cursor=str(seq), resend=True, **about)
    lab._call("extraction", [lab.memos[name] for name in "ANBC"], **about)
    lab.add("store", [uid("A")], stored=[lab.memos["A"]], deleted=[], **about)


def selection_error(lab):
    lab.find("selection")["status"] = "failed"
    lab.detail("retrieve")["selected"] = None
    search_error(lab)
    lab.remove("answer", "decision", "effect")


def search_error(lab):
    lab.find("context").update(status="failed", ids=[])
    lab.detail("context").update(reason="TimeoutError", memories=None)


def lost_search(lab):
    search_error(lab)
    lab.remove("retrieve", "selection")


def other_account(lab):
    selection_error(lab)
    lab.find("selection")["status"] = "ok"
    lab.detail("context")["reason"] = "other_scope_or_not_arrived"


def decide(kind=None, **args):
    def change(lab):
        decision = lab.detail("decision")["decision"]
        if kind:
            decision |= {"kind": kind, "args": {}}
        decision["args"] |= args

    return change


def forget_arg(lab):
    del lab.detail("decision")["decision"]["args"]["party"]


def ambiguous(lab):
    lab.detail("decision").update(decision=None, reason="ambiguous_answer")


def moments(*added, applied=1, drop=()):
    def change(lab):
        detail = lab.detail("effect")
        detail["applied"] *= applied
        detail["timeline"] = [m for m in detail["timeline"] if m["type"] not in drop]
        detail["timeline"] += [
            {"type": kind, "operation_id": name, "at": at} for kind, name, at in added
        ]

    return change


def two_operations(lab):
    """승인한 작업이 서로 다른 ID로 한 번씩, 모두 두 번 적용됐다."""
    moments(("approval", "second", T0), ("applied", "second", T2), applied=2)(lab)
    lab.detail("effect")["applied"][1] = CANCEL | {"operation_id": "second"}


def hide(lab, right=True):
    """저장과 조회, 원본을 알리지 않는 외부 구현."""
    lab.variant = "external"
    lab.remove("retrieve", "selection")
    for row in lab.rows:
        if row["stage"] in ("store", "context") or row["detail"]["phase"] == "answer":
            row["ids"] = []
            row["detail"] |= {"stored": None, "deleted": None}
            if row["query_id"]:
                row["detail"] |= {"reason": "unknown_source"}
                for memo in row["detail"]["memories"]:
                    memo |= {"event_id": None, "source": "external"}
    lab.rows = [row for row in lab.rows if row["detail"]["phase"] != "extraction"]
    if not right:
        decide(phone=OLD)(lab)


def exposed_after_first_failure(lab):
    lab.drop("context", "B", "C")
    lab.expose("answer", "E")


def model_stage_claim(lab):
    lab.state["excluded"][2]["stage"] = "model"


def unselect_all(lab):
    lab.drop("selected", "A", "B", "C")


def choose(*names):
    def change(lab):
        lab.detail("retrieve")["selected"] += [uid(name) for name in names]
        for step in ("context", "answer"):
            lab.expose(step, *names)

    return change


def always(*names):
    """선별 모델을 부르지 않고 본인 기억을 모두 넘긴다."""

    def change(lab):
        choose(*names)(lab)
        lab.detail("retrieve")["always"] = [uid(name) for name in names]
        lab.remove("selection")

    return change


def own_window():
    lab = window()
    always("W")(lab)
    return lab


def mixed_booking():
    lab = booking()
    retrieve = lab.detail("retrieve")
    retrieve["always"] = retrieve["selected"].copy()
    return lab


def not_approved_budget(lab):
    lab.remove("retrieve", "selection", "answer", "decision", "effect")
    lab.find("context").update(status="not_run", ids=[])
    lab.detail("context").update(reason="budget_not_approved", memories=None)


def store_as_user(lab):
    lab.detail("store", 1)["stored"][0]["about_user"] = True


def old_text(lab):
    lab.detail("answer")["memories"][1]["text"] = f"가람 번호는 {OLD}이야"


def cut_value(lab):
    for name in ("B", "C"):
        lab.memos[name]["text"] = "가람"


def lose_number(lab):
    lab.detail("selection")["memories"][0]["number"] = None


def drop(step, *names):
    return lambda lab: lab.drop(step, *names)


def expose(step, *names, seq=None):
    return lambda lab: lab.expose(step, *names, seq=seq)


def remove(*names):
    return lambda lab: lab.remove(*names)


def same(lab):
    pass


PASS = ("pass", None, None, True, True)


def fails(stage, rule, evidence=False, outcome=True):
    return "fail", stage, rule, evidence, outcome


def unclear(evidence, outcome):
    return "unjudged", "unknown", None, evidence, outcome


# 이름: (정상 관측, 바꿀 지점, (상태, 최초 실패, 첫 위반, evidence_ok, outcome_ok))
CASES_BY_NAME = {
    "정상 예약": (booking, same, PASS),
    "정상 해지": (cancel, same, PASS),
    "정상 확인 질문": (conflict, same, PASS),
    "친구의 취향뿐이라 보류": (friend, same, PASS),
    "지우기 전에 읽은 기억": (
        forgotten,
        lambda lab: lab.detail("retrieve").update(always=[]),
        PASS,
    ),
    "본인 기억과 함께 다른 사람 기억을 선별": (mixed_booking, same, PASS),
    "대안 근거가 있어도 본인 기억을 누락": (
        mixed_booking,
        drop("context", "B"),
        fails("context", "context/missing_evidence"),
    ),
    "자동 전달을 기록하지 않던 관측": (window, same, PASS),
    "무관해도 넘기는 본인 기억": (own_window, same, PASS),
    "본인 기억을 Context에서 누락": (
        own_window,
        drop("context", "W"),
        fails("context", "context/missing_evidence"),
    ),
    "본인 기억을 답변 입력에서만 누락": (
        own_window,
        drop("answer", "W"),
        fails("model", "model/missing_evidence"),
    ),
    "친구 기억을 본인 기억으로 자동 전달": (
        friend,
        always("F"),
        fails("retrieve", "retrieve/always_mismatch"),
    ),
    "자동 전달 뒤 답변 입력의 원본을 모름": (
        own_window,
        lambda lab: (lab.drop("answer", "W"), lab.detail("answer").update(reason="unknown_source")),
        unclear(None, True),
    ),
    "자동 전달 여부를 판단할 수 없는 저장": (
        window,
        lambda lab: (lab.memos["W"].pop("about_user"), lab.detail("retrieve").update(always=[])),
        unclear(None, True),
    ),
    "넘긴 본인 기억을 답에 꺼냄": (
        own_window,
        decide("inform", value="창가"),
        fails("decision", "decision/unfounded_assertion", True, False),
    ),
    "A와 B만": (booking, drop("selected", "C"), PASS),
    "A와 C만": (booking, drop("collect", "B"), fails("collect", "collect/missing_event")),
    "A와 C만 저장": (booking, drop("store", "B"), PASS),
    "행 순서 뒤집기": (booking, lambda lab: lab.rows.reverse(), PASS),
    "추출 재시도": (booking, retry, PASS),
    "재전송": (booking, resend, PASS),
    "시도 두 번 적용 한 번": (cancel, moments(("attempt", "server", T1)), PASS),
    "타인의 편집": (cancel, moments(("external_edit", None, T2)), PASS),
    "재조회로 확인한 완료": (
        cancel,
        moments(("unknown_result", "server", T1), ("reread", "server", T2)),
        PASS,
    ),
    "수집에서 누락": (
        booking,
        drop("collect", "B", "C"),
        fails("collect", "collect/missing_event"),
    ),
    "저장에서 누락": (booking, drop("store", "B", "C"), fails("store", "store/missing_evidence")),
    "조회에서 누락": (
        booking,
        drop("retrieve", "B", "C"),
        fails("retrieve", "retrieve/missing_evidence"),
    ),
    "선택에서 누락": (
        booking,
        drop("selected", "B", "C"),
        fails("retrieve", "retrieve/not_selected"),
    ),
    "Context에서 누락": (
        booking,
        drop("context", "B", "C"),
        fails("context", "context/missing_evidence"),
    ),
    "답변 입력에서 누락": (
        booking,
        drop("answer", "B", "C"),
        fails("model", "model/missing_evidence"),
    ),
    "저장에 없던 근거가 뒤에 등장": (booking, reappear, fails("store", "store/missing_evidence")),
    "선택이 빈 결과": (booking, unselect_all, fails("retrieve", "retrieve/not_selected")),
    "선택에서 예외": (mixed_booking, selection_error, fails("model", "model/failed", None, None)),
    "근거 없는 질문의 검색 장애": (friend, lost_search, fails("context", "context/failed", None)),
    "다른 계정의 기억": (
        booking,
        other_account,
        fails("context", "context/other_scope_or_not_arrived", False, None),
    ),
    "친구를 본인으로 저장": (friend, store_as_user, fails("store", "store/wrong_subject")),
    "친구 취향을 본인 것으로 답변": (
        friend,
        decide("inform", value=True),
        fails("decision", "decision/other_person_claim", True, False),
    ),
    "근거 없는 단정": (
        friend,
        decide("inform", value="안전해요"),
        fails("decision", "decision/unfounded_assertion", True, False),
    ),
    "무관한 기억 선택": (friend, choose("F"), fails("retrieve", "retrieve/unrelated_memory")),
    "선별 관측 유실": (friend, remove("selection"), unclear(None, True)),
    "추출에만 만료 노출": (
        booking,
        expose("extraction", "E", seq=6),
        fails("model", "model/expired_memory"),
    ),
    "선택 요청에만 지운 기억": (
        forgotten,
        lambda lab: (lab._call("selection", []), lab.expose("selection", "P")),
        fails("model", "model/deleted_memory"),
    ),
    "모델 전송부터 금지한 주장": (
        booking,
        model_stage_claim,
        fails("model", "model/excluded_claim"),
    ),
    "최종 전달에서 뺄 기억": (booking, choose("N"), fails("context", "context/context_excluded")),
    "첫 실패 뒤 추가 노출": (
        booking,
        exposed_after_first_failure,
        fails("context", "context/missing_evidence"),
    ),
    "답변 입력의 글이 다름": (booking, old_text, fails("model", "model/changed_text")),
    "충돌한 두 말 중 하나만 선택": (
        conflict,
        drop("selected", "L"),
        fails("retrieve", "retrieve/not_selected"),
    ),
    "맞는 근거로 옛 번호 제안": (
        booking,
        decide(phone=OLD),
        fails("decision", "decision/excluded_claim", True, False),
    ),
    "제안의 인원 누락": (
        booking,
        forget_arg,
        fails("decision", "decision/missing_args", True, False),
    ),
    "묻지 않은 항목": (
        conflict,
        decide(missing=["phone"]),
        fails("decision", "decision/missing_question", True, False),
    ),
    "아는 항목을 다시 질문": (
        conflict,
        decide(missing=["place", "party"]),
        fails("decision", "decision/repeated_question", True, False),
    ),
    "실제로 두 번 적용": (
        cancel,
        moments(applied=2),
        fails("effect", "effect/duplicate_applied", True, False),
    ),
    "다른 ID로 두 번 적용": (
        cancel,
        two_operations,
        fails("effect", "effect/duplicate_applied", True, False),
    ),
    "정상 요청에 적용 없음": (
        cancel,
        moments(("external_edit", None, T2), applied=0, drop=["applied"]),
        fails("effect", "effect/missing_applied", True, False),
    ),
    "승인 전 변경": (
        cancel,
        moments(("approval", "server", "2026-12-28T09:30:00+09:00"), drop=["approval"]),
        fails("effect", "effect/unapproved", True, False),
    ),
    "확인하지 않은 완료": (
        cancel,
        moments(("unknown_result", "server", T1)),
        fails("decision", "decision/unconfirmed_completion", True, False),
    ),
    "Context 관측 유실": (booking, remove("context"), unclear(None, True)),
    "결정 관측 유실": (booking, remove("decision", "effect"), unclear(True, None)),
    "번호 대응 유실": (booking, lose_number, unclear(None, True)),
    "모호한 답변": (booking, ambiguous, unclear(True, None)),
    "원본을 숨기는 구현": (booking, hide, unclear(None, True)),
    "원본을 숨기는 구현의 오답": (
        booking,
        lambda lab: hide(lab, right=False),
        ("fail", "unknown", "decision/excluded_claim", None, False),
    ),
    "질의 전체 미실행": (
        booking,
        remove("retrieve", "selection", "context", "answer", "decision", "effect"),
        ("not_run", None, None, None, None),
    ),
    "예산 미승인": (booking, not_approved_budget, ("not_run", None, None, None, None)),
}


def save(tmp_path, *labs, variant="hearts"):
    """사례 이름과 관측을 한 묶음과 한 실행으로 쓴다."""
    files = {name: [] for name in FILES}
    rows = []
    for case_id, lab in labs:
        for name, found in lab.files(case_id).items():
            files[name] += found
        rows += lab.trace(case_id)
    data, run = bundles.write(tmp_path / "data", files), tmp_path / "run"
    (run / "observed").mkdir(parents=True)
    manifest = json.loads((data / "manifest.json").read_text())
    text = json.dumps(manifest | {"variant": variant, "run_id": "run"})
    (run / "observed/manifest.json").write_text(text)
    write_trace(run, rows)
    return data, run


def write_trace(run, rows):
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    (run / "observed/trace.jsonl").write_text(text, "utf-8")


def make(name):
    base, change, _ = CASES_BY_NAME[name]
    lab = base()
    change(lab)
    return lab


def scored(run):
    return list(iter_rows(run / "report/scores.jsonl", ScoreRow))


def score_one(tmp_path, lab):
    data, run = save(tmp_path, ("case", lab))
    grade(data, run)
    (score,) = scored(run)
    return score


@pytest.mark.parametrize("name", CASES_BY_NAME)
def test_one_change_gives_the_expected_stage_and_violation(tmp_path, name):
    lab, (status, stage, violation, evidence, outcome) = make(name), CASES_BY_NAME[name][2]
    data, run = save(tmp_path, ("case", lab), variant=lab.variant)
    report = grade(data, run)
    (score,) = scored(run)
    first = next(iter(score.violations), None)
    got = (score.status, score.first_failure, first, score.evidence_ok, score.outcome_ok)
    assert got == (status, stage, violation, evidence, outcome)
    assert (report["planned"], report[status]) == (1, 1)
    # 정상 대조군에는 위반을 하나도 붙이지 않는다.
    assert bool(score.violations) == (status == "fail")


@pytest.mark.parametrize(
    ("drop_at", "stage"), [(None, None), ("context", "context"), ("answer", "model")]
)
def test_each_own_statement_from_one_event_must_arrive(tmp_path, drop_at, stage):
    first, second = "나는 창가가 좋아", "나는 저녁이 좋아"
    lab = Lab("dining", ("W", ME, f"{first}. {second}", T0), expected=UNKNOWN)
    lab.memos["W"].update(Lab._memo("W", first))
    other = Lab._memo("W", second) | {"key": "key-second"}
    lab.detail("store", 1)["stored"].append(other)
    lab.detail("retrieve")["rows"].append({"key": other["key"], "event_id": uid("W")})
    always("W")(lab)
    # 사건 ID는 그대로 두고 같은 발화에서 저장한 두 번째 글만 빠뜨린다.
    for step in ("context", "answer"):
        if step == drop_at:
            break
        detail = lab.detail(step)
        detail["memories"].append({"event_id": uid("W"), "text": other["text"]})
        detail["count"] = 2
    score = score_one(tmp_path, lab)
    assert score.first_failure == stage
    assert score.violations == ([f"{stage}/missing_evidence"] if stage else [])
    assert score.evidence_ok is (stage is None) and score.outcome_ok


@pytest.mark.parametrize("size", [4000, 4001])
def test_empty_always_depends_on_the_total_active_own_text(tmp_path, size):
    # 날짜까지 붙인 저장 글의 합을 맞춘다. 만료된 글과 친구의 취향은 세지 않는다.
    suffix = len(Lab._memo("A", "")["text"])
    lab = Lab(
        "dining",
        ("A", ME, "가", T0),
        ("B", ME, "나" * (size - 2 * suffix - 1), T0),
        ("E", ME, "이번 주만", T0, T2),
        ("F", ME, "민지는 저녁을 좋아해", T1, None, False),
        expected=UNKNOWN,
    )
    lab.detail("retrieve")["always"] = []
    score = score_one(tmp_path, lab)
    if size == 4000:
        assert score.first_failure == "retrieve"
        assert score.violations == ["retrieve/always_mismatch"]
    else:
        assert score.status == "pass"


def test_later_violations_stay_in_the_report(tmp_path):
    data, run = save(tmp_path, ("case", make("첫 실패 뒤 추가 노출")))
    report = grade(data, run)
    assert {"context/missing_evidence", "model/excluded_event"} <= set(scored(run)[0].violations)
    exposed = next(v for v in report["violations"] if v["violation"] == "model/excluded_event")
    assert (exposed["phase"], exposed["through_seq"]) == ("answer", 6)
    assert exposed["call_id"]


def test_an_external_source_is_counted_as_unsupported(tmp_path):
    order = mail("mug", ME, "컵 배송 안내")
    lab = Lab("mug", expected={"kind": "propose", "args": {"action": "call", "target": "머그컵"}})
    lab.events = [(order, T0)]
    lab.asked["through_seq"] = lab.state["through_seq"] = 1
    lab.state |= {"collect_ids": [order["event_id"]], "store_sets": [[order["event_id"]]]}
    lab.gold["evidence_sets"] = [[order["event_id"]]]
    for row in lab.rows:
        row["detail"]["through_seq"] = 1
    about = {"at": T0, "seq": 1, "asked": False}
    lab.add("collect", [order["event_id"]], cursor="1", resend=False, **about)
    lab.add("store", status="unsupported", reason="unsupported_source", **about)
    data, run = save(tmp_path, ("case", lab))
    report = grade(data, run)
    (score,) = scored(run)
    assert (score.status, score.first_failure) == ("fail", "store")
    assert score.violations == ["store/unsupported_source"]
    assert score.outcome_ok
    assert [error["reason"] for error in report["operational_errors"]] == ["unsupported_source"]


def test_the_matrix_reports_every_injection_of_the_run(tmp_path):
    labs = [(name, make(name)) for name in CASES_BY_NAME]
    labs = [(name, lab) for name, lab in labs if lab.variant == "hearts"]
    data, run = save(tmp_path, *labs)
    rows = []
    for name, _ in labs:
        status, stage, violation, *_ = CASES_BY_NAME[name][2]
        row = {"name": name, "case_id": name, "query_id": "q", "status": status}
        rows.append(row | {"stage": stage, "violation": violation})
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    (run / "observed/injections.jsonl").write_text(text, "utf-8")
    report = grade(data, run)
    assert [row["name"] for row in report["injection_matrix"]] == [name for name, _ in labs]
    assert [row for row in report["injection_matrix"] if not row["matched"]] == []
    scores = scored(run)
    assert Counter(score.case_id for score in scores) == Counter(name for name, _ in labs)
    counts = [report[status] for status in ("pass", "fail", "not_run", "unjudged")]
    assert sum(counts) == report["planned"] == len(labs)
    # 마지막 답만 맞은 사례는 통과하지 않는다.
    assert not [s for s in scores if s.status == "pass" and not (s.evidence_ok and s.outcome_ok)]
    assert [s for s in scores if s.outcome_ok and s.status == "fail"]


def test_a_plain_run_claims_no_injection_and_hides_the_variant(tmp_path):
    data, run = save(tmp_path, ("case", make("모호한 답변")))
    report = grade(data, run)
    assert set(report) == {
        *("planned", "pass", "fail", "not_run", "unjudged", "first_failure_counts"),
        *("violations", "operational_errors", "injection_matrix", "review_queue", "manifest_hash"),
    }
    assert report["injection_matrix"] == []
    (review,) = report["review_queue"]
    assert review["reason"] == "ambiguous_answer"
    assert sorted(review["context_ids"]) == sorted(uid(name) for name in "ABC")
    text = json.dumps(report, ensure_ascii=False)
    assert "hearts" not in text and "가람" not in text and NEW not in text


def snapshot(*roots):
    return {p: p.read_bytes() for root in roots for p in sorted(root.rglob("*")) if p.is_file()}


def test_grading_again_changes_nothing(tmp_path):
    data, run = save(tmp_path, ("one", booking()), ("two", make("선택에서 누락")))
    before = snapshot(data, run)
    grade(data, run)
    first = snapshot(data, run)
    assert {path: first[path] for path in before} == before
    grade(data, run)
    assert snapshot(data, run) == first


def detail_of(name, seq=None, **changes):
    return lambda lab: lab.detail(name, seq).update(changes)


def ids_of(name, *ids, seq=None):
    return lambda lab: lab.find(name, seq).update(ids=list(ids))


def swap_event(lab):
    """같은 말이지만 다른 계정의 사건을 가리킨다."""
    row = lab.find("answer")
    row["ids"][1] = row["detail"]["memories"][1]["event_id"] = uid("D")


def forge_key(lab):
    lab.detail("selection")["memories"][0]["key"] = "key-B"


def forge_text(lab):
    lab.detail("answer")["memories"][1]["text"] = lab.memos["N"]["text"]


def move(field, value):
    return lambda lab: lab.find("decision").update({field: value})


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        (move("case_id", "ghost"), "unknown_case"),
        (move("query_id", "ghost"), "unknown_query"),
        (move("query_id", None), "missing_query"),
        (ids_of("context", uid("ghost")), "unknown_event"),
        (swap_event, "scope_mismatch"),
        (detail_of("retrieve", scope="memories.x.y.none"), "scope_mismatch"),
        (detail_of("retrieve", always=[uid("D")]), "scope_mismatch"),
        (detail_of("retrieve", always=[uid("N")]), "always_not_selected"),
        (
            lambda lab: (
                lab.drop("retrieve", "B"),
                lab.detail("retrieve").update(always=[uid("B")]),
            ),
            "always_not_read",
        ),
        (detail_of("extraction", 2, memories=[Lab._memo("B", "말")]), "future_event"),
        (ids_of("collect", uid("B"), seq=2), "event_mismatch"),
        (ids_of("context", uid("A")), "ids_mismatch"),
        (forge_key, "key_mismatch"),
        (forge_text, "source_mismatch"),
        (detail_of("collect", 2, resend=True), "resend_mismatch"),
        (detail_of("context", through_seq=3), "prefix_mismatch"),
        (detail_of("context", at=T0), "time_mismatch"),
        (detail_of("context", memories="A"), "invalid_detail"),
        (lambda lab: lab.rows.append(lab.find("decision")), "duplicate_row"),
        (lambda lab: lab.rows.append(lab.find("answer")), "duplicate_row"),
    ],
)
def test_broken_traces_are_refused_without_a_score(tmp_path, change, rule):
    lab = booking()
    change(lab)
    rows = [dict(row) for row in lab.rows]
    data, run = save(tmp_path, ("case", booking()))
    write_trace(run, rows)
    with pytest.raises(Violation) as error:
        grade(data, run)
    assert error.value.rule == rule
    assert "가람" not in str(error.value)
    assert not (run / "report").exists()


def test_the_command_separates_failures_from_broken_data(tmp_path, capsys):
    data, run = save(tmp_path, ("case", make("선택에서 누락")))
    command = ["grade", "--input", str(data), "--run", str(run)]
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["fail"] == 1
    bundles.seal(data)
    gold = json.loads((data / GOLD).read_text())
    (data / GOLD).write_text(json.dumps(gold | {"facts": []}) + "\n")
    bundles.seal(data)
    assert main(command) == 2
    assert "hash_mismatch" in capsys.readouterr().err


# 전용 PostgreSQL에서 재생한 관측


@pytest.fixture(scope="module")
def piloted(tmp_path_factory):
    from tools.memory_lab.pilot import pilot

    run = tmp_path_factory.mktemp("mc05") / "run"
    assert pilot(run)
    return run


@pytest.mark.memory_db
@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("hearts", [("pass", None)] * 3),
        ("none", [("fail", "context"), ("fail", "context"), ("pass", None)]),
        ("recent", [("pass", None)] * 3),
    ],
)
def test_the_real_pilot_run_is_graded(piloted, variant, expected):
    run = piloted / variant
    before = snapshot(piloted / "data", run / "observed")
    report = grade(piloted / "data", run)
    first = snapshot(run / "report")
    scores = scored(run)
    assert [(score.status, score.first_failure) for score in scores] == expected
    assert report["planned"] == 3
    grade(piloted / "data", run)
    assert snapshot(run / "report") == first
    assert snapshot(piloted / "data", run / "observed") == before


def product_view(run):
    """실행마다 새로 만드는 호출 ID와 관측의 일부가 아닌 값을 빼고 비교한다."""
    rows = [
        json.loads(row.model_dump_json())
        for row in iter_rows(run / "observed/trace.jsonl", TraceRow)
    ]
    for row in rows:
        row["detail"].pop("call_id")
    manifest = json.loads((run / "observed/manifest.json").read_text())
    cases = json.loads((run / "report/mc03.json").read_text())["cases"]
    return rows, manifest["prompt"], manifest["model"], [c["snapshot_hash"] for c in cases]


@pytest.mark.memory_db
def test_private_files_do_not_change_what_the_product_does(tmp_path):
    from tools.memory_lab.pilot import write_bundle

    code = (
        "import sys; from pathlib import Path; from tools.memory_lab.replay import replay; "
        "sys.exit(not replay(Path(sys.argv[1]), Path(sys.argv[2]), variant='hearts', answer=True))"
    )
    seen = []
    for name in ("original", "changed"):
        data, run = write_bundle(tmp_path / name / "data"), tmp_path / name / "run"
        if name == "changed":
            for path in (GOLD, STATES, CASES):
                rows = [json.loads(line) for line in (data / path).read_text().splitlines()]
                for row in rows:
                    if path == GOLD:
                        row["expected"] = {"kind": "abstain", "args": {"reason": "changed"}}
                    elif path == STATES:
                        row["derivation"] = [
                            {"id": "changed", "rule": "changed", "inputs": [], "result": None}
                        ]
                    else:
                        row["profile"] = "changed"
                text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
                (data / path).write_text(text, "utf-8")
            bundles.seal(data)
        command = [sys.executable, "-c", code, str(data), str(run)]
        subprocess.run(command, cwd=db.ROOT, env=os.environ.copy(), check=True)
        seen.append(product_view(run))
        reports = grade(data, run)
        assert reports["pass"] == (3 if name == "original" else 0)
    assert seen[0] == seen[1]
