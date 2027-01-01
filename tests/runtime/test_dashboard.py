"""집계는 실행 ID로 세고 원문과 개인 식별자는 내보내지 않는다."""

import asyncio
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.runtime.dashboard import DashboardFilter, Review

from .api_helpers import issue, shared_client, web
from .run_helpers import new_scope


@pytest.mark.parametrize(
    "bad",
    [
        {"days": 0},
        {"days": 31},
        {"limit": 201},
        {"text": "원문"},
        {"min_ms": -0.1},
        {"min_ms": "nan"},
        {"min_ms": "inf"},
    ],
)
def test_bounded_filter(bad):
    with pytest.raises(ValidationError):
        DashboardFilter(**bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"verdict": "passed", "first_mismatch": "input"},
        {"verdict": "unreviewed", "cause": "other"},
        {"verdict": "missed", "cause": "개인 정보"},
        {"verdict": "missed", "text": "자유 메모"},
    ],
)
def test_only_structured_manual_misses_can_carry_a_cause(bad):
    with pytest.raises(ValidationError):
        Review(**bad)


@pytest.fixture
def dashboard_headers(monkeypatch):
    from app.core.dashboard_access import DashboardAccess

    def verify(self, token, *, request=None):
        assert token == "test.jwt.placeholder"
        return "account-test"

    monkeypatch.setattr(DashboardAccess, "verify", verify)
    return {
        "Host": "admin.heyiris.xyz",
        "Origin": "https://admin.heyiris.xyz",
        "Cf-Access-Jwt-Assertion": "test.jwt.placeholder",
    }


def test_dashboard_separate_from_basic_and_api_keys(proxy, engine, monkeypatch, dashboard_headers):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with shared_client(proxy) as client:
        path = f"/runs/records/{uuid4()}/review"
        for prefix, headers, statuses in (
            ("", web(), {403}),
            ("", web("dev2"), {403}),
            ("/api", {"X-API-Key": issue(client, "testadmin")["api_key"]}, {404, 405, 422}),
        ):
            assert client.get(prefix + "/runs/dashboard", headers=headers).status_code in statuses
            search = client.post(prefix + "/runs/records/search", headers=headers, json={})
            assert search.status_code in statuses
            result = client.post(prefix + path, headers=headers, json={"verdict": "passed"})
            assert result.status_code in statuses
        # 권한을 확인한 뒤에만 저장소가 없는 사실을 알린다.
        assert client.get("/runs/dashboard", headers=dashboard_headers).status_code == 404
        assert client.get("/runs/records", headers=dashboard_headers).status_code in {403, 404}
        assert client.get("/runs/records", headers=web()).status_code == 404


@pytest.mark.runtime_db
def test_filters_reviews_and_audit_follow_consent(
    reopen, proxy, engine, monkeypatch, dashboard_headers
):
    release = "test-" + uuid4().hex[:10]
    monkeypatch.setenv("HEARTS_RELEASE", release)
    owner, mobile, browser, other = new_scope(), uuid4(), uuid4(), uuid4()

    async def seed():
        async with reopen() as storage:
            records = storage.records
            await records.decide(owner, True)
            write = records.bind(owner, mobile)
            write("request", feature="mobile", mobile=["org.demo.shop"], message="비공개 요청")
            write("observation", app="org.demo.shop", screen={"label": "비공개 화면"})
            for attempt in [1, 2]:
                write(
                    "model",
                    role="mobile_plan",
                    skill="cart",
                    guide="add/item",
                    model="demo-model",
                    attempt=attempt,
                    duration_ms=100 * attempt,
                    messages=["비공개 모델 입력"],
                )
            write("refused", op="tap", app="org.demo.shop", by="server", reason="repeated_action")
            write("end", by="model", status="completed", message="비공개 답변")
            write = records.bind(owner, browser)
            write("request", input_type="image")
            write("tool", name="browser_use", duration_ms=200)
            write("api", name="demo", status="failed", reason="timeout", duration_ms=900)
            write("end", status="failed", by="system", reason="timeout")
            write = records.bind(owner, other)
            write("request", input_type="text")
            write("model", role="chat")
            write("wait")
            records.bind(owner, uuid4())("attachment", stage="upload")
            await records._queue.join()
            assert await records.annotate(mobile, "검토 passed / 비공개 메모")
            async with storage.store.conn.connection() as conn:
                await conn.execute(
                    "DELETE FROM runtime.run_records WHERE run_id=%s AND kind='model' AND role='chat'",
                    (other,),
                )

    async def clear():
        async with reopen() as storage:
            async with storage.store.conn.connection() as conn:
                result = await conn.execute(
                    "SELECT DISTINCT operation FROM runtime.run_record_access "
                    "JOIN runtime.run_records USING (record_id) WHERE user_id=%s",
                    (owner.user_id,),
                )
                assert {"dashboard", "review", "find"} <= {
                    r["operation"] for r in await result.fetchall()
                }
            await storage.records.decide(owner, False)

    asyncio.run(seed())
    route = f"/runs/records/{mobile}/review"
    with shared_client(proxy) as client:

        def report(**filters):
            result = client.get(
                "/runs/dashboard", headers=dashboard_headers, params={"release": release, **filters}
            ).raise_for_status()
            assert result.headers["cache-control"] == "no-store"
            assert "비공개" not in result.text and str(owner.user_id) not in result.text
            return result.json()

        search = client.post(
            "/runs/records/search",
            headers=dashboard_headers,
            json={
                "days": 7,
                "text": "비공개 요청",
                "limit": 50,
                "request_key": None,
                "file_id": None,
            },
        ).raise_for_status()
        assert not search.request.url.query and search.headers["cache-control"] == "no-store"
        assert any(row["run_id"] == str(mobile) for row in search.json())
        assert (
            client.post(
                "/runs/records/search", headers=dashboard_headers, json={"days": 31}
            ).status_code
            == 422
        )
        detail = f"/runs/records/{mobile}"
        assert client.get("/runs/records", headers=dashboard_headers).status_code in {403, 404}
        note = client.post(detail + "/note", headers=dashboard_headers, json={"text": "검토 메모"})
        assert note.status_code == 204
        for headers in (dashboard_headers, web()):
            rows = client.get(detail, headers=headers).raise_for_status()
            assert rows.headers["cache-control"] == "no-store"
            assert rows.json()[-1]["data"]["text"] == "검토 메모"
        data = report(limit=1)
        assert data["runs"] == 3 and data["events"] == 12 and data["uploads"] == 1
        assert data["statuses"] == {"completed": 1, "failed": 1, "unknown": 1}
        assert data["missing_end"] == 1 and data["timed"] == 2 and data["gaps"] == 1
        assert data["signals"] == dict(refused=1, repeated=1, retry=1, failed=1, missing_end=1)
        assert report(signal="missing_end")["examples"][0]["run_id"] == str(other)
        assert report(signal="retry")["examples"][0]["run_id"] == str(mobile)
        assert report(signal="failed", stage="action")["runs"] == 0
        assert report(signal="failed", stage="execute")["examples"][0]["run_id"] == str(browser)
        action = next(stage for stage in data["stages"] if stage["stage"] == "action")
        slow = report(stage="action", min_ms=action["p95_ms"])
        assert slow["runs"] == 1 and slow["examples"][0]["run_id"] == str(mobile)
        assert slow["events"] == 6  # 조건에 맞은 실행의 다른 이벤트도 유지한다.
        assert report(stage="action", min_ms=200, signal="retry")["runs"] == 1
        assert report(stage="action", min_ms=200.01)["runs"] == 0
        assert report(stage="action", min_ms=100, signal="refused")["runs"] == 0
        assert report(stage="request", min_ms=0)["runs"] == 0
        assert report(min_ms=900)["examples"][0]["run_id"] == str(browser)
        assert report(signal="repeated", stage="action")["runs"] == 1
        assert report(signal="refused", reason="repeated_action", operation="tap")["runs"] == 1
        assert report(by="server")["runs"] == 0
        assert data["reviews"]["unreviewed"] == 3 and len(data["examples"]) == 1
        assert [r["runs"] for r in data["routes"]] == [1, 1, 1]
        assert report(input_type="image", provider="demo", reason="timeout")["runs"] == 1
        assert report(route="mobile", status="failed")["runs"] == 0
        assert report(route="other")["p95_ms"] is None
        assert report(offset=1, limit=1)["examples"] != data["examples"]
        assert report(stage="execute", tool="browser_use")["examples"][0]["run_id"] == str(browser)

        def review(**value):
            result = client.post(route, headers=dashboard_headers, json=value)
            assert result.status_code == 204, result.text
            assert result.headers["cache-control"] == "no-store"

        review(verdict="missed", first_mismatch="action", cause="knowledge")
        data = report(
            skill="cart",
            guide="add/item",
            status="completed",
            app="org.demo.shop",
            model="demo-model",
            cause="knowledge",
            first_mismatch="action",
            verdict="missed",
        )
        assert data["runs"] == 1 and data["events"] == 6
        assert data["reviews"]["missed"] == 1
        action = next(r for r in data["stages"] if r["stage"] == "action")
        assert action["runs"] == action["refused"] == action["first_mismatch"] == 1
        assert action["repeated"] == action["retries"] == 1 and action["events"] == 3
        assert action["p50_ms"] == 150 and action["p95_ms"] == 195
        (skill,) = data["dimensions"]["skills"]
        assert skill["runs"] == 1 and skill["events"] == 2
        assert skill["first_mismatch"]["action"] == skill["missed"] == 1 and not skill["failed"]
        review(verdict="passed")
        assert report(verdict="passed")["runs"] == 1 and report(cause="knowledge")["runs"] == 0
        review(verdict="unreviewed")
        assert report()["reviews"]["unreviewed"] == 3
        asyncio.run(clear())
        assert report()["runs"] == 0
        assert (
            client.post(route, headers=dashboard_headers, json={"verdict": "unknown"}).status_code
            == 404
        )


@pytest.mark.runtime_db
def test_window_and_review_expiry_do_not_extend_retention(reopen, monkeypatch):
    from app.runtime.dashboard import aggregate, review_record

    release = "test-" + uuid4().hex[:10]
    monkeypatch.setenv("HEARTS_RELEASE", release)
    owner, actor, route, main = new_scope(), uuid4(), uuid4(), uuid4()
    request_id = uuid4()

    async def scenario():
        async with reopen() as storage:
            records = storage.records
            await records.decide(owner, True)
            classify = records.bind(owner, route, request_id=request_id)
            classify("request", source="mobile-route")
            classify("model", role="tool_select", answer="RouteChoice", duration_ms=10)
            classify("end", status="completed")
            run = records.bind(owner, main, request_id=request_id)
            run("request", feature="mobile")
            run("receipt", status="applied")
            await records._queue.join()
            async with storage.store.conn.connection() as conn:

                async def read(**filters):
                    return await aggregate(
                        conn, DashboardFilter(release=release, **filters), actor=actor
                    )

                data = await read(route="mobile")
                assert data["runs"] == 2 and data["events"] == 5
                assert data["stages"][1]["runs"] == 1
                assert data["stages"][1]["p50_ms"] == 10
                assert (await read(stage="route"))["examples"][0]["run_id"] == str(route)
                verdict = Review(verdict="unknown")
                assert await review_record(conn, route, verdict, actor=actor)
                rows = await conn.execute(
                    "SELECT min(at) AS first, max(at) FILTER (WHERE kind='note') AS note "
                    "FROM runtime.run_records WHERE run_id=%s",
                    (route,),
                )
                row = await rows.fetchone()
                assert row["note"] == row["first"]
                await conn.execute(
                    "UPDATE runtime.run_records SET at=at-interval '2 days' WHERE run_id=%s",
                    (route,),
                )
                assert (await read(days=1))["runs"] == 1
                assert (await read(days=7))["reviews"]["unknown"] == 1
                await conn.execute(
                    "UPDATE runtime.run_records SET at=at-interval '30 days' WHERE run_id=%s",
                    (route,),
                )
                assert (await read(days=30))["runs"] == 1
                assert not await review_record(conn, route, verdict, actor=actor)
            await records.decide(owner, False)

    asyncio.run(scenario())
