"""업무 하나를 실행하는 동안만 유지하는 LangGraph 상태."""

from typing import NotRequired

from langgraph.graph import MessagesState


class AgentState(MessagesState):
    # messages는 LangGraph가 각 노드의 새 메시지를 기존 대화 뒤에 이어 붙인다.
    model_calls: int
    tool_calls: int
    failure: NotRequired[str]
