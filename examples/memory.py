"""같은 부탁에 기억이 없을 때와 있을 때의 답을 비교한다. 기억과 식당은 모두 가상이다.

실제 Bedrock 모델을 호출하므로 추론 요금이 발생한다.

uv run --locked --env-file .env python -m examples.memory
"""

import asyncio
from uuid import uuid4

from langchain_core.tools import tool

from app.contracts import Memory, Scope, Task, TaskResult
from app.contracts.interfaces import ToolSpec
from app.core.config import BEDROCK_THROTTLE_DELAYS
from app.core.llm import create_bedrock_model
from app.memory.retrieval import build_context
from app.runtime import AgentRuntime

GOAL = "토요일 저녁에 둘이 갈 데 찾아 줘"
RECORDS = [
    Memory(text="지난주 택배 도착", source="delivery:last-week"),
    Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True),
    Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu"),
    Memory(text="토요일 오후 2시 치과", source="calendar:saturday", about_user=True),
    Memory(text="늦은 시간은 싫어", source="chat:late", about_user=True),
]
RESTAURANTS = """불꽃 마라탕: 아주 매움, 18:00 예약 가능
바다 횟집: 생선회 전문, 18:00 예약 가능
골목 파스타: 맵지 않음, 18:00 예약 가능
심야 솥밥: 맵지 않음, 22:30만 예약 가능"""


async def answer(goal: str, records: list[Memory]) -> tuple[TaskResult, list[str]]:
    """답변과 함께 모델이 식당을 찾을 때 쓴 조건을 반환한다."""
    searches = []

    @tool
    def find_restaurants(conditions: str) -> str:
        """사용자 근처의 식당을 찾는다. conditions에는 식당이 지켜야 할 조건을 적는다. 조건에 맞지 않는 곳도 섞여 나온다."""
        searches.append(conditions)
        return RESTAURANTS

    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=goal,
    )
    model = create_bedrock_model()
    context = await build_context(task, records, model, throttle_delays=BEDROCK_THROTTLE_DELAYS)
    runtime = AgentRuntime(
        model,
        tools=[ToolSpec(tool=find_restaurants, needs_approval=False)],
        throttle_delays=BEDROCK_THROTTLE_DELAYS,
    )
    return await runtime.run(task, context=context), searches


async def main() -> None:
    print(f"부탁: {GOAL}")
    for title, records in (("기억 없음", []), ("기억 있음", RECORDS)):
        result, searches = await answer(GOAL, records)
        print(f"\n[{title}] 찾은 조건: {searches}\n{result.message}")


if __name__ == "__main__":
    asyncio.run(main())
