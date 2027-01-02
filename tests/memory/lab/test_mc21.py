"""가상 인물 세 명에게 같은 질문을 해, 저장한 기억이 실제 답변 요청까지 가는지 확인한다.

memory_db 시험은 `python -m tools.memory_lab db test -- tests/memory/lab/test_mc21.py`로 실행한다.
"""

import asyncio
import json
import subprocess
import sys
from datetime import timedelta
from uuid import uuid4

import pytest

from app.contracts import Context, Event, Memory, Scope, Task
from app.memory.extraction import split_day
from app.runtime.checkpoint import memory_storage
from tests.memory.lab import bundles
from tests.memory.test_conversation import Script, said
from tools.memory_lab import db, pilot, replay
from tools.memory_lab.adapters import Run, open_adapter
from tools.memory_lab.answer import respond
from tools.memory_lab.schema import QUERIES, QueryRow, TraceRow, iter_rows, validate_run
from tools.memory_lab.worker import Quote, trace_calls

NO = {"kind": "inform", "args": {"value": False}}
YES = {"kind": "inform", "args": {"value": True}}
UNKNOWN = {"kind": "abstain", "args": {"reason": "no_evidence"}}
SAID = [pilot._uid(f"person-{number}/said") for number in (1, 2, 3)]


def ask(*texts, goal=pilot.QUESTION):
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    memories = [
        Memory(text=text, source=f"chat:{n}", about_user=True) for n, text in enumerate(texts)
    ]
    task = Task(task_id=uuid4(), scope=scope, source="user", goal=goal)
    ids = [str(uuid4()) for _ in texts]
    return ids, asyncio.run(respond(task, Context(scope=scope, memories=memories), ids))


@pytest.mark.parametrize(
    ("texts", "decision"),
    [
        (["나는 늦은 저녁이 싫어"], NO),
        (["나는 늦은 저녁이 좋아"], YES),
        ([], UNKNOWN),
        (["나는 이른 아침이 좋아"], UNKNOWN),
        (["나는 늦은 저녁이 싫어", "나는 늦은 저녁이 좋아"], None),
    ],
    ids=["싫다", "좋다", "기억 없음", "다른 이야기", "어긋난 말"],
)
def test_the_answer_comes_only_from_memories_in_the_real_request(texts, decision):
    ids, found = ask(*texts)
    (call,) = found["calls"]
    assert [m["event_id"] for m in call["memories"]] == ids
    assert [m["text"] for m in call["memories"]] == texts
    assert call["utterance"] == pilot.QUESTION
    assert (found["decision"], found["applied"]) == (decision, [])
    assert found["reason"] == (None if decision else "ambiguous_answer")


def test_the_bundle_is_valid_and_the_question_does_not_hold_the_answer(tmp_path):
    root = pilot.write_bundle(tmp_path / "data")
    assert validate_run(root) == {"version": 2, "cases": 3, "events": 3, "queries": 3, "gold": 3}
    assert {row.text for row in iter_rows(root / QUERIES, QueryRow)} == {pilot.QUESTION}


@pytest.mark.parametrize("name", ["Iris", "Hearts"])
def test_product_adapter_never_learns_the_quoted_answer(name):
    owner = Scope.model_validate(bundles.scope("one"))
    model = Script(remember=[said("나는 아침이 좋아"), said("나는 저녁이 좋아")], seen=[])
    run = Run(run_id="r", resources={"store": memory_storage().store, "model": model})
    text = f"{name}의 이전 메시지\n> 나는 아침이 좋아\n\n나는 저녁이 좋아"

    async def scenario():
        async with open_adapter("iris", owner, run) as adapter:
            event = Event.model_validate(bundles.talk("A", bundles.scope("one"), text))
            await adapter.ingest(event, at=pilot.START)
            task = Task(task_id=uuid4(), scope=owner, source="user", goal=pilot.QUESTION)
            return (await adapter.context(task, at=pilot.START)).memories

    assert [split_day(m.text)[0] for m in asyncio.run(scenario())] == ["나는 저녁이 좋아"]


def test_one_open_adapter_can_store_and_then_forget():
    owner = Scope.model_validate(bundles.scope("one"))
    at = pilot.START
    store = memory_storage().store
    model = Script(remember=[said("나는 늦은 저녁이 싫어")], seen=[])
    run = Run(run_id="r", resources={"store": store, "model": model})

    async def scenario():
        async with open_adapter("iris", owner, run) as adapter:
            task = Task(task_id=uuid4(), scope=owner, source="user", goal=pilot.QUESTION)
            first = bundles.talk("A", bundles.scope("one"), "나는 늦은 저녁이 싫어")
            await adapter.ingest(Event.model_validate(first), at=at)
            before = await adapter.context(task, at=at)
            model.remember, model.forget, model.asked = [], [1], True
            forget = bundles.talk("B", bundles.scope("one"), "그 말은 잊어 줘")
            await adapter.ingest(Event.model_validate(forget), at=at)
            return before.memories, (await adapter.context(task, at=at)).memories

    before, after = asyncio.run(scenario())
    assert [m.source for m in before] == [f"chat:{bundles.uid('A')}"] and after == []


def test_a_selection_from_unknown_sources_is_not_an_empty_selection():
    sent = [{"id": 1, "text": "조회한 기억과 다른 글"}]
    call = {"phase": "selection", "utterance": "q", "sent": sent, "selected": [1], "answered": True}
    active = {"key": Memory(text="저장한 글", source=f"chat:{SAID[0]}")}
    (found,) = trace_calls(Quote(calls=[call]), active)
    assert found["selected"] is None
    assert [(m["key"], m["event_id"]) for m in found["memories"]] == [(None, None)]


def test_pilot_refuses_a_used_directory(tmp_path):
    (tmp_path / "old").touch()
    with pytest.raises(db.LabError):
        pilot.pilot(tmp_path)


def traces(run):
    return list(iter_rows(run / "observed/trace.jsonl", TraceRow))


def decisions(run):
    return [r.detail.model_extra["decision"] for r in traces(run) if r.stage == "decision"]


def answer_inputs(run):
    return [[str(i) for i in r.ids] for r in traces(run) if r.detail.phase == "answer"]


@pytest.fixture
def play(tmp_path):
    def run(name="run", restart_after=None, variant="iris", **bundle):
        data = pilot.write_bundle(tmp_path / f"{name}-data", **bundle)
        ok = replay.replay(data, tmp_path / name, restart_after, variant, answer=True)
        return ok, tmp_path / name

    return run


@pytest.mark.memory_db
def test_pilot_observes_three_people_in_three_implementations(tmp_path):
    run = tmp_path / "run"
    command = [sys.executable, "-m", "tools.memory_lab", "pilot", "--run", str(run)]
    done = subprocess.run(command, cwd=db.ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert decisions(run / "iris") == decisions(run / "recent") == [NO, YES, UNKNOWN]
    assert decisions(run / "none") == [UNKNOWN] * 3
    assert answer_inputs(run / "iris") == [[SAID[0]], [SAID[1]], []]
    assert {row.status for name in pilot.VARIANTS for row in traces(run / name)} == {"ok"}

    rows = [row for row in traces(run / "iris") if row.case_id == "person-1"]
    # 저장, 조회, 최종 입력이 같은 키와 원본으로 이어진다. 본인 기억뿐이라 선별 모델은 부르지 않는다.
    store = next(row for row in rows if row.stage == "store").detail.model_extra
    retrieve = next(row for row in rows if row.stage == "retrieve").detail.model_extra
    (stored,), (found,) = store["stored"], retrieve["rows"]
    assert stored["event_id"] == found["event_id"] == SAID[0]
    assert store["keys"] == [stored["key"]] == [found["key"]]
    assert retrieve["always"] == retrieve["selected"] == [SAID[0]]
    assert [row.detail.phase for row in rows if row.stage == "model"] == ["extraction", "answer"]
    assert [r.detail.model_extra["applied"] for r in rows if r.stage == "effect"] == [[]]

    report = json.loads((run / "report/mc21.json").read_text())
    assert report["answered_without_memory"] == [] and report["product_turn_error"] is None
    iris, recent = report["variants"]["iris"], report["variants"]["recent"]
    assert [person["unobserved"] for person in iris.values()] == [[]] * 3
    assert [person["state_changed_by_query"] for person in iris.values()] == [False] * 3
    # 보이지 않는 단계를 지어내지 않는다.
    assert recent["person-1"]["unobserved"] == ["retrieve", "store"]
    assert recent["person-1"]["state_changed_by_query"] is None
    turn = report["product_turn"]
    assert turn["request_learned"] and turn["decision"] == NO
    assert turn["answer_input"] == [SAID[0]]
    assert turn["model_calls"] == ["extraction"]
    assert turn["mock_mode"] == {"completed": True, "stored": 0}
    assert "저녁" not in json.dumps(report, ensure_ascii=False)


@pytest.mark.memory_db
def test_swapping_two_records_swaps_only_those_answers(play):
    ok, run = play(first=pilot.LOVES, second=pilot.HATES)
    assert ok and decisions(run) == [YES, NO, UNKNOWN]
    assert answer_inputs(run) == [[SAID[0]], [SAID[1]], []]


@pytest.mark.memory_db
def test_another_day_and_a_restart_give_the_same_answers(play):
    ok, later = play("later", start=pilot.START + timedelta(days=40))
    assert ok and decisions(later) == [NO, YES, UNKNOWN]
    ok, restarted = play("restarted", restart_after=("person-1", 1))
    assert ok and decisions(restarted) == [NO, YES, UNKNOWN]
    first, *_ = json.loads((restarted / "report/mc03.json").read_text())["cases"]
    assert len(first["processes"]) == 2 and answer_inputs(restarted)[0] == [SAID[0]]


def faulty(monkeypatch, patch):
    code = "import sys\nfrom tools.memory_lab import adapters, answer, worker\n" + patch
    monkeypatch.setattr(replay, "_PATCH", code)


@pytest.mark.memory_db
@pytest.mark.parametrize(
    ("patch", "stage", "ok", "seen"),
    [
        (
            # 한도를 0으로 두면 본인 기억도 모델이 고른다.
            "from app.memory import retrieval\n"
            "retrieval.OWN_MAX_CHARS = 0\n"
            "generate = worker.Quote._generate\n"
            "def fail(self, messages, *args, **kwargs):\n"
            "    if self.tool == 'Selection':\n"
            "        generate(self, messages)\n"
            "        self.calls[-1]['answered'] = False\n"
            "        raise TimeoutError\n"
            "    return generate(self, messages)\n"
            "worker.Quote._generate = fail",
            "context",
            False,
            [("person-1", "TimeoutError"), ("person-2", "TimeoutError")],
        ),
        (
            "def fail(*args): raise TimeoutError\nanswer.Preference._answer = fail",
            "decision",
            True,
            [(f"person-{n}", "answer_failed") for n in (1, 2, 3)],
        ),
    ],
    ids=["선별 실패", "답변 실패"],
)
def test_a_model_error_is_not_an_empty_memory(play, monkeypatch, patch, stage, ok, seen):
    faulty(monkeypatch, patch)
    finished, run = play()
    failed = [row for row in traces(run) if row.stage == stage and row.status == "failed"]
    assert finished == ok and [(r.case_id, r.detail.reason) for r in failed] == seen
    # 실패한 요청에도 무엇을 보냈는지는 남는다.
    broken = [row for row in traces(run) if row.stage == "model" and row.status == "failed"]
    assert [str(i) for i in broken[0].ids] == [SAID[0]]
    assert all(row.detail.model_extra["decision"] is None for row in failed if stage == "decision")


@pytest.mark.memory_db
def test_an_implementation_that_hides_its_sources_still_answers(play, monkeypatch):
    faulty(
        monkeypatch,
        "from dataclasses import replace\n"
        "recent = adapters._Recent\n"
        "recent.capabilities = replace(recent.capabilities, traces_sources=False)",
    )
    ok, run = play(variant="recent")
    assert ok and decisions(run) == [NO, YES, UNKNOWN]
    answers = [row for row in traces(run) if row.detail.phase == "answer"]
    assert [(row.ids, row.detail.reason) for row in answers] == [
        ([], "unknown_source"),
        ([], "unknown_source"),
        ([], None),
    ]


@pytest.mark.memory_db
def test_asking_again_does_not_change_the_answer(tmp_path):
    data = pilot.write_bundle(tmp_path / "data")
    for name in (QUERIES, "private/gold.jsonl", "private/states.jsonl"):
        rows = [json.loads(line) for line in (data / name).read_text().splitlines()]
        rows += [row | {"query_id": "again"} for row in rows]
        (data / name).write_text("".join(json.dumps(row) + "\n" for row in rows))
    bundles.seal(data)
    assert replay.replay(data, tmp_path / "run", variant="iris", answer=True)
    assert decisions(tmp_path / "run") == [NO, NO, YES, YES, UNKNOWN, UNKNOWN]
