"""모델 입력 선별·송신 대조(L3)와 목적별 응답 검사(L4).

검사 대상은 서버가 원본에서 읽은 자료와 송수신부의 실제 바이트다. 판정에는
본문을 넘기지 않는다. 자격·권한·시각·시도 시작 여부는 같은 시점에 별도 대조한다.
"""

import json
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.contracts.policy import Code, Finding, PolicyAction, PolicyRecord, Route, Version
from app.contracts.task import Scope

from .policy import finding

Exposure = Literal["district", "hour"]


class SourceState(PolicyRecord):
    """요청에서 직접 받지 않는 원본 한 건의 현재 상태 및 허용 목적."""

    scope: Scope
    source_id: UUID
    version: Version
    consent_version: Version
    restriction: int = Field(ge=0)
    expires_at: AwareDatetime
    routes: frozenset[Route]
    consented: bool | None
    deleted: bool | None
    origin: Code
    topic: str = Field(repr=False, max_length=64)
    district: str | None = Field(default=None, repr=False, max_length=32)
    hour: int | None = Field(default=None, repr=False, ge=0, le=23)

    @property
    def exposures(self) -> frozenset[Exposure]:
        return frozenset(k for k in ("district", "hour") if getattr(self, k) is not None)


class RecipientHistory(PolicyRecord):
    """저장소에서 같은 사용자의 결합 가능 범위 전체를 잠근 뒤 조회한다.

    원문·값의 해시를 추가로 남기지 않는다. 완전한 이력이 없으면 빈 집합 대신
    None을 넘긴다. 이번 후보의 예약과 송신 시작 확정까지 잠금을 유지해야 한다.
    """

    user_id: UUID
    group: Code
    sent: frozenset[Exposure]
    uncertain: frozenset[Exposure]
    reserved: frozenset[Exposure]


class SelectedInput(PolicyRecord):
    """이번 시도에만 쓸 최초 선별본. 선별은 송신 허가가 아니다."""

    action: PolicyAction
    attempt_id: UUID
    source: SourceState = Field(repr=False)
    payload: bytes = Field(repr=False)

    @property
    def exposures(self) -> frozenset[Exposure]:
        return self.source.exposures

    @property
    def recipient_group(self) -> str | None:
        recipient = _RECIPIENTS.get(self.action.route)
        return recipient.group if recipient else None


class ToolProposal(PolicyRecord):
    name: Code
    topic: str = Field(repr=False, max_length=64)


class ModelResponse(PolicyRecord):
    """송수신부가 전체 모델 반환값에 원 시도와 최종본 참조를 붙인다."""

    operation_id: UUID
    attempt_id: UUID
    input_ref: UUID
    final_ref: UUID
    complete: bool
    text: str | None = Field(default=None, repr=False, max_length=4096)
    vector: tuple[float, ...] | None = Field(default=None, repr=False, max_length=512)
    tool: ToolProposal | None = Field(default=None, repr=False)

    def payload(self) -> bytes:
        """표시·저장·재입력에 사용할 실제 표현. 내부 참조와 완료 신호는 내보내지 않는다."""
        if self.text is not None:
            return self.text.encode()
        if self.tool is not None:
            return _encode(self.tool.model_dump())
        return _encode(self.vector)


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _exact_record(value: object, record: type[PolicyRecord]) -> bool:
    # model_copy(update=...)로 검증을 건너뛴 필드나 하위 형식의 값까지 묵인하지 않는다.
    return type(value) is record and vars(value).keys() == record.model_fields.keys()


# 격리 환경용 등록표. 도구 분류명은 공개 카탈로그 중 사전 검토한 범위만 쓴다.
# 가상 일정은 장소와 시각을 분리해도 결합될 수 있다. 실업체·자유문은 등록하지 않는다.
CHAT_SEND = Route(
    action="model.chat", phase="send", purpose="conversation", destination="mock.chat"
)
EMBED_SEND = Route(
    action="model.embed", phase="send", purpose="tool_selection", destination="mock.embedding"
)
ANSWER_PREPARE = Route(
    action="answer.draft", phase="prepare", purpose="conversation", destination="mock.answer"
)
CHAT_DISPLAY = Route(
    action="answer.show", phase="disclose", purpose="conversation", destination="mock.screen"
)
TOOL_PROPOSE = Route(
    action="tools.propose", phase="prepare", purpose="tool_selection", destination="mock.tools"
)
ANSWER_REINPUT = Route(
    action="answer.reuse", phase="prepare", purpose="next_input", destination="mock.input"
)
ANSWER_STORE = Route(
    action="answer.save", phase="store", purpose="recovery", destination="mock.storage"
)
EMBED_RANK = Route(
    action="tools.rank", phase="disclose", purpose="tool_selection", destination="mock.ranker"
)
_TOPICS = frozenset({"공항", "교통", "날씨·환경", "도서·교육", "여행", "지역·환경"})
_DISTRICTS = frozenset({"서울", "부산", "대전", "광주", "대구", "인천", "울산", "세종"})


@dataclass(frozen=True)
class _Recipient:
    role: str
    group: str
    origins: frozenset[str]
    uses: frozenset[Route]


_RECIPIENTS = MappingProxyType(
    {
        CHAT_SEND: _Recipient(
            "chat",
            "mock",
            frozenset({"public", "synthetic"}),
            frozenset({ANSWER_PREPARE, CHAT_DISPLAY, TOOL_PROPOSE, ANSWER_REINPUT, ANSWER_STORE}),
        ),
        EMBED_SEND: _Recipient(
            "tool_embedding", "mock", frozenset({"public"}), frozenset({EMBED_RANK})
        ),
    }
)


def _request(route: Route, source: SourceState) -> bytes | None:
    """허용 필드만 사용해 전체 요청을 다시 만든다. 의미가 달라지는 축소는 하지 않는다."""
    recipient = _RECIPIENTS.get(route)
    if (
        not recipient
        or not _exact_record(source, SourceState)
        or source.origin not in recipient.origins
        or source.topic not in _TOPICS
    ):
        return None
    body: dict[str, str | int] = {
        "model": route.destination,
        "role": recipient.role,
        "topic": source.topic,
    }
    if source.origin == "public" and source.exposures:
        return None
    if source.district is not None:
        if source.district not in _DISTRICTS:
            return None
        body["district"] = source.district
    if source.hour is not None:
        if type(source.hour) is not int or not 0 <= source.hour < 24:
            return None
        body["hour"] = source.hour
    return _encode(body)


def _combination(selected: SelectedInput, history: RecipientHistory | None) -> bool | None:
    fields = selected.exposures
    if not fields:
        # 전체 요청을 재구성해 확인한 공개 항목은 다른 전송과 결합해도 안전하다.
        return True
    if len(fields) > 1:
        return False
    if history is None:
        return None
    if (
        history.user_id != selected.action.scope.user_id
        or history.group != selected.recipient_group
    ):
        return None
    return len(fields | history.sent | history.uncertain | history.reserved) == 1


def _source_checks(
    action: PolicyAction, original: SourceState, current: SourceState | None
) -> tuple[Finding, Finding]:
    """동의·삭제는 모르는 상태와 명시적인 금지를 구별하고 두 시점의 기한을 모두 적용한다."""
    return (
        finding(
            "source",
            original.scope == action.scope,
            original.version == action.versions.source,
            action.route in original.routes,
            None
            if current is None
            else (
                _exact_record(current, SourceState)
                and current.scope == original.scope
                and current.source_id == original.source_id
                and current.version == original.version
                and current.origin == original.origin
                and current.topic == original.topic
                and current.district == original.district
                and current.hour == original.hour
                and current.routes == original.routes
            ),
            until=original.expires_at,
        ),
        finding(
            "restriction",
            original.restriction == action.versions.restriction,
            original.consented,
            None if original.deleted is None else not original.deleted,
            None
            if current is None
            else (
                current.restriction == original.restriction
                and current.consent_version == original.consent_version
            ),
            current.consented if current else None,
            None if current is None or current.deleted is None else not current.deleted,
            until=current.expires_at if current else None,
        ),
    )


def select_input(
    action: PolicyAction, source: SourceState | None, *, attempt_id: UUID
) -> SelectedInput | None:
    """최초 선별본은 큐·저장용 허가가 아니다. 사용할 때 최신 원본과 다시 비교한다."""
    if source is None or action.authority not in ("original", "independent"):
        return None
    payload = _request(action.route, source)
    if (
        payload is None
        or len(source.exposures) > 1
        or None
        in (
            action.credential_ref,
            action.operation_id,
            action.final_ref,
            action.expires_at,
            action.versions.grant,
        )
        or any(f.state != "verified" for f in _source_checks(action, source, source))
    ):
        return None
    return SelectedInput(action=action, attempt_id=attempt_id, source=source, payload=payload)


def inspect_input(
    action: PolicyAction,
    selected: SelectedInput | None,
    source: SourceState | None,
    payload: bytes | None,
    *,
    attempt_id: UUID,
    history: RecipientHistory | None = None,
) -> tuple[Finding, ...]:
    """대기·재시도 후에도 송신 직전, 현재 시도와 직렬화한 마지막 바이트까지 비교한다."""
    if selected is None:
        if source is None:
            return (finding("input", None),)
        return (
            *_source_checks(action, source, source),
            finding("recipient", action.route in _RECIPIENTS),
            finding("dlp", _request(action.route, source) is not None),
            finding("combination", False if len(source.exposures) > 1 else None),
            finding("input", None),
        )
    expected = _request(action.route, selected.source)
    return (
        *_source_checks(action, selected.source, source),
        finding("recipient", action.route in _RECIPIENTS, action.route == selected.action.route),
        finding(
            "dlp",
            expected is not None and selected.payload == expected,
            None if payload is None else type(payload) is bytes and payload == expected,
        ),
        finding("combination", _combination(selected, history)),
        finding(
            "input",
            action.authority in ("original", "independent"),
            selected.action == action,
            selected.attempt_id == attempt_id,
        ),
    )


def _permitted_response(route: Route, source: SourceState, response: ModelResponse) -> bool:
    """응답 종류가 섞이거나 완전한 값을 확인할 수 없으면 일부만 골라 쓰지 않는다."""
    if not _exact_record(response, ModelResponse):
        return False
    if sum(v is not None for v in (response.text, response.tool, response.vector)) != 1:
        return False
    if route == EMBED_RANK:
        vector = response.vector
        return (
            vector is not None
            and len(vector) == 2
            and all(math.isfinite(v) and abs(v) <= 1 for v in vector)
            and any(vector)
        )
    if route == TOOL_PROPOSE:
        return _exact_record(response.tool, ToolProposal) and response.tool == ToolProposal(
            name="public_catalog.search", topic=source.topic
        )
    # 공개 분류명만 답변으로 사용한다. 설명·링크·완료 주장·임의 인자를 덧붙일 수 없다.
    return response.text == source.topic


def inspect_output(
    action: PolicyAction,
    selected: SelectedInput | None,
    source: SourceState | None,
    response: ModelResponse | None,
    *,
    attempt_id: UUID,
    payload: bytes | None,
) -> tuple[Finding, ...]:
    """후보의 각 사용처에서 호출한다. 재입력·도구 제안의 허용은 새 송신·실행권이 아니다."""
    if selected is None:
        checks = _source_checks(action, source, source) if source else ()
        return (*checks, finding("output", None))
    send = selected.action
    recipient = _RECIPIENTS.get(send.route)
    expected = send.model_copy(update={"route": action.route, "final_ref": action.final_ref})
    request = _request(send.route, selected.source)
    safe_response = None
    if response is not None and request is not None:
        safe_response = _permitted_response(action.route, selected.source, response)
    return (
        *_source_checks(action, selected.source, source),
        finding("recipient", recipient is not None and action.route in recipient.uses),
        finding("combination", len(selected.exposures) <= 1),
        finding(
            "dlp",
            request is not None and selected.payload == request,
            safe_response,
            None
            if not safe_response or payload is None
            else type(payload) is bytes and payload == response.payload(),
        ),
        finding(
            "output",
            action == expected,
            action.authority in ("original", "independent"),
            send.route in selected.source.routes,
            selected.attempt_id == attempt_id,
            None
            if response is None
            else (
                response.complete is True
                and response.operation_id == send.operation_id
                and response.attempt_id == attempt_id
                and response.input_ref == send.final_ref
                and response.final_ref == action.final_ref
                and response.final_ref != response.input_ref
            ),
        ),
    )
