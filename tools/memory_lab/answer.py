"""답변을 만드는 오프라인 대역. AgentRuntime이 실제로 보낸 글만 보고 답한다.

연결을 확인할 뿐 실제 모델의 성적이 아니다.
"""

import json
import re
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.contracts import AgentEventType, Context, Task, TaskStatus
from app.runtime import AgentRuntime
from app.runtime.graph import MEMORY_RULES

LIKES, DISLIKES, UNKNOWN = "네, 좋아하세요.", "아니요, 싫어하세요.", "모르겠어요."
MIXED = "좋아한다고도 싫어한다고도 하셨어요."
DECISIONS: dict[str, dict] = {
    LIKES: {"kind": "inform", "args": {"value": True}},
    DISLIKES: {"kind": "inform", "args": {"value": False}},
    UNKNOWN: {"kind": "abstain", "args": {"reason": "no_evidence"}},
}


def read_request(text: str) -> tuple[str, list[dict]]:
    """모델이 받은 글에서 질문과 기억을 나눈다."""
    question, rules, rest = text.partition(f"\n\n{MEMORY_RULES}")
    return question, json.loads(rest.splitlines()[-1]) if rules else []


class Preference(BaseChatModel):
    """받은 기억에 질문의 대상을 좋아하거나 싫어한다는 말이 있을 때만 답한다."""

    calls: list = []

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        question, memories = read_request(messages[-1].text)
        call = {"phase": "answer", "utterance": question, "sent": memories, "answered": False}
        self.calls.append(call)
        message = AIMessage(content=self._answer(question, memories))
        call["answered"] = True
        return ChatResult(generations=[ChatGeneration(message=message)])

    @staticmethod
    def _answer(question: str, memories: list[dict]) -> str:
        asked = re.fullmatch(r"나는 (.+)[을를] 좋아해\?", question)
        said = [m["text"] for m in memories if asked and asked[1] in m["text"]]
        likes, dislikes = (any(word in text for text in said) for word in ("좋아", "싫어"))
        if likes and dislikes:
            return MIXED
        return LIKES if likes else DISLIKES if dislikes else UNKNOWN

    @property
    def _llm_type(self):
        return "offline-preference"


async def respond(task: Task, context: Context, ids: list[str | None]) -> dict[str, Any]:
    """ids는 Context의 기억마다 연결한 원본. 보낸 기억이 Context와 다르면 연결하지 않는다."""
    model, events = Preference(calls=[]), []
    result = await AgentRuntime(model).run(task, context=context, on_event=events.append)
    chosen = [(m.text, m.source, m.about_user) for m in context.memories]
    calls = []
    for call in model.calls:
        sent = [(m["text"], m["source"], m["about_user"]) for m in call["sent"]]
        known = ids if sent == chosen else [None] * len(sent)
        memories = [
            {"number": None, "key": None, "event_id": event, "text": text}
            for event, (text, _, _) in zip(known, sent, strict=True)
        ]
        calls.append(
            {k: call[k] for k in ("phase", "utterance", "answered")} | {"memories": memories}
        )
    completed = result.status == TaskStatus.COMPLETED
    decision = DECISIONS.get(result.message) if completed else None
    reason = None if decision else "ambiguous_answer" if completed else "answer_failed"
    # 쓰기 도구를 주지 않았다. 도구 호출이 없을 때만 적용이 없었다고 적는다.
    called = any(event.event_type == AgentEventType.TOOL_STARTED for event in events)
    return {
        "status": "ok" if completed else "failed",
        "calls": calls,
        "text": result.message,
        "decision": decision,
        "reason": reason,
        "applied": None if called else [],
    }
