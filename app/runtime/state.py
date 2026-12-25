"""업무 하나를 실행하는 동안 유지하는 LangGraph 상태. 승인을 기다리는 동안에는 DB에 저장된다."""

from typing import NotRequired, TypedDict

from langgraph.graph import MessagesState
from pydantic import JsonValue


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


class AgentState(MessagesState):
    # messages는 LangGraph가 각 노드의 새 메시지를 기존 대화 뒤에 이어 붙인다.
    model_calls: int
    tool_calls: int
    failure: NotRequired[str]
    # 상위 판단에서 Terra를 처음 사용한 위치(0부터). 재개해도 Luna로 돌아가지 않는다.
    terra_from: NotRequired[int]
    direct_answer: NotRequired[str]
    # 처리 중인 Approval의 JSON. 결과를 모델에 돌려주면 비운다.
    approval: NotRequired[dict[str, JsonValue] | None]
    clarification: NotRequired[dict[str, JsonValue] | None]
    question_count: NotRequired[int]
    # 이미 승인을 요청한 도구. 거절하거나 결과를 모르는 요청을 모델이 반복하지 못하게 한다.
    requested: NotRequired[list[str]]
    step: NotRequired[StepState | None]
