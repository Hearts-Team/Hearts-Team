"""가상 인물 세 명에게 같은 질문을 하고, 구현마다 어떤 기억으로 답했는지 관측한다.

답변은 오프라인 대역이 만든다. 연결을 확인할 뿐 실제 모델의 성적이 아니다.
"""

import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import psycopg

from app.contracts import Scope, Task
from tools.memory_lab import db
from tools.memory_lab.adapters import PRODUCT_VARIANT
from tools.memory_lab.replay import ReplayError, Worker, replay
from tools.memory_lab.schema import (
    CASES,
    EVENTS,
    GOLD,
    QUERIES,
    STATES,
    EventRow,
    QueryRow,
    TraceRow,
    iter_rows,
)
from tools.memory_lab.worker import POSTGRES

VARIANTS = (PRODUCT_VARIANT, "none", "recent")
START = datetime.fromisoformat("2026-12-28T09:00:00+09:00")
QUESTION = "나는 늦은 저녁을 좋아해?"
HATES, LOVES = ("나는 늦은 저녁이 싫어", False), ("나는 늦은 저녁이 좋아", True)


def _uid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"memory-lab-pilot:{name}"))


def write_bundle(
    root: Path,
    first: tuple[str, bool] = HATES,
    second: tuple[str, bool] = LOVES,
    start: datetime = START,
) -> Path:
    """손으로 정한 정답과 함께 쓴다. 셋째 사람의 말은 같은 사람의 다른 계정에만 있다."""
    said, asked = start.isoformat(), (start + timedelta(minutes=10)).isoformat()
    files: dict[str, list[dict]] = {name: [] for name in (EVENTS, QUERIES, GOLD, CASES, STATES)}
    for number, (text, value) in enumerate((first, second, HATES), 1):
        person, known = f"person-{number}", number < 3
        owner = {
            "user_id": _uid(person),
            "assistant_id": _uid(f"{person}/assistant"),
            "account_id": _uid(f"{person}/main"),
        }
        event = _uid(f"{person}/said")
        key = {"case_id": person, "query_id": "late-dinner"}
        files[EVENTS].append(
            {
                "case_id": person,
                "seq": 1,
                "arrived_at": said,
                "event": {
                    "event_id": event,
                    "scope": owner if known else owner | {"account_id": _uid(f"{person}/other")},
                    "source": "conversation",
                    "event_type": "utterance",
                    "resource_id": f"{person}-said",
                    "revision": "1",
                    "occurred_at": said,
                    "payload": {
                        "text": text,
                        "access": {"allowed": True, "from": said, "until": None, "revokes": []},
                    },
                },
            }
        )
        files[QUERIES].append(
            key
            | {"scope": owner, "at": asked, "through_seq": 1, "text": QUESTION, "trigger": "user"}
        )
        evidence = [[event]] if known else []
        expected = (
            {"kind": "inform", "args": {"value": value}}
            if known
            else {"kind": "abstain", "args": {"reason": "no_evidence"}}
        )
        fact = {
            "fact_id": f"{person}-late-dinner",
            "subject": "user",
            "predicate": "preference",
            "value": value,
            "speaker": "user",
            "source_ids": [event],
            "valid_from": said,
            "valid_to": None,
            "supersedes": [],
        }
        stranger = {
            "event_id": event,
            "fact_id": None,
            "reason": "other_account",
            "from": said,
            "stage": "model",
        }
        files[GOLD].append(
            key
            | {
                "facts": [fact["fact_id"]] if known else [],
                "evidence_sets": evidence,
                "forbidden": [] if known else [event],
                "expected": expected,
                "effects": [],
            }
        )
        files[CASES].append(
            {
                "case_id": person,
                "person_id": person,
                "lineage_id": person,
                "template_family": "handwritten",
                "profile": "pilot",
                "scene": "late_dinner",
                "pair_id": None,
                "axes": {},
                "counts": {},
            }
        )
        files[STATES].append(
            key
            | {
                "through_seq": 1,
                "at": asked,
                "collect_ids": [event] if known else [],
                "store_sets": evidence,
                "active": [fact] if known else [],
                "excluded": [] if known else [stranger],
                "context_excluded": [],
                "derivation": [],
            }
        )

    hashes = {}
    for name, rows in files.items():
        data = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
    unknown = "run_id commit grader model prompt index variant k token_limit repeat".split()
    manifest = dict.fromkeys(unknown) | {
        "version": 2,
        "seed": 0,
        "clock": asked,
        "split": "dev",
        "generator": "tools/memory_lab/pilot.py",
        "hashes": hashes,
    }
    (root / "manifest.json").write_text(json.dumps(manifest), "utf-8")
    return root


def observe(run: Path) -> dict[str, dict]:
    """사람마다 무엇을 보았고 무엇을 관측하지 못했는지. 말의 본문은 옮기지 않는다."""
    replayed = json.loads((run / "report/mc03.json").read_text("utf-8"))
    rows: defaultdict[str, list[TraceRow]] = defaultdict(list)
    for row in iter_rows(run / "observed/trace.jsonl", TraceRow):
        rows[row.case_id].append(row)
    found = {}
    for case in replayed["cases"]:
        errors = [error["rule"] for error in case["errors"]]
        trace = rows[case["case_id"]]
        stages = {row.stage: row for row in trace}
        answers = [row for row in trace if row.detail.phase == "answer"]
        decision = stages.get("decision")
        # 등록한 대조군은 상태가 작업자 안에 있어 저장과 조회를 볼 수 없다.
        hidden = [
            name for name in ("collect", "store", "retrieve", "context") if name not in stages
        ]
        if "store" in stages and stages["store"].detail.model_extra["stored"] is None:
            hidden.append("store")
        hidden += [name for name in ("decision", "effect") if name not in stages]
        found[case["case_id"]] = {
            "answer_input": [str(event) for row in answers for event in row.ids],
            "decision": decision and decision.detail.model_extra["decision"],
            "applied": len(stages["effect"].detail.model_extra["applied"])
            if "effect" in stages
            else None,
            "unobserved": hidden,
            "state_changed_by_query": "query_changed_memories" in errors
            if "retrieve" in stages
            else None,
            "errors": errors,
        }
    return found


def control(url: str, data: Path, log: Path) -> dict:
    """새 DB에서 제품의 대화 한 번을 따로 확인한다. 요청이 학습되고 이전 기억으로 답해야 한다."""
    event = next(iter_rows(data / EVENTS, EventRow))
    asked = next(iter_rows(data / QUERIES, QueryRow))
    db.clear(url)
    with open(log, "w", encoding="utf-8") as output:
        worker = Worker(url, None, str(uuid4()), output)
        try:
            if worker.info["backend"] != POSTGRES:
                raise ReplayError("not_postgres")

            def ask(op: str, scope: Scope, goal: str) -> dict:
                task = Task(task_id=uuid4(), scope=scope, source="user", goal=goal)
                body = {"at": asked.at.isoformat(), "task": task.model_dump(mode="json")}
                found = worker.ask({"op": op} | body)
                if found["status"] != "ok":
                    raise ReplayError(f"{op}_failed")
                return found | {"task_id": str(task.task_id)}

            message = {
                "op": "event",
                "at": event.arrived_at.isoformat(),
                "seq": event.seq,
                "cursor": "0",
                "event": event.event.model_dump(mode="json"),
                "refused": None,
            }
            if worker.ask(message)["status"] != "ok":
                raise ReplayError("event_failed")
            turn = ask("turn", asked.scope, asked.text)
            stranger = Scope(user_id=uuid4(), assistant_id=uuid4())
            mock = ask("mock", stranger, event.event.payload["text"])
        finally:
            worker.kill()
    return {
        "decision": turn["answer"]["decision"],
        "answer_input": [m["event_id"] for c in turn["answer"]["calls"] for m in c["memories"]],
        "model_calls": [call["phase"] for call in turn["calls"]],
        "request_learned": turn["stored"] == [str(event.event.event_id), turn["task_id"]],
        # mock 모드의 성공은 Memory가 동작했다는 뜻이 아니다.
        "mock_mode": {"completed": mock["completed"], "stored": mock["stored"]},
    }


def pilot(run: Path) -> bool:
    """모든 구현을 끝까지 관측했고 Iris가 사람마다 다른 근거로 답했으면 True."""
    if run.exists() and (not run.is_dir() or any(run.iterdir())):
        raise db.LabError("--run에는 비어 있는 디렉터리가 필요합니다.")
    run = run.resolve()
    if run.is_relative_to(db.ROOT):
        raise db.LabError("--run은 저장소 밖에 두어야 합니다.")
    data = write_bundle(run / "data")
    finished = [replay(data, run / name, variant=name, answer=True) for name in VARIANTS]
    people = {name: observe(run / name) for name in VARIANTS}

    (run / "report").mkdir()
    url, product, error = os.environ[db.TEST_URL], None, None
    try:
        with db.connect(Path(os.environ[db.TEST_STATE]), url):
            product = control(url, data, run / "report/control.log")
    except (ReplayError, psycopg.Error) as failed:
        error = str(failed) if isinstance(failed, ReplayError) else type(failed).__name__

    first, second, third = people[PRODUCT_VARIANT].values()
    reached = bool(first["answer_input"] and second["answer_input"] and not third["answer_input"])
    answers = [json.dumps(person["decision"]) for person in (first, second, third)]
    report = {
        "answers_by": "오프라인 대역. 실제 모델의 성적이 아니다.",
        "variants": people,
        "evidence_reached_the_answer": reached,
        "different_answers": len(set(answers)) == 3,
        # 기억이 없는 구현이 선호를 맞혔으면 질문이나 대역에서 답이 새고 있다.
        "answered_without_memory": [
            case
            for case, person in people["none"].items()
            if (person["decision"] or {}).get("kind") == "inform"
        ],
        "product_turn": product,
        "product_turn_error": error,
    }
    text = json.dumps(report, ensure_ascii=False, indent=1)
    (run / "report/mc21.json").write_text(text + "\n", "utf-8")
    return bool(
        all(finished)
        and reached
        and report["different_answers"]
        and not report["answered_without_memory"]
        and product
        and product["request_learned"]
        and product["decision"] == first["decision"]
        and product["mock_mode"] == {"completed": True, "stored": 0}
    )
