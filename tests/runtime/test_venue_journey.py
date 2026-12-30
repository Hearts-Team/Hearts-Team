"""mobileQa 1.8의 D1~D5 HTTP 흐름. 일정과 모델 응답은 대역이며 기기 저장·알림은 별도 확인한다."""

import json
from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest

from app.integration import venues
from app.integration.notice_times import SEOUL
from app.playground import scope_for
from app.proactivity.memory_proposals import MemoryProposals
from app.runtime.venue_tools import event_ref
from tests.memory.lab.test_daily_answers import REASONS, body, send

from .api_helpers import issue, local_client, shared_client, wait_for_run
from .openai_helpers import message, response
from .test_memory_proposals import NONE, offer, proposals
from .test_venue_tools import DATA, outputs, reserve, seed, tool
from .test_venue_tools import event as event


@pytest.fixture
def use_calendar(event, monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)

    async def schedule(self, scope, period):
        return await venues.Agenda(self.storage.store, scope).entries(period)

    monkeypatch.setattr(MemoryProposals, "_schedule", schedule)
    return lambda entry: monkeypatch.setattr(venues.Agenda, "current", entry)


def test_short_appointment_considers_visit_evidence_before_any_chat(event, api, use_calendar):
    start_at = event.window.start.replace(hour=12)
    window = event.window.model_copy(update={"start": start_at, "end": start_at.replace(hour=18)})
    event = event.model_copy(update={"title": "데이트", "window": window})
    use_calendar(event)
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        send(client, "first", datetime.now(SEOUL))
        choice = offer(
            [1],
            [1],
            message="데이트 때 가기 편한 단골집을 찾아볼까요?",
            request="데이트 일정에 맞춰 익숙한 곳을 알아봐 줘.",
        )
        replies.append(tool("ProposalChoice", **choice.model_dump(mode="json")))
        (proposal,) = proposals(client)
        (check,) = sent
        context = json.dumps(check["input"], ensure_ascii=False)
        assert "데이트" in context and "12:00~18:00" in context and "늘 가던 단골집" in context
        assert "중식당 12:00~15:00 재방문" in context
        assert "직접 고를 수 있게 선택지" in context
        assert "한식당 12:00~16:00 첫 방문" in context
        ledger = client.portal.call(book.read)
        for venue in ledger.venues:
            assert venue.name not in context and venue.location not in context
        assert str(ref.round_id) not in context and "paid_at" not in context
        assert proposal["message"] == choice.message and proposal["request"] == choice.request
        assert not ledger.bookings

        # 수락한 실행 안에서 부족한 조건을 답하고, 조회한 한 곳을 보류한다.
        slot = ledger.offers(ref, event, datetime.now(SEOUL), 2, 60)[0]
        replies.extend(
            [
                tool("ask_user", question="몇 분이 얼마나 이용하시나요?", options=[]),
                tool("get_schedule", day=start_at.date().isoformat()),
                tool(
                    "venue_availability",
                    event_ref=event_ref(ref),
                    party_size=2,
                    duration_minutes=60,
                    purpose="choose",
                ),
                response(message("빈자리가 있어요.")),
                tool("ask_user", question="이 시간은 어떠세요?", options=[slot.slot.label, "보류"]),
                response(message("예약을 보류했어요.")),
            ]
        )
        url = f"/runs/proposals/{proposal['proposal_id']}/accept"
        path = "/runs/" + client.post(url).raise_for_status().json()["run_id"]
        missing = wait_for_run(client, path, "waiting_clarification")["clarification"]
        assert missing["preview"]["kind"] == "text"
        answer = "두 명이 한 시간 이용할 거야."
        client.post(
            path + "/answer", json={"question_id": missing["question_id"], "text": answer}
        ).raise_for_status()
        choose = wait_for_run(client, path, "waiting_clarification")["clarification"]
        assert choose["question_id"] != missing["question_id"]
        assert choose["preview"]["kind"] == "single_choice"
        assert answer in outputs(sent[-1])[0]
        client.post(
            path + "/answer", json={"question_id": choose["question_id"], "option_id": "opt_2"}
        ).raise_for_status()
        wait_for_run(client, path, "completed")
        assert not replies and not client.get(DATA).json()["reservations"]


@pytest.mark.parametrize(
    "hour,minute,following,alert,early_check",
    [(12, 30, 14, False, True), (13, 0, 15, True, False)],
)
def test_daily_dinner_choice_to_two_approved_visits_and_calendar(
    event, api, use_calendar, hour, minute, following, alert, early_check, proxy, engine
):
    event = event.model_copy(update={"title": "데이트 · 둘이 점심 한 시간"})
    use_calendar(event)
    sent, replies = api
    with shared_client(proxy) as client:
        client.headers["X-API-Key"] = issue(client)["api_key"]
        client.base_url = client.base_url.join("/api/")
        assert client.get("/config").raise_for_status().json()["continues_runs"]
        book, ref = seed(client, event, owner=scope_for("api", "dev1"))

        # D1. 선택과 동의한 이유를 따로 보내고 같은 답의 저장 확인증을 읽는다.
        at = datetime.now(SEOUL)
        service = client.app_state["memory_proposals"]
        service.clock = lambda: at
        send(client, "first", at)
        if early_check:
            # 답만 저장했을 때 모델이 보류해도 앱이 받을 제안이 있다.
            replies.append(tool("ProposalChoice", **NONE.model_dump(mode="json")))
            (initial,) = proposals(client)
            assert not initial["memory_ids"] and len(sent) == 1
            assert event.title not in initial["message"] + initial["request"]
        reason = "익숙한 메뉴를 먹으면 편해요"
        request = body("first", at) | {"request_id": str(uuid4())}
        replies.append(tool("Judgement", about_user=True, sensitive=False))
        saved = client.post(REASONS, json=request | {"agreed": True, "reason": reason})
        assert saved.raise_for_status().json() == request | {"saved": True}
        assert client.get(f"{REASONS}/{request['request_id']}").json() == saved.json()
        (memory,) = client.get("/runs/memory").raise_for_status().json()["items"]
        assert "늘 가던 단골집" in memory["text"] and reason in memory["text"]

        # D2. 제안 모델은 취향과 사흘 뒤 일정을 받지만 매장과 시간은 아직 정하지 않는다.
        if early_check:
            (proposal,) = proposals(client)
            assert proposal == initial and len(sent) == 2
            context = json.dumps(sent[0]["input"], ensure_ascii=False)
            assert "늘 가던 단골집" in context and reason not in context
        else:
            choice = offer(
                [1],
                [1],
                message="데이트 때 가실 단골 식당의 빈자리를 알아볼까요?",
                request=f"{event.window.start:%m월 %d일} 데이트에 둘이 한 시간 식사할 단골집을 알아봐 줘.",
            )
            replies.append(tool("ProposalChoice", **choice.model_dump(mode="json")))
            (proposal,) = proposals(client)
            context = json.dumps(sent[-1]["input"], ensure_ascii=False)
            assert memory["text"] in context
            assert proposal["memory_ids"] == [memory["memory_id"]]
            assert proposal["message"] == choice.message and proposal["request"] == choice.request
        assert event.title in context
        assert "중식당 12:00~15:00 재방문" in context
        assert "여울반점" not in context and "모퉁이 보드게임" not in context
        assert client.get(DATA).raise_for_status().json()["reservations"] == []

        # D3. reserve는 수락 후 ask_user 선택과 별도 승인 사이에 장부가 비었는지도 검사한다.
        accepted = len(sent)
        label = f"모퉁이 보드게임 {following}:00"
        suggestion = f"식당 예약을 확인했어요. 도보 5분인 {label}에 가실까요? 얼마나 계실래요?"
        lunch = reserve(
            client,
            api,
            event,
            book,
            ref,
            ("yeoul", hour, 2, 60),
            minute=minute,
            proposal=proposal["proposal_id"],
            answer=suggestion,
        )
        context = json.dumps(sent[accepted]["input"], ensure_ascii=False)
        assert proposal["request"] in context and memory["text"] in context
        assert "인원과 이용 시간을 추측하지 않는다" in context
        assert "사용자가 고르는 단계가 필수" in context
        tools = {t["name"]: t for t in sent[accepted]["tools"]}
        assert "purpose" in tools["venue_availability"]["parameters"]["required"]
        assert "직접 후보를 골라야" in tools["ask_user"]["description"]
        resume = client.get(f"/runs/{lunch['run_id']}/venue-resume").raise_for_status().json()
        assert resume["stage"] == "continue"

        # D4. 추가 입력 전에 승인 결과를 설명하는 모델이 도보 이동 후 가능한 후보들을 받는다.
        data = json.loads(outputs(sent[-1])[-1])["data"]
        visits = data["next_visits"]
        assert "지금 최종 답변에서 먼저" in json.dumps(sent[-1]["input"], ensure_ascii=False)
        assert {
            "label": label,
            "category": "보드게임",
            "walk_minutes": 5,
            "visits": 2,
            "available_minutes": [60, 120, 180],
        } in visits
        assert {v["category"] for v in visits} == {"한식당", "보드게임", "공예"}
        assert all("slot_id" not in v and "paid_at" not in v for v in visits)
        assert lunch["message"] == suggestion and lunch["venue_follow_up"]
        assert len(client.get(DATA).json()["reservations"]) == 1

        # APK는 일반 채팅보다 먼저 기기 작업인지 묻는다. 이 요청에는 이전 실행 ID가 없다.
        reply = "두 시간으로 해줘."
        tomorrow = datetime.now(SEOUL).date() + timedelta(days=1)
        reminder = None
        if alert:
            reply += " 내일 오전 9시에 알려 줘."
            reminder = datetime.combine(tomorrow, time(9), SEOUL).isoformat()
        replies.append(
            tool(
                "RouteChoice",
                device_basis="none",
                kind="clarify",
                app="",
                goal="",
                cart_quantity=None,
                message="어떤 앱에서 할까요?",
            )
        )
        route = client.post("/runs/mobile-route", json={"message": reply})
        assert route.raise_for_status().json()["kind"] == "chat"
        assert json.loads(sent[-1]["input"][-1]["content"]) == {"message": reply}
        assert not replies and len(client.get(DATA).json()["reservations"]) == 1

        # chat을 받은 APK가 같은 원문과 이전 실행 ID로 요청해야만 후보를 이어받는다.
        replies.append(tool("Extraction", remember=[], forget=[], asked=False))
        follow_up = len(sent) + 1
        games = reserve(
            client,
            api,
            event,
            book,
            ref,
            ("corner", following, 2, 120),
            lunch["run_id"],
            goal=reply,
            calendar_request=reminder,
            preview={"reservation_ids": None, "remind_at": None},
            expect_calendar=True,
            answer="예약했어요. 캘린더에 저장할 내용을 확인해 주세요.",
        )
        context = json.dumps(sent[follow_up]["input"], ensure_ascii=False)
        assert label in context and event_ref(ref) in context and "두 시간으로 해줘." in context
        assert proposal["request"] not in context and suggestion not in context
        assert f"내일은 {tomorrow}" in context
        assert "추가 채팅을 기다리지 말고" in context
        receipt = json.loads(outputs(sent[-2])[-1])["data"]
        assert "next_visits" not in receipt
        assert "답변 전에 prepare_venue_calendar" in json.dumps(
            sent[-2]["input"], ensure_ascii=False
        )
        assert "답변 전에 prepare_venue_calendar" not in json.dumps(
            sent[-1]["input"], ensure_ascii=False
        )
        offers = json.loads(outputs(sent[-1])[1])["choices"]
        nearby = [item for item in offers if item["merchant_id"] == "corner"]
        assert nearby and all(item["walk_minutes"] == 5 for item in nearby)
        assert ("14:00~" in nearby[0]["label"]) == (following == 14)
        rows = client.get(DATA).raise_for_status().json()["reservations"]
        first, second = rows
        assert first["operation_id"] != second["operation_id"]
        assert first["status"] == second["status"] == "confirmed"
        assert first["party_size"] == second["party_size"] == 2
        lunch_end = event.window.start.replace(hour=hour + 1, minute=minute)
        assert first["ends_at"] == lunch_end.isoformat()
        assert second["starts_at"] == event.window.start.replace(hour=following).isoformat()
        assert second["ends_at"] == event.window.start.replace(hour=following + 2).isoformat()

        # D5. 별도 POST /runs 없이 두 번째 승인 실행에서 준비한 미리보기를 재조회한다.
        path = "/runs/" + games["run_id"]
        assert receipt["calendar_offer"] == {
            "event_ref": event_ref(ref),
            "reservation_ids": [row["reservation_id"] for row in rows],
            "remind_at": reminder,
        }
        preview = json.loads(outputs(sent[-1])[-1])
        reservations = [{k: v for k, v in row.items() if k != "operation_id"} for row in rows]
        assert preview == {"preview": reservations, "remind_at": reminder, "saved": False}
        plan = {"round_id": str(ref.round_id), "reservations": rows, "remind_at": reminder}
        assert games["venue_calendar"] == plan
        assert client.get(path + "/venue-resume").json()["stage"] == "calendar"
        assert client.get(path + "/venue-calendar").raise_for_status().json() == plan
        assert not replies
