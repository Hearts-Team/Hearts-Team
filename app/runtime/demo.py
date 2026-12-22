"""오프라인 일정 조회 예시. python -m app.runtime.demo 로 실행한다."""

import argparse
import asyncio
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from app.contracts import Scope, Task, TaskSource

from .graph import AgentRuntime

SCHEDULE = {
    "월요일": "오후 2시 면접",
    "화요일": "오전 10시 팀 회의",
}


async def main(question: str) -> None:
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal=question,
    )
    print("사용자 요청 ", task.goal)

    runtime = AgentRuntime(DemoModel(), read_tools=[get_schedule])
    result = await runtime.run(task)

    print(f"최종 응답    [{result.status}] {result.message}")


class DemoModel(BaseChatModel):
    """요일만 인식하는 규칙 기반 대역. API 키나 네트워크를 사용하지 않는다."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        last_message = messages[-1]

        if isinstance(last_message, ToolMessage):
            # 도구 실행 후에는 조회 결과를 사용해 답변한다.
            print(f"③ 도구 결과  {last_message.text}")
            reply = AIMessage(content=f"조회한 일정은 다음과 같습니다. {last_message.text}")
        else:
            reply = self._request_schedule(last_message.text)

        return ChatResult(generations=[ChatGeneration(message=reply)])

    @staticmethod
    def _request_schedule(question: str) -> AIMessage:
        for day in SCHEDULE:
            if day in question:
                print(f"① 모델 판단  {day} 일정 조회 필요")
                tool_call = {
                    "name": "get_schedule",
                    "args": {"day": day},
                    "id": "demo-call",
                }
                return AIMessage(content="", tool_calls=[tool_call])

        return AIMessage(content="월요일과 화요일 중 언제의 일정을 확인할까요?")

    @property
    def _llm_type(self) -> str:
        return "offline-demo"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)


@tool
def get_schedule(day: str) -> str:
    """테스트 일정에서 해당 요일의 약속을 조회한다."""
    print(f"② 도구 실행  get_schedule(day={day!r})")
    return SCHEDULE.get(day, "일정 없음")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="테스트용 월요일·화요일 일정 조회")
    parser.add_argument("question", nargs="?", default="월요일에 무슨 일정이 있어?")
    asyncio.run(main(parser.parse_args().question))
