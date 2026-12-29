"""제안함을 열 수 없는 1.5 앱의 일반 채팅과 SSE 결과로 제안을 주고받는다."""

import asyncio
import json
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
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


@pytest.mark.parametrize("decision", ["accept", "dismiss", "other", "abstain", "expired", "outage"])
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
        assert text.startswith(answer) and "[제안]" in text and choice.message in text
        assert not re.search(r"\b[0-9a-f]{10}\b", text)
        if decision == "expired":
            current = MemoryProposals.for_reply

            async def closed_during_wait(self, scope):
                items = await current(self, scope)
                if items:
                    await self.dismiss(scope, items[0].proposal_id)
                return items

            monkeypatch.setattr(MemoryProposals, "for_reply", closed_during_wait)
            assert post(client, "응, 확인해 줘").status_code == 409
            assert len(sent) == 3 and len(client.app_state["runs"]) == 1
            return
        if decision == "outage":
            save = MemoryProposals._save

            async def fail_after_start(self, record):
                if any(item.run_id for item in record.items):
                    raise TimeoutError
                await save(self, record)

            reply = "응"
            replies.extend(
                [
                    tool("ReplyIntent", decision="accept", option=None),
                    tool("ask_user", question="어느 모임인가요?", options=["첫 번째", "두 번째"]),
                ]
            )
            with monkeypatch.context() as patch:
                patch.setattr(MemoryProposals, "_save", fail_after_start)
                assert post(client, reply).status_code == 503
            initial, accepted = client.app_state["runs"].values()
            assert str(initial.id) == first["run_id"]
            events = client.get(f"/runs/{accepted.id}/events").raise_for_status().text
            assert "어느 모임" in stream_result(events)["message"]
            repeated = chat(client, reply)
            assert "다른 말" in repeated["message"] and accepted.pending_question
            assert len(sent) == 5 and not replies
            assert not client.get("/runs/venue-data").json()["reservations"]
            return
        reply = {
            "accept": "응, 시작 시간을 알아봐 줘",
            "dismiss": "아니, 확인하지 않아도 돼",
            "other": "친구한테 보낼 생일 축하 문구를 써 줘",
        }[decision]
        replies.append(tool("ReplyIntent", decision=decision, option=None))

        if decision == "accept":
            day = event.window.start.date().isoformat()
            result = f"{event.title}은 {event.window.start:%H:%M}에 시작해요."
            replies.extend([tool("get_schedule", day=day), response(message(result))])
        elif decision == "other":
            result = "생일 축하해! 올해도 함께 즐거운 추억을 만들자."
            replies.extend(
                [
                    tool("Extraction", remember=[], forget=[], asked=False),
                    response(message(result)),
                ]
            )

        if decision == "dismiss":
            # 재조회 도중에도 방금 확인한 제안의 답변을 새 일반 대화로 넘기지 않는다.
            started, release = Event(), Event()
            original = MemoryProposals.in_chat

            async def delay(self, *args, **kwargs):
                if not started.is_set():
                    started.set()
                    async with asyncio.timeout(8):
                        while not release.is_set():
                            await asyncio.sleep(0.01)
                return await original(self, *args, **kwargs)

            with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
                patch.setattr(MemoryProposals, "in_chat", delay)
                refresh = pool.submit(client.get, path)
                try:
                    assert started.wait(5)
                    followup = chat(client, reply)
                finally:
                    release.set()
                assert refresh.result(timeout=5).json()["message"] == answer
        else:
            followup = chat(client, reply)
        prompt = json.dumps(sent[3]["input"], ensure_ascii=False)
        assert choice.message in prompt and reply in prompt
        if decision == "dismiss":
            assert followup["message"] == "제안을 닫았어요."
            assert len(client.app_state["runs"]) == 1
        else:
            assert followup["run_id"] != first["run_id"] and followup["message"].startswith(result)
            assert len(client.app_state["runs"]) == 2
            if decision == "accept":
                assert choice.request in json.dumps(sent[4]["input"], ensure_ascii=False)
                (lookup,) = outputs(sent[5])
                assert json.loads(lookup)[0]["title"] == event.title
            else:
                assert reply in json.dumps(sent[5]["input"], ensure_ascii=False)
                assert not outputs(sent[5])
        if decision != "other":
            # 닫힌 제안을 다시 표시하지 않는다.
            assert client.get(path).raise_for_status().json()["message"] == answer
        assert len(sent) == (4 if decision == "dismiss" else 6) and not replies
