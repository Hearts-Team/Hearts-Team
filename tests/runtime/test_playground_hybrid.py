"""Playground의 7c 혼합 실행을 HTTP 접수부터 SDK 요청과 사용량까지 대조한다."""

import asyncio
import json
from threading import Event

import httpx
import pytest

from app.core import llm
from app.core.budget import NANO
from app.core.config import LUNA_MODEL_ID as LUNA
from app.core.config import OPENAI_MODEL_ID as TERRA
from app.core.pricing import PRICES
from app.runtime import demo_conflict

from .api_helpers import HOST, issue, login, shared_client, stream_result, wait_for_run
from .openai_helpers import call, response
from .test_playground_gateway import GATEWAY, begin, request
from .test_playground_gateway import offline as offline

INTERVIEW = "월요일 면접 시간과 장소를 교차 확인해 줘"
FIELDS = ["면접 시간", "면접 장소"]
TIME = "월요일 면접 시간은 오후 2시입니다."
PLACE = "월요일 면접 장소는 서울입니다."
NONE = {"code": "none", "targets": []}
REVIEW = {"code": "dependent_constraints", "targets": FIELDS}
NOTICE = "최종 안내문 조회"
PORTAL = "채용 포털 확정 내역 조회"


def hybrid(text=INTERVIEW):
    return request(text, llm_gateway="hybrid", agent_loop="7c")


@pytest.fixture
def wire(monkeypatch, budget_path):
    sent, replies = [], []

    async def send(req):
        body = json.loads(req.content)
        sent.append(body)
        model, choices, review, *pause = replies.pop(0)
        text = json.loads(body["input"][1]["content"])["request"]
        part = {"text": text, "choices": choices, "remainder": "none"}
        args = {"parts": [part]}
        if review is not None:
            args["review"] = review
        item = call("ReadPlan", **args)
        item.update(call_id=f"call_{len(sent)}", id=f"fc_{len(sent)}")
        if pause:
            started, resume = pause
            started.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
        return httpx.Response(request=req, **response(item, model=model))

    monkeypatch.setattr(
        llm,
        "DefaultAsyncHttpxClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(send)),
    )
    return sent, replies


@pytest.mark.parametrize(
    ("text", "choices", "review"),
    [
        ("월요일 일정", ["월요일 일정"], NONE),
        (
            "월요일과 화요일 일정 알려줘",
            ["월요일 일정", "화요일 일정"],
            {"code": "dependent_constraints", "targets": ["월요일 일정", "화요일 일정"]},
        ),
    ],
)
def test_hybrid_verified_schedule_ends_after_luna(wire, client, text, choices, review):
    sent, replies = wire
    replies.append((LUNA, choices, review))
    result = wait_for_run(client, begin(client, hybrid(text)), "completed")
    assert [p["model"] for p in sent] == [LUNA]
    assert result["summary"]["model_calls"] == 1
    assert result["summary"]["tool_calls"] == len(choices)
    assert "월요일 오후 2시 면접" in result["message"]
    assert ("화요일 오전 10시 팀 회의" in result["message"]) == (len(choices) == 2)


def test_hybrid_conflicts_get_one_fresh_plan_and_one_charge_per_model(proxy, engine, wire):
    sent, replies = wire
    replies.extend([(LUNA, FIELDS, REVIEW), (TERRA, [f"{f} · {NOTICE}" for f in FIELDS], None)])
    body = hybrid()
    with shared_client(proxy) as client:
        login(client, issue(client))
        origin = {"Origin": f"https://{HOST}"}
        path = begin(client, body, headers=origin)
        result = wait_for_run(client, path, "completed")
        assert result["agent_loop"] == "7c" and result["llm_gateway"] == "hybrid"
        assert result["message"] == f"{TIME}\n{PLACE}"
        assert result["summary"]["tool_calls"] == result["summary"]["model_calls"] == 2
        assert stream_result(client.get(path + "/events").text) == result
        assert begin(client, body, headers=origin) == path
        changed = body | {"llm_gateway": "luna"}
        assert client.post(GATEWAY, json=changed, headers=origin).status_code == 409
        usage = client.get("/runs/usage").json()

    assert [p["model"] for p in sent] == [LUNA, TERRA]
    for payload, keys in zip(sent, ({"parts", "review"}, {"parts"}), strict=True):
        assert [t["name"] for t in payload["tools"]] == ["ReadPlan"]
        assert set(payload["tools"][0]["parameters"]["properties"]) == keys
        assert [m["role"] for m in payload["input"]] == ["system", "user"]
        assert payload["store"] is False
    assert json.loads(sent[0]["input"][1]["content"]) == {
        "request": INTERVIEW,
        "constraints": [],
        "options": FIELDS,
    }
    deep = json.loads(sent[1]["input"][1]["content"])
    assert deep.keys() == {"request", "constraints", "options"}
    assert set(deep["options"]) == {f"{f} · {m}" for f in FIELDS for m in (NOTICE, PORTAL)}
    assert all(label in deep["request"] for label in FIELDS)
    # 도구 원본, 첫 응답, 최초 요청과 실행 식별자를 후속 모델에 재전송하지 않는다.
    followup = json.dumps([sent[1], deep], ensure_ascii=False)
    for private in (
        INTERVIEW,
        "오후 2시",
        "오후 3시",
        "서울",
        "부산",
        "dependent_constraints",
        "call_1",
        body["request_id"],
        result["run_id"],
    ):
        assert private not in followup

    summary = result["summary"]["bedrock"]
    assert {(r["role"], r["model_id"]) for r in summary["roles"]} == {
        ("agent", LUNA),
        ("reason", TERRA),
    }
    total = usage["total"]
    assert total["requests"] == summary["total_requests"] == 2
    assert total["retries"] == summary["retries"] == 0
    assert total["total_tokens"] == 32
    costs = {model: PRICES["openai", model].standard(12, 4) for model in (LUNA, TERRA)}
    assert (
        total["estimated_cost_usd"] == summary["estimated_cost_usd"] == sum(costs.values()) / NANO
    )
    assert {
        row["model_id"]: (row["requests"], row["total_tokens"], row["estimated_cost_usd"])
        for row in usage["models"]
    } == {model: (1, 16, amount / NANO) for model, amount in costs.items()}


@pytest.mark.parametrize(
    ("matches", "review", "status", "confirmed"),
    [
        ({"time": "오후 2시"}, REVIEW, "partial_failed", (TIME,)),
        ({"place": "서울"}, REVIEW, "partial_failed", (PLACE,)),
        ({"time": "오후 2시", "place": "서울"}, REVIEW, "completed", (TIME, PLACE)),
        ({}, NONE, "failed", ()),
    ],
)
def test_hybrid_needs_both_conflicts_and_a_proposal(
    wire, client, monkeypatch, matches, review, status, confirmed
):
    sent, replies = wire
    for key, value in matches.items():
        monkeypatch.setitem(demo_conflict._INVITATION, key, value)
    replies.append((LUNA, FIELDS, review))
    result = wait_for_run(client, begin(client, hybrid()), status)
    assert [p["model"] for p in sent] == [LUNA]
    assert result["summary"]["model_calls"] == result["summary"]["tool_calls"] == 1
    for answer in (TIME, PLACE):
        assert (answer in result["message"]) == (answer in confirmed)


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        {"code": "none", "targets": FIELDS},
        {"code": "dependent_constraints", "targets": [FIELDS[0]]},
        {"code": "dependent_constraints", "targets": [FIELDS[0], FIELDS[0]]},
        {"code": "dependent_constraints", "targets": FIELDS[::-1]},
        {"code": "dependent_constraints", "targets": [FIELDS[0], "월요일 일정"]},
        REVIEW | {"reason": "등록하지 않은 값"},
    ],
)
def test_hybrid_invalid_review_never_starts_or_repairs_the_plan(wire, client, invalid):
    sent, replies = wire
    replies.append((LUNA, FIELDS, invalid))
    result = wait_for_run(client, begin(client, hybrid()), "failed")
    assert [p["model"] for p in sent] == [LUNA]
    assert result["summary"]["model_calls"] == 1
    assert result["summary"]["tool_calls"] == 0
    assert result["summary"]["bedrock"]["total_requests"] == 1


def test_hybrid_runs_do_not_share_proposals_or_verified_fields(wire, client, monkeypatch):
    sent, replies = wire
    sources = []
    confirm = demo_conflict.get_interview_confirmation.func

    def track(source):
        sources.append(source)
        return confirm(source)

    monkeypatch.setattr(demo_conflict.get_interview_confirmation, "func", track)
    choices = [f"면접 시간 · {NOTICE}", f"면접 장소 · {PORTAL}"]
    replies.extend([(LUNA, FIELDS, REVIEW), (TERRA, choices, None), (LUNA, FIELDS, NONE)])
    first = wait_for_run(client, begin(client, hybrid()), "completed")
    second = wait_for_run(client, begin(client, hybrid()), "failed")
    assert first["run_id"] != second["run_id"]
    assert sources == ["notice", "portal"]
    assert first["summary"]["tool_calls"] == 3
    assert first["message"] == f"{TIME}\n{PLACE}"
    assert second["summary"]["tool_calls"] == 1
    assert second["summary"]["bedrock"]["total_requests"] == 1
    assert TIME not in second["message"] and PLACE not in second["message"]
    assert [p["model"] for p in sent] == [LUNA, TERRA, LUNA]


@pytest.mark.parametrize(
    "choices, review",
    [
        ([f"면접 시간 · {NOTICE}"], None),
        ([f"면접 시간 · {NOTICE}", f"면접 시간 · {PORTAL}"], None),
        ([f"면접 시간 · {NOTICE}", f"면접 장소 · {PORTAL}"], NONE),
        ([f"면접 시간 · {NOTICE}", "면접 장소 · 미등록 조회"], None),
    ],
)
def test_hybrid_rejects_incomplete_or_unregistered_followup(wire, client, choices, review):
    sent, replies = wire
    replies.extend([(LUNA, FIELDS, REVIEW), (TERRA, choices, review)])
    result = wait_for_run(client, begin(client, hybrid()), "failed")
    assert [p["model"] for p in sent] == [LUNA, TERRA]
    assert result["summary"]["bedrock"]["total_requests"] == 2
    assert result["summary"]["tool_calls"] == 1
    assert TIME not in result["message"] and PLACE not in result["message"]


def test_hybrid_preserves_the_original_budget_before_terra(wire, client, monkeypatch):
    sent, replies = wire
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0.006")
    replies.append((LUNA, FIELDS, REVIEW))
    result = wait_for_run(client, begin(client, hybrid()), "failed")
    assert [p["model"] for p in sent] == [LUNA]
    assert result["summary"]["tool_calls"] == 1
    assert result["summary"]["bedrock"]["total_requests"] == 1
    assert TIME not in result["message"] and PLACE not in result["message"]


def test_hybrid_run_keeps_its_own_review_while_another_run_finishes(client, wire):
    sent, replies = wire
    started, resume = Event(), asyncio.Event()
    replies.extend(
        [
            (LUNA, FIELDS, REVIEW, started, resume),
            (LUNA, FIELDS, NONE),
            (TERRA, [f"{f} · {NOTICE}" for f in FIELDS], None),
        ]
    )
    first = hybrid()
    path = begin(client, first)
    try:
        assert started.wait(5)
        assert begin(client, first) == path
        other = wait_for_run(client, begin(client, hybrid()), "failed")
        assert other["summary"]["bedrock"]["total_requests"] == 1
        assert TIME not in other["message"] and PLACE not in other["message"]
    finally:
        client.portal.call(resume.set)
    result = wait_for_run(client, path, "completed")
    assert result["run_id"] != other["run_id"]
    assert result["message"] == f"{TIME}\n{PLACE}"
    assert result["summary"]["bedrock"]["total_requests"] == 2
    assert [p["model"] for p in sent] == [LUNA, LUNA, TERRA]
