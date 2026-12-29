"""가상 일정 조회 예시. --openai 또는 --bedrock을 지정할 때만 실제 모델을 호출한다."""

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Callable
from typing import Literal
from uuid import uuid4

from langchain_core.callbacks import get_usage_metadata_callback
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from pydantic import BaseModel

from app.contracts import Scope, Task, TaskSource, TaskStatus, ToolOutcome
from app.contracts.interfaces import Arguments, ToolSpec
from app.core.config import ModelRoutes

from .graph import AgentRuntime

SCHEDULE = {
    "월요일": "오후 2시 면접",
    "화요일": "오전 10시 팀 회의",
}


def schedule_day(goal: str) -> str | None:
    """전체 문장이 한 요일의 가상 일정 조회와 일치할 때만 요일을 반환한다."""
    goal = re.sub(r"\s+", "", goal).rstrip("?.!")
    match = re.fullmatch(
        r"(월요일|화요일)(?:에)?(?:가상)?(?:무슨)?일정(?:이|을|은)?"
        r"(?:알려줘|보여줘|조회해줘|있어|뭐야|어떻게돼)?",
        goal,
    )
    if match:
        return match[1]
    if re.fullmatch(r"화요일(?:에)?팀회의(?:가|는)?몇시(?:야|예요)?", goal):
        return "화요일"
    return None


def schedule_answer(task: Task, args: Arguments, text: str) -> str | None:
    day = schedule_day(task.goal)
    if day is None or args != {"day": day} or text != SCHEDULE[day]:
        return None
    return f"{day} {text}"


async def main(question: str, *, bedrock: bool = False, openai: bool = False) -> int:
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal=question,
    )
    print("사용자 요청 ", task.goal)

    model: BaseChatModel
    routes = None
    if openai:
        from app.core.config import OpenAIConfigError, openai_model_id
        from app.core.llm import create_openai_model

        try:
            model = create_openai_model()
        except OpenAIConfigError as exc:
            print(f"OpenAI 설정 오류. {exc}", file=sys.stderr)
            return 1
        routes = ModelRoutes.load("openai")
        print("① OpenAI    ", "Luna · Terra 자동 선택" if routes.automatic else openai_model_id())
    elif bedrock:
        from botocore.exceptions import BotoCoreError, ClientError

        from app.core.config import BedrockConfigError, bedrock_preset
        from app.core.llm import create_bedrock_model

        try:
            model = create_bedrock_model(preset=bedrock_preset())
        except BedrockConfigError as exc:
            print(f"Bedrock 설정 오류. {exc}", file=sys.stderr)
            return 1
        except (ValueError, BotoCoreError, ClientError):
            print("Bedrock 초기화 실패. AWS 프로필과 리전, 모델 ID를 확인하세요.", file=sys.stderr)
            return 1
        print(f"① Bedrock    {model.model_id} ({model.client.meta.region_name})")
    else:
        model = DemoModel(verbose_demo=True)

    runtime = AgentRuntime(
        model,
        routes=routes,
        tools=[
            ToolSpec(
                tool=get_schedule,
                needs_approval=False,
                direct_answer=schedule_answer if routes and routes.automatic else None,
            )
        ],
    )
    # LangChain이 원본 응답에서 usage를 꺼내므로 변환된 메시지의 사용량을 집계한다.
    with get_usage_metadata_callback() as usage:
        result = await runtime.run(task)

    print(f"최종 응답    [{result.status}] {result.message}")
    if (openai or bedrock) and not usage.usage_metadata:
        print("토큰 사용량  확인 불가")
    for tokens in usage.usage_metadata.values():
        print(
            f"토큰 사용량  입력 {tokens['input_tokens']} / 출력 {tokens['output_tokens']}"
            f" / 합계 {tokens['total_tokens']}"
        )
    return 0 if result.status == TaskStatus.COMPLETED else 1


class DemoModel(BaseChatModel):
    """요일만 인식하는 규칙 기반 대역. API 키나 네트워크를 사용하지 않는다."""

    verbose_demo: bool = False

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        last_message = messages[-1]

        if isinstance(last_message, ToolMessage) and last_message.name == "ask_user":
            day = json.loads(last_message.text)["answer"]
            reply = self._request_schedule(day)
            if not reply.tool_calls:
                reply = AIMessage(content="가상 일정은 월요일과 화요일만 조회할 수 있어요.")
        elif isinstance(last_message, ToolMessage):
            # 도구 실행 후에는 조회 결과를 사용해 답변한다.
            calls = next(m.tool_calls for m in reversed(messages) if isinstance(m, AIMessage))
            days = {c["id"]: c["args"]["day"] for c in calls}
            rows = [
                f"{days[m.tool_call_id]} {m.text}"
                for m in messages[-len(calls) :]
                if isinstance(m, ToolMessage)
            ]
            reply = AIMessage(content="조회한 일정은 다음과 같습니다.\n" + "\n".join(rows))
        else:
            reply = self._request_schedule(last_message.text)
            if (
                not reply.tool_calls
                and "일정" in last_message.text
                and any(t.name == "ask_user" for t in kwargs.get("tools", ()))
            ):
                reply = AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "ask_user",
                            "id": "demo-day",
                            "args": {
                                "question": "어느 요일의 일정을 확인할까요?",
                                "options": [] if "직접" in last_message.text else list(SCHEDULE),
                            },
                        }
                    ],
                )

        return ChatResult(generations=[ChatGeneration(message=reply)])

    def _request_schedule(self, question: str) -> AIMessage:
        calls = []
        for day in SCHEDULE:
            if day in question:
                if self.verbose_demo:
                    print(f"① 모델 판단  {day} 일정 조회 필요")
                calls.append({"name": "get_schedule", "args": {"day": day}, "id": f"demo-{day}"})
        if calls:
            return AIMessage(content="", tool_calls=calls)

        return AIMessage(content="월요일과 화요일 중 언제의 일정을 확인할까요?")

    @property
    def _llm_type(self) -> str:
        return "offline-demo"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)


_DemoDay = Literal["월요일", "화요일"]


class _ScheduleInput(BaseModel):
    day: _DemoDay


def schedule_tool(on_lookup: Callable[[str, str], None] | None = None):
    """개발 화면에서만 가상 일정의 입출력을 별도로 표시한다."""

    @tool(args_schema=_ScheduleInput, response_format="content_and_artifact")
    def get_schedule(day: _DemoDay) -> tuple[str, ToolOutcome]:
        """월요일 또는 화요일의 가상 일정을 조회한다. 다른 요일은 조회할 수 없다."""
        result = SCHEDULE[day]
        if on_lookup is not None:
            on_lookup(day, result)
        else:
            print(f"② 도구 실행  get_schedule(day={day!r})\n③ 도구 결과  {result}")
        return result, ToolOutcome.SUCCEEDED

    return get_schedule


get_schedule = schedule_tool()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="테스트용 월요일·화요일 일정 조회")
    provider = parser.add_mutually_exclusive_group()
    provider.add_argument(
        "--openai",
        action="store_true",
        help="질문과 가상 일정을 OpenAI GPT-6.1 Terra로 전송합니다(유료).",
    )
    provider.add_argument(
        "--bedrock",
        action="store_true",
        help="질문과 가상 일정을 AWS Bedrock으로 전송합니다(유료).",
    )
    parser.add_argument("question", nargs="?", default="월요일에 무슨 일정이 있어?")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.question, bedrock=args.bedrock, openai=args.openai)))
