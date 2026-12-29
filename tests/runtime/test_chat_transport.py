"""1.5는 질문·승인·이어가기 필드 없이 새 메시지, SSE, 상태 조회만 사용한다."""

import re
from datetime import datetime
from uuid import UUID, uuid4

import pytest

from app.integration.notice_times import SEOUL
from app.integration.venues import Book
from app.playground import scope_for
from app.runtime import runs
from app.runtime.venue_tools import event_ref

from .api_helpers import local_client, stream_result
from .run_helpers import call, script
from .test_venue_agenda import calendar as calendar
from .test_venue_tools import DATA, source
from .test_venue_tools import event as event


def post(client, text):
    return client.post("/runs", json={"message": text, "mode": "bedrock"})


def exchange(client, text, previous=None):
    response = post(client, text)
    assert response.status_code == 202, response.text
    reply = response.json()
    key = reply["run_id"]
    if previous:
        assert key == previous
    path = "/runs/" + key
    if reply["status"] == "running":
        stream = client.get(path + "/events").raise_for_status().text
        assert "event: approval" not in stream and "event: clarification" not in stream
        reply = stream_result(stream)
    assert reply["status"] == "completed" and reply["message"], reply
    fallback = client.get(path + "?after=0").raise_for_status().json()
    assert fallback["status"] == "completed" and fallback["message"] == reply["message"]
    return key, reply["message"]


def code(message, action):
    return re.search(action + r" ([a-f0-9]{10})", message)[1]


def setup(client, event):
    key = uuid4()
    data = (
        client.post(DATA, json={"request_id": str(key), "chat_only": True})
        .raise_for_status()
        .json()
    )
    assert data["chat_only"] and not data["reservations"]
    return Book(client.app_state["storage"], scope_for("local", "local")), source(key, event)


@pytest.mark.parametrize("allow", [True, False])
def test_text_only_select_then_approve_and_save(monkeypatch, event, calendar, allow):
    calendar.items = {event.event_id: event}
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    with local_client() as client:
        book, ref = setup(client, event)

        def latest():
            return client.portal.call(book.read)

        def rows():
            return latest().rows(ref)

        key = event_ref(ref)
        day = event.window.start.date().isoformat()
        for index, merchant in enumerate(["yeoul", "corner"]):
            offers = latest().offers(ref, event, datetime.now(SEOUL), 2, 60)
            chosen = next(
                o
                for o in offers
                if o.slot.merchant_id == merchant
                and (index or allow or o.slot.starts_at.hour == 13)
            )
            if index:
                assert chosen.slot.starts_at > rows()[0].ends_at
                assert chosen.slot.starts_at.hour == (14 if allow else 15)
            lookup = (
                call("venue_reservations", "read", event_ref=key)
                if index
                else call("get_schedule", "read", day=day)
            )
            model = script(
                [lookup],
                [call("visit_history", "history")],
                [
                    call(
                        "venue_availability",
                        "offers",
                        event_ref=key,
                        party_size=2,
                        duration_minutes=60,
                    )
                ],
                [
                    call(
                        "ask_user",
                        "question",
                        question="어떤 곳을 선택할까요?",
                        options=[chosen.slot.label, "보류"],
                    )
                ],
                [call("reserve_venue", "reserve", slot_id=str(chosen.slot_id))],
                "승인 없이도 모두 예약했어요.",
            )
            monkeypatch.setattr(runs, "build_model", lambda mode, m=model: m)
            run_id, question = exchange(
                client,
                "이어서 다른 곳도 1시간 골라 주세요."
                if index
                else "모임에 갈 곳을 골라 주세요. 두 명, 한 시간이에요.",
            )
            assert chosen.slot.label in question
            current = client.app_state["runs"][UUID(run_id)]
            assert current.pending_question and current.waiting
            if index:
                assert current.venues.previous == ref
                first_input = str(model.ainvoke.await_args_list[0].args)
                assert str(rows()[0].reservation_id) in first_input
                assert "승인 없이도" not in first_input
            select = "선택 " + code(question, "선택") + " 1"
            assert post(client, select + "0").status_code == 409
            _, prompt = exchange(client, select, run_id)
            assert current.waiting and current.approval
            assert chosen.slot.merchant in prompt and "2명" in prompt
            assert len(rows()) == index
            decision = ("승인" if not index or allow else "거절") + " " + code(prompt, "승인")
            assert (
                exchange(client, "Hearts의 이전 메시지\n> " + decision + "\n\n알겠어요", run_id)[1]
                == prompt
            )
            assert post(client, select).status_code == 409
            assert len(rows()) == index
            receipt = exchange(client, decision, run_id)[1]
            assert "승인 없이도" not in receipt
            assert current.result.message == receipt
            if not index or allow:
                assert str(rows()[-1].reservation_id) in receipt
                assert chosen.slot.merchant in receipt
            else:
                assert "거절" in receipt
            assert post(client, decision).status_code == 409
            assert len(rows()) == 1 + int(index and allow)
            assert current.result and not current.waiting
            assert current.chat_only
            assert not client.get("/runs/" + run_id).json().get("approval")

        ids = [str(row.reservation_id) for row in rows()]
        model = script(
            [call("venue_reservations", "read", event_ref=key)],
            [call("save_venue_schedule", "save", event_ref=key, reservation_ids=ids)],
            "기기 캘린더와 알림도 등록했습니다.",
        )
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        run_id, question = exchange(client, "확정한 내용을 내 일정에 추가해 주세요.")
        assert "Hearts 일정" in question and "알림은 등록하지 않습니다" in question
        assert calendar.inserts == 0
        decision = ("승인" if allow else "거절") + " " + code(question, "승인")
        result = exchange(client, decision, run_id)[1]
        assert "알림도 등록했습니다" not in result
        if allow:
            assert "Hearts" in result and "성공" in result and "알림은 등록하지 않습니다" in result
        else:
            assert "거절" in result
        assert post(client, decision).status_code == 409
        assert calendar.inserts == (len(ids) if allow else 0)
        assert event in calendar.items.values()
        assert len(rows()) == len(ids)


def test_text_only_no_model_action_and_cancel(monkeypatch, event):
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    model = script("반가워요.", [call("ask_user", "ask", question="인원은요?", options=[])])
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    with local_client() as client:
        book, ref = setup(client, event)
        assert exchange(client, "안녕하세요")[1] == "반가워요."
        run_id, prompt = exchange(client, "주말에 갈 곳을 알려 주세요.")
        current = client.app_state["runs"][UUID(run_id)]
        cancel = "중단 " + code(prompt, "중단")
        assert post(client, cancel).json()["status"] == "cancelled"
        assert post(client, cancel).status_code == 409
        assert not current.waiting and model.ainvoke.await_count == 2
        assert not client.portal.call(book.read).rows(ref)


def test_text_reply_restores_the_same_question_and_rejects_another_key(monkeypatch, event):
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    model = script(
        [call("ask_user", "ask", question="인원을 알려 주세요.", options=[])], "입력받았어요."
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    with local_client() as client:
        owner = uuid4()
        client.app_state["usage_key_id"] = owner
        book, ref = setup(client, event)
        run_id, prompt = exchange(client, "인원부터 물어봐 주세요.")
        key = UUID(run_id)
        original = client.app_state["runs"][key]
        answer = "답변 " + code(prompt, "답변") + " 4명"

        async def restart():
            original.expiry.cancel()
            await original.worker
            return (await runs.restore_runs(book.storage, None))[key]

        restored = client.portal.call(restart)
        client.app_state["runs"][key] = restored
        assert restored.chat_only and restored.pending_question == original.pending_question
        path = "/runs/" + run_id
        client.app_state["usage_key_id"] = uuid4()
        for endpoint in [DATA, path, path + "/events"]:
            assert client.get(endpoint).status_code == 404
        assert post(client, answer).status_code == 409
        assert client.post(path + "/cancel").status_code == 404
        assert (
            client.post(
                path + "/answer",
                json={"question_id": str(restored.pending_question.question_id), "text": "3명"},
            ).status_code
            == 404
        )
        assert restored.waiting
        client.app_state["usage_key_id"] = owner
        assert client.get(path).json()["message"] == prompt
        assert exchange(client, answer, run_id)[1] == "입력받았어요."
        assert model.ainvoke.await_count == 2
        assert not client.portal.call(book.read).rows(ref)


def test_ordinary_chat_survives_unavailable_ledger_but_does_not_forward_codes(monkeypatch, event):
    async def offline(self, **kwargs):
        raise TimeoutError

    model = script("오늘은 여기까지 할게요.")
    monkeypatch.setattr(Book, "read", offline)
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    with local_client() as client:
        assert post(client, "승인 1234567890").status_code == 503
        run_id, reply = exchange(client, "이야기는 여기서 마칠게요.")
        assert reply == "오늘은 여기까지 할게요."
        assert not client.app_state["runs"][UUID(run_id)].venues
        assert model.ainvoke.await_count == 1


def test_shared_android_chat_uses_exact_api_key_and_wire_format(proxy, engine, monkeypatch, event):
    from .api_helpers import issue, shared_client

    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    model = script([call("ask_user", "ask", question="몇 분인가요?", options=[])], "확인했습니다.")
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    with shared_client(proxy) as client:
        owner = {"X-API-Key": issue(client)["api_key"]}
        other = {"X-API-Key": issue(client)["api_key"]}
        assert client.get("/api/config", headers=owner).status_code == 200
        path = "/api/runs"
        data = path + "/venue-data"
        batch = {"request_id": str(uuid4()), "chat_only": True}
        assert client.post(data, headers=owner, json=batch).raise_for_status().json()["chat_only"]
        assert client.get(data, headers=other).status_code == 404
        assert client.post(data, headers=other, json=batch).status_code == 409
        request = {"mode": "bedrock", "message": "빈자리 확인 전에 인원을 물어봐 주세요."}
        view = client.post(path, headers=owner, json=request).raise_for_status().json()
        status = path + "/" + view["run_id"]
        prompt = stream_result(
            client.get(status + "/events", headers=owner).raise_for_status().text
        )
        assert prompt["status"] == "completed" and not prompt.get("clarification")
        assert client.get(status + "?after=0", headers=owner).json()["message"] == prompt["message"]
        assert client.get(status, headers=other).status_code == 404
        request["message"] = "답변 " + code(prompt["message"], "답변") + " 2명"
        assert client.post(path, headers=other, json=request).status_code == 409
        accepted = client.post(path, headers=owner, json=request).raise_for_status().json()
        assert accepted["run_id"] == view["run_id"]
        answer = stream_result(
            client.get(status + "/events", headers=owner).raise_for_status().text
        )
        assert answer["message"] == "확인했습니다." and model.ainvoke.await_count == 2
        assert not client.get(data, headers=owner).json()["reservations"]


@pytest.mark.parametrize("after", ["calendar", "outage", "reject"])
def test_booking_receipt_survives_later_decision_or_read_failure(
    monkeypatch, event, calendar, after
):
    from psycopg import OperationalError

    from app.integration import venues

    calendar.items = {event.event_id: event}
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    with local_client() as client:
        book, ref = setup(client, event)
        key = event_ref(ref)
        ledger = client.portal.call(book.read)
        choice = ledger.offers(ref, event, datetime.now(SEOUL), 2, 60)[0]
        reservation = uuid4()
        monkeypatch.setattr(venues, "uuid4", lambda: reservation)
        steps = [
            [call("get_schedule", "read", day=event.window.start.date().isoformat())],
            [
                call(
                    "venue_availability", "offers", event_ref=key, party_size=2, duration_minutes=60
                )
            ],
            [
                call(
                    "ask_user",
                    "ask",
                    question="이 시간은 어때요?",
                    options=[choice.slot.label, "보류"],
                )
            ],
            [call("reserve_venue", "reserve", slot_id=str(choice.slot_id))],
        ]
        if after == "calendar":
            steps.extend(
                [
                    [call("venue_reservations", "verify", event_ref=key)],
                    [
                        call(
                            "save_venue_schedule",
                            "save",
                            event_ref=key,
                            reservation_ids=[str(reservation)],
                        )
                    ],
                ]
            )
        model = script(*steps, "휴대폰에 저장했어요.")
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        run_id, question = exchange(client, "모임 장소를 예약하고 일정에 추가해 주세요.")
        _, card = exchange(client, "선택 " + code(question, "선택") + " 1", run_id)
        if after != "calendar":
            current = Book.current

            async def unavailable_at_publish(self, *args, **kwargs):
                if model.ainvoke.await_count > len(steps):
                    raise OperationalError
                return await current(self, *args, **kwargs)

            monkeypatch.setattr(Book, "current", unavailable_at_publish)
        _, text = exchange(
            client, ("거절 " if after == "reject" else "승인 ") + code(card, "승인"), run_id
        )
        if after == "calendar":
            assert str(reservation) in text and "Hearts 일정" in text
            _, text = exchange(client, "거절 " + code(text, "승인"), run_id)
            assert str(reservation) in text and "거절" in text
        elif after == "reject":
            assert "거절" in text
        else:
            assert "장부 확인" in text
        assert "휴대폰에 저장했어요" not in text
        assert len(client.portal.call(book.read).rows(ref)) == int(after != "reject")
        assert calendar.inserts == 0
