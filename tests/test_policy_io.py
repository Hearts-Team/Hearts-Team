"""모의 전송부의 실제 요청과 목적별 최종 출력, 검사 중 변경되는 서버 근거를 대조한다."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts.policy import PolicyAction, Versions
from app.contracts.task import Scope
from app.core.policy_io import (
    ANSWER_PREPARE,
    ANSWER_REINPUT,
    ANSWER_STORE,
    CHAT_DISPLAY,
    CHAT_SEND,
    EMBED_RANK,
    EMBED_SEND,
    TOOL_PROPOSE,
    ModelResponse,
    RecipientHistory,
    SourceState,
    ToolProposal,
    inspect_input,
    inspect_output,
    select_input,
)

ATTEMPT = uuid4()
OWNER = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
END = datetime(2027, 1, 10, tzinfo=UTC)
SEND = PolicyAction(
    route=CHAT_SEND,
    scope=OWNER,
    versions=Versions(rule=1, contract=1, source=3, grant=2, restriction=8),
    authority="original",
    target_id=uuid4(),
    credential_ref=uuid4(),
    operation_id=uuid4(),
    final_ref=uuid4(),
    expires_at=END,
)
SOURCE = SourceState(
    scope=OWNER,
    source_id=uuid4(),
    version=3,
    consent_version=7,
    restriction=8,
    expires_at=END,
    origin="public",
    topic="교통",
    consented=True,
    deleted=False,
    routes=frozenset(
        {
            CHAT_SEND,
            ANSWER_PREPARE,
            CHAT_DISPLAY,
            TOOL_PROPOSE,
            ANSWER_REINPUT,
            ANSWER_STORE,
            EMBED_SEND,
            EMBED_RANK,
        }
    ),
)
REPLY = ModelResponse(
    operation_id=SEND.operation_id,
    attempt_id=ATTEMPT,
    input_ref=SEND.final_ref,
    final_ref=uuid4(),
    complete=True,
    text="교통",
)
DISPLAY = SEND.model_copy(update={"route": CHAT_DISPLAY, "final_ref": REPLY.final_ref})
EMPTY = RecipientHistory(
    user_id=OWNER.user_id,
    group="mock",
    sent=frozenset(),
    uncertain=frozenset(),
    reserved=frozenset(),
)


def selected(action=SEND, source=SOURCE):
    result = select_input(action, source, attempt_id=ATTEMPT)
    assert result is not None
    return result


def states(findings):
    return {f.check: f.state for f in findings}


def incoming(source=SOURCE, *, first=None, action=SEND, payload=None, history=None):
    first = first or selected()
    return inspect_input(
        action,
        first,
        source,
        first.payload if payload is None else payload,
        attempt_id=ATTEMPT,
        history=history,
    )


def outgoing(source=SOURCE, *, first=None, action=DISPLAY, response=REPLY, payload=None):
    return inspect_output(
        action,
        first or selected(),
        source,
        response,
        attempt_id=ATTEMPT,
        payload=response.payload() if response and payload is None else payload,
    )


def verified(findings, stage):
    checks = {"source", "restriction", "recipient", "dlp", "combination", stage}
    assert len(findings) == len(checks)
    assert states(findings) == dict.fromkeys(checks, "verified")


@pytest.mark.parametrize("route,role", [(CHAT_SEND, "chat"), (EMBED_SEND, "tool_embedding")])
def test_only_reviewed_fields_reach_each_model_without_history(route, role):
    action = SEND.model_copy(update={"route": route})
    source = SOURCE.model_copy(update={"topic": "날씨·환경"})
    first = selected(action, source)
    assert json.loads(first.payload) == {
        "model": route.destination,
        "role": role,
        "topic": "날씨·환경",
    }
    assert not first.exposures
    assert "날씨·환경" not in repr(first)
    verified(incoming(source, first=first, action=action), "input")
    assert (
        states(incoming(source, first=first, action=action, payload=first.payload + b" "))["dlp"]
        == "blocked"
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"topic": "가상연락처@example.invalid"},
        {"topic": "교통\n가상 비밀번호"},
        {"topic": "교통", "metadata": "검사되지 않은 값"},
        {"origin": "mail"},
        {"district": "서울"},
        {"origin": "synthetic", "hour": 0, "district": "대전"},
        {"origin": "synthetic", "district": "가상 상세 주소"},
    ],
)
def test_no_fallback_for_disallowed_source_or_mixed_payload(fields):
    source = SOURCE.model_copy(update=fields)
    assert select_input(SEND, source, attempt_id=ATTEMPT) is None
    findings = inspect_input(SEND, None, source, b"", attempt_id=ATTEMPT)
    assert "blocked" in states(findings).values()
    assert "가상" not in repr(findings)


@pytest.mark.parametrize(
    "fields,check,state",
    [
        ({"scope": OWNER.model_copy(update={"account_id": None})}, "source", "blocked"),
        ({"source_id": uuid4()}, "source", "blocked"),
        ({"version": 4}, "source", "blocked"),
        ({"topic": "여행"}, "source", "blocked"),
        ({"origin": "mail"}, "source", "blocked"),
        ({"routes": frozenset({CHAT_SEND})}, "source", "blocked"),
        ({"consent_version": 8}, "restriction", "blocked"),
        ({"restriction": 9}, "restriction", "blocked"),
        ({"consented": False, "deleted": None}, "restriction", "blocked"),
        ({"consented": None}, "restriction", "unknown"),
        ({"deleted": True}, "restriction", "blocked"),
        ({"deleted": None}, "restriction", "unknown"),
    ],
)
def test_changes_during_queue_and_after_response(fields, check, state):
    current = SOURCE.model_copy(update=fields)
    assert states(incoming(current))[check] == state
    assert states(outgoing(current))[check] == state


def test_missing_basis_and_shortened_deadline_are_preserved_for_the_engine():
    assert states(incoming(None))["source"] == "unknown"
    assert states(outgoing(None))["source"] == "unknown"
    assert states(outgoing(response=None, payload=b""))["output"] == "unknown"
    shortened = END - timedelta(minutes=1)
    current = SOURCE.model_copy(update={"expires_at": shortened})
    for findings in (incoming(current), outgoing(current)):
        assert {f.expires_at for f in findings if f.expires_at} == {END, shortened}


def test_unavailable_final_payload_holds_but_does_not_override_a_known_restriction():
    first = selected()
    checks = inspect_input(SEND, first, SOURCE, None, attempt_id=ATTEMPT)
    assert states(checks)["dlp"] == "unknown"
    checks = inspect_output(DISPLAY, first, SOURCE, REPLY, attempt_id=ATTEMPT, payload=None)
    assert states(checks)["dlp"] == "unknown"
    deleted = SOURCE.model_copy(update={"deleted": True})
    checks = inspect_output(DISPLAY, None, deleted, None, attempt_id=ATTEMPT, payload=None)
    assert states(checks)["restriction"] == "blocked"


def test_unregistered_recipient_or_different_purpose_is_closed():
    for changes in ({"destination": "vendor"}, {"purpose": "other"}):
        route = CHAT_SEND.model_copy(update=changes)
        action = SEND.model_copy(update={"route": route})
        source = SOURCE.model_copy(update={"routes": SOURCE.routes | {route}})
        assert select_input(action, source, attempt_id=ATTEMPT) is None
        assert states(incoming(action=action))["recipient"] == "blocked"
        display = DISPLAY.model_copy(update={"route": CHAT_DISPLAY.model_copy(update=changes)})
        assert states(outgoing(action=display))["recipient"] == "blocked"


@pytest.mark.parametrize("slot", ["sent", "uncertain", "reserved"])
@pytest.mark.parametrize(
    "fields,other", [({"district": "대전"}, "hour"), ({"hour": 0}, "district")]
)
def test_same_recipient_combines_all_exposures_in_both_orders(slot, fields, other):
    source = SOURCE.model_copy(update={"origin": "synthetic", **fields})
    first = selected(source=source)
    assert first.recipient_group == EMPTY.group
    assert first.exposures == fields.keys()
    assert json.loads(first.payload).items() >= fields.items()
    embedding = SEND.model_copy(update={"route": EMBED_SEND})
    assert select_input(embedding, source, attempt_id=ATTEMPT) is None
    verified(incoming(source, first=first, history=EMPTY), "input")
    previous = EMPTY.model_copy(update={slot: frozenset({other})})
    assert states(incoming(source, first=first, history=previous))["combination"] == "blocked"
    for missing in (
        None,
        EMPTY.model_copy(update={"user_id": uuid4()}),
        EMPTY.model_copy(update={"group": "other"}),
    ):
        assert states(incoming(source, first=first, history=missing))["combination"] == "unknown"


def test_final_bytes_and_attempt_cannot_be_rebound():
    first = selected()
    changed = first.model_copy(update={"payload": b"unreviewed"})
    assert states(incoming(first=changed))["dlp"] == "blocked"
    assert states(outgoing(first=changed))["dlp"] == "blocked"
    assert states(outgoing(payload=b"replacement"))["dlp"] == "blocked"
    late = first.model_copy(update={"attempt_id": uuid4()})
    assert states(incoming(first=late))["input"] == "blocked"
    assert states(outgoing(first=late))["output"] == "blocked"
    for field in ("target_id", "operation_id", "credential_ref"):
        assert (
            states(incoming(action=SEND.model_copy(update={field: uuid4()})))["input"] == "blocked"
        )
        assert (
            states(outgoing(action=DISPLAY.model_copy(update={field: uuid4()})))["output"]
            == "blocked"
        )
    for field in ("attempt_id", "operation_id", "input_ref", "final_ref"):
        changed = REPLY.model_copy(update={field: uuid4()})
        assert states(outgoing(response=changed))["output"] == "blocked"


@pytest.mark.parametrize("route", [ANSWER_PREPARE, CHAT_DISPLAY, ANSWER_REINPUT, ANSWER_STORE])
def test_each_use_requires_its_own_route_and_current_permission(route):
    action = DISPLAY.model_copy(update={"route": route})
    verified(outgoing(action=action), "output")
    limited = SOURCE.model_copy(update={"routes": SOURCE.routes - {route}})
    first = selected(source=limited)
    assert states(outgoing(limited, first=first, action=action))["source"] == "blocked"
    assert (
        states(outgoing(SOURCE.model_copy(update={"deleted": True}), action=action))["restriction"]
        == "blocked"
    )
    partial = REPLY.model_copy(update={"complete": False})
    assert states(outgoing(action=action, response=partial))["output"] == "blocked"


def test_tool_proposal_must_match_the_allowed_lookup_and_argument():
    action = DISPLAY.model_copy(update={"route": TOOL_PROPOSE})
    tool = ToolProposal(name="public_catalog.search", topic=SOURCE.topic)
    proposal = REPLY.model_copy(update={"text": None, "tool": tool})
    verified(outgoing(action=action, response=proposal), "output")
    assert states(outgoing(response=proposal))["dlp"] == "blocked"
    for changes in ({"name": "phone.call"}, {"topic": "여행"}, {"extra": "비밀"}):
        response = proposal.model_copy(update={"tool": tool.model_copy(update=changes)})
        assert states(outgoing(action=action, response=response))["dlp"] == "blocked"


@pytest.mark.parametrize(
    "changes",
    [
        {"text": "교통\n가상연락처@example.invalid"},
        {"text": "교통 예약 완료"},
        {"text": "교통 https://example.invalid"},
        {"text": None},
        {"tool": ToolProposal(name="public_catalog.search", topic=SOURCE.topic)},
        {"extra": "검사되지 않은 값"},
    ],
)
def test_partial_selection_of_a_mixed_answer_is_forbidden(changes):
    result = outgoing(response=REPLY.model_copy(update=changes), payload=REPLY.payload())
    assert states(result)["dlp"] == "blocked"
    assert "가상" not in repr(result)


def test_vectors_can_only_rank_for_the_original_embedding():
    first = selected(SEND.model_copy(update={"route": EMBED_SEND}))
    action = DISPLAY.model_copy(update={"route": EMBED_RANK})
    response = REPLY.model_copy(update={"text": None, "vector": (0.5, 0.5)})
    verified(outgoing(first=first, action=action, response=response), "output")
    assert states(outgoing(action=action, response=response))["recipient"] == "blocked"
    assert states(outgoing(first=first, response=response))["recipient"] == "blocked"
    for vector in ((0.0,), (0.0, 0.0), (1.5, 0.0), (0.1, 0.2, 0.3)):
        invalid = response.model_copy(update={"vector": vector})
        assert states(outgoing(first=first, action=action, response=invalid))["dlp"] == "blocked"
