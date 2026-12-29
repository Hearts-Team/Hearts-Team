"""상품 비교의 동작은 모델이 고르고, 서버는 현재 관측에서 허용되는지만 판단한다."""

import asyncio
import json
import logging

import pytest

from app.interaction import shopping
from app.runtime import router, runs

from .api_helpers import issue, shared_client
from .openai_helpers import call, message, response

PATH = "/api/runs/shopping-step"


def row(price, ml, state="verified"):
    return {"price": price, "ml": ml, "state": state}


def turn(*rows, phase="results", **changes):
    return {
        "category": "바디워시",
        "max_price": None,
        "min_ml": None,
        "phase": phase,
        "rows": list(rows),
    } | changes


def pick(action, *rows):
    return response(call("ShoppingAction", action=action, rows=list(rows)))


def evidence(request):
    return json.loads(request["input"][-1]["content"])


@pytest.fixture
def shop(proxy, engine, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    with shared_client(proxy) as client:
        headers = {"X-API-Key": issue(client)["api_key"]}
        yield lambda body: client.post(PATH, headers=headers, json=body), client, headers


def test_model_drives_each_step_with_only_the_current_numbers(shop, api):
    step, client, headers = shop
    sent, replies = api
    limits = {"max_price": 10_000, "min_ml": 300}
    first = turn(
        row(4000, 500, "candidate"),
        row(7200, 1000, "candidate"),
        row(9000, None, "candidate"),
        **limits,
    )
    # 상세 확인 뒤 목록의 순서와 값이 바뀐다. 순번은 새 목록의 것이다.
    second = turn(row(7000, 1000), row(9000, None, "candidate"), row(4000, 500), **limits)
    steps = (
        (turn(phase="search", **limits), "search", []),
        (first, "inspect", [2, 1]),
        (second, "compare", [1, 3]),
        (turn(row(4000, 500), phase="approved", **limits), "add", [1]),
    )
    for body, action, rows in steps:
        replies.append(pick(action, *rows))
        result = step(body)
        assert result.status_code == 200, result.text
        assert result.json() == {"action": action, "rows": rows}

    assert len(sent) == len(steps)
    for request, (body, _, _) in zip(sent, steps, strict=True):
        seen = evidence(request)
        units = [r.pop("won_per_100ml") for r in seen["rows"]]
        assert [r.pop("row") for r in seen["rows"]] == list(range(1, len(body["rows"]) + 1))
        assert seen == body
        assert units == [r["ml"] and r["price"] * 100 / r["ml"] for r in body["rows"]]
    usage = client.get("/api/runs/usage", headers=headers).json()["total"]
    assert usage["requests"] == len(steps) and usage["total_tokens"] == 16 * len(steps)


def test_same_screen_follows_whichever_choice_the_model_makes(shop, api):
    step, _, _ = shop
    _, replies = api
    body = turn(row(4000, 500), row(7200, 1000), row(5000, None, "candidate"))
    for action, rows in (("inspect", [3]), ("compare", [2, 1]), ("stop", [])):
        replies.append(pick(action, *rows))
        assert step(body).json() == {"action": action, "rows": rows}


VERIFIED = turn(row(4000, 500), row(7200, 1000), row(7000, 1000), row(5000, 600, "candidate"))


@pytest.mark.parametrize(
    "body,action,rows",
    [
        (turn(phase="search"), "inspect", [1]),
        (turn(phase="search"), "add", [1]),
        (VERIFIED, "search", []),
        (VERIFIED, "add", [1]),
        (VERIFIED, "inspect", []),
        (VERIFIED, "inspect", [1]),
        (VERIFIED, "inspect", [4, 4]),
        (VERIFIED, "inspect", [5]),
        (VERIFIED, "inspect", [0]),
        (VERIFIED, "inspect", [-1]),
        (VERIFIED, "compare", [3]),
        (VERIFIED, "compare", [3, 3]),
        (VERIFIED, "compare", [3, 4]),
        (VERIFIED, "compare", [3, 12]),
        (VERIFIED, "compare", [3, 1, 2]),
        # 고른 상품끼리는 순서가 맞지만 가장 저렴한 3번을 빠뜨렸다.
        (VERIFIED, "compare", [2, 1]),
        (VERIFIED, "stop", [1]),
        (turn(row(4000, 500), phase="approved"), "add", []),
        (turn(row(4000, 500), phase="approved"), "add", [2]),
        (turn(row(4000, 500), phase="approved"), "inspect", [1]),
        (turn(row(4000, 500), phase="approved"), "search", []),
    ],
)
def test_choice_outside_the_observation_is_refused_without_a_second_call(
    shop, api, body, action, rows
):
    step, _, _ = shop
    sent, replies = api
    replies.append(pick(action, *rows))
    result = step(body)
    assert result.status_code == 503 and set(result.json()) == {"detail"}
    assert len(sent) == 1


@pytest.mark.parametrize(
    "output",
    [
        message("비공개 설명"),
        call("ShoppingAction", action="inspect", rows=["4"]),
        call("ShoppingAction", action="inspect", rows=[4.0]),
        call("ShoppingAction", action="add", rows=[True]),
        call("ShoppingAction", action="stop"),
        call("ShoppingAction", action="checkout", rows=[]),
        call("ShoppingAction", action="stop", rows=[], url="https://example.invalid/비공개"),
    ],
)
def test_malformed_model_output_is_refused_without_a_second_call(shop, api, output):
    step, _, _ = shop
    sent, replies = api
    replies.append(response(output))
    result = step(VERIFIED)
    assert result.status_code == 503 and "비공개" not in result.text
    assert len(sent) == 1


def test_provider_failure_is_not_retried(shop, api):
    step, _, _ = shop
    sent, replies = api
    replies.append({"status_code": 503, "json": {"error": {"message": "비공개 오류"}}})
    result = step(VERIFIED)
    assert result.status_code == 503 and "비공개" not in result.text
    assert len(sent) == 1


def test_smallest_unit_price_difference_and_ties(shop, api):
    step, _, _ = shop
    sent, replies = api
    # 교차 곱의 차이가 1뿐이다. 소수 몇 자리로 반올림하면 두 단가가 같아진다.
    close = turn(row(98_999_902, 999_999), row(98_999_803, 999_998))
    replies.append(pick("compare", 1, 2))
    assert step(close).json()["rows"] == [1, 2]
    cheaper, dearer = (r["won_per_100ml"] for r in evidence(sent[-1])["rows"])
    assert cheaper < dearer and round(cheaper, 6) == round(dearer, 6)
    replies.append(pick("compare", 2, 1))
    assert step(close).status_code == 503

    tied = turn(row(4000, 500), row(8000, 1000))
    for rows in ([1, 2], [2, 1]):
        replies.append(pick("compare", *rows))
        assert step(tied).json()["rows"] == rows


OK = row(4000, 500)


@pytest.mark.parametrize(
    "body",
    [
        {k: v for k, v in turn(OK).items() if k != "max_price"},
        {k: v for k, v in turn(OK).items() if k != "min_ml"},
        turn(OK, message="비공개"),
        turn(OK | {"title": "비공개"}),
        turn(OK | {"url": "https://example.invalid/비공개"}),
        turn(OK, category="비공개"),
        turn(OK, category="치약"),
        turn(OK, phase="비공개"),
        turn({"price": 4000, "state": "candidate"}),
        turn(row(4000, None)),
        turn(row("비공개", 500)),
        turn(row("4000", 500)),
        turn(row(4000.0, 500)),
        turn(row(True, 500)),
        turn(row(0, 500)),
        turn(row(100_000_000, 500)),
        turn(row(4000, 0)),
        turn(row(4000, 1_000_000)),
        turn(OK, max_price=0),
        turn(OK, min_ml=1_000_000),
        turn(OK, max_price=3999),
        turn(OK, min_ml=501),
        turn(row(4000, 500, "candidate"), min_ml=501),
        turn(),
        turn(*[OK] * 13),
        turn(OK, phase="search"),
        turn(phase="approved"),
        turn(OK, OK, phase="approved"),
        turn(row(4000, 500, "candidate"), phase="approved"),
    ],
)
def test_invalid_observation_never_reaches_the_model_or_the_logs(shop, api, caplog, body):
    step, _, _ = shop
    caplog.set_level(logging.DEBUG)
    result = step(body)
    assert result.status_code == 422
    assert result.json() == {"detail": "모바일 요청 형식을 확인하세요."}
    assert "비공개" not in caplog.text
    assert not api[0]


def test_limits_are_inclusive_and_a_full_list_is_accepted(shop, api):
    step, _, _ = shop
    _, replies = api
    body = turn(*[row(4000, 500, "candidate")] * 12, max_price=4000, min_ml=500)
    replies.append(pick("inspect", 12))
    assert step(body).json() == {"action": "inspect", "rows": [12]}


def test_key_size_and_capacity_are_checked_before_the_model(shop, api, monkeypatch):
    step, client, _ = shop
    assert client.post(PATH, json=VERIFIED).status_code == 401
    bad = {"X-API-Key": "invalid"}
    assert client.post(PATH, headers=bad, json=VERIFIED).status_code == 401
    assert step(turn(OK, message="가" * 20_000)).status_code == 413
    monkeypatch.setattr(runs, "MAX_ACTIVE", 0)
    busy = step(VERIFIED)
    assert busy.status_code == 429 and busy.headers["X-Error-Code"] == "AGENT_BUSY"
    assert not api[0]


def test_timeout_cancels_the_choice_and_returns_the_slot(shop, api, monkeypatch):
    step, _, _ = shop
    _, replies = api
    cancelled = []

    async def stalled(**_):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)
    with monkeypatch.context() as patch:
        patch.setattr(router, "MOBILE_DECISION_SECONDS", 0.05)
        patch.setattr(shopping.gateway, "structured", stalled)
        assert step(VERIFIED).status_code == 503
    assert cancelled == [True]
    replies.append(pick("stop"))
    assert step(VERIFIED).status_code == 200


def test_spending_is_limited_per_key_and_shared_with_mobile_route(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.10")
    sent, replies = api
    # Terra 일반 입력 1만 토큰당 1센트. 첫 호출이 하루 한도 10센트를 모두 쓴다.
    spent = pick("stop")
    spent["json"]["usage"].update(input_tokens=99_980, total_tokens=99_984)
    replies.extend([spent, pick("stop")])
    with shared_client(proxy) as client:
        first, second = ({"X-API-Key": issue(client)["api_key"]} for _ in range(2))
        assert client.post(PATH, headers=first, json=VERIFIED).status_code == 200
        assert client.post(PATH, headers=first, json=VERIFIED).status_code == 503
        route = client.post(
            "/api/runs/mobile-route", headers=first, json={"message": "가상의 기기 명령"}
        )
        assert route.status_code == 503
        assert len(sent) == 1
        assert client.post(PATH, headers=second, json=VERIFIED).status_code == 200
        assert len(sent) == 2
        for headers in (first, second):
            usage = client.get("/api/runs/usage", headers=headers).json()["total"]
            assert usage["requests"] == 1
