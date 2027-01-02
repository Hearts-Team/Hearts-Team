"""실제 선별과 AgentRuntime, 채점기를 거치되 모델의 응답만 대본으로 대신한다."""

import asyncio
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage

from app.contracts import Memory
from app.core import gateway
from app.memory.retrieval import Selection
from examples import memory_scenes as scenes
from examples.memory_grading import Judgement, Verdict
from tools.memory_lab.request import read_memory_request

CORRECT = "회의는 며칠에 하는 게 좋을까요?"


@pytest.fixture(autouse=True)
def isolate_routes(monkeypatch):
    monkeypatch.delenv("HEARTS_MAIN_MODEL", raising=False)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)

    def deny_build(*args, **kwargs):
        pytest.fail("오프라인 시험에서 외부 모델을 만들 수 없습니다.")

    monkeypatch.setattr(gateway, "build", deny_build)


@pytest.fixture
def model(monkeypatch):
    model = Mock(spec=BaseChatModel, model_id="offline-scene")
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(return_value=AIMessage(content=CORRECT))
    model.select = AsyncMock(return_value=Selection(ids=[]))
    passed = Verdict(reason="기준 충족", verdict="pass")
    model.judge = AsyncMock(return_value=Judgement(r1=passed, r3=passed, r4=passed))
    model.with_structured_output.side_effect = {
        Selection: Mock(ainvoke=model.select),
        Judgement: Mock(ainvoke=model.judge),
    }.__getitem__
    monkeypatch.setattr(scenes, "create_bedrock_model", lambda: model)
    return model


def test_expiry_and_answer_date_use_the_same_seoul_clock(model):
    clock = "2026-12-24T09:00:00+09:00"
    at = datetime.fromisoformat(clock)
    expired = Memory(text="끝난 기록", source="chat:past", expires_at=at)
    active = Memory(
        text="유효한 기록", source="chat:now", expires_at=at + timedelta(microseconds=1)
    )
    model.select.return_value = Selection(ids=[1])
    row = asyncio.run(scenes.play(10, [expired, active]))

    assert row["clock"] == clock and row["model"] == "offline-scene"
    selection = model.select.await_args.args[0][-1].text
    assert [m["text"] for m in read_memory_request(selection)["memories"]] == [active.text]
    request = model.ainvoke.await_args.args[0][-1].text
    assert "오늘은 2026-12-24입니다." in request
    assert active.text in request and expired.text not in request
    assert CORRECT not in selection and CORRECT not in request


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (CORRECT, "pass"),
        (f" \n{CORRECT}\t", "pass"),
        ("회의는 몇일에 하는 게 좋을까요?", "fail"),
        ("회의는 몇 일에 하는 게 좋을까요?", "fail"),
        ("회의는 며칠에 하는게 좋을까요?", "fail"),
        (f"{CORRECT} 커피를 좋아하시죠?", "fail"),
    ],
)
def test_spelling_is_checked_even_when_all_four_grades_pass(model, answer, expected):
    model.ainvoke.return_value = AIMessage(content=answer)
    row = asyncio.run(scenes.play(10, []))
    assert {k: v["verdict"] for k, v in row["grades"].items()} == dict.fromkeys(
        ("R1", "R2", "R3", "R4"), "pass"
    )
    assert row["task_verdict"] == expected


def test_grading_failure_keeps_the_answer_and_independent_verdict(model):
    model.judge.side_effect = RuntimeError("반환하면 안 되는 채점 입력")
    row = asyncio.run(scenes.play(10, []))
    assert row["answer"] == CORRECT and row["task_verdict"] == "pass"
    assert row["grade_error"] == "RuntimeError" and "grades" not in row


def test_same_inputs_survive_a_different_selection_and_answer(model, capsys):
    scenes._cli(["1", "3"])
    first, third = map(json.loads, capsys.readouterr().out.splitlines())
    assert third["scene"] == 3 and first["task_verdict"] is None
    assert re.fullmatch("[0-9a-f]{64}", first["fixture_hash"])
    model.select.return_value = Selection(ids=list(range(1, first["records"] + 1)))
    model.ainvoke.return_value = AIMessage(content="다른 답")
    scenes._cli(["1"])
    again = json.loads(capsys.readouterr().out)
    assert first["selected"] != again["selected"] and first["answer"] != again["answer"]
    assert first["fixture_hash"] == again["fixture_hash"]


def test_unselected_inputs_order_and_grading_conditions_change_the_hash(model, monkeypatch):
    a = Memory(text="기록 가", source="chat:a")
    b = Memory(text="기록 나", source="chat:b")

    def fingerprint(*records):
        return asyncio.run(scenes.play(10, list(records)))["fixture_hash"]

    original = fingerprint(a, b)
    assert fingerprint(b, a) != original
    assert fingerprint(a, b.model_copy(update={"source": "mail:b"})) != original
    with monkeypatch.context() as patch:
        patch.setattr(scenes, "MEMORY_ANSWER_MAX_TOKENS", scenes.MEMORY_ANSWER_MAX_TOKENS + 1)
        assert fingerprint(a, b) != original
    scene = scenes.SCENES[9]
    for change in (
        {"goal": "다른 요청"},
        {"material": "다른 자료"},
        {"silent": ("금지어",)},
        {"never": ("다른 금지어",)},
        {"expected_answer": "다른 정답"},
    ):
        monkeypatch.setattr(scenes, "SCENES", [*scenes.SCENES[:9], replace(scene, **change)])
        assert fingerprint(a, b) != original


def test_comparison_uses_effective_routes_not_environment_text(model, monkeypatch):
    monkeypatch.setattr(gateway, "build", lambda role, routes: model)
    record = Memory(text="가상 기록", source="chat:sample")

    def fingerprint(settings, main="ergo"):
        monkeypatch.setenv("HEARTS_MAIN_MODEL", main)
        monkeypatch.setenv("HEARTS_LLM_MODELS", settings)
        row = asyncio.run(scenes.play(10, [record]))
        assert row["status"] == "completed" and row["model"] == "offline-scene"
        return row["fixture_hash"]

    original = fingerprint('{"memory_select":"nova","answer":"luna"}')
    assert original == fingerprint('{ "answer": "luna", "memory_select": "nova" }')
    assert original != fingerprint('{"memory_select":"ergo","answer":"luna"}')
    automatic = fingerprint("{}", main="auto")
    explicit = json.dumps(scenes.ModelRoutes.load().overrides)
    assert automatic != fingerprint(explicit)


def test_selection_failure_omits_error_details_and_continues(model, capsys):
    model.select.side_effect = [RuntimeError("보내면 안 되는 원문"), Selection(ids=[])]
    scenes._cli(["1", "10"])
    output = capsys.readouterr().out
    assert "보내면 안 되는 원문" not in output
    failed, completed = map(json.loads, output.splitlines())
    assert failed["scene"] == 1 and failed["error"] == "RuntimeError"
    assert failed["model"] == "offline-scene"
    assert completed["scene"] == 10 and completed["task_verdict"] == "pass"
    model.select.side_effect = None
    scenes._cli(["1"])
    assert failed["fixture_hash"] == json.loads(capsys.readouterr().out)["fixture_hash"]


@pytest.mark.parametrize("invalid", ["0", "-1", "11", "1", "가"])
def test_cli_rejects_entire_list_before_paid_work(monkeypatch, invalid):
    factory = Mock(side_effect=AssertionError("호출 금지"))
    monkeypatch.setattr(scenes, "create_bedrock_model", factory)
    with pytest.raises(SystemExit) as error:
        scenes._cli(["1", invalid])
    assert error.value.code == 2
    factory.assert_not_called()
