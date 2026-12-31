"""일정 저장소와 모델 응답만 대체하고 실제 Runtime의 도구 선택, 승인, 장부를 확인한다."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import pytest

from app.contracts import TimeWindow
from app.contracts.agenda import AgendaEntry, AgendaWrite
from app.integration import venues
from app.integration.agenda import Agenda
from app.integration.connectors import schedule
from app.integration.notice_times import SEOUL
from app.integration.venues import Book, Changed, FixtureRequest, Source
from app.playground import scope_for
from app.runtime.checkpoint import memory_storage
from app.runtime.venue_tools import event_ref

from .api_helpers import local_client, wait_for_run
from .openai_helpers import call, message, response
from .run_helpers import new_scope

DATA = "/runs/venue-data"


def window():
    start = (datetime.now(SEOUL) + timedelta(days=3)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    return TimeWindow(start=start, end=start + timedelta(hours=10))


@pytest.fixture
def event(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "0")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    for key in ("HEARTS_MAIN_MODEL", "HEARTS_LLM_MODELS", "RUNTIME_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    entry = AgendaEntry(
        event_id=uuid4(), revision=uuid4(), title="동아리 정기 모임", window=window()
    )

    class Calendar:
        current = entry

        def __init__(self, store, scope):
            pass

        async def entries(self, period):
            assert period.start <= self.current.window.start < period.end
            return [self.current]

        async def get(self, key):
            assert key == self.current.event_id
            return self.current

        @staticmethod
        @asynccontextmanager
        async def edit(store, scope):
            yield Calendar(store, scope)

    monkeypatch.setattr(venues, "Agenda", Calendar)
    monkeypatch.setattr(schedule, "Agenda", Calendar)
    return entry


def source(round_id, event):
    return Source(round_id=round_id, event_id=event.event_id, revision=event.revision)


def seed(client, event, *, owner=None):
    request = {"request_id": str(uuid4())}
    assert client.get(DATA).status_code == 404
    initial = client.post(DATA, json=request).raise_for_status().json()
    assert initial == {"round_id": request["request_id"], "reservations": []}
    assert client.post(DATA, json=request).json() == initial
    book = Book(client.app_state["storage"], owner or scope_for("local", "local"))
    return book, source(initial["round_id"], event)


def start(client, goal, previous=None):
    body = {"message": goal, "request_id": str(uuid4()), "previous_run_id": previous}
    run_id = client.post("/runs", json=body).raise_for_status().json()["run_id"]
    assert run_id != previous
    assert client.post("/runs", json=body).raise_for_status().json()["run_id"] == run_id
    return "/runs/" + run_id


def tool(name, **args):
    key = uuid4().hex
    return response(call(name, **args) | {"id": "fc_" + key, "call_id": "call_" + key})


def outputs(request):
    return [item["output"] for item in request["input"] if item["type"] == "function_call_output"]


@pytest.mark.parametrize("extra", ["none", "parallel_empty", "parallel_more", "next_visit"])
def test_missing_choice_stays_in_same_run_until_selection_and_approval(event, api, extra):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        ledger = client.portal.call(book.read)
        slot = ledger.offers(ref, event, datetime.now(SEOUL), 3, 90)[0]
        conditions = dict(event_ref=event_ref(ref), party_size=3, purpose="choose")
        requests = [call("venue_availability", duration_minutes=90, **conditions)]
        if extra.startswith("parallel"):
            minutes = 60 if extra == "parallel_more" else 1
            requests.append(
                call("venue_availability", duration_minutes=minutes, **conditions)
                | {"id": "fc_2", "call_id": "call_2"}
            )
        replies.extend(
            [
                tool("get_schedule", day=event.window.start.date().isoformat()),
                response(*requests),
                response(message("예약 가능한 시간을 채팅으로 적어 드릴게요.")),
                tool(
                    "ask_user", question="어느 시간으로 할까요?", options=[slot.slot.label, "보류"]
                ),
                tool("reserve_venue", slot_id=str(slot.slot_id)),
            ]
        )
        if extra == "next_visit":
            replies.append(tool("venue_availability", duration_minutes=60, **conditions))
        replies.append(response(message("예약을 확인했어요.")))
        path = start(client, "모임에 세 명이 90분 있을 곳을 예약하고 싶어.")
        waiting = wait_for_run(client, path, "waiting_clarification")
        question = waiting["clarification"]
        assert question["preview"]["kind"] == "single_choice"
        assert [o["label"] for o in question["preview"]["options"]] == [slot.slot.label, "보류"]
        assert len(sent) == 4 and outputs(sent[2]) == outputs(sent[3])
        retry = json.dumps(sent[3]["input"], ensure_ascii=False)
        assert "채팅으로 적어" not in retry and "선택지를 다시" in retry
        assert not client.get(DATA).json()["reservations"]
        client.post(
            path + "/answer", json={"question_id": question["question_id"], "option_id": "opt_1"}
        ).raise_for_status()
        card = wait_for_run(client, path, "waiting_approval")["approval"]
        assert card["action"]["arguments"]["slot_id"] == str(slot.slot_id)
        assert not client.get(DATA).json()["reservations"]
        client.post(
            path + "/decision", json={"approval_id": card["approval_id"], "approve": True}
        ).raise_for_status()
        done = wait_for_run(client, path, "completed")
        assert done["venue_follow_up"] is True
        if extra == "next_visit":
            assert json.loads(outputs(sent[-1])[-1])["choices"]
        (row,) = client.get(DATA).json()["reservations"]
        assert row["operation_id"] == card["action"]["operation_id"]
        assert len(sent) == (7 if extra == "next_visit" else 6) and not replies


@pytest.mark.parametrize(
    "case", ["lookup", "empty", "error", "wrong", "missing", "limit", "tool_limit"]
)
def test_choice_review_only_retries_once_for_available_choices(event, api, case, monkeypatch):
    from app.runtime import runs

    sent, replies = api
    if case == "limit":
        # 최초 세 번의 판단 뒤 선택·승인 요청과 결과 확인까지는 한 번이 부족하다.
        monkeypatch.setattr(runs, "AgentRuntime", partial(runs.AgentRuntime, max_model_calls=5))
    if case == "tool_limit":
        monkeypatch.setattr(runs, "AgentRuntime", partial(runs.AgentRuntime, max_tool_calls=4))
    with local_client() as client:
        book, ref = seed(client, event)
        slot = client.portal.call(book.read).offers(ref, event, datetime.now(SEOUL), 3, 90)[0]
        replies.extend(
            [
                tool("get_schedule", day=event.window.start.date().isoformat()),
                tool(
                    "venue_availability",
                    event_ref="unknown" if case == "error" else event_ref(ref),
                    party_size=999 if case == "empty" else 3,
                    duration_minutes=90,
                    purpose="lookup" if case == "lookup" else "choose",
                ),
                response(message("조회 결과만 안내할게요.")),
            ]
        )
        if case == "wrong":
            replies.append(tool("ask_user", question="고를까요?", options=["가짜 후보", "보류"]))
        if case == "tool_limit":
            replies[-1] = tool("ask_user", question="고를까요?", options=[])
        if case == "missing":
            replies.append(tool("reserve_venue", slot_id=str(slot.slot_id)))
        path = start(client, "모임 장소를 알아봐 줘.")
        failed = case in {"wrong", "missing", "limit", "tool_limit"}
        result = wait_for_run(client, path, "failed" if failed else "completed")
        if failed:
            assert "선택지" in result["message"]
        else:
            assert result["message"] == "조회 결과만 안내할게요."
        assert not replies and len(sent) == (4 if case in {"wrong", "missing"} else 3)
        assert not client.get(DATA).json()["reservations"]


def reserve(
    client,
    api,
    event,
    book,
    ref,
    choice,
    previous=None,
    *,
    stop=None,
    proposal=None,
    goal=None,
    minute=0,
    answer="선택하신 매장 예약을 확인했어요.",
    calendar_request=None,
    preview=None,
    expect_calendar=False,
):
    sent, replies = api
    ledger = client.portal.call(book.read)
    merchant, hour, size, minutes = choice
    offers = ledger.offers(ref, event, datetime.now(SEOUL), size, minutes)
    selected = next(
        o
        for o in offers
        if o.slot.merchant_id == merchant
        and o.slot.starts_at.hour == hour
        and o.slot.starts_at.minute == minute
    )
    other = next(o for o in offers if o.slot_id != selected.slot_id)
    lookup = tool("get_schedule", day=event.window.start.date().isoformat())
    if previous:
        # 이전 실행을 정리한 뒤에도 저장한 참조를 써야 한다. 일정을 다시 조회하지 않는다.
        replies.append(tool("venue_reservations", event_ref=event_ref(ref)))
    elif merchant == "studio":
        replies.extend([tool("visit_history"), lookup])
    else:
        replies.extend([lookup, tool("visit_history")])
    replies.append(
        tool(
            "venue_availability",
            event_ref=event_ref(ref),
            party_size=size,
            duration_minutes=minutes,
            purpose="choose",
        )
    )
    replies.append(
        tool(
            "ask_user",
            question="어느 곳과 시간이 좋을까요?",
            options=[other.slot.label, selected.slot.label, "보류"],
        )
    )
    if stop != "choice":
        replies.append(
            tool("reserve_venue", slot_id=str(selected.slot_id), calendar_request=calendar_request)
        )
    if preview is not None:
        replies.append(tool("prepare_venue_calendar", event_ref=event_ref(ref), **preview))
    if stop:
        answer = "여기까지 확인할게요."
    if stop != "cancel":
        replies.append(response(message(answer)))
    if proposal:
        url = f"/runs/proposals/{proposal}/accept"
        run_id = client.post(url).raise_for_status().json()["run_id"]
        assert client.post(url).raise_for_status().json()["run_id"] == run_id
        path = "/runs/" + run_id
    else:
        goal = goal or f"모임 때 갈 수 있는 곳을 골라 보자. {size}명, {minutes}분이야."
        path = start(client, goal, previous)
    question = wait_for_run(client, path, "waiting_clarification", timeout=10)["clarification"]
    assert question["preview"]["kind"] == "single_choice"
    assert [o["label"] for o in question["preview"]["options"]] == [
        other.slot.label,
        selected.slot.label,
        "보류",
    ]
    evidence = [json.loads(output) for output in outputs(sent[-1])]
    if previous:
        assert [r["reservation_id"] for r in evidence[0]] == [
            str(row.reservation_id) for row in ledger.rows(ref)
        ]
    else:
        schedule_rows, history = evidence[:2] if merchant != "studio" else evidence[1::-1]
        assert schedule_rows[0]["title"] == event.title
        assert schedule_rows[0]["event_ref"] == event_ref(ref)
        assert {r["merchant_id"]: r["visits"] for r in history}["yeoul"] == 2
    assert {
        "slot_id": str(selected.slot_id),
        "merchant_id": merchant,
        "label": selected.slot.label,
        "visits": selected.visits,
        "walk_minutes": selected.walk_minutes,
    } in evidence[-1]["choices"]
    option = {"choice": "opt_3", "mismatch": "opt_1"}.get(stop, "opt_2")
    client.post(
        path + "/answer", json={"question_id": question["question_id"], "option_id": option}
    ).raise_for_status()
    if stop not in ("choice", "mismatch"):
        card = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        assert card["action"]["tool_name"] == "reserve_venue"
        assert card["action"]["arguments"]["slot_id"] == str(selected.slot_id)
        fields = card["preview"]["fields"]
        assert fields[0]["value"] == selected.slot.merchant
        assert fields[-1]["value"] == f"{size}명 · {minutes}분"
        assert client.get(DATA).json() == ledger.view().model_dump(mode="json")
        assert client.get(path + "/venue-resume").status_code == 503
        if stop == "cancel":
            client.post(path + "/cancel").raise_for_status()
            return wait_for_run(client, path, "cancelled", timeout=10)
        if stop == "full":
            full = tuple(v.model_copy(update={"occupied": v.seats}) for v in ledger.venues)
            client.portal.call(book._save, ledger.model_copy(update={"venues": full}))
        if stop in {"changed", "changed_reject"}:
            venues.Agenda.current = event.model_copy(update={"revision": uuid4()})
        decision = {
            "approval_id": card["approval_id"],
            "approve": stop not in {"reject", "changed_reject"},
        }
        client.post(path + "/decision", json=decision).raise_for_status()
        assert client.post(path + "/decision", json=decision).status_code == 409
    if stop in ("full", "changed"):
        done = wait_for_run(client, path, "partial_failed", timeout=10)
        assert "실패" in done["message"]
    else:
        done = wait_for_run(client, path, "completed", timeout=10)
        assert done["message"] == answer
    assert ("venue_calendar" in done) == expect_calendar
    rows = client.portal.call(book.read).rows(ref)
    if stop:
        assert rows == ledger.rows(ref)
        assert all("next_visits" not in output for output in outputs(sent[-1]))
    else:
        assert rows[:-1] == ledger.rows(ref)
        assert rows[-1].operation_id == UUID(card["action"]["operation_id"])
        assert rows[-1].starts_at == selected.slot.starts_at
        assert rows[-1].merchant_id == merchant and rows[-1].status == "confirmed"
        receipt = outputs(sent[-2] if preview is not None else sent[-1])[-1]
        assert str(rows[-1].reservation_id) in receipt
        assert done.get("venue_follow_up", False) is not expect_calendar
        if not selected.previous:
            assert "calendar_offer" not in receipt
    return done


@pytest.mark.parametrize(
    "goal,answer,label",
    [
        (
            "세 명이 한 시간 반 체험할 곳을 찾아 줘.",
            "예약했어요. 여울반점 13:00은요?",
            "여울반점 13:00",
        ),
        ("체험 한 곳만 예약해 줘.", "요청하신 한 곳을 예약했어요.", None),
        ("체험을 예약해 줘.", "여울반점 13:00 또는 모퉁이 보드게임 14:00은요?", None),
        ("체험을 예약해 줘.", "여울반점 12:30은요?", None),
    ],
)
def test_only_one_known_visit_can_be_carried_forward(event, api, goal, answer, label):
    sent, _ = api
    with local_client() as client:
        book, ref = seed(client, event)
        done = reserve(
            client, api, event, book, ref, ("studio", 11, 3, 90), goal=goal, answer=answer
        )
        visits = json.loads(outputs(sent[-1])[-1])["data"]["next_visits"]
        assert {v["label"] for v in visits} == {"여울반점 13:00", "모퉁이 보드게임 14:00"}
        assert "한 곳만 원하거나" in json.dumps(sent[-1]["input"], ensure_ascii=False)
        run = client.app_state["runs"][UUID(done["run_id"])]
        (row,) = client.portal.call(book.read).rows(ref)
        expected = (row.reservation_id, label) if label else None
        assert run.suggested_visit() == expected


@pytest.mark.parametrize("no_time", [True, False])
def test_empty_or_failed_suggestion_keeps_confirmed_visit(event, api, monkeypatch, no_time):
    sent, _ = api
    if not no_time:

        def unavailable(*args):
            raise Changed

        monkeypatch.setattr("app.runtime.venue_tools._next_visits", unavailable)
    with local_client() as client:
        book, ref = seed(client, event)
        done = reserve(client, api, event, book, ref, ("corner", 18 if no_time else 14, 2, 120))
        assert json.loads(outputs(sent[-1])[-1])["data"]["next_visits"] == []
        assert done["venue_follow_up"] and len(client.get(DATA).json()["reservations"]) == 1


def test_evicted_run_keeps_booking_reference_without_suggested_visit(event, api):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        done = reserve(
            client, api, event, book, ref, ("studio", 11, 3, 90), answer="여울반점 13:00은요?"
        )
        before = client.app_state["runs"].pop(UUID(done["run_id"]))
        assert before.suggested_visit() is not None
        replies.append(response(message("어느 장소를 말씀하시나요?")))
        path = start(client, "한 시간으로 해줘.", done["run_id"])
        wait_for_run(client, path, "completed")
        context = json.dumps(sent[-1]["input"], ensure_ascii=False)
        assert event_ref(ref) in context and "여울반점" not in context
        assert "추측하지 말고 묻는다" in context
        assert len(client.get(DATA).json()["reservations"]) == 1


@pytest.mark.parametrize("requested", [False, True])
def test_first_booking_needs_explicit_calendar_request(event, api, monkeypatch, requested):
    with local_client() as client:
        book, ref = seed(client, event)
        key = uuid4()
        monkeypatch.setattr(venues, "uuid4", lambda: key)
        goal = "세 명이 공방만 90분 이용할래."
        done = reserve(
            client,
            api,
            event,
            book,
            ref,
            ("studio", 10, 3, 90),
            goal=goal + (" 이 예약을 캘린더에 바로 넣어 줘." if requested else ""),
            calendar_request="events_only" if requested else None,
            preview={"reservation_ids": [str(key)]},
            expect_calendar=requested,
        )
        if requested:
            assert done["venue_calendar"]["reservations"] == client.get(DATA).json()["reservations"]


@pytest.mark.parametrize("change", [None, "events_only", "decline"])
def test_followup_calendar_uses_only_linked_request(event, api, change):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        earlier = (event.window.start - timedelta(days=1, minutes=23)).isoformat()
        first = reserve(
            client,
            api,
            event,
            book,
            ref,
            ("studio", 10, 3, 90),
            goal="공방을 세 명이 90분 이용할래. 모임 전날 오전 9시 37분에 알려 줘.",
            calendar_request=earlier,
        )
        client.app_state["runs"].pop(UUID(first["run_id"]))
        goal = "그 다음은 셋이 한 시간 점심을 먹고 싶어."
        if change == "decline":
            goal += " 캘린더는 필요 없어."
        elif change == "events_only":
            goal += " 알림은 빼 줘."
        second = reserve(
            client,
            api,
            event,
            book,
            ref,
            ("yeoul", 12, 3, 60),
            first["run_id"],
            goal=goal,
            calendar_request=change,
            # 모델이 예약 시간과 다른 알림을 임의로 넣어도 앞서 확인한 요청만 반영한다.
            preview={"remind_at": (event.window.start - timedelta(hours=1)).isoformat()},
            expect_calendar=change != "decline",
        )
        path = "/runs/" + second["run_id"]
        receipt = json.loads(outputs(sent[-2])[-1])["data"]
        assert "공방을 세 명이" not in json.dumps(sent[-2]["input"], ensure_ascii=False)
        assert not replies and len(client.get(DATA).json()["reservations"]) == 2
        client.app_state["runs"].pop(UUID(second["run_id"]))
        if change == "decline":
            assert "calendar_offer" not in receipt
            assert client.get(path + "/venue-calendar").status_code == 404
            return
        plan = second["venue_calendar"]
        assert plan["remind_at"] == (None if change else earlier)
        assert plan["reservations"] == client.get(DATA).json()["reservations"]
        assert client.get(path + "/venue-calendar").raise_for_status().json() == plan
        # 완료 응답 발행 전에 중단된 경우 같은 작업과 같은 계획만 복원할 수 있다.
        run_id = UUID(second["run_id"])
        saved = client.portal.call(book.restore, run_id, datetime.now(SEOUL))
        client.portal.call(
            partial(
                book.remember,
                ref,
                run_id,
                saved.mode,
                datetime.now(SEOUL),
                saved.calendar,
                booking=saved.rows[-1],
            )
        )
        assert client.portal.call(book.restore, run_id, datetime.now(SEOUL)) == saved


@pytest.mark.parametrize("case", ["partial", "duplicate", "unavailable", "lost", "no_request"])
def test_calendar_cannot_change_confirmed_booking(event, api, monkeypatch, case):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        first = reserve(client, api, event, book, ref, ("studio", 10, 3, 90))
        key = client.get(DATA).json()["reservations"][0]["reservation_id"]
        preview = {}
        if case in {"partial", "duplicate"}:
            preview["reservation_ids"] = [key] if case == "partial" else [key, key]
        if case in {"unavailable", "lost"}:
            remember = Book.remember

            async def fail(*args, **kwargs):
                if case == "lost":
                    await remember(*args, **kwargs)
                raise TimeoutError

            monkeypatch.setattr(Book, "remember", fail)
        if case == "no_request":
            preview["remind_at"] = (event.window.start - timedelta(minutes=3)).isoformat()
        second = reserve(
            client,
            api,
            event,
            book,
            ref,
            ("yeoul", 12, 3, 60),
            first["run_id"],
            preview=preview,
            expect_calendar=case in {"no_request", "lost"},
        )
        assert not replies and len(client.portal.call(book.read).bookings) == 2
        path = "/runs/" + second["run_id"]
        if case in {"no_request", "lost"}:
            assert second["venue_calendar"]["remind_at"] is None
            assert client.get(path + "/venue-calendar").json() == second["venue_calendar"]
        else:
            assert client.get(path + "/venue-calendar").status_code == 404
            assert client.get(path + "/venue-resume").json()["stage"] == "continue"
        if case == "unavailable":
            assert json.loads(outputs(sent[-1])[-1])["saved"] is False


def test_calendar_offer_rechecks_the_approved_group_before_publish(event):
    async def scenario():
        book = Book(memory_storage(), new_scope())
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        ref = source(view.round_id, event)

        async def book_next():
            run_id = uuid4()
            offer = min(
                (await book.read()).offers(ref, event, now, 3, 60),
                key=lambda choice: choice.slot.starts_at,
            )
            await book.reserve(
                offer, uuid4(), lambda: now, lambda: False, run_id=run_id, mode="openai"
            )
            return run_id

        await book_next()
        run_id = await book_next()
        ledger = await book.read()
        first, second = ledger.rows(ref)
        ids, reminder = ledger.calendar_offer(ref, run_id, "openai", second, now)
        plan = ledger.plan(ref, ids, reminder, now)
        assert plan.reservations == (first, second)
        with pytest.raises(Changed):
            ledger.calendar_offer(ref, run_id, "bedrock", second, now)
        with pytest.raises(Changed):
            ledger.calendar_offer(ref, run_id, "openai", first, now)
        # 다른 실행의 추가 예약은 직전 승인의 저장 대상에 포함하지 않는다.
        await book_next()
        with pytest.raises(Changed):
            await book.remember(ref, run_id, "openai", now, plan, booking=second)
        current = await book.read()
        assert current.links[run_id].calendar is None and len(current.rows(ref)) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "choices,alert",
    [
        ([("studio", 10, 3, 90)], False),
        ([("yeoul", 12, 2, 60), ("corner", 14, 2, 120)], True),
        ([("studio", 10, 3, 90), ("yeoul", 12, 3, 60), ("studio", 14, 3, 90)], True),
    ],
)
def test_model_selects_venues_and_previews_confirmed_rows(event, api, choices, alert):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        previous = None
        for choice in choices:
            done = reserve(client, api, event, book, ref, choice, previous)
            if previous:
                assert client.get(f"/runs/{previous}/venue-resume").status_code == 409
            previous = done["run_id"]
            client.app_state["runs"].pop(UUID(previous))
            path = "/runs/" + previous
            resume = client.get(path + "/venue-resume").raise_for_status().json()
            assert resume["stage"] == "continue"
            assert client.get(path + "/venue-calendar").status_code == 404
            rows = client.get(DATA).raise_for_status().json()["reservations"]
            assert all(r["reservation_id"] in resume["message"] for r in rows)
        assert [r["merchant_id"] for r in rows] == [choice[0] for choice in choices]
        remind_at = (event.window.start - timedelta(minutes=97)).isoformat() if alert else None
        replies.extend(
            [
                tool("venue_reservations", event_ref=event_ref(ref)),
                tool(
                    "prepare_venue_calendar",
                    event_ref=event_ref(ref),
                    reservation_ids=[r["reservation_id"] for r in rows],
                    **({"remind_at": remind_at} if alert else {}),
                ),
                response(message("기기에 저장할 내용을 확인해 주세요.")),
            ]
        )
        path = start(client, "예약한 일정의 캘린더 미리보기를 보여줘.", previous)
        result = wait_for_run(client, path, "completed", timeout=10)
        assert json.loads(outputs(sent[-1])[-1])["saved"] is False
        assert not replies and "venue_follow_up" not in result
        plan = result["venue_calendar"]
        assert plan["reservations"] == rows and plan.get("remind_at") == remind_at
        assert plan["round_id"] == str(ref.round_id)
        client.app_state["runs"].pop(UUID(result["run_id"]))
        assert client.get(path + "/venue-resume").json()["stage"] == "calendar"
        assert client.get(path + "/venue-calendar").raise_for_status().json() == plan
        request = {"request_id": str(ref.round_id)}
        assert client.post(DATA, json=request).json()["reservations"] == rows
        venues.Agenda.current = event.model_copy(update={"revision": uuid4()})
        for suffix in ("/venue-calendar", "/venue-resume"):
            assert client.get(path + suffix).status_code == 409
        assert client.get(DATA).json()["reservations"] == rows


@pytest.mark.parametrize(
    "stop", ["choice", "mismatch", "cancel", "reject", "full", "changed", "changed_reject"]
)
def test_no_reservation_without_matching_choice_approval_and_capacity(event, api, stop):
    with local_client() as client:
        book, ref = seed(client, event)
        result = reserve(client, api, event, book, ref, ("soso", 13, 2, 45), stop=stop)
        assert not result.get("venue_follow_up") and not result.get("venue_calendar")
        assert client.get(DATA).json()["reservations"] == []
        assert client.get(f"/runs/{result['run_id']}/venue-resume").status_code == 404


def test_model_can_decline_to_use_tools_even_after_a_booking(event, api):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        first = reserve(client, api, event, book, ref, ("studio", 11, 4, 60))
        before = client.get(DATA).json()
        count = len(sent)
        replies.append(response(message("모임 이름은 ‘함께 걷기’가 어때요?")))
        path = start(client, "다른 얘긴데 모임 이름을 추천해 줘.", first["run_id"])
        result = wait_for_run(client, path, "completed", timeout=10)
        assert len(sent) == count + 1 and not outputs(sent[-1])
        assert "함께 걷기" in result["message"]
        assert not result.get("venue_calendar") and not result.get("venue_follow_up")
        assert client.get(DATA).json() == before
        assert client.get(path + "/venue-resume").status_code == 404


def test_reading_confirmed_visits_keeps_reference_without_extending_deadline(event, api):
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        first = reserve(client, api, event, book, ref, ("yeoul", 12, 2, 60))
        ledger = client.portal.call(book.read)
        original = ledger.links[UUID(first["run_id"])]
        replies.extend(
            [
                tool("venue_reservations", event_ref=event_ref(ref)),
                response(message("확정된 일정을 확인했어요.")),
            ]
        )
        path = start(client, "방금 예약한 곳이 몇 시에 끝나지?", first["run_id"])
        done = wait_for_run(client, path, "completed")
        assert done["venue_follow_up"] and "venue_calendar" not in done
        assert str(original.rows[0].reservation_id) in outputs(sent[-1])[-1]
        linked = client.portal.call(book.read)
        assert linked.bookings == ledger.bookings
        assert linked.links[UUID(done["run_id"])] == original
        client.app_state["runs"].pop(UUID(done["run_id"]))
        assert client.get(path + "/venue-resume").json()["stage"] == "continue"
        with pytest.raises(Changed):
            client.portal.call(book.restore, UUID(done["run_id"]), original.until)
        reserve(client, api, event, book, ref, ("corner", 14, 2, 120), done["run_id"])
        assert client.get(path + "/venue-resume").status_code == 409
        assert len(client.portal.call(book.read).bookings) == 2


@pytest.mark.parametrize("before_read", [True, False])
def test_in_flight_lookup_cannot_inherit_a_concurrent_booking(event, monkeypatch, before_read):
    from app.runtime import runs

    from .run_helpers import call as action
    from .run_helpers import script

    async def scenario():
        scope = new_scope()
        storage = memory_storage()
        book = Book(storage, scope)
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        ref = source(view.round_id, event)
        first, second = uuid4(), uuid4()

        async def book_next(run_id):
            offer = (await book.read()).offers(ref, event, now, 2, 60)[0]
            await book.reserve(
                offer, uuid4(), lambda: now, lambda: False, run_id=run_id, mode="openai"
            )

        await book_next(first)
        model = script(
            [action("venue_reservations", "read", event_ref=event_ref(ref))],
            "예약 내역을 확인했어요.",
        )
        invoke = model.ainvoke

        async def during_query(*args, **kwargs):
            # 처음 실행한 예약을 복원한 뒤, 장부를 읽기 직전 또는 직후에 다른 실행이 승인된다.
            if invoke.await_count == (0 if before_read else 1):
                await book_next(second)
            return await invoke(*args, **kwargs)

        model.ainvoke = during_query
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        run = runs.Run(
            "앞 예약 확인해 줘.", "openai", scope, storage=storage, previous_run_id=first
        )
        await run.worker
        assert run.view().status == "completed" and not run.view().venue_follow_up
        assert run.venues.previous_run_id == first
        assert len(run.venues.confirmed[event_ref(ref)]) == (2 if before_read else 1)
        assert run.id not in (await book.read()).links
        assert len((await book.restore(second, now)).rows) == 2
        with pytest.raises(Changed):
            await book.restore(first, now)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "goal,target",
    [
        ("이번 토요일 내 일정 알려줘", "2027-01-02"),
        ("이번 금요일 제 약속 보여 주세요", "2027-01-01"),
    ],
    ids=["saturday", "friday"],
)
def test_model_sees_korean_week_and_uses_schedule_without_a_script(
    event, api, monkeypatch, goal, target
):
    from app.memory import conversation

    received = datetime(2026, 12, 29, 16, 15, tzinfo=UTC)
    monkeypatch.setattr(conversation, "now", lambda: received)
    day = datetime.fromisoformat(target).replace(tzinfo=SEOUL, hour=14)
    venues.Agenda.current = event.model_copy(
        update={"window": TimeWindow(start=day, end=day + timedelta(hours=1))}
    )
    sent, replies = api
    replies.extend([tool("get_schedule", day=target), response(message(event.title))])
    with local_client() as client:
        seed(client, event)
        path = start(client, goal)
        view = wait_for_run(client, path, "completed")
        assert view["message"] == event.title and not view["clarification"]
        assert len(sent) == 2 and not replies
        request = json.dumps(sent[0]["input"], ensure_ascii=False)
        assert goal in request and "2026-12-30 01:15" in request
        assert "금요일 2027-01-01" in request and "토요일 2027-01-02" in request
        assert {t["name"] for t in sent[0]["tools"]} >= {"get_schedule", "ask_user"}
        assert json.loads(outputs(sent[1])[0])[0]["start"] == day.isoformat()
        assert not client.get(DATA).json()["reservations"]


def test_venue_tools_require_data_and_cannot_book_on_a_model_choice_alone(event, api):
    sent, replies = api
    with local_client() as client:
        replies.append(response(message("일정을 먼저 확인할까요?")))
        path = start(client, "데이트 예약을 도와줘.")
        wait_for_run(client, path, "completed", timeout=10)
        assert "reserve_venue" not in {t["name"] for t in sent[0]["tools"]}
        book, ref = seed(client, event)
        ledger = client.portal.call(book.read)
        offer = ledger.offers(ref, event, datetime.now(SEOUL), 3, 90)[0]
        replies.extend(
            [
                tool("get_schedule", day=event.window.start.date().isoformat()),
                tool(
                    "venue_availability",
                    event_ref=event_ref(ref),
                    party_size=3,
                    duration_minutes=90,
                    purpose="lookup",
                ),
                tool("reserve_venue", slot_id=str(offer.slot_id)),
                response(message("먼저 후보를 골라 주세요.")),
            ]
        )
        path = start(client, "모임에 갈 곳을 찾아줘. 세 명이고 90분 쓸 거야.")
        done = wait_for_run(client, path, "completed", timeout=10)
        assert str(offer.slot_id) in outputs(sent[-1])[-2]
        assert not done.get("approval") and "venue_follow_up" not in done
        assert client.get(DATA).json()["reservations"] == []


def test_rejected_followup_keeps_original_reservation_and_expiry(event, api):
    with local_client() as client:
        book, ref = seed(client, event)
        first = reserve(client, api, event, book, ref, ("yeoul", 12, 2, 90))
        second = reserve(
            client, api, event, book, ref, ("corner", 15, 2, 180), first["run_id"], stop="reject"
        )
        assert second["venue_follow_up"] is True
        ledger = client.portal.call(book.read)
        link = ledger.links[UUID(first["run_id"])]
        assert ledger.links[UUID(second["run_id"])] == link
        assert len(link.rows) == 1
        with pytest.raises(Changed):
            client.portal.call(book.restore, UUID(second["run_id"]), link.until)
        assert client.post(DATA, json={"request_id": str(uuid4())}).status_code == 409
        reset = {"request_id": str(uuid4()), "previous_round_id": str(ledger.round_id)}
        assert client.post(DATA, json=reset).raise_for_status().json()["reservations"] == []
        assert client.get(f"/runs/{second['run_id']}/venue-resume").status_code == 404


def test_lost_write_response_is_verified_without_resending(event, api, monkeypatch):
    reserve_once = Book.reserve
    operations = []

    async def lose_response(book, offer, operation_id, *args, **kwargs):
        operations.append(operation_id)
        await reserve_once(book, offer, operation_id, *args, **kwargs)
        raise TimeoutError

    monkeypatch.setattr(Book, "reserve", lose_response)
    with local_client() as client:
        book, ref = seed(client, event)
        done = reserve(client, api, event, book, ref, ("yeoul", 13, 2, 60))
        (row,) = client.portal.call(book.read).rows(ref)
        assert operations == [row.operation_id]
        client.app_state["runs"].pop(UUID(done["run_id"]))
        for _ in range(2):
            resume = client.get(f"/runs/{done['run_id']}/venue-resume").raise_for_status().json()
            assert resume["stage"] == "continue"
            assert str(row.reservation_id) in resume["message"]
        assert operations == [row.operation_id]


def test_temporary_agenda_failure_keeps_the_verified_link_for_retry(event, api, monkeypatch):
    from app.contracts.operations import ResourceReadError

    async def unavailable(self, key):
        raise ResourceReadError("unavailable")

    with local_client() as client:
        book, ref = seed(client, event)
        run = reserve(client, api, event, book, ref, ("studio", 11, 3, 90))
        path = f"/runs/{run['run_id']}/venue-resume"
        original = client.get(path).raise_for_status().json()
        with monkeypatch.context() as patch:
            patch.setattr(venues.Agenda, "get", unavailable)
            assert client.get(path).status_code == 503
        assert client.get(path).raise_for_status().json() == original
        assert len(client.get(DATA).json()["reservations"]) == 1


def test_races_and_recovery_preserve_one_operation_and_reject_other_scopes(event):
    async def scenario():
        storage = memory_storage()
        book = Book(storage, new_scope())
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        ref = source(view.round_id, event)
        candidate = (await book.read()).offers(ref, event, now, 3, 90)[0]

        def request(operation, stop=False):
            return book.reserve(
                candidate, operation, lambda: now, lambda: stop, run_id=uuid4(), mode="openai"
            )

        with pytest.raises(Changed):
            await request(uuid4(), True)
        assert not (await book.read()).rows(ref)
        attempts = await asyncio.gather(request(uuid4()), request(uuid4()), return_exceptions=True)
        assert sum(isinstance(e, Changed) for e in attempts) == 1
        assert attempts.count(None) == 1
        ledger = await book.read()
        (row,) = ledger.rows(ref)
        (run_id,) = ledger.links
        await request(row.operation_id)
        assert (await book.read()) == ledger
        wrong = candidate.slot.model_copy(update={"party_size": 2})
        with pytest.raises(Changed):
            ledger.verified(candidate.model_copy(update={"slot": wrong}), row.operation_id)
        with pytest.raises(Changed):
            await book.current(ref.model_copy(update={"round_id": uuid4()}))
        other = Book(storage, new_scope())
        with pytest.raises(Changed):
            await other.current(ref)
        with pytest.raises(KeyError):
            await other.restore(run_id, now)
        assert (await book.restore(run_id, now)).rows == (row,)
        for ids, reminder in (
            ([], None),
            ([uuid4()], None),
            ([row.reservation_id] * 2, None),
            ([row.reservation_id], now - timedelta(days=1)),
            ([row.reservation_id], row.starts_at),
        ):
            with pytest.raises(Changed):
                ledger.plan(ref, ids, reminder, now)
        later = ledger.offers(ref, event, now, 3, 60)
        assert later and any(o.walk_minutes > 0 for o in later)
        assert all(
            row.ends_at + timedelta(minutes=o.walk_minutes) <= o.slot.starts_at
            and o.slot.ends_at <= event.window.end
            for o in later
        )

    asyncio.run(scenario())


def test_capacity_and_payment_are_checked_before_offering_and_again_before_writing(event):
    async def scenario():
        book = Book(memory_storage(), new_scope())
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        ref = source(view.round_id, event)
        original = await book.read()
        candidate = original.offers(ref, event, now, 2, 60)[0]
        nearly_full = tuple(v.model_copy(update={"occupied": v.seats - 1}) for v in original.venues)
        for change in ({"payments": ()}, {"venues": nearly_full}):
            changed = original.model_copy(update=change)
            assert not changed.offers(ref, event, now, 2, 60)
            await book._save(changed)
            with pytest.raises(Changed):
                await book.reserve(
                    candidate, uuid4(), lambda: now, lambda: False, run_id=uuid4(), mode="openai"
                )
            assert not (await book.read()).rows(ref)

    asyncio.run(scenario())


def test_daily_answer_to_ordinary_proposal_and_confirmed_reservation(event, api, monkeypatch):
    from app.proactivity.memory_proposals import MemoryProposals

    from .test_memory_proposals import offer, proposals

    monkeypatch.setenv("HEARTS_MEMORY", "1")

    async def available(self, scope, period):
        return [event]

    monkeypatch.setattr(MemoryProposals, "_schedule", available)
    sent, replies = api
    with local_client() as client:
        book, ref = seed(client, event)
        answer = {
            "question_id": "1cb64171-4be1-5891-81df-cf7522028189",
            "option_id": "first",
            "answered_at": datetime.now(SEOUL).isoformat(),
        }
        assert client.post("/runs/memory/answers", json=answer).status_code == 204
        choice = offer(
            [1],
            [1],
            message="모임 준비를 도와드릴까요?",
            request="동아리 모임에서 세 사람이 한 시간 반 체험할 곳을 알아봐 줘.",
        )
        replies.append(tool("ProposalChoice", **choice.model_dump(mode="json")))
        (item,) = proposals(client)
        assert "준비 여부" in json.dumps(sent[0]["input"], ensure_ascii=False)
        assert "금방 끝나는 일부터" in json.dumps(sent[0], ensure_ascii=False)
        assert not client.get(DATA).json()["reservations"]
        result = reserve(
            client, api, event, book, ref, ("studio", 11, 3, 90), proposal=item["proposal_id"]
        )
        assert not replies
        assert choice.request in json.dumps(sent[1], ensure_ascii=False)
        assert client.get(f"/runs/{result['run_id']}/venue-resume").json()["stage"] == "continue"
        assert len(client.get("/runs/memory").json()["items"]) == 1


@pytest.mark.parametrize("hour,minute,expected", [(12, 30, 14), (13, 0, 15)])
def test_moving_first_visit_recomputes_next_available_start(event, hour, minute, expected):
    async def scenario():
        book = Book(memory_storage(), new_scope())
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        ref = source(view.round_id, event)
        slots = (await book.read()).offers(ref, event, now, 2, 60)
        first = next(
            o
            for o in slots
            if o.slot.merchant_id == "yeoul"
            and (o.slot.starts_at.hour, o.slot.starts_at.minute) == (hour, minute)
        )
        await book.reserve(
            first, uuid4(), lambda: now, lambda: False, run_id=uuid4(), mode="openai"
        )
        later = (await book.read()).offers(ref, event, now, 2, 120)
        next_visit = min(
            (o for o in later if o.slot.merchant_id == "corner"), key=lambda o: o.slot.starts_at
        )
        assert next_visit.walk_minutes == 5
        assert next_visit.slot.starts_at == event.window.start.replace(hour=expected)
        assert next_visit.slot.ends_at == next_visit.slot.starts_at + timedelta(hours=2)

    asyncio.run(scenario())


def test_graph_progress_restores_venue_evidence_without_replaying_tools(event, monkeypatch):
    from app.runtime import runs

    from .run_helpers import call as action
    from .run_helpers import script
    from .test_result_recovery import interrupt

    async def scenario():
        scope = new_scope()
        storage = memory_storage()
        book = Book(storage, scope)
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        ref = source(view.round_id, event)
        first = (await book.read()).offers(ref, event, now, 3, 60)[0]
        await book.reserve(
            first, uuid4(), lambda: now, lambda: False, run_id=uuid4(), mode="openai"
        )
        ledger = await book.read()
        (row,) = ledger.rows(ref)
        model = script(
            [action("get_schedule", "s", day=event.window.start.date().isoformat())],
            [
                action(
                    "venue_availability",
                    "v",
                    event_ref=event_ref(ref),
                    party_size=3,
                    duration_minutes=60,
                    purpose="lookup",
                )
            ],
            [
                action(
                    "prepare_venue_calendar",
                    "c",
                    event_ref=event_ref(ref),
                    reservation_ids=[str(row.reservation_id)],
                )
            ],
        )
        entered = asyncio.Event()
        invoke = model.ainvoke

        async def pause(*args, **kwargs):
            if invoke.await_count == 3:
                entered.set()
                await asyncio.Future()
            return await invoke(*args, **kwargs)

        model.ainvoke = pause
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        run = runs.Run("예약을 확인해 줘.", "openai", scope, storage=storage)
        await interrupt(run, entered)
        assert run.venues.draft and run.venues.offers
        model = script("미리보기를 확인하세요.")
        resumed = (await runs.restore_runs(storage, None))[run.id]
        await resumed.worker
        assert resumed.venues == run.venues
        assert resumed.view().venue_calendar == run.venues.draft
        assert resumed.view().summary.tool_calls == 3
        assert (await book.restore(run.id, now)).calendar == run.venues.draft

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_real_agenda_and_book_reopen_and_reject_a_changed_event(reopen):
    async def scenario():
        scope = new_scope()
        now = datetime.now(SEOUL)
        body = AgendaWrite(title="가족 모임", window=window())
        run_id = uuid4()
        async with reopen() as storage:
            entry = await Agenda(storage.store, scope).put(uuid4(), body)
            book = Book(storage, scope)
            view = await book.seed(FixtureRequest(request_id=uuid4()), now)
            ref = source(view.round_id, entry)
            first = (await book.read()).offers(ref, entry, now, 3, 60)[0]
            await book.reserve(
                first, uuid4(), lambda: now, lambda: False, run_id=run_id, mode="openai"
            )
        async with reopen() as storage:
            book = Book(storage, scope)
            link = await book.restore(run_id, now)
            ledger, original = await book.current(link.source)
            assert original == entry and ledger.rows(ref) == link.rows and len(link.rows) == 1
            later = ledger.offers(ref, original, now, 3, 60)[0]
            await Agenda(storage.store, scope).put(
                entry.event_id,
                body.model_copy(update={"expected_revision": entry.revision, "title": "일정 변경"}),
            )
            with pytest.raises(Changed):
                await book.restore(run_id, now)
            with pytest.raises(Changed):
                await book.reserve(
                    later, uuid4(), lambda: now, lambda: False, run_id=uuid4(), mode="openai"
                )
            assert (await book.read()).rows(ref) == link.rows

    asyncio.run(scenario())


def test_after_closing_uses_next_open_day_within_the_actual_window(event, monkeypatch):
    async def scenario():
        book = Book(memory_storage(), new_scope())
        now = datetime.now(SEOUL)
        view = await book.seed(FixtureRequest(request_id=uuid4()), now)
        begin = event.window.start.replace(hour=22)
        end = event.window.start + timedelta(days=1, hours=5)
        overnight = event.model_copy(update={"window": TimeWindow(start=begin, end=end)})
        monkeypatch.setattr(venues.Agenda, "current", overnight)
        ref = source(view.round_id, overnight)
        ledger = await book.read()
        choices = ledger.offers(ref, overnight, now, 2, 90)
        assert choices and all(
            o.slot.starts_at.date() == end.date() and o.slot.ends_at <= end for o in choices
        )
        assert not ledger.offers(ref, overnight, now, 2, 90, on_date=begin.date())
        assert choices == ledger.offers(ref, overnight, now, 2, 90, on_date=end.date())
        await book.reserve(
            choices[0], uuid4(), lambda: now, lambda: False, run_id=uuid4(), mode="openai"
        )
        assert (await book.read()).rows(ref)[0].starts_at == choices[0].slot.starts_at

    asyncio.run(scenario())
