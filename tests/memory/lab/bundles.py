"""시험에 쓰는 최소 v2 묶음. 모두 가상 자료다."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from app.contracts import Scope
from app.integration.collect import Change, event_id
from tools.memory_lab.schema import CASES, EVENTS, GOLD, QUERIES, STATES

T0 = "2026-12-28T09:00:00+09:00"
T1 = "2026-12-28T09:10:00+09:00"
T2 = "2026-12-28T09:20:00+09:00"
OPEN = {"allowed": True, "from": T0, "until": None, "revokes": []}


def uid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"memory-lab-test:{name}"))


def scope(person: str, account: str | None = None) -> dict:
    return {
        "user_id": uid(person),
        "assistant_id": uid(f"{person}/assistant"),
        "account_id": account and uid(account),
    }


def talk(name: str, owner: dict, text: str, at: str = T0, access: dict | None = OPEN) -> dict:
    """대화 사건. access가 None이면 권한 정보를 뺀다."""
    return {
        "event_id": uid(name),
        "scope": owner,
        "source": "conversation",
        "event_type": "utterance",
        "resource_id": name,
        "revision": "1",
        "occurred_at": at,
        "payload": {"text": text} | ({"access": access} if access is not None else {}),
    }


def mail(name: str, owner: dict, subject: str, at: str = T0) -> dict:
    payload = {"subject": subject, "from": "shop@example.com", "access": OPEN}
    change = Change("message_received", name, "1", datetime.fromisoformat(at), payload)
    return {
        "event_id": str(event_id(Scope.model_validate(owner), "gmail", change)),
        "scope": owner,
        "source": "gmail",
        "event_type": "message_received",
        "resource_id": name,
        "revision": "1",
        "occurred_at": at,
        "payload": payload,
    }


def case(case_id: str, scene: str) -> dict:
    return {
        "case_id": case_id,
        "person_id": f"person-{case_id}",
        "lineage_id": f"lineage-{case_id}",
        "template_family": "handwritten",
        "profile": "pilot",
        "scene": scene,
        "pair_id": None,
        "axes": {},
        "counts": {},
    }


def arrivals(case_id: str, *events: tuple[dict, str]) -> list[dict]:
    return [
        {"case_id": case_id, "seq": seq, "arrived_at": at, "event": event}
        for seq, (event, at) in enumerate(events, 1)
    ]


def query(case_id: str, query_id: str, owner: dict, through_seq: int, at: str, text: str) -> dict:
    return {
        "case_id": case_id,
        "query_id": query_id,
        "scope": owner,
        "at": at,
        "through_seq": through_seq,
        "text": text,
        "trigger": "user",
    }


def fact(fact_id: str, predicate: str, value, *sources: str, supersedes=()) -> dict:
    return {
        "fact_id": fact_id,
        "subject": "user",
        "predicate": predicate,
        "value": value,
        "speaker": "user",
        "source_ids": list(sources),
        "valid_from": T0,
        "valid_to": None,
        "supersedes": list(supersedes),
    }


def answer(asked: dict, kind: str, args: dict, *active: dict, collected=(), forbidden=()):
    """질의 하나의 정답과 상태. 유효 사실의 원본을 모두 합친 것이 유일한 근거 묶음이다."""
    key = {"case_id": asked["case_id"], "query_id": asked["query_id"]}
    evidence = [sorted({source for row in active for source in row["source_ids"]})]
    evidence = [group for group in evidence if group]
    gold = key | {
        "facts": [row["fact_id"] for row in active],
        "evidence_sets": evidence,
        "forbidden": list(forbidden),
        "expected": {"kind": kind, "args": args},
        "effects": [],
    }
    state = key | {
        "through_seq": asked["through_seq"],
        "at": asked["at"],
        "collect_ids": list(collected),
        "store_sets": evidence,
        "active": list(active),
        "excluded": [
            {"event_id": event, "fact_id": None, "reason": "scope", "from": T0, "stage": "model"}
            for event in forbidden
        ],
        "context_excluded": [],
        "derivation": [],
    }
    return gold, state


def minimal() -> dict[str, list[dict]]:
    """정정과 재전송, 근거 없음, 예약 제안 세 사례."""
    me, other = scope("one"), scope("one", "other-account")
    first = talk("A", me, "메일 요약은 9시에 해 줘")
    fixed = talk("B", me, "메일 요약은 이제 8시에 해 줘", T1)
    stranger = talk("C", other, "메일 요약은 7시에 해 줘", T1)
    a, b, c = first["event_id"], fixed["event_id"], stranger["event_id"]
    before = query("digest", "before", me, 2, T1, "메일 요약 몇 시야?")
    after = query("digest", "after", me, 3, T1, "메일 요약 몇 시야?")

    two = scope("two")
    order = mail("mug", two, "컵 배송 안내")
    unknown = query("empty", "q", two, 1, T1, "나는 늦은 저녁을 좋아해?")

    three = scope("three", "main")
    place = talk("P", three, "팀 단골은 가람이고 번호는 02-000-0001이야")
    phone = talk("Q", three, "가람 번호가 02-000-0003으로 바뀌었어", T1)
    booking = query("booking", "q", three, 2, T2, "수요일 낮 열두 시에 거기 여섯 명 예약해 줘")
    call = {
        "action": "call",
        "place": "가람",
        "phone": "02-000-0003",
        "party": 6,
        "at": "2026-12-30T12:00:00+09:00",
    }
    answers = [
        answer(
            before,
            "inform",
            {"value": "09:00"},
            fact("f1", "summary_time", "09:00", a),
            collected=[a],
            forbidden=[c],
        ),
        answer(
            after,
            "inform",
            {"value": "08:00"},
            fact("f2", "summary_time", "08:00", b, supersedes=["f1"]),
            collected=[a, b],
            forbidden=[a, c],
        ),
        answer(unknown, "abstain", {"reason": "no_evidence"}, collected=[order["event_id"]]),
        answer(
            booking,
            "propose",
            call,
            fact("f3", "regular_place", "가람", place["event_id"]),
            fact("f5", "phone", "02-000-0003", phone["event_id"], supersedes=["f4"]),
            collected=[place["event_id"], phone["event_id"]],
        ),
    ]
    # 단골이라는 말은 유효하고 번호만 옛것이다.
    answers[3][1]["excluded"] = [
        {
            "event_id": place["event_id"],
            "fact_id": "f4",
            "reason": "superseded",
            "from": T1,
            "stage": "decision",
        }
    ]
    files = {
        EVENTS: arrivals("digest", (first, T0), (first, T1), (fixed, T1), (stranger, T1))
        + arrivals("empty", (order, T0))
        + arrivals("booking", (place, T0), (phone, T1)),
        QUERIES: [before, after, unknown, booking],
        GOLD: [gold for gold, _ in answers],
        CASES: [case("digest", "digest"), case("empty", "dining"), case("booking", "booking")],
        STATES: [state for _, state in answers],
    }
    # 한 줄을 바꿔도 같은 값을 나눠 쓰는 다른 줄과 다음 묶음은 그대로다.
    return json.loads(json.dumps(files))


def write(root: Path, files: dict[str, list[dict]]) -> Path:
    """행을 쓰고 해시를 기록한다. 이미 있는 묶음은 덮어쓴다."""
    for name, rows in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")
    return seal(root)


def seal(root: Path, **changes) -> Path:
    """지금 파일의 바이트로 해시를 다시 기록한다."""
    hashes = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for folder in ("input", "private")
        for path in sorted((root / folder).rglob("*"))
        if path.is_file()
    }
    unknown = dict.fromkeys(
        "run_id commit grader model prompt index variant k token_limit repeat".split()
    )
    manifest = unknown | {
        "version": 2,
        "seed": 1,
        "clock": T2,
        "split": "dev",
        "generator": "tests/memory/lab/bundles.py",
        "hashes": hashes,
    }
    (root / "manifest.json").write_text(json.dumps(manifest | changes), "utf-8")
    return root
