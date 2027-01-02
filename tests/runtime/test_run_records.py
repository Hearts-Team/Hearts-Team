"""원문은 동의한 사용자에게서만 남고, 철회와 만료 뒤에는 남지 않는다. 값은 모두 가상이다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from app.contracts.mobile_use import MobileOffer
from app.interaction import account, ai_consent, mobile_use
from app.runtime import mobile, router, run_records, runs
from app.runtime.demo import DemoModel
from app.runtime.run_records import masked, snapshot
from tools.run_records import listing, timeline

from .api_helpers import issue, shared_client, web
from .openai_helpers import call, message, response
from .run_helpers import DATABASE, new_scope


def plain(value):
    return masked(snapshot(value))


def test_text_is_kept_without_secrets_or_file_bodies():
    kept = plain(
        [
            HumanMessage(
                [
                    {"type": "text", "text": "비밀번호는 hunter2 바나나우유 1,700원\x00\ud800"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
                ]
            ),
            AIMessage(
                "",
                tool_calls=[
                    {"name": "look", "args": {"type": ["a"]}, "id": "call_1aB2cD3eF4gH5iJ6kL7mN8"}
                ],
            ),
        ]
    )
    text = json.dumps(kept, ensure_ascii=False)
    assert "바나나우유 1,700원" in text
    assert "hunter2" not in text and "QUJD" not in text and "\\u0000" not in text
    assert kept[1]["tool_calls"][0]["id"] == "call_1aB2cD3eF4gH5iJ6kL7mN8"


def test_a_secret_split_across_stream_chunks_is_masked():
    kept = plain([AIMessageChunk("비밀번호는 hun"), AIMessageChunk("ter2 입니다")])
    assert "ter2" not in json.dumps(kept, ensure_ascii=False)


@pytest.mark.parametrize(
    "value",
    [
        {"password": "ab-cd", "otp": 482910},
        {"edits": {"accessToken": "ab-cd"}},
        '{"password": "ab-cd", "otp": 482910}',
        '{"api_key":\n  "ab-cd"}',
        json.dumps({"inner": json.dumps({"token": "ab-cd", "otp": "482910"})}),
    ],
)
def test_a_value_named_as_a_secret_is_masked_in_objects_and_json_text(value):
    text = json.dumps(plain(value))
    assert "ab-cd" not in text and "482910" not in text


def test_token_counts_and_neighbours_of_a_secret_stay():
    assert plain({"input_tokens": 12}) == {"input_tokens": 12}
    assert "바나나우유" in plain('{"password": "ab-cd", "item": "바나나우유"}')


@pytest.mark.runtime_db
def test_a_row_keeps_the_moment_it_was_recorded(reopen):
    async def scenario():
        async with reopen() as storage:
            owner, run_id = new_scope(), uuid4()
            await storage.records.decide(owner, True)
            args = {"items": ["우유"], "file": {"type": "file", "base64": "QUJD"}}
            storage.records.bind(owner, run_id)("tool", args=args)
            (queued,) = storage.records._queue._queue
            assert "QUJD" not in str(queued.data)
            args["items"].append("나중")
            (row,) = await rows(storage, run_id)
            assert row["data"]["args"]["items"] == ["우유"]
            # 다시 동의해도 처음 동의한 시각을 지킨다. 재시작한 서버도 동의를 안다.
            first = await storage.records.consent(owner)
            assert await storage.records.decide(owner, True) == first
        async with reopen() as storage:
            assert storage.records.bind(owner, run_id) is not None
            assert storage.records.bind(new_scope(), run_id) is None

    asyncio.run(scenario())


async def rows(storage, run_id):
    await storage.records._queue.join()
    return await storage.records.read(run_id)


@pytest.mark.runtime_db
def test_only_an_agreeing_owner_is_recorded_and_withdrawal_erases(reopen):
    async def scenario():
        async with reopen() as storage:
            records, owner, other = storage.records, new_scope(), new_scope()
            mine, theirs = uuid4(), uuid4()
            assert (await records.consent(owner)).decided_at is None
            assert records.bind(owner, mine) is None

            for scope, run_id in ((owner, mine), (other, theirs)):
                assert (await records.decide(scope, True)).agreed
                records.bind(scope, run_id)("request", message="합성 요청")
            assert [r["data"]["message"] for r in await rows(storage, mine)] == ["합성 요청"]

            # 철회 전에 줄을 선 원문은 다시 동의해도 저장하지 않는다.
            late = records.bind(owner, mine)
            late("request", message="철회 직전")
            await records.decide(owner, False)
            assert not await records.annotate(mine, "철회 뒤 메모")
            late("end", status="completed")
            await records.decide(owner, True)
            assert await rows(storage, mine) == []
            assert len(await rows(storage, theirs)) == 1

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_expired_rows_are_swept_and_a_note_expires_with_its_run(reopen):
    async def scenario():
        async with reopen() as storage:
            owner, old, new = new_scope(), uuid4(), uuid4()
            await storage.records.decide(owner, True)
            for run_id in (old, new):
                storage.records.bind(owner, run_id)("request", message="합성 요청")
            await storage.records._queue.join()
            async with storage.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE runtime.run_records SET at=now()-interval '31 days' WHERE run_id=%s",
                    (old,),
                )
                # 동의는 그 실행보다 먼저 했다.
                await conn.execute(
                    "UPDATE runtime.store SET value=jsonb_set(value,'{decided_at}',"
                    "to_jsonb(now()-interval '32 days')) WHERE prefix=%s",
                    (run_records.consent_prefix(owner),),
                )
            assert await storage.records.annotate(old, "원인 메모")
            assert not await storage.records.annotate(uuid4(), "없는 실행")
            await storage.store.sweep_ttl()
            assert await storage.records.read(old) == []
            assert len(await storage.records.read(new)) == 1

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_a_storage_failure_drops_only_that_row(reopen, monkeypatch, caplog):
    async def scenario():
        async with reopen() as storage:
            owner, run_id = new_scope(), uuid4()
            await storage.records.decide(owner, True)
            real = run_records.masked
            monkeypatch.setattr(run_records, "masked", lambda value: 1 / 0)
            record = storage.records.bind(owner, run_id)
            record("request", message="합성 비공개")
            await storage.records._queue.join()
            monkeypatch.setattr(run_records, "masked", real)
            record("end", status="completed")
            events = await rows(storage, run_id)
            assert [r["kind"] for r in events] == ["end"]
            assert "기록 누락: 1건" in timeline(events)
            assert "합성 비공개" not in caplog.text and "ZeroDivisionError" in caplog.text

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_consent_generation_and_audit_share_record_lifetime(reopen):
    async def scenario():
        async with reopen() as storage:
            records, owner, actor = storage.records, new_scope(), uuid4()
            old = datetime.now(UTC) - timedelta(minutes=1)
            await records.decide(owner, True)
            assert records.bind(owner, uuid4(), started_at=old) is None
            run_id, file_id = uuid4(), uuid4()
            record = records.bind(owner, run_id)
            record("request", message="합성 비밀번호는 hunter2", file_ids=[file_id])
            record("attachment", file_id=str(file_id), input_type="image", status="included")
            record("tool", name="web_search", args={}, result={}, status="done", outcome="failed")
            record("api", name="exa", reason="timeout")
            await records._queue.join()
            found = await records.search(
                run_records.RecordFilter(
                    input_type="image",
                    file_id=file_id,
                    tool="web_search",
                    feature="api",
                    reason="timeout",
                ),
                actor=actor,
            )
            assert [r["run_id"] for r in found] == [run_id]
            assert "hunter2" not in str(await records.read(run_id, actor=actor))

            async def accesses():
                async with storage.store.conn.connection() as conn:
                    cur = await conn.execute(
                        "SELECT operation FROM runtime.run_record_access WHERE actor=%s "
                        "ORDER BY operation",
                        (str(actor),),
                    )
                    return [row["operation"] for row in await cur.fetchall()]

            assert await accesses() == ["find", "show"]
            await records.decide(owner, False)
            await records.decide(owner, True)
            record("end", message="합성 이전 실행의 답")
            assert records._queue.empty()
            assert await rows(storage, run_id) == []
            assert await accesses() == []

    asyncio.run(scenario())


def test_show_keeps_hidden_target_and_reason_before_long_text():
    def event(kind, **data):
        return dict(
            kind=kind,
            data=data,
            at=datetime.now(UTC),
            release="test",
            role="mobile_plan" if kind == "model" else None,
            skill=None,
            guide=None,
        )

    view = {
        "goal": "가" * 500,
        "previous": {"status": "applied"},
        "cart_verified": True,
        "screen": {"elements": [{"id": "13", "label": "합성 대상"}]},
    }
    model = event(
        "model",
        messages=[{"content": json.dumps(view)}],
        status="ok",
        model="test",
        reply=[{"tool_calls": [{"name": "Choice", "args": {"target": "13"}}]}],
        duration_ms=5,
    )
    tool = event(
        "tool",
        name="browser_use",
        status="done",
        outcome="failed",
        args={},
        result=json.dumps({"pages": [{"text": "가" * 500}], "reason": "not_found"}),
    )
    shown = timeline([model, tool])
    for clue in (
        "applied",
        "합성 대상",
        "cart_verified=True",
        "not_found",
        "skill=없음",
        "종료 기록 없음",
    ):
        assert clue in shown


@pytest.fixture
def records_client(proxy, engine, api, monkeypatch):
    if not DATABASE:
        pytest.skip("DB 주소 없음")
    monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setenv("HEARTS_IPHONE_USE", "1")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    with shared_client(proxy) as client:
        yield client, {"X-API-Key": issue(client, "rec" + uuid4().hex[:8])["api_key"]}, api


def saved(client, run_id):
    for _ in range(100):
        found = client.get(f"/runs/records/{run_id}", headers=web())
        if found.status_code == 200 and found.json()[-1]["kind"] == "end":
            return found.json()
        client.portal.call(asyncio.sleep, 0.05)
    raise AssertionError(found.text)


def test_shutdown_during_user_cancellation_does_not_change_the_cause(monkeypatch):
    async def scenario():
        ready, saving, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def block(*args, **kwargs):
            ready.set()
            await asyncio.Future()

        monkeypatch.setattr(DemoModel, "ainvoke", block)
        run = runs.Run("월요일 일정", "mock", new_scope())
        events = []
        run.recorder = lambda kind, **data: events.append((kind, data))
        persist = run._persist_end

        async def paused(result):
            saving.set()
            await resume.wait()
            await persist(result)

        monkeypatch.setattr(run, "_persist_end", paused)
        await ready.wait()
        cancel = asyncio.create_task(router.cancel_run(run, v2=False))
        await saving.wait()
        asyncio.get_running_loop().call_soon(resume.set)
        await run.suspend()
        await cancel
        (end,) = [data for kind, data in events if kind == "end"]
        assert (end["by"], end["reason"]) == ("user", "cancelled")

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.runtime_db
@pytest.mark.parametrize("shutdown", [False, True])
def test_cancel_while_mobile_run_is_waiting_for_its_first_slot(reopen, shutdown):
    async def scenario():
        async with reopen() as storage:
            owner = new_scope()
            await storage.records.decide(owner, True)
            offer = MobileOffer(
                version=1,
                platform="android",
                session_id=uuid4(),
                capabilities=["elements", "tap"],
                allowed_apps=["org.example.shop"],
            )
            session = mobile.MobileSession(offer, b"", "합성 요청")
            run = runs.Run("합성 요청", "openai", owner, storage=storage, mobile=session)
            # 아직 worker에 실행권을 넘기지 않았다.
            assert run.trace is None
            if shutdown:
                await run.suspend()
            else:
                await run.cancel()
            await run.worker
            assert run.result.status.value == "cancelled"
            events = await rows(storage, run.id)
            assert [e["kind"] for e in events] == ["request", "end"]
            end = events[-1]["data"]
            assert (end["by"], end["reason"]) == (
                ("server", "shutdown") if shutdown else ("user", "cancelled")
            )
            assert end["model_calls"] == 0

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_phone_run_keeps_each_choice_with_its_playbook(records_client, monkeypatch):
    client, key, (sent, replies) = records_client
    choice = client.put("/api/runs/record-consent", headers=key, json={"agreed": True})
    assert choice.status_code == 200 and choice.json()["agreed"]
    scene = json.loads((Path(__file__).parents[2] / "examples/mobile-use.json").read_text())
    monkeypatch.setattr(mobile_use, "task_skill", lambda goal: {"id": "shopping/cart", "hint": "s"})
    monkeypatch.setattr(
        mobile_use.mobile_guides, "app_guide", lambda *a, **k: {"id": "product/add", "hint": "g"}
    )
    headers = key | {"X-Mobile-Token": str(uuid4())}
    scene["start"]["request_id"] = str(uuid4())
    for request_id in (str(uuid4()), scene["start"]["request_id"]):
        replies.append(
            response(
                call(
                    "RouteChoice",
                    device_basis="current",
                    kind="device",
                    app="가상마켓",
                    goal=scene["start"]["message"],
                    cart_quantity=None,
                    message="",
                )
            )
        )
        client.post(
            "/api/runs/mobile-route",
            headers=key | {"X-Hearts-Platform": "android", "X-Hearts-Request-Id": request_id},
            json={"message": "합성 마켓에서 찾아줘"},
        ).raise_for_status()
    picked = {"goal_status": "pending", "op": "tap", "target": "1"}
    replies.append(response(call("Choice", **picked, text="", direction="", message="")))
    # 앱 플레이북은 웹이 아닌 설치된 앱에만 붙는다.
    scene["start"]["mobile"]["allowed_apps"] = ["org.example.shop"]
    scene["first"]["screen"]["app_key"] = "org.example.shop"
    started = client.post("/api/runs", headers=headers, json=scene["start"])
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    path = "/api/runs/" + run_id
    first = client.post(path + "/mobile", headers=headers, json=scene["first"])
    assert first.json()["kind"] == "command", first.text
    assert client.post(path + "/cancel", headers=headers, json={}).status_code == 200

    history = saved(client, run_id)
    kinds = [r["kind"] for r in history]
    assert kinds.index("observation") < kinds.index("model") < kinds.index("command")
    command = next(r["data"] for r in history if r["kind"] == "command")
    assert command["command_id"] == first.json()["command_id"]
    assert history[-1]["data"]["by"] == "user"
    linked = (
        client.get(
            "/runs/records",
            headers=web(),
            params={"request_key": history[0]["data"]["request_key"], "feature": "mobile"},
        )
        .raise_for_status()
        .json()
    )
    assert sorted(r["request"] for r in linked) == sorted(
        ["합성 마켓에서 찾아줘", scene["start"]["message"]]
    )
    model = next(r for r in history if r["kind"] == "model")
    assert (model["role"], model["skill"], model["guide"]) == (
        "mobile_plan",
        "shopping/cart",
        "product/add",
    )
    assert scene["start"]["message"] in json.dumps(model["data"]["messages"], ensure_ascii=False)
    assert history[-1]["data"]["status"] == "cancelled"
    shown = timeline(history)
    assert "guide=product/add" in shown and "Choice(" in shown

    # 태그와 화면 글로 다시 찾고, 확인한 원인을 덧붙인다.
    assert (
        client.post(
            f"/runs/records/{run_id}/note", headers=web(), json={"text": "합성 원인"}
        ).status_code
        == 204
    )
    found = client.get(
        "/runs/records",
        headers=web(),
        params={
            "guide": "product/add",
            "status": "cancelled",
            "input_type": "text",
            "app": "org.example.shop",
            "reason": "cancelled",
        },
    ).json()
    (row,) = [r for r in found if r["run_id"] == run_id]
    assert row["notes"] == ["합성 원인"] and "합성 원인" in listing([row])
    for wrong in (web("dev2"), key):
        prefix = "/api" if wrong is key else ""
        assert client.get(prefix + "/runs/records", headers=wrong).status_code == 403


@pytest.mark.runtime_db
def test_chat_and_route_keep_the_message_and_the_answer(records_client):
    client, key, (sent, replies) = records_client
    client.put("/api/runs/record-consent", headers=key, json={"agreed": True})
    replies.append(response(message("합성 답변이에요.")))
    replies.extend(response(message("합성 답변이에요.")) for _ in range(3))
    started = client.post("/api/runs", headers=key, json={"message": "합성 인사", "mode": "openai"})
    assert started.status_code == 202, started.text
    history = saved(client, started.json()["run_id"])
    assert history[0]["data"]["message"] == "합성 인사"
    assert any(r["kind"] == "model" for r in history)
    assert history[-1]["data"]["message"] == "합성 답변이에요."


@pytest.mark.runtime_db
def test_account_erasure_removes_records_and_consent(reopen, monkeypatch):
    # 다른 기능이 만드는 표는 이 시험 DB에 없다. 등록 여부를 확인한 뒤 원문 표만 남긴다.
    assert "runtime.run_records" in account.TABLES
    monkeypatch.setattr(account, "TABLES", ("runtime.run_records",))

    async def scenario():
        async with reopen() as storage:
            owner, run_id = new_scope(), uuid4()
            await storage.records.decide(owner, True)
            choice = ai_consent.Choice(version=ai_consent.VERSION, revision=0, agreed=True)
            assert (await ai_consent.state(storage.store, owner, choice)).agreed
            storage.records.bind(owner, run_id)("request", message="합성 요청")
            assert len(await rows(storage, run_id)) == 1
            async with storage.store.conn.connection() as conn, conn.transaction():
                await account.erase_scope(conn, owner)
            assert (await ai_consent.state(storage.store, owner)).revision == 0
            # 탈퇴 뒤에 도착한 원문도 남지 않는다.
            storage.records.bind(owner, run_id)("end", status="completed")
            assert await rows(storage, run_id) == []

    asyncio.run(scenario())
