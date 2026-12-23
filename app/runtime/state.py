"""업무 하나를 실행하는 동안 유지하는 LangGraph 상태. 승인을 기다리는 동안에는 DB에 저장된다."""

from typing import NotRequired

from langgraph.graph import MessagesState
from pydantic import JsonValue


class AgentState(MessagesState):
    # messages는 LangGraph가 각 노드의 새 메시지를 기존 대화 뒤에 이어 붙인다.
    model_calls: int
    tool_calls: int
    failure: NotRequired[str]
    # 처리 중인 Approval의 JSON. 결과를 모델에 돌려주면 비운다.
    approval: NotRequired[dict[str, JsonValue] | None]
    # 이미 승인을 요청한 도구. 거절하거나 결과를 모르는 요청을 모델이 반복하지 못하게 한다.
    requested: NotRequired[list[str]]
