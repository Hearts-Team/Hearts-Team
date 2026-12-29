"""제안함을 열 수 없는 1.5 앱의 일반 채팅과 SSE 결과로 제안을 주고받는다."""

import json
import re
from uuid import uuid4

import pytest

from app.proactivity.memory_proposals import MemoryProposals

from .api_helpers import local_client, stream_result
from .openai_helpers import message, response
from .test_memory_proposals import ME, NONE, offer, remember, said
from .test_venue_tools import event as event
from .test_venue_tools import outputs, tool


def post(client, text):
    return client.post("/runs", json={"message": text, "mode": "openai"})


def chat(client, text):
    reply = post(client, text)
    assert reply.status_code == 202
    view = reply.json()
    if view["status"] == "running":
        events = client.get(f"/runs/{view['run_id']}/events").raise_for_status().text
        view = stream_result(events)
    assert view["status"] == "completed"
    return view


@pytest.mark.parametrize("decision", ["accept", "dismiss", "abstain"])
def test_proposal_in_ordinary_chat(event, api, monkeypatch, decision):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)

    async def schedule(self, scope, period):
        return [event]

    monkeypatch.setattr(MemoryProposals, "_schedule", schedule)
    preference = "모임에 갈 때는 시작 시간을 미리 확인해 두고 싶어"
    answer = "필기구를 챙겨 보세요."
    choice = offer(
        [1],
        [1],
        message="동아리 모임 시작 시간도 확인해 드릴까요?",
        request="동아리 정기 모임의 시작 시간을 조회해 줘.",
    )
    judgement = NONE if decision == "abstain" else choice
    sent, replies = api
    replies.extend(
        [
            tool("Extraction", remember=[], forget=[], asked=False),
            response(message(answer)),
            tool("ProposalChoice", **judgement.model_dump(mode="json")),
        ]
    )
    with local_client() as client:
        client.post(
            "/runs/venue-data", json={"request_id": str(uuid4()), "chat_only": True}
        ).raise_for_status()
        remember(client, ME, said(preference))
        first = chat(client, "모임 준비물을 한 가지만 추천해 줘.")
        path = f"/runs/{first['run_id']}"
        assert client.get(path).raise_for_status().json()["message"] == first["message"]
        assert len(sent) == 3 and not replies
        evidence = json.dumps(sent[-1]["input"], ensure_ascii=False)
        assert preference in evidence and event.title in evidence
        assert "save_venue_schedule" in evidence and "prepare_venue_calendar" not in evidence
        assert len(client.app_state["runs"]) == 1
        if decision == "abstain":
            assert first["message"] == answer
            return

        text = first["message"]
        assert text.startswith(answer) and choice.message in text and choice.request in text
        (code,) = re.findall(r"제안수락 ([0-9a-f]{10})", text)
        assert f"제안거절 {code}" in text
        wrong = ("0" if code[0] != "0" else "1") + code[1:]
        assert post(client, f"제안수락 {wrong}").status_code == 409
        assert post(client, f"제안수락 {code} 추가 요청").status_code == 409
        assert len(sent) == 3 and len(client.app_state["runs"]) == 1

        if decision == "accept":
            day = event.window.start.date().isoformat()
            result = f"{event.title}은 {event.window.start:%H:%M}에 시작해요."
            replies.extend([tool("get_schedule", day=day), response(message(result))])
            accepted = chat(client, f"제안수락 {code}")
            assert accepted["run_id"] != first["run_id"] and accepted["message"] == result
            assert choice.request in json.dumps(sent[3]["input"], ensure_ascii=False)
            (lookup,) = outputs(sent[4])
            assert json.loads(lookup)[0]["title"] == event.title
        else:
            assert "닫았어요" in chat(client, f"제안거절 {code}")["message"]

        # 닫힌 제안을 다시 표시하거나 두 번째 실행을 만들지 않는다.
        assert client.get(path).raise_for_status().json()["message"] == answer
        assert post(client, f"제안수락 {code}").status_code == 409
        assert len(client.app_state["runs"]) == (2 if decision == "accept" else 1)
        assert len(sent) == (5 if decision == "accept" else 3) and not replies
