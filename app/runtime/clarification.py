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

from .check_selection import CheckSelection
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
    """필수 정보가 부족하거나 사용자가 직접 후보를 골라야 할 때 질문 하나를 한국어로 묻는다. 다른 도구와 함께 호출하지 않는다.
    options는 사용자가 고를 수 있는 서로 다른 짧은 이름 2~8개, 직접 입력은 빈 배열이다.
    비밀 정보나 실행 승인을 요구하지 않는다. 답변은 정보 보충에만 쓰며 승인으로 간주하지 않는다.
    """
    raise RuntimeError("추가 질문은 그래프의 clarify 노드에서만 처리합니다.")


CHECK_TEXT_TITLE = "연결된 계정과 예약 정보를 확인하셨나요?"


def public_check_question(question: Clarification | None) -> Clarification | None:
    """이전 체크포인트의 자유 질문도 화면에는 서버 문구로만 표시한다."""
    if not question or question.preview.kind != "text":
        return question
    preview = question.preview.model_copy(update={"title": CHECK_TEXT_TITLE})
    return question.model_copy(update={"preview": preview})


class CheckQuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(max_length=300, pattern=r"\S")
    candidate_refs: list[str] = Field(default_factory=list, max_length=8)

    def prepare(
        self,
        selection: CheckSelection,
        *,
        now: datetime | None = None,
        deadline: datetime | None = None,
    ) -> Clarification:
        if self.candidate_refs != selection.refs:
            raise ValueError("조회한 후보 전체를 순서대로 지정하세요.")
        if selection.choices:
            # 모델이 임의로 만든 계정명이나 일정명으로 선택을 유도하지 못하도록 한다.
            title = (
                "어떤 일정을 확인할까요?" if selection.account else "어떤 계정의 일정을 확인할까요?"
            )
            question = QuestionInput(question=title, options=selection.labels).prepare()
        else:
            # 자유 문장에는 실행 전에도 완료 주장이나 승인 유도가 들어갈 수 있다.
            question = QuestionInput(question=CHECK_TEXT_TITLE).prepare()
        now = now or datetime.now(UTC)
        expires_at = now + CLARIFICATION_TTL
        if deadline is not None:
            if deadline <= now:
                raise ValueError("질문에 답할 기한이 지났습니다.")
            expires_at = min(deadline, expires_at)
        question = question.model_copy(update={"expires_at": expires_at})
        selection.attach(question)
        return question


@tool("ask_user", args_schema=CheckQuestionInput)
def ask_check_user(question: str, candidate_refs: list[str]) -> str:
    """부족한 정보만 질문한다. 여러 후보가 있으면 서버가 제공한 참조 전체를 순서대로
    candidate_refs에 넣는다. 빈 배열은 연결된 계정과 예약 정보를 확인했는지 묻는 용도다.
    표시 문구는 서버가 정한다. 비밀 정보나 승인을 묻지 않는다.
    """
    raise RuntimeError("추가 질문은 그래프의 clarify 노드에서만 처리합니다.")


def clarify(state: AgentState) -> dict:
    # 이 노드는 재개 시 다시 실행된다. 질문 ID와 만료 시각은 앞 노드에서 이미 확정했다.
    answer = interrupt(state["clarification"])
    calls = state["messages"][-1].tool_calls
    question = next(c for c in calls if c["name"] == ask_user.name)
    return {
        # 이전 모델이 만든 선택지 문구는 직접 입력한 답과 다르다.
        **(
            {"typed_answer": answer}
            if "memory_evidence" in state and state["clarification"]["preview"]["kind"] == "text"
            else {}
        ),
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
