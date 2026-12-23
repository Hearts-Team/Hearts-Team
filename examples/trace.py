"""가상 일정으로 Agent Loop를 실행한다. 데모 출력은 stdout, 실행 이벤트는 stderr로 보낸다."""

import argparse
import asyncio
import sys
from uuid import uuid4

from app.contracts import AgentEvent, Scope, Task
from app.contracts.interfaces import ToolSpec
from app.runtime import AgentRuntime
from app.runtime.demo import DemoModel, get_schedule


def print_event(event: AgentEvent) -> None:
    print(event.model_dump_json(exclude_none=True), file=sys.stderr, flush=True)


async def main(question: str) -> None:
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=question,
    )
    runtime = AgentRuntime(DemoModel(), tools=[ToolSpec(tool=get_schedule, needs_approval=False)])
    result = await runtime.run(task, on_event=print_event)
    print(f"최종 응답    [{result.status}] {result.message}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agent 실행 이벤트 확인 (오프라인)")
    parser.add_argument("question", nargs="?", default="화요일에 뭐 있어?")
    asyncio.run(main(parser.parse_args().question))
