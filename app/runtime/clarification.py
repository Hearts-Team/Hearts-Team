"""모델이 요청한 추가 질문을 저장하고, 해당 질문의 답변만 모델에 돌려준다."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field

from app.contracts import Clarification, ClarificationOption, ClarificationPreview
from app.core.config import CLARIFICATION_TTL

from .state import AgentState

QUESTION_RULES = (
    " 필수 정보가 부족하면 추측하지 말고 ask_user로 물으세요. 답변은 실행 승인이 아닙니다."
)


class QuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(max_length=300)
    options: list[str] = Field(default_factory=list, max_length=8)

    def prepare(self) -> Clarification:
        choices = tuple(
            ClarificationOption(id=f"opt_{i}", label=label.strip())
            for i, label in enumerate(self.options, start=1)
        )
        return Clarification(
            question_id=uuid4(),
            expires_at=datetime.now(UTC) + CLARIFICATION_TTL,
            preview=ClarificationPreview(
                title=self.question.strip(),
                kind="single_choice" if choices else "text",
                options=choices,
                placeholder=None if choices else "답변을 입력하세요",
                notice="비밀번호나 인증번호 등 민감한 정보는 입력하지 마세요."
                if not choices
                else None,
            ),
        )


@tool(args_schema=QuestionInput)
def ask_user(question: str, options: list[str]) -> str:
    """업무에 꼭 필요한 정보가 없을 때만 질문 하나를 한국어로 묻는다. 다른 도구와 함께 호출하지 않는다.
    options는 사용자가 고를 수 있는 서로 다른 짧은 이름 2~8개, 직접 입력은 빈 배열이다.
    비밀 정보나 실행 승인을 요구하지 않는다. 답변은 정보 보충에만 쓰며 승인으로 간주하지 않는다.
    """
    raise RuntimeError("추가 질문은 그래프의 clarify 노드에서만 처리합니다.")


def clarify(state: AgentState) -> dict:
    # 이 노드는 재개 시 다시 실행된다. 질문 ID와 만료 시각은 앞 노드에서 이미 확정했다.
    answer = interrupt(state["clarification"])
    calls = state["messages"][-1].tool_calls
    question = next(c for c in calls if c["name"] == ask_user.name)
    return {
        "clarification": None,
        "messages": [
            ToolMessage(
                json.dumps({"answer": answer}, ensure_ascii=False)
                if call["id"] == question["id"]
                else "추가 질문과 함께 요청되어 보류했습니다. 답변을 반영해 다시 판단하세요.",
                tool_call_id=call["id"],
                name=call["name"],
            )
            for call in calls
        ],
    }
