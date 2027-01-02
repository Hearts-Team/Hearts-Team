"""앱과 서버 사이의 가상 교환 예시와 HTTP 본문 검증. 실제 실행은 만들지 않는다."""

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError

from app.contracts.mobile_use import (
    MobileConfig,
    MobileGrant,
    MobileOffer,
    MobileReply,
    MobileSteer,
    MobileTurn,
    SteerReply,
)

EXAMPLE = Path(__file__).parents[1] / "examples" / "mobile-use.json"


@pytest.fixture
def scene():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("platform", ["ios", "android"])
def test_mobile_example(scene, platform):
    support = MobileConfig.model_validate(scene["config"]["mobile_use"])
    offer = MobileOffer.model_validate(dict(scene["start"]["mobile"], platform=platform))
    grant = MobileGrant.model_validate(scene["accepted"]["mobile"])
    assert set(grant.capabilities) <= set(offer.capabilities) <= set(support.capabilities)
    assert scene["accepted"]["run_id"] == scene["result"]["run_id"]
    assert scene["result"]["status"] == "completed" and scene["result"]["message"]

    turn, reply, steer = map(TypeAdapter, (MobileTurn, MobileReply, MobileSteer))
    first, fresh, poll, after = (
        turn.validate_python(scene[k]) for k in ("first", "fresh", "poll", "after")
    )
    late, wait, tap, done = (
        reply.validate_python(scene[k]) for k in ("late", "wait", "tap", "done")
    )
    pause, update = (steer.validate_python(scene[k]) for k in ("pause", "update"))
    paused, awaiting = (SteerReply.model_validate(scene[k]) for k in ("paused", "awaiting"))
    exchanges = (first, pause, paused, late, update, awaiting, fresh, wait, poll, tap, after, done)
    assert all(item.session_id == offer.session_id == grant.session_id for item in exchanges)
    assert [t.turn_id for t in (first, fresh, poll, after)] == [1, 2, 3, 4]
    assert pause.event_id != update.event_id
    assert pause.intent_rev == first.intent_rev == late.intent_rev == grant.intent_rev
    assert paused.intent_rev == pause.intent_rev + 1
    assert paused.phase == "paused" and awaiting.phase == "awaiting_screen"
    assert all(t.intent_rev == paused.intent_rev for t in exchanges[4:])
    assert fresh.previous.command_id == late.command_id != tap.command_id
    assert fresh.previous.status == "discarded"
    assert wait.kind == "wait" and poll.kind == "poll"
    assert [tap.app_key] == offer.allowed_apps
    assert tap.app_key == fresh.screen.app_key and tap.screen_rev == fresh.screen.screen_rev
    chosen = next(e for e in fresh.screen.elements if e.id == tap.target)
    assert tap.op in chosen.actions and "6900원" in chosen.context
    assert after.previous.command_id == tap.command_id and after.previous.status == "applied"
    assert after.screen.screen_rev != tap.screen_rev
    assert "300g" in after.screen.elements[0].label and done.kind == "done"


@pytest.mark.parametrize(
    "change",
    [
        {"op": "scroll", "direction": "up"},
        {"op": "type", "text": "딸기\n"},
        {"op": "type", "text": "가" * 121},
        {"op": "purchase"},
        {"expires_at": "2030-01-01T00:00:10"},
        {"screen_rev": 0},
        {"target": ""},
    ],
)
def test_bad_commands(scene, change):
    with pytest.raises(ValidationError):
        TypeAdapter(MobileReply).validate_python(scene["tap"] | change)


def test_bad_observations(scene):
    first = scene["first"]
    screen = first["screen"]
    item = screen["elements"][0]
    turn = TypeAdapter(MobileTurn)
    for elements in (
        [item, item],
        [dict(item, role="text")],
        [dict(item, actions=["type"])],
        [dict(item, value="private")],
        [dict(item, id=str(i)) for i in range(51)],
    ):
        with pytest.raises(ValidationError):
            turn.validate_python(dict(first, screen=dict(screen, elements=elements)))
    with pytest.raises(ValidationError):
        turn.validate_python(dict(first, kind="poll"))


def test_scope_and_controls(scene):
    mobile = scene["start"]["mobile"]
    for change in (
        {"allowed_apps": ["one", "two"]},
        {"allowed_apps": ["web:example.com/path?key=fixture"]},
        {"capabilities": ["tap"]},
        {"version": 2},
        {"version": True},
    ):
        with pytest.raises(ValidationError):
            MobileOffer.model_validate(mobile | change)
    with pytest.raises(ValidationError):
        TypeAdapter(MobileSteer).validate_python(dict(scene["update"], text=" "))
    with pytest.raises(ValidationError):
        TypeAdapter(MobileSteer).validate_python(dict(scene["pause"], text="딸기"))


def test_mobile_types_in_openapi():
    api = FastAPI()

    @api.post("/mobile")
    def mobile(turn: MobileTurn) -> MobileReply: ...

    @api.post("/steer")
    def steer(event: MobileSteer) -> SteerReply: ...

    assert set(api.openapi()["paths"]) == {"/mobile", "/steer"}


def test_round_trip(scene):
    for model, keys in (
        (MobileTurn, ("first", "fresh", "poll", "after")),
        (MobileSteer, ("pause", "update")),
        (MobileReply, ("late", "tap", "wait", "done")),
        (SteerReply, ("paused", "awaiting")),
    ):
        adapter = TypeAdapter(model)
        for key in keys:
            value = adapter.validate_json(json.dumps(scene[key]))
            assert json.loads(adapter.dump_json(value, exclude_none=True)) == scene[key]


def test_done_accepts_optional_message(scene):
    reply = TypeAdapter(MobileReply)
    assert reply.validate_python(scene["done"]).message is None
    done = dict(scene["done"], message="화면 변경을 확인했습니다.")
    assert reply.validate_python(done).message == done["message"]


def test_search_scroll_and_handoff(scene):
    reply = TypeAdapter(MobileReply)
    command = scene["tap"].copy()
    command.pop("target")
    reply.validate_python(dict(command, op="scroll", direction="down"))
    reply.validate_python(dict(command, op="type", target="q", text="딸기"))
    handoff = dict(scene["done"], kind="handoff", message="여기서부터 직접 진행해 주세요.")
    reply.validate_python(handoff)
    with pytest.raises(ValidationError):
        reply.validate_python(dict(handoff, message=" "))


@pytest.mark.parametrize("quantity", [0, 100, -1, "5", True, 2.5])
def test_cart_quantity_requires_integer_range(scene, quantity):
    with pytest.raises(ValidationError):
        MobileOffer.model_validate(dict(scene["start"]["mobile"], cart_quantity=quantity))
    with pytest.raises(ValidationError):
        TypeAdapter(MobileSteer).validate_python(dict(scene["update"], cart_quantity=quantity))
