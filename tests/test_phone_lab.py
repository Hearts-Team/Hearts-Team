"""PostgreSQL과 네트워크 없이 휴대폰용 프록시의 인증 경계와 스트리밍을 확인한다."""

import asyncio

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.runtime import mobile
from tools.phone_lab.proxy import HOST, PhoneProxy


def client(app):
    proxy = PhoneProxy(app, "proxy", lambda: "google", "calendar")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy), base_url="http://127.0.0.1")


async def echo(scope, receive, send):
    request = Request(scope, receive)
    response = JSONResponse(
        {
            "headers": {name: request.headers.getlist(name) for name in request.headers},
            "method": request.method,
            "query": request.url.query,
            "body": (await request.body()).decode(),
        }
    )
    await response(scope, receive, send)


def test_only_proxy_can_set_trust_headers():
    async def check():
        async with client(echo) as api:
            response = await api.put(
                "/api/widgets/calendar?timezone=Asia%2FSeoul",
                headers=[
                    ("Host", "untrusted"),
                    ("X-Hearts-User", "admin"),
                    ("X-Hearts-Proxy-Key", "first"),
                    ("x-hearts-proxy-key", "second"),
                    ("X-Forwarded-Proto", "http"),
                    ("X-Forwarded-For", "192.0.2.5"),
                    ("Authorization", "Basic untrusted"),
                    ("Cookie", "session=untrusted"),
                    ("X-API-Key", "client"),
                    ("X-Calendar-Access-Token", "calendar"),
                ],
                content=b"{}",
            )
            data = response.json()
            headers = data["headers"]
            assert headers["host"] == [HOST]
            assert headers["x-forwarded-proto"] == ["https"]
            assert headers["x-forwarded-for"] == ["127.0.0.1"]
            assert headers["x-hearts-proxy-key"] == ["proxy"]
            assert not {"cookie", "authorization", "x-hearts-user"}.intersection(headers)
            assert headers["x-api-key"] == ["client"]
            assert headers["x-calendar-access-token"] == ["calendar"]
            assert data["method"] == "PUT" and data["body"] == "{}"
            assert data["query"] == "timezone=Asia%2FSeoul"
            for name in ("google", "apple", "apple/nonce", "kakao", "kakao/nonce"):
                path = "/api/auth/" + name
                login = await api.post(path, headers={"X-API-Key": "client"})
                assert "x-api-key" not in login.json()["headers"]
                assert (await api.get(path)).status_code == 404
            assert (await api.delete("/api/widgets/calendar")).json()["method"] == "DELETE"
            upload = await api.post(
                "/api/runs/files",
                headers={"X-API-Key": "client", "X-File-Id": "file", "X-File-Name": "a.txt"},
                content=b"text",
            )
            headers = upload.json()["headers"]
            assert headers["x-api-key"] == ["client"]
            assert headers["x-file-id"] == ["file"] and headers["x-file-name"] == ["a.txt"]
            request_id = "366ab02b-a811-4470-8919-bf7bb99d1268"
            route = await api.post(
                "/api/runs/mobile-route", headers={"X-Hearts-Request-Id": request_id}
            )
            assert route.json()["headers"]["x-hearts-request-id"] == [request_id]

    asyncio.run(check())


def test_android_app_can_use_mobile_through_the_proxy(monkeypatch):
    monkeypatch.delenv("HEARTS_IPHONE_USE", raising=False)

    async def upstream(scope, receive, send):
        request = Request(scope, receive)
        request.state.mobile_api = True
        await JSONResponse(mobile.enabled(request))(scope, receive, send)

    async def check():
        async with client(upstream) as api:
            for headers, allowed in (
                ({"User-Agent": "okhttp/4.12.0"}, True),
                ({"X-Hearts-Platform": "android"}, True),
                ({"User-Agent": "okhttp/4.12.0", "X-Hearts-Platform": "ios"}, False),
                ({"User-Agent": "Hearts/1 CFNetwork"}, False),
            ):
                assert (await api.get("/api/config", headers=headers)).json() is allowed

    asyncio.run(check())


def test_denied_paths_and_qa_tokens_never_reach_the_app():
    async def upstream(scope, receive, send):
        raise AssertionError("앱으로 보내지 말아야 할 요청이에요.")

    async def check():
        async with client(upstream) as api:
            for path in (
                "/developer/keys",
                "/api/developer/keys",
                "/api/widgets/calendar/extra",
                "/api/runs-private",
                "/api/config%2Fadmin",
                "/__qa/other",
            ):
                assert (await api.get(path)).status_code == 404
            assert (await api.patch("/api/runs")).status_code == 404
            for name, field in (("google", "id_token"), ("calendar", "access_token")):
                path = f"/__qa/{name}-token"
                response = await api.get(path)
                assert response.json() == {field: name}
                assert response.headers["cache-control"] == "no-store"
                assert (await api.post(path)).status_code == 404
                assert (await api.get(path, headers={"Host": "other.invalid"})).status_code == 404

    asyncio.run(check())


def test_sse_reaches_the_client_while_the_app_still_waits():
    # httpx.ASGITransport는 전체 응답을 모은 뒤 반환하므로 ASGI 경계에서 직접 읽는다.
    async def check():
        delivered = asyncio.Queue()
        release = asyncio.Event()

        async def stream(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            for chunk in (b"data: 1\n\n", b"data: 2\n\n"):
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await release.wait()
            await send({"type": "http.response.body", "body": b""})

        scope = {"type": "http", "method": "GET", "path": "/api/widgets/events", "headers": []}
        proxy = PhoneProxy(stream, "proxy", lambda: "google", "calendar")
        task = asyncio.create_task(proxy(scope, asyncio.Queue().get, delivered.put))
        try:
            async with asyncio.timeout(1):
                assert (await delivered.get())["status"] == 200
                assert (await delivered.get())["body"] == b"data: 1\n\n"
                assert (await delivered.get())["body"] == b"data: 2\n\n"
                assert not task.done()
        finally:
            release.set()
            await task

    asyncio.run(check())
