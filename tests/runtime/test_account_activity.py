"""계정 화면에는 허용한 상태와 고정 업무명만 남는다."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request
from psycopg import OperationalError

from app.contracts import AgentEvent
from app.runtime.account_activity import account_activity
from app.runtime.checkpoint import memory_storage
from app.runtime.runs import Run

from .run_helpers import new_scope


def _request(storage):
    request = Request({"type": "http"})
    request.state.scope = new_scope()
    request.state.storage = storage
    request.state.runs = {}
    return request


def test_live_projection_is_scoped_and_counts_the_original_run_once(monkeypatch):
    request = _request(memory_storage())
    app, web, other = new_scope(), new_scope(), new_scope()
    scopes = {"first": (app, web), "other": (other, new_scope())}
    monkeypatch.setattr(Run, "_launch", lambda self: None)

    def live(scope, **fields):
        run = Run("비공개 입력", "mock", scope, storage=request.state.storage)
        run._slot = asyncio.Event()
        run._slot.set()
        for name, value in fields.items():
            setattr(run, name, value)
        request.state.runs[run.id] = run
        return run

    live(
        app,
        waiting=True,
        _slot=None,
        approval=SimpleNamespace(action=SimpleNamespace(tool_name="make_phone_call")),
    )
    live(web, waiting=True, clarification=SimpleNamespace(status="pending"), _slot=None)
    live(app, queued=True, _queued_wait=True)
    live(web, _waiting_result=True, _slot=None)
    live(web, check=SimpleNamespace(execution=True), _slot=None)
    live(web, result=object())
    live(app, expired=True)
    live(app.model_copy(update={"account_id": uuid4()}))
    live(app.model_copy(update={"assistant_id": uuid4()}))
    live(other, mobile=object())
    tool = live(app)
    tool.previews._names["synthetic"] = "비공개 도구명"
    tool.previews.record(
        AgentEvent(
            task_id=tool.task.task_id,
            run_id=tool.id,
            sequence=1,
            call_index=1,
            event_type="tool_started",
            occurred_at=datetime.now(UTC),
            tool_name="synthetic",
        ),
        approved_tool=None,
    )
    # 제안 확인과 7a도 같은 실행 등록부를 사용한다.
    request.state.checks = SimpleNamespace(runs=request.state.runs)
    result = asyncio.run(account_activity(request, scopes, history_owner="first"))
    assert [(t["channel"], t["status"]) for t in result["first"]["current"]] == [
        ("app", "waiting_approval"),
        ("web", "waiting_answer"),
        ("app", "queued"),
        ("web", "running"),
        ("web", "running"),
        ("app", "running"),
    ]
    assert result["first"]["current"][0]["action"] == "전화 발신"
    assert result["first"]["current"][-1]["action"] == "도구"
    assert not result["first"]["history_available"]
    assert [t["action"] for t in result["other"]["current"]] == ["기기 작업"]
    assert "비공개" not in str(result) and str(app.user_id) not in str(result)


def test_only_selected_owner_queries_history_and_outage_preserves_live_status():
    calls = 0

    def unavailable():
        nonlocal calls
        calls += 1
        raise OperationalError("비공개 오류")

    request = _request(
        SimpleNamespace(
            records=object(),
            store=SimpleNamespace(conn=SimpleNamespace(connection=unavailable)),
            live_conversations={},
        )
    )
    scopes = {"one": (new_scope(), new_scope()), "two": (new_scope(), new_scope())}
    request.state.runs[uuid4()] = SimpleNamespace(
        task=SimpleNamespace(scope=scopes["one"][0]),
        expired=False,
        result=None,
        waiting=True,
        pending_question=None,
        approval=None,
        received_at=None,
    )
    asyncio.run(account_activity(request, scopes))
    assert calls == 0
    result = asyncio.run(account_activity(request, scopes, history_owner="one"))
    assert calls == 1 and not result["one"]["history_available"]
    assert result["one"]["current"][0]["status"] == "waiting_approval"
    assert "비공개" not in str(result)


@pytest.mark.runtime_db
def test_recent_requires_consent_and_completed_runs_within_retention(reopen):
    app, web, other = new_scope(), new_scope(), new_scope()
    scopes = {"first": (app, web), "other": (other, new_scope())}

    async def exercise():
        async with reopen() as storage:
            records = storage.records
            request = _request(storage)
            for scope in [app, web, other]:
                await records.decide(scope, True)

            def write(scope, status, *, source="user", tool=None):
                key = uuid4()
                record = records.bind(scope, key)
                record("request", source=source, message="비공개 입력")
                if tool:
                    record("tool", name=tool, arguments="비공개 인자")
                if status:
                    record("end", status=status, message="비공개 결과")
                return key

            async def recent():
                result = await account_activity(request, scopes, history_owner="first")
                assert result["first"]["history_available"]
                assert result["other"]["recent"] == []
                assert "비공개" not in str(result)
                return result["first"]["recent"]

            try:
                older = write(web, "failed")
                for status in ["cancelled", "failed", "partial_failed", "completed"]:
                    write(app, status, tool="비공개 도구명")
                write(web, "completed", tool="web_search")
                write(other, "cancelled")
                write(app, "completed", source="mobile-route")
                write(web, None)
                write(web, "비공개 상태")
                expired = write(app, "cancelled")
                await records._queue.join()
                assert await records.annotate(older, "비공개 메모")
                async with storage.store.conn.connection() as conn:
                    await conn.execute(
                        "UPDATE runtime.run_records SET at=now()-interval '31 days' WHERE run_id=%s",
                        (expired,),
                    )
                rows = await recent()
                assert [t["status"] for t in rows] == [
                    "completed",
                    "completed",
                    "partial_failed",
                    "failed",
                    "cancelled",
                ]
                assert [t["channel"] for t in rows] == ["web", "app", "app", "app", "app"]
                assert rows[0]["action"] == "웹 검색" and rows[1]["action"] == "도구"
                assert all(t["at"].tzinfo is UTC for t in rows)
                async with storage.store.conn.connection() as conn:
                    audit = await conn.execute(
                        "SELECT count(*) AS n FROM runtime.run_record_access "
                        "WHERE actor=%s AND operation='dashboard'",
                        (str(request.state.scope.user_id),),
                    )
                    assert (await audit.fetchone())["n"] == 5
                await records.decide(app, False)
                assert [t["status"] for t in await recent()] == ["completed", "failed"]
                await records.decide(web, False)
                assert await recent() == []
            finally:
                for scope in [app, web, other]:
                    await records.decide(scope, False)

    asyncio.run(exercise())
