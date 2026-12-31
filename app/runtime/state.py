"""업무 하나를 실행하는 동안 유지하는 LangGraph 상태. 승인을 기다리는 동안에는 DB에 저장된다."""

from typing import Any, Literal, NotRequired, TypedDict

from langgraph.graph import MessagesState
from pydantic import JsonValue

Mode = Literal["mock", "openai", "bedrock"]
CheckFailure = Literal[
    "target_missing",
    "access_revoked",
    "source_unavailable",
    "confirmation_unsupported",
    "window_conflict",
    "followup_limit",
]
CheckIssue = Literal[CheckFailure, "call_unsupported"]


class StepState(TypedDict):
    """마지막 검증 위치와 아직 응답을 확인하지 못한 행동을 구분한다."""

    call_id: str
    call_index: int
    started_at: float
    deadline: float
    action: str | None
    steps: int
    verified: int
    model_calls: int
    reopened: bool


class RunProgress(TypedDict):
    """그래프가 실행 기록보다 먼저 저장한 호출 집계와 화면 복원 정보."""

    trace: dict[str, Any]
    # 기존 서버의 재개를 위해 시작 위치와 SSE 문자열을 함께 기록한다.
    event_offset: NotRequired[int]
    last_sse_id: NotRequired[int]
    sse_ids: NotRequired[list[int]]
    events: list[dict[str, JsonValue]] | list[str]
    previews: dict[str, JsonValue]
    lookups: list[dict[str, JsonValue]]
    search: dict[str, JsonValue] | None
    venues: NotRequired[dict[str, JsonValue]]
    # 등록한 파일 도구의 조회 결과와 같은 체크포인트에 저장한다. 이름·경로·본문은 제외한다.
    file_revisions: NotRequired[dict[str, str]]


class ReviewState(TypedDict):
    """보완 전에는 요청만 저장한다. 모델 진입 여부는 서버의 동일 실행 기록과 대조한다."""

    version: int
    unmet: list[str]
    repair: bool
    used: bool
    # 승인 전 조회에서 서버가 확인한 사유만 저장한다. 기존 체크포인트에는 없다.
    check_issue: NotRequired[CheckIssue]


class GoalStep(TypedDict):
    goal: str
    tool: str
    after: list[int]
    outcome: str
    # 별도 원문을 저장하지 않고 이 실행의 조회 요청과 결과만 대조한다.
    observed_at: NotRequired[int]
    after_changes: NotRequired[int]


class Attempt(TypedDict):
    tool: str
    target: str
    outcome: str
    step: int | None


class PendingResult(TypedDict):
    until: float
    due: float
    reads: int
    result: dict[str, JsonValue]


class AgentState(MessagesState):
    # messages는 LangGraph가 각 노드의 새 메시지를 기존 대화 뒤에 이어 붙인다.
    model_calls: int
    tool_calls: int
    # 글은 매 전송 때 저장소에서 새로 읽는다. 이전 메시지와 도구 인자는 이 근거에 의존한다.
    memory_evidence: NotRequired[dict[str, JsonValue]]
    typed_answer: NotRequired[str]
    # 앞 실행에서 주고받은 말. 근거인 기억을 잃으면 비운다.
    recent_messages: NotRequired[list[dict[str, str]]]
    # tool_calls는 승인 후 질문·재조회 때문에 전체를 차단한 묶음을 제외한 요청 수다.
    # 실제로 시작한 호출만 progress에 집계한다.
    progress: NotRequired[RunProgress]
    failure: NotRequired[str]
    # 상위 판단에서 Terra를 처음 사용한 위치(0부터). 재개해도 Luna로 돌아가지 않는다.
    terra_from: NotRequired[int]
    direct_answer: NotRequired[str]
    # 처리 중인 Approval의 JSON. 결과를 모델에 돌려주면 비운다.
    approval: NotRequired[dict[str, JsonValue] | None]
    clarification: NotRequired[dict[str, JsonValue] | None]
    # 확인 질문에서만 사용하는 서버의 계정·일정 연결. messages에는 공개 참조만 보낸다.
    check_selection: NotRequired[dict[str, JsonValue]]
    check_candidate: NotRequired[dict[str, JsonValue] | None]
    check_call_id: NotRequired[str | None]
    # 재개한 중단과 서버가 검증한 후속 요청 한 건의 참조. 실행 권한은 서버에서 다시 읽는다.
    check_approved: NotRequired[dict[str, str]]
    authorized_request_ref: NotRequired[str | None]
    completion_review: NotRequired[ReviewState | None]
    # 조건이 바뀌어 실행하지 않은 승인 중단과 원래 호출의 응답을 연결한다.
    check_discard: NotRequired[dict[str, str]]
    # clarify가 실제로 응답한 마지막 중단만 기록한다. 답변 원문은 저장하지 않는다.
    check_reply: NotRequired[dict[str, str | None]]
    question_count: NotRequired[int]
    # 선택 질문 보완 지침. 한 번 사용한 실행은 None으로 남겨 재개 시 반복하지 않는다.
    choice_retry: NotRequired[str | None]
    # 번호는 계획을 수정하거나 같은 실행을 복원해도 바뀌지 않는다.
    plan: NotRequired[list[GoalStep]]
    plan_repairs: NotRequired[int]
    retry_plan: NotRequired[bool]
    attempts: NotRequired[list[Attempt]]
    pending_result: NotRequired[PendingResult | None]
    # 이전 체크포인트와 제안 확인 경로에도 필요한 승인 이력.
    requested: NotRequired[list[str]]
    step: NotRequired[StepState | None]
