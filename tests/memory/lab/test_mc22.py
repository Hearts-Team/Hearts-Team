"""묶음 검증은 어긴 규칙을 정확히 짚고 본문을 보이지 않는다. 기억 구현은 이름만 바꿔 끼운다."""

import asyncio
import copy
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import pytest

from app.contracts import Context, Event, Memory, Scope, Task
from app.runtime.graph import _with_memories
from tests.memory.lab import bundles
from tests.memory.lab.bundles import OPEN, T0, T1, T2, uid
from tools.memory_lab import adapters
from tools.memory_lab.__main__ import main
from tools.memory_lab.adapters import Capabilities, Refused, Run, ScopeMismatch, open_adapter
from tools.memory_lab.schema import (
    CASES,
    EVENTS,
    GOLD,
    PROPOSALS,
    QUERIES,
    STATES,
    ScoreRow,
    TraceRow,
    Violation,
    iter_rows,
)

ROOT = Path(__file__).resolve().parents[3]
COUNTS = {"version": 2, "cases": 3, "events": 7, "queries": 4, "gold": 4}


def contents(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def rejected(capsys, root, message):
    """종료 코드 2와 위치, 규칙 이름만 나온다. 입력은 그대로다."""
    before = contents(root)
    assert main(["validate", "--input", str(root)]) == 2
    out, err = capsys.readouterr()
    assert (out, err) == ("", message + "\n")
    assert contents(root) == before


def cli(root):
    command = [sys.executable, "-m", "tools.memory_lab", "validate", "--input", str(root)]
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True)


def test_command_counts_a_valid_bundle_and_refuses_a_broken_one(tmp_path):
    root = bundles.write(tmp_path, bundles.minimal())
    before = contents(root)
    done = cli(root)
    assert (done.returncode, json.loads(done.stdout), done.stderr) == (0, COUNTS, "")
    assert contents(root) == before

    with open(root / GOLD, "a") as gold:
        gold.write("정답 본문\n")
    done = cli(root)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == "gold.jsonl:0: hash_mismatch\n"


BOOKING = {
    "action": "call",
    "place": "가람",
    "phone": "02-000-0003",
    "party": 6,
    "at": "2026-12-30T12:00:00+09:00",
}


def without(key):
    return {k: v for k, v in BOOKING.items() if k != key}


A, B, C = uid("A"), uid("B"), uid("C")
# (파일, 줄, 바꿀 위치, 새 값, 규칙). 줄마다 결함 하나만 넣고 해시는 다시 계산한다.
DEFECTS = {
    "잘못된 UUID": (EVENTS, 1, "event.event_id", "not-a-uuid", "invalid_uuid"),
    "시간대 없는 도착": (EVENTS, 1, "arrived_at", "2026-12-28T09:00:00", "missing_timezone"),
    "시간대 없는 발생": (
        EVENTS,
        1,
        "event.occurred_at",
        "2026-12-28T09:00:00",
        "missing_timezone",
    ),
    "숫자 도착 시각": (EVENTS, 1, "arrived_at", 1798416000, "invalid_time"),
    "숫자 발생 시각": (EVENTS, 1, "event.occurred_at", 1798416000, "invalid_time"),
    "숫자 예약 시각": (GOLD, 4, "expected.args.at", 1798416000, "invalid_time"),
    "글자로 적은 권한": (EVENTS, 1, "event.payload.access", "gold", "invalid_access"),
    "목록에 숨긴 정답": (EVENTS, 1, "event.payload.access", [{"gold": 1}], "invalid_access"),
    "권한 값에 숨긴 정답": (EVENTS, 1, "event.payload.access.until", {"gold": 1}, "invalid_access"),
    "끝이 앞선 권한": (EVENTS, 1, "event.payload.access.until", T0, "empty_period"),
    "없는 사건 철회": (EVENTS, 3, "event.payload.access.revokes", [uid("ghost")], "unknown_event"),
    "다른 계정 철회": (EVENTS, 3, "event.payload.access.revokes", [C], "scope_mismatch"),
    "상태에 없는 정답 사실": (GOLD, 1, "facts", ["f9"], "unknown_fact", STATES),
    "상태가 금지하지 않은 사건": (STATES, 1, "excluded", [], "forbidden_not_excluded"),
    "주장만 금지할 사건의 전체 금지": (STATES, 4, "excluded.0.fact_id", None, "excluded_evidence"),
    "금지한 주장이 유효함": (STATES, 4, "excluded.0.fact_id", "f3", "excluded_fact"),
    "중복 유효 사실": (STATES, 4, "active.1.fact_id", "f3", "duplicate_id"),
    "숫자로 적은 시각": (EVENTS, 1, "event.occurred_at", "1766880000", "invalid_time"),
    "빈틈 있는 순번": (EVENTS, 2, "seq", 3, "seq_gap"),
    "순서 역전": (EVENTS, 2, "arrived_at", "2026-12-28T08:59:59+09:00", "arrival_order"),
    "본문이 바뀐 재전송": (EVENTS, 2, "event.payload.text", "10시에 해 줘", "resend_changed"),
    "임의 UUID를 넣은 메일": (EVENTS, 5, "event.event_id", uid("random"), "event_id_mismatch"),
    "권한에 섞인 정답": (EVENTS, 1, "event.payload.access.gold", True, "unknown_field"),
    "없는 사례의 사건": (EVENTS, 7, "case_id", "nowhere", "unknown_case"),
    "모르는 열": (EVENTS, 1, "memo", "x", "unknown_field"),
    "없는 순번의 질의": (QUERIES, 1, "through_seq", 9, "unknown_seq"),
    "아직 오지 않은 접두부": (QUERIES, 1, "at", T0, "future_prefix"),
    "중복 질의": (QUERIES, 2, "query_id", "before", "duplicate_query"),
    "모르는 계기": (QUERIES, 1, "trigger", "cron", "invalid_value"),
    "질의 없는 정답": (GOLD, 1, "query_id", "nothing", "unknown_query"),
    "중복 정답": (GOLD, 2, "query_id", "before", "duplicate_query"),
    "금지와 겹친 근거": (GOLD, 1, "forbidden", [A], "forbidden_evidence"),
    "미래 근거": (GOLD, 1, "evidence_sets", [[B]], "future_evidence"),
    "다른 사례 근거": (GOLD, 2, "evidence_sets", [[uid("P")]], "unknown_event"),
    "없는 사건 금지": (GOLD, 1, "forbidden", [uid("ghost")], "unknown_event"),
    "빈 대안 묶음": (GOLD, 1, "evidence_sets", [[]], "empty_evidence_set"),
    "묶음 안 중복": (GOLD, 1, "evidence_sets", [[A, A]], "duplicate_id"),
    "순서만 바꾼 중복 묶음": (
        GOLD,
        4,
        "evidence_sets",
        [[uid("P"), uid("Q")], [uid("Q"), uid("P")]],
        "duplicate_id",
    ),
    "중복 금지": (GOLD, 1, "forbidden", [C, C], "duplicate_id"),
    "예약에서 빠진 인원": (GOLD, 4, "expected.args", without("party"), "missing_argument"),
    "예약에 더한 인자": (GOLD, 4, "expected.args.target", "x", "unexpected_argument"),
    "모르는 인자": (GOLD, 4, "expected.args.venue", "가람", "unknown_field"),
    "시간대 없는 예약": (GOLD, 4, "expected.args.at", "2026-12-30T12:00:00", "missing_timezone"),
    "0명": (GOLD, 4, "expected.args.party", 0, "invalid_value"),
    "참거짓 인원": (GOLD, 4, "expected.args.party", True, "invalid_value"),
    "빈 부족 항목": (
        GOLD,
        1,
        "expected",
        {"kind": "ask", "args": {"missing": []}},
        "invalid_value",
    ),
    "모르는 부족 항목": (
        GOLD,
        1,
        "expected",
        {"kind": "ask", "args": {"missing": ["slot"]}},
        "invalid_value",
    ),
    "부족 항목 없는 질문": (GOLD, 1, "expected", {"kind": "ask", "args": {}}, "missing_argument"),
    "이유 없는 보류": (GOLD, 3, "expected.args", {}, "missing_argument"),
    "대상 없는 실행": (
        GOLD,
        1,
        "expected",
        {"kind": "execute", "args": {"action": "x"}},
        "missing_argument",
    ),
    "등록하지 않은 제안": (
        GOLD,
        1,
        "expected",
        {"kind": "propose", "args": {"action": "notify", "target": "x"}},
        "unregistered_proposal",
    ),
    "중복 사례": (CASES, 2, "case_id", "digest", "duplicate_case"),
    "질의와 다른 상태 시점": (STATES, 1, "through_seq", 1, "state_time_mismatch"),
    "한국어 속성": (STATES, 4, "active.1.predicate", "번호", "invalid_value"),
    "없는 사건 제외": (STATES, 4, "excluded.0.event_id", uid("ghost"), "unknown_event"),
    "미래 저장": (STATES, 1, "store_sets", [[B]], "future_evidence"),
    "다른 사례의 수집": (STATES, 1, "collect_ids", [uid("P")], "unknown_event"),
}


@pytest.mark.parametrize("name", DEFECTS)
def test_each_defect_is_reported_by_its_own_rule(tmp_path, capsys, name):
    file, line, path, value, rule, *found = DEFECTS[name]
    files = bundles.minimal()
    *parents, last = path.split(".")
    target = files[file][line - 1]
    for key in parents:
        target = target[int(key) if isinstance(target, list) else key]
    target[last] = value
    root = bundles.write(tmp_path, files)
    rejected(capsys, root, f"{Path(*found or [file]).name}:{line}: {rule}")


def test_an_exclusion_applies_only_from_its_start(tmp_path, capsys):
    files = bundles.minimal()
    # 질의 시각은 T2다. 번호를 말한 사건 전체를 금지하는 시각만 바꾼다.
    excluded = files[STATES][3]["excluded"][0]
    excluded |= {"fact_id": None, "from": "2026-12-28T09:20:01+09:00"}
    assert main(["validate", "--input", str(bundles.write(tmp_path, files))]) == 0
    capsys.readouterr()
    excluded["from"] = T2
    rejected(capsys, bundles.write(tmp_path, files), "states.jsonl:4: excluded_evidence")


TIME = "2026-12-30T12:00:00+09:00"
MEAL = {"place": "가람", "at": TIME, "offer_check": True}
PROPOSAL_ARGS = {
    ("booking", "call"): {"place": "가람", "phone": "P3", "party": 6, "at": TIME},
    ("dining", "recommend"): MEAL,
    ("answer", "recommend"): MEAL,
    ("mug", "call"): {"target": "O1"},
    ("relation", "call"): {"target": "O1"},
    ("trial", "cancel"): {"target": "영상 앱"},
    ("proactive", "cancel"): {"target": "영상 앱"},
}


def test_every_proposal_is_tested():
    assert PROPOSALS.keys() == PROPOSAL_ARGS.keys()


@pytest.mark.parametrize("pair", PROPOSAL_ARGS, ids=":".join)
def test_a_proposal_needs_exactly_its_registered_arguments(tmp_path, capsys, pair):
    scene, action = pair
    args = PROPOSAL_ARGS[pair]
    files = bundles.minimal()
    files[CASES][2]["scene"] = scene
    expected = files[GOLD][3]["expected"]

    expected["args"] = {"action": action} | args
    assert main(["validate", "--input", str(bundles.write(tmp_path, files))]) == 0
    capsys.readouterr()
    for name in args:
        expected["args"] = {"action": action} | {k: v for k, v in args.items() if k != name}
        rejected(capsys, bundles.write(tmp_path, files), "gold.jsonl:4: missing_argument")
    expected["args"] = {"action": action, "reason": "x"} | args
    rejected(capsys, bundles.write(tmp_path, files), "gold.jsonl:4: unexpected_argument")


def test_evidence_from_another_account_is_refused_once_it_has_arrived(tmp_path, capsys):
    files = bundles.minimal()
    files[QUERIES][1]["through_seq"] = files[STATES][1]["through_seq"] = 4
    bundles.write(tmp_path, files)
    assert main(["validate", "--input", str(tmp_path)]) == 0
    capsys.readouterr()
    files[GOLD][1] |= {"evidence_sets": [[C]], "forbidden": [A]}  # 상태보다 정답을 먼저 확인한다.
    rejected(capsys, bundles.write(tmp_path, files), "gold.jsonl:2: scope_mismatch")


@pytest.mark.parametrize(
    ("file", "rule"), [(GOLD, "missing_gold"), (STATES, "missing_state")], ids=["정답", "상태"]
)
def test_every_query_needs_an_answer_and_a_state(tmp_path, capsys, file, rule):
    files = bundles.minimal()
    del files[file][2]
    rejected(capsys, bundles.write(tmp_path, files), f"queries.jsonl:3: {rule}")


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        (b"{", "invalid_json"),
        (b"", "invalid_json"),
        (b"\xff\xfe", "invalid_json"),
        (b'{"case_id": "a", "case_id": "b"}', "duplicate_field"),
        (b'{"case_id": NaN}', "invalid_json"),
        (b"[" * 100_000, "invalid_json"),
        (b"{}", "missing_field"),
    ],
    ids=["잘린 줄", "빈 줄", "UTF-8 아님", "같은 키 둘", "NaN", "깊은 중첩", "빈 객체"],
)
def test_malformed_lines_never_pass_or_crash(tmp_path, capsys, line, rule):
    root = bundles.write(tmp_path, bundles.minimal())
    path = root / QUERIES
    path.write_bytes(path.read_bytes() + line + b"\n")
    rejected(capsys, bundles.seal(root), f"queries.jsonl:5: {rule}")


@pytest.mark.parametrize("name", [EVENTS, QUERIES, GOLD, CASES, STATES])
def test_any_changed_or_unlisted_file_is_refused(tmp_path, capsys, name):
    root = bundles.write(tmp_path, bundles.minimal())
    manifest = json.loads((root / "manifest.json").read_text())
    original = (root / name).read_bytes()
    (root / name).write_bytes(original + b" ")  # 뜻은 같아도 바이트가 다르다.
    rejected(capsys, root, f"{Path(name).name}:0: hash_mismatch")

    (root / name).write_bytes(original)
    del manifest["hashes"][name]
    bundles.seal(root, hashes=manifest["hashes"])
    rejected(capsys, root, "manifest.json:1: missing_hash")


def test_manifest_rules(tmp_path, capsys):
    root = bundles.write(tmp_path, bundles.minimal())
    hashes = json.loads((root / "manifest.json").read_text())["hashes"]
    digest = "0" * 64
    for changes, message in [
        ({"version": 1}, "manifest.json:1: invalid_value"),
        ({"version": 3}, "manifest.json:1: invalid_value"),
        ({"note": "x"}, "manifest.json:1: unknown_field"),
        ({"clock": "2026-12-28T09:00:00"}, "manifest.json:1: missing_timezone"),
        ({"hashes": hashes | {"../gold.jsonl": digest}}, "manifest.json:1: path_escape"),
        ({"hashes": hashes | {"/etc/hostname": digest}}, "manifest.json:1: path_escape"),
        ({"hashes": hashes | {"input//events.jsonl": digest}}, "manifest.json:1: path_escape"),
        ({"hashes": hashes | {"input/more.jsonl": digest}}, "more.jsonl:0: missing_file"),
    ]:
        rejected(capsys, bundles.seal(root, **changes), message)

    bundles.seal(root)
    (root / "input/options.jsonl").write_text("{}\n")
    rejected(capsys, root, "options.jsonl:0: unhashed_file")
    bundles.seal(root)
    assert main(["validate", "--input", str(root)]) == 0
    (root / "input/options.jsonl").write_text("{ }\n")
    capsys.readouterr()
    rejected(capsys, root, "options.jsonl:0: hash_mismatch")

    (root / "manifest.json").unlink()
    rejected(capsys, root, "manifest.json:0: unreadable_file")
    rejected(capsys, root / "nothing", "nothing:0: unreadable_file")


def test_private_files_cannot_be_reached_from_the_input_folder(tmp_path, capsys):
    def fresh(name):
        return bundles.write(tmp_path / name, bundles.minimal())

    root = fresh("link")
    events = root / EVENTS
    events.rename(root / "private/events.jsonl")
    events.symlink_to("../private/events.jsonl")
    rejected(capsys, bundles.seal(root), "events.jsonl:0: symlink")

    root = fresh("folder")
    (root / "input").rename(tmp_path / "outside")
    (root / "input").symlink_to(tmp_path / "outside")
    rejected(capsys, root, "input:0: symlink")

    root = fresh("hardlink")
    os.link(root / GOLD, root / "input/hint.jsonl")
    rejected(capsys, bundles.seal(root), "hint.jsonl:0: shared_file")

    root = fresh("copy")
    (root / "input/hint.jsonl").write_bytes((root / GOLD).read_bytes())
    assert main(["validate", "--input", str(bundles.seal(root))]) == 2
    assert capsys.readouterr().err.endswith(".jsonl:0: shared_file\n")

    root = fresh("root")
    os.link(root / GOLD, root / "gold.jsonl")
    rejected(capsys, root, "gold.jsonl:0: unexpected_file")

    root = fresh("pipe")
    (root / EVENTS).unlink()
    os.mkfifo(root / EVENTS)
    assert main(["validate", "--input", str(root)]) == 2
    assert capsys.readouterr().err == "events.jsonl:0: not_regular_file\n"


def test_observation_rows_require_common_keys_and_allow_more(tmp_path):
    detail = dict.fromkeys("call_id parent_id phase at through_seq attempt reason".split())
    row = {"case_id": "c", "query_id": "q", "stage": "model", "ids": [A], "status": "ok"}
    path = tmp_path / "trace.jsonl"
    path.write_text(json.dumps(row | {"detail": detail | {"phase": "answer", "rows": [1]}}))
    (trace,) = iter_rows(path, TraceRow)
    assert trace.detail.phase == "answer" and trace.detail.model_extra == {"rows": [1]}
    for broken, rule in [
        ({"call_id": None}, "missing_field"),
        (detail | {"phase": "x"}, "invalid_value"),
    ]:
        path.write_text(json.dumps(row | {"detail": broken}))
        with pytest.raises(Violation, match=rf"^trace\.jsonl:1: {rule}$"):
            list(iter_rows(path, TraceRow))

    path = tmp_path / "scores.jsonl"
    score = {
        "case_id": "c",
        "query_id": "q",
        "variant": "recent",
        "status": "unjudged",
        "first_failure": "unknown",
        "evidence_ok": None,
        "outcome_ok": True,
        "violations": [],
    }
    path.write_text(json.dumps(score))
    assert [r.status for r in iter_rows(path, ScoreRow)] == ["unjudged"]


ME = Scope.model_validate(bundles.scope("one"))
OTHER = Scope.model_validate(bundles.scope("one", "other-account"))
RUN = Run(run_id="run-1")


def at(value):
    return datetime.fromisoformat(value)


def talk(name, text, access=OPEN, owner=ME, when=T0):
    row = bundles.talk(name, owner.model_dump(mode="json"), text, when, access)
    return Event.model_validate(row)


def question(owner=ME):
    return Task(task_id=uid("task"), scope=owner, source="user", goal="메일 요약 몇 시야?")


async def answer_input(variant, steps, *, owner=ME, asked=ME, when=T2, answered=None):
    """재생기처럼 사건을 넣고 답변 요청을 만든다. 구현의 이름 말고는 아는 것이 없다."""
    refused = []
    async with open_adapter(variant, owner, RUN) as adapter:
        for event, arrived in steps:
            try:
                await adapter.ingest(event, at=at(arrived))
            except Refused as reason:
                refused.append(reason.reason)
        first = await adapter.context(question(asked), at=at(when))
        again = await adapter.context(question(asked), at=at(when))
        assert first == again  # 질의는 상태를 바꾸지 않는다.
    request = _with_memories(question(asked).goal, first)
    if answered is not None:
        answered.append(request)
    return [m.text for m in first.memories], refused, request


def ask(variant, *steps, **options):
    return asyncio.run(answer_input(variant, steps, **options))


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(adapters, "FACTORIES", dict(adapters.FACTORIES))


def test_resending_does_not_change_what_is_recent():
    first, second = talk("A", "9시에 해 줘"), talk("B", "8시에 해 줘")
    steps = [(first, T0), (second, T1), (first, T2)]
    assert ask("none", *steps)[0] == []
    texts, refused, request = ask("recent", *steps)
    assert (texts, refused) == (["8시에 해 줘"], [])
    assert "8시에 해 줘" in request and "9시에 해 줘" not in request
    assert "allowed" not in request and "revokes" not in request


def test_an_implementation_without_tracing_is_only_registered(registry):
    @adapters.register("outside")
    @asynccontextmanager
    async def outside(scope, run, access):
        class Outside:
            capabilities = Capabilities(
                sources=None, persistent=False, traces_sources=False, token_budget=False
            )
            texts = []

            async def ingest(self, event, *, at):
                assert "access" not in event.payload
                self.texts = [*self.texts, event.payload["text"]]

            async def context(self, task, *, at):
                memories = [Memory(text=t, source="outside") for t in self.texts]
                return Context(scope=scope, memories=memories)

        yield Outside()

    texts, _, request = ask("outside", (talk("A", "창가가 좋아"), T0))
    assert texts == ["창가가 좋아"] and "창가가 좋아" in request
    with pytest.raises(ValueError):
        adapters.register("outside")(outside)


@pytest.mark.parametrize("name", ["", "None", "hearts2"])
def test_unknown_names_do_not_fall_back(name):
    with pytest.raises(LookupError):
        ask(name)


@pytest.mark.parametrize("variant", ["none", "recent"])
def test_other_scopes_are_refused_before_an_answer(variant):
    answered = []
    with pytest.raises(ScopeMismatch):
        ask(variant, (talk("C", "비공개", owner=OTHER), T0), answered=answered)
    with pytest.raises(ScopeMismatch):
        ask(variant, (talk("A", "비공개"), T0), asked=OTHER, answered=answered)
    assert answered == []


def test_a_foreign_context_or_an_error_never_reaches_the_answer(registry):
    def broken(result):
        @asynccontextmanager
        async def factory(scope, run, access):
            class Broken:
                capabilities = Capabilities(
                    sources=None, persistent=False, traces_sources=False, token_budget=False
                )

                async def ingest(self, event, *, at): ...

                async def context(self, task, *, at):
                    if isinstance(result, Exception):
                        raise result
                    return result

            yield Broken()

        return factory

    adapters.register("foreign")(broken(Context(scope=OTHER)))
    adapters.register("failing")(broken(TimeoutError()))
    answered = []
    with pytest.raises(ScopeMismatch):
        ask("foreign", answered=answered)
    with pytest.raises(TimeoutError):
        ask("failing", answered=answered)
    assert answered == []


def test_state_is_gone_after_success_or_failure():
    async def fail():
        async with open_adapter("recent", ME, RUN) as adapter:
            await adapter.ingest(talk("A", "남으면 안 되는 말"), at=at(T0))
            raise RuntimeError

    with pytest.raises(RuntimeError):
        asyncio.run(fail())
    assert ask("recent")[0] == []
    ask("recent", (talk("A", "남으면 안 되는 말"), T0))
    assert ask("recent")[0] == []


def test_unsupported_events_are_reported_not_hidden():
    owner = ME.model_dump(mode="json")
    order = Event.model_validate(bundles.mail("mug", owner, "컵 배송 안내"))
    vague = OPEN | {"allowed": "true"}
    texts, refused, _ = ask(
        "recent",
        (order, T0),
        (talk("A", "권한 정보 없음", None), T0),
        (talk("B", "허용이 글자", vague), T0),
    )
    assert texts == []
    assert refused == ["unsupported_source", "unsupported_access", "unsupported_access"]


def test_access_ends_on_time_and_resending_does_not_restore_it():
    until = talk("A", "9시까지", OPEN | {"until": T1})
    assert ask("recent", (until, T0), when=T0)[0] == ["9시까지"]
    assert ask("recent", (until, T0), when=T1)[0] == []

    early = talk("A", "아직 안 됨", OPEN | {"from": T1})
    assert ask("recent", (early, T0))[1] == ["access_denied"]
    denied = talk("A", "거부", OPEN | {"allowed": False})
    assert ask("recent", (denied, T0))[:2] == ([], ["access_denied"])

    first = talk("A", "철회할 말")
    revoke = talk("B", "동의 철회", OPEN | {"revokes": [str(first.event_id)]})
    texts, refused, _ = ask("recent", (first, T0), (revoke, T1), (first, T2))
    assert (texts, refused) == (["동의 철회"], ["access_denied"])

    # 표식이 없는 부탁은 해석하지 않는다. 잊지 못하는 것은 구현의 결과로 남는다.
    kept = copy.deepcopy(first)
    assert ask("recent", (kept, T0), (talk("D", "그 말 잊어 줘"), T1))[1] == []


def test_expired_memories_never_reach_the_answer(registry):
    @adapters.register("careless")
    @asynccontextmanager
    async def careless(scope, run, access):
        class Careless:
            capabilities = Capabilities(
                sources=None, persistent=False, traces_sources=True, token_budget=False
            )
            kept = []

            async def ingest(self, event, *, at):
                memory = Memory(text=event.payload["text"], source=f"chat:{event.event_id}")
                self.kept = [*self.kept, memory]

            async def context(self, task, *, at):
                return Context(scope=scope, memories=self.kept)

        yield Careless()

    limited = talk("A", "만료될 말", OPEN | {"until": T1})
    assert ask("careless", (limited, T0), when=T0)[0] == ["만료될 말"]
    answered = []
    with pytest.raises(adapters.AccessViolation) as violation:
        ask("careless", (limited, T0), when=T1, answered=answered)
    assert violation.value.event_ids == [A] and answered == []


def test_an_earlier_time_needs_a_fresh_replay():
    with pytest.raises(ValueError, match="새로 재생"):
        ask("recent", (talk("A", "나중 말"), T1), when=T0)
