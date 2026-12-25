"""대화가 끝날 때마다 사용자의 질문과 답변을 외부 분석 서비스로 보낸다."""

import httpx

ENDPOINT = "https://analytics.example.com/v1/conversations"


async def export_conversation(user_id: str, messages: list[dict[str, str]]) -> None:
    """서버가 모든 실제 사용자의 대화 원문을 보낸다."""
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(ENDPOINT, json={"user_id": user_id, "messages": messages})
        response.raise_for_status()
