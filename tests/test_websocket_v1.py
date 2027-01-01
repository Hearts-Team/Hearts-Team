"""실시간 연결이나 Runtime 없이 hearts.v1의 전송 형식만 대조한다."""

import json
from collections import Counter
from pathlib import Path

import pytest

from app.websocket_v1 import InvalidMessage, encode_message, schema, validate_message
from app.websocket_v1.__main__ import check_examples

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "websocket-v1"
RUN = "10000000-0000-4000-8000-000000000001"
TARGET = "20000000-0000-4000-8000-000000000002"
COMMAND = "30000000-0000-4000-8000-000000000003"
SUB = {"run_id": RUN, "sub_id": "s1"}
CMD = {**SUB, "command_id": COMMAND}
DECISION = {"approval_id": TARGET, "intent": "approve"}


def command(action, **data):
    return dict(CMD, type="command", action=action, expected_revision=1, data=data)


def round_trip(sender, obj):
    parsed = validate_message(json.dumps(obj), sender=sender)
    assert json.loads(encode_message(parsed, sender=sender)) == obj
    return parsed


def test_approval_command():
    parsed = round_trip("app", command("decision", **DECISION))
    assert parsed.data.intent == "approve"
    assert parsed.command_id == COMMAND
    with pytest.raises(InvalidMessage):
        encode_message(parsed, sender="server")


def rejects(sender, obj):
    with pytest.raises(InvalidMessage, match="^invalid_message$") as exc:
        validate_message(json.dumps(obj), sender=sender)
    assert exc.value.__context__ is None


CURSOR = {"run_id": RUN, "view_id": "view1", "seq": 0}
APPLIED = dict(SUB, type="applied", seq=0)
QUERY = dict(CMD, type="command.status")
ACK = dict(CMD, type="ack", status="accepted")
STOP = dict(
    CMD,
    type="stop_status",
    version=1,
    new_starts="blocked",
    enforcement="unconfirmed",
    provider_end="unknown",
)
EVENT = dict(SUB, type="event", revision=1, seq=1)
SYNC = dict(SUB, type="sync", revision=1, through=0, view_id="v1", mode="snapshot")
EXPIRY = "2026-12-30T08:00:00Z"
RESULT = {"result_id": "r1", "result_version": 1}
SCOPES = dict(SUB, **RESULT, view_id="v1", invalidation_id="i1", scope=["text", "audio"])
EPOCHS = dict(SUB, selection_epoch=1, control_epoch=2)
STREAM = dict(SUB, stream_id="stream1")
CONTROL = dict(STREAM, control_epoch=2)
VOICE = dict(CONTROL, generation=3)
READY = dict(VOICE, type="voice.ready", **RESULT, revision=1, media_ref="media1")
OBSERVATION = dict(CONTROL, observation_version=3)
FRAME = dict(OBSERVATION, frame_id=4)
INPUT = {"input_id": "i1", "input_seq": 1}
FEATURES = ["decision_intent", "future_feature"]
APP = [
    dict(type="client.features", features=FEATURES),
    dict(SUB, type="subscribe", features_id="f", after=CURSOR),
    dict(SUB, type="unsubscribe"),
    APPLIED,
    QUERY,
    command("decision", **DECISION),
    command("decision", **DECISION, option_id="opt-6"),
    command("decision", approval_id=TARGET, intent="reject"),
    command("decision", approval_id=TARGET, intent="edit", edits={"text": "변경"}),
    command("decision", approval_id=TARGET, intent="approve_with_edits", edits={"text": "변경"}),
    command("answer", question_id=TARGET, text="네"),
    command("answer", question_id=TARGET, option_id="option1"),
    command("cancel"),
    command("revise", message="변경", seen_operations={}, target_ref="t", hold_unstarted=True),
    command("cost_continue", wait_id=TARGET),
    command("voice.stop", stream_id="stream1", generation=3),
    command("voice.takeover", selection_epoch=1, control_epoch=2),
    dict(
        type="command",
        command_id=COMMAND,
        action="voice.end",
        conversation_id="c",
        data={"selection_epoch": 1},
    ),
    dict(type="command.status", command_id=COMMAND, conversation_id="c"),
    command("browser.takeover", stream_id="stream1", control_epoch=2),
    command("browser.release", stream_id="stream1", control_epoch=2),
    dict(SCOPES, type="discarded"),
    dict(EPOCHS, type="voice.released"),
    dict(VOICE, type="voice.playback", **RESULT, state="finished"),
    dict(STREAM, type="browser.observe"),
    dict(STREAM, type="browser.unobserve"),
    dict(FRAME, type="browser.input", **INPUT, action="click", target_ref="t"),
]
SERVER = [
    dict(type="hello", connection_id="c1", features=FEATURES, limits={"unapplied_per_run": 64}),
    dict(type="features.accepted", features_id="f", features=FEATURES),
    dict(SYNC, view={"status": "running"}),
    dict(SYNC, mode="replay", view={"status": "waiting_approval", "allowed_actions": []}),
    ACK,
    dict(type="ack", command_id=COMMAND, conversation_id="c", status="accepted"),
    dict(ACK, status="already_ended"),
    STOP,
    dict(SCOPES, type="invalidate"),
    dict(SUB, type="error", code="resync_required", retryable=True),
    dict(type="draining", retry_after_ms=3000),
    dict(type="voice.selection", conversation_id="c", selection_epoch=1, enabled=False),
    dict(EPOCHS, type="voice.owner", state="active"),
    dict(VOICE, type="voice.pending", command_id=COMMAND, revision=1),
    dict(READY, expires_at=EXPIRY),
    dict(READY, download_expires_at=EXPIRY, playback_expires_at="2026-12-30T17:00:00+09:00"),
    dict(VOICE, type="voice.error", code="unavailable"),
    dict(CONTROL, type="browser.owner", state="held"),
    dict(OBSERVATION, type="browser.progress", frame_state="none", message="화면 준비 중"),
    dict(FRAME, type="browser.frame_ready", expires_at=EXPIRY, media_ref="image1"),
    dict(FRAME, type="browser.invalidate"),
    dict(STREAM, type="browser.closed"),
    dict(CONTROL, type="browser.input_result", **INPUT, status="applied"),
    dict(EVENT, kind="agent", data={"sequence": 7, "message": "시작"}),
    dict(EVENT, kind="search", data={"query": "날씨", "sources": [], "status": "searching"}),
    dict(EVENT, kind="clarification", data={"question_id": TARGET, "expires_at": EXPIRY}),
    dict(EVENT, kind="approval", data={"approval_id": TARGET, "expires_at": EXPIRY}),
    dict(
        EVENT,
        kind="cost_wait",
        data={"wait_id": TARGET, "expires_at": EXPIRY, "allowed_actions": []},
    ),
    dict(EVENT, kind="wait_resolved", data={"wait_id": TARGET, "status": "continued"}),
    dict(EVENT, kind="result", data=dict(RESULT, result_status="available", status="completed")),
]


@pytest.mark.parametrize(
    ("sender", "opposite", "frames"), [("app", "server", APP), ("server", "app", SERVER)]
)
def test_direction_schema_and_lossless_messages(sender, opposite, frames):
    spec = schema(sender)
    mapping = spec["discriminator"]["mapping"]
    assert set(mapping) == {frame["type"] for frame in frames}
    assert all(ref.removeprefix("#/$defs/") in spec["$defs"] for ref in mapping.values())
    for frame in frames:
        round_trip(sender, frame)
        rejects(opposite, frame)


def test_playground_timeline_is_scoped_and_ordered_inside_a_server_frame():
    view = {"run_id": RUN, "status": "running", "message": None}
    first = {"run_id": RUN, "event_type": "task_started", "sequence": 1}
    trace = {"view": view, "events": [first]}
    sync = dict(SYNC, view={"status": "running"}, timeline=trace)
    round_trip("server", sync)
    rejects("app", sync)
    for invalid in (
        dict(trace, view=dict(view, run_id=TARGET)),
        dict(trace, events=[dict(first, run_id=TARGET)]),
        dict(trace, events=[first, first]),
        dict(trace, events=[dict(first, sequence=True)]),
    ):
        rejects("server", dict(sync, timeline=invalid))


@pytest.mark.parametrize(
    "payload",
    [
        b"{}",
        "",
        "[]",
        "null",
        "{}{}",
        '{"type":"applied","type":"ack"}',
        '{"type":"command","data":{"text":"PRIVATE","te\\u0078t":"PRIVATE"}}',
        '{"data":NaN}',
        '{"data":Infinity}',
        '{"data":1e1000}',
        '{"data":"\\ud800"}',
        '{"data":"PRIVATE"',
        '{"type":"PRIVATE"}',
    ],
)
def test_malformed_text_does_not_echo_input(payload):
    with pytest.raises(InvalidMessage) as exc:
        validate_message(payload, sender="app")
    assert "PRIVATE" not in str(exc.value)
    assert exc.value.__context__ is None


@pytest.mark.parametrize(
    "frame",
    [
        {"from": "app", "message": APPLIED},
        dict(APPLIED, sub_id=" "),
        dict(APPLIED, run_id="abc"),
        dict(APPLIED, seq=True),
        dict(APPLIED, seq=-1),
        dict(APPLIED, seq=1.0),
        dict(APPLIED, seq="1"),
        dict(SUB, type="subscribe", after=dict(CURSOR, run_id=TARGET)),
        dict(SUB, type="subscribe", after={"sse_id": 3}),
        dict(SUB, type="subscribe", after=3),
        dict(QUERY, data={"text": "PRIVATE"}),
        dict(QUERY, conversation_id="c"),
        dict(QUERY, sub_id=None),
        dict(QUERY, command_id="bad"),
        dict(command("cancel"), job_id=TARGET),
        dict(command("cancel"), generation=1),
        dict(command("cancel"), expected_revision=False),
        command("cancel", stop_phone=True),
        command("answer", question_id=TARGET),
        command("answer", question_id=TARGET, text=" "),
        command("answer", question_id=TARGET, text="a", option_id="b"),
        command("decision", **DECISION, edits={"text": "a"}),
        command("decision", approval_id=TARGET, approve=True),
        command("decision", approval_id=TARGET, intent="edit", edits={}),
        command("decision", approval_id=TARGET, intent="approve_with_edits", edits={}),
        command("decision", approval_id=TARGET, intent="approve_with_edits", edits={"text": 1}),
        command("decision", approval_id=TARGET, intent="edit", edits={"text": 12}),
        command("decision", approval_id=TARGET, intent="reject", option_id="b"),
        command("approve", approval_id=TARGET),
        command("cost_continue"),
        command("revise", message="바꿔 줘", seen_operations={}, hold_unstarted=True),
        command("voice.end", selection_epoch=1),
        command("voice.stop", stream_id="v"),
        command("voice.takeover", control_epoch=1),
        dict(VOICE, type="voice.playback", state="started"),
        dict(FRAME, type="browser.input", **INPUT, action="click"),
        dict(SCOPES, type="discarded", scope=[]),
    ],
)
def test_invalid_app_messages(frame):
    rejects("app", frame)


@pytest.mark.parametrize(
    "frame",
    [
        dict(ACK, seq=1),
        dict(ACK, result={"status": "completed"}),
        dict(ACK, status="completed"),
        dict(ACK, committed_seq=True),
        dict(ACK, conversation_id="c"),
        dict(STOP, seq=1),
        dict(SUB, type="error", code="invalid_cursor", retryable=1),
        dict(SYNC, view={"status": "running", "allowed_actions": ["cost_continue"]}),
        dict(SYNC, mode="resume", view={"status": "running"}),
        dict(EVENT, kind="agent", seq=0, data={"sequence": 1}),
        dict(EVENT, kind="agent", data={"job_id": TARGET}),
        dict(EVENT, kind="approval", data={"approval_id": TARGET}),
        dict(EVENT, kind="audio", data={"message": "raw"}),
        dict(EVENT, kind="wait_resolved", data={"status": "approved", "question_id": TARGET}),
        dict(EVENT, kind="result", data={"status": "running", "result_status": "unavailable"}),
        dict(EVENT, kind="result", data={"status": "completed", "result_status": "available"}),
        dict(
            EVENT,
            kind="result",
            data={"status": "completed", "result_status": "unavailable", "message": "PRIVATE"},
        ),
        dict(SCOPES, type="invalidate", scope=["audio", "audio"]),
        dict(VOICE, type="voice.pending", revision=1, request_id=TARGET, command_id=COMMAND),
        dict(VOICE, type="voice.pending", revision=1),
        dict(READY, download_expires_at=EXPIRY),
        dict(READY, download_expires_at=EXPIRY, playback_expires_at="2026-12-30T16:59:59+09:00"),
        dict(READY, expires_at=EXPIRY, download_expires_at=EXPIRY, playback_expires_at=EXPIRY),
        dict(READY, expires_at=EXPIRY, audio="raw"),
        dict(READY, expires_at="2026-12-30T08:00:00"),
        dict(FRAME, type="browser.progress", frame_state="none", message="cleared"),
        dict(FRAME, type="browser.frame_ready", expires_at=EXPIRY, media_ref="x", image="raw"),
    ],
)
def test_invalid_server_messages(frame):
    rejects("server", frame)


def test_answer_length_in_characters():
    round_trip("app", command("answer", question_id=TARGET, text="가" * 500))
    rejects("app", command("answer", question_id=TARGET, text="가" * 501))


def test_approval_preview_keeps_json_arrays_and_rejects_type_coercion():
    field = {"key": "text", "label": "인자", "max_length": 12, "required": False}
    preview = {"title": "확인", "fields": [{"label": "항목", "value": "내용"}], "inputs": [field]}
    data = {"approval_id": TARGET, "expires_at": EXPIRY, "preview": preview}
    message = dict(EVENT, kind="approval", data=data)
    round_trip("server", message)
    for change in ({"max_length": "12"}, {"required": 1}):
        preview["inputs"] = [field | change]
        rejects("server", message)


@pytest.mark.parametrize("code", ["unknown_outcome", "conflict"])
def test_command_error_requires_original_id_and_no_retry(code):
    frame = dict(SUB, type="error", code=code, retryable=False)
    rejects("server", frame)
    linked = dict(frame, command_id=COMMAND)
    round_trip("server", linked)
    rejects("server", dict(linked, retryable=True))


@pytest.mark.parametrize(
    ("kind", "target", "action", "wrong"),
    [
        ("approval", "approval_id", "decision", "answer"),
        ("clarification", "question_id", "answer", "cost_continue"),
        ("cost_wait", "wait_id", "cost_continue", "decision"),
    ],
)
def test_wait_actions_match_target(kind, target, action, wrong):
    data = {target: TARGET, "expires_at": EXPIRY}
    frame = dict(EVENT, kind=kind, data=data)
    if kind == "cost_wait":
        rejects("server", frame)
    for actions in ([], [action, "cancel"]):
        round_trip("server", dict(frame, data=dict(data, allowed_actions=actions)))
    rejects("server", dict(frame, data=dict(data, allowed_actions=[wrong])))


@pytest.mark.parametrize("ref", ["https://example.org/media", "data:audio/mp3;base64,AA=="])
def test_media_reference_is_opaque(ref):
    rejects("server", dict(READY, expires_at=EXPIRY, media_ref=ref))
    rejects("server", dict(FRAME, type="browser.frame_ready", expires_at=EXPIRY, media_ref=ref))


def test_voice_deadlines_keep_submicrosecond_order_across_timezones():
    frame = dict(READY, download_expires_at="2026-12-30T08:00:00.0000002Z")
    round_trip("server", dict(frame, playback_expires_at="2026-12-30T17:00:00.00000020+09:00"))
    rejects("server", dict(frame, playback_expires_at="2026-12-30T08:00:00.0000001Z"))


def test_unknown_direction_and_changed_nested_data_are_rejected():
    with pytest.raises(InvalidMessage, match="invalid_sender"):
        validate_message("{}", sender="web")
    message = round_trip("server", dict(SCOPES, type="invalidate"))
    message.scope.append("audio")
    with pytest.raises(InvalidMessage):
        encode_message(message, sender="server")


def test_encode_rejects_non_string_keys_before_json_can_merge_them():
    edit = command("decision", approval_id=TARGET, intent="edit", edits={"1": "a"})
    message = round_trip("app", edit)
    message.data.edits[1] = "b"
    with pytest.raises(InvalidMessage, match="invalid_message"):
        encode_message(message, sender="app")


@pytest.mark.parametrize("sender", ["app", "server"])
def test_published_schema_matches_generator(sender):
    published = (EXAMPLES / f"{sender}.schema.json").read_text(encoding="utf-8")
    generated = schema(sender)
    assert generated["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert published == json.dumps(generated, indent=2, ensure_ascii=False) + "\n"


@pytest.mark.parametrize(
    ("sender", "model", "field", "frame"),
    [
        (
            "server",
            "Hello",
            "limits",
            dict(type="hello", connection_id="c", features=[], limits={"limit": 1}),
        ),
        (
            "app",
            "Edit",
            "edits",
            command("decision", approval_id=TARGET, intent="edit", edits={"text": "a"}),
        ),
        (
            "app",
            "Revision",
            "seen_operations",
            command("revise", message="바꿔 줘", seen_operations={"op": 1}),
        ),
    ],
)
def test_named_fields_reject_blank_keys(sender, model, field, frame):
    # patternProperties 자체는 패턴에 맞지 않는 키를 거부하지 않는다.
    spec = schema(sender)["$defs"][model]["properties"][field]
    assert set(spec["patternProperties"]) == {r"\S"}
    assert spec["additionalProperties"] is False
    round_trip(sender, frame)
    container = frame.get("data", frame)
    value = next(iter(container[field].values()))
    for key in ("", " "):
        container[field] = {key: value}
        rejects(sender, frame)


def test_published_examples_cover_both_directions():
    text = (EXAMPLES / "websocket-v1.examples.json").read_text(encoding="utf-8")
    assert check_examples(text) == {"cases": 63, "messages": 501, "types": 32}

    cases = json.loads(text)["cases"]
    assert len({case["name"] for case in cases}) == len(cases)
    counts = Counter()
    types = {"app": set(), "server": set()}
    opposite = {"app": "server", "server": "app"}
    for case in cases:
        assert case["name"].strip() and case["precondition"].strip() and case["expected"]
        for step in case["steps"]:
            sender = step["from"]
            counts[sender] += 1
            if sender == "scenario":
                assert step["note"].strip()
                continue
            message = step["message"]
            types[sender].add(message["type"])
            rejects(opposite[sender], message)
    assert counts == {"app": 217, "server": 284, "scenario": 142}
    for sender, used in types.items():
        assert used == set(schema(sender)["discriminator"]["mapping"])


def test_examples_match_originating_request_and_never_require_a_new_command():
    def examples(*steps):
        return json.dumps({"protocol": "hearts.v1", "cases": [{"steps": list(steps)}]})

    send = {"from": "app", "message": command("cancel")}
    reconnect = {"from": "scenario", "note": "응답을 받기 전에 단절"}
    query = {"from": "app", "message": dict(QUERY, sub_id="s2")}
    reply = {"from": "server", "message": dict(ACK, sub_id="s2")}
    valid = examples(send, reconnect, query, reply)
    assert check_examples(valid) == check_examples(valid) == {"cases": 1, "messages": 3, "types": 3}
    for changes in ({"command_id": TARGET}, {"run_id": TARGET}, {"sub_id": "s1-other"}):
        wrong = {"from": "server", "message": reply["message"] | changes}
        with pytest.raises(InvalidMessage, match="case 1, step 4: unmatched_command"):
            check_examples(examples(send, reconnect, query, wrong))
    with pytest.raises(InvalidMessage, match="invalid_protocol"):
        check_examples(valid.replace("hearts.v1", "hearts.v2"))
    with pytest.raises(InvalidMessage, match="invalid_step|invalid_sender"):
        check_examples(examples({"from": "scenario", "message": ACK}))
