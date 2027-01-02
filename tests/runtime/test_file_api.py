"""첨부 업로드와 취소의 HTTP 경계, PostgreSQL에서 만료된 원본과 기록을 함께 지우는 순서."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from langgraph.store.memory import InMemoryStore

from app.contracts import Scope
from app.contracts.files import MAX_FILE_BYTES, FileProblem, FileSupport
from app.integration.files import NAMESPACE, BlobError, LocalBlobs, files_for
from app.runtime import file_api
from app.runtime.run_records import RunRecords, consent_prefix

TOO_LARGE = FileProblem("too_large").detail


def new_scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


def headers(file_id=None, name="메모.txt", media_type="text/plain", **extra):
    return {
        "X-File-Id": str(file_id or uuid4()),
        "X-File-Name": quote(name, safe=""),
        "Content-Type": media_type,
        **extra,
    }


def chunks(count, size=1024 * 1024, taken=None):
    async def body():
        for number in range(count):
            if taken is not None:
                taken.append(number)
            yield b"a" * size

    return body()


@asynccontextmanager
async def router_client(blobs, *, slots=4, owner=None):
    app = FastAPI()
    app.include_router(file_api.router)
    storage = SimpleNamespace(
        store=InMemoryStore(), blobs=blobs, upload_slots=asyncio.Semaphore(slots)
    )
    current = SimpleNamespace(storage=storage, scope=owner or new_scope())

    @app.middleware("http")
    async def state(request, call_next):
        request.state.storage, request.state.scope = current.storage, current.scope
        return await call_next(request)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        yield client, current


def test_upload_resend_conflict_and_cancel(tmp_path):
    async def scenario():
        async with router_client(LocalBlobs(tmp_path)) as (client, current):
            file_id = uuid4()
            first = await client.post("/runs/files", headers=headers(file_id), content=b"hello")
            assert first.status_code == 201
            view = first.json()
            assert view.keys() == {"file_id", "name", "media_type", "size", "expires_at"}
            assert (view["file_id"], view["name"], view["size"]) == (str(file_id), "메모.txt", 5)
            again = await client.post("/runs/files", headers=headers(file_id), content=b"hello")
            assert (again.status_code, again.json()) == (201, view)
            other = await client.post("/runs/files", headers=headers(file_id), content=b"other")
            assert other.status_code == 409
            assert other.json() == {"detail": FileProblem("conflict").detail}

            owner, current.scope = current.scope, new_scope()
            assert (await client.delete(f"/runs/files/{file_id}")).status_code == 404
            current.scope = owner
            assert (await client.delete(f"/runs/files/{file_id}")).status_code == 204
            assert (await client.delete(f"/runs/files/{file_id}")).status_code == 404
            assert not list(tmp_path.iterdir())

    asyncio.run(scenario())


def test_body_size_is_checked_before_and_while_reading(tmp_path):
    async def scenario():
        async with router_client(LocalBlobs(tmp_path)) as (client, _):
            taken = []
            reply = await client.post(
                "/runs/files", headers=headers(), content=chunks(1, taken=taken)
            )
            assert reply.status_code == 411 and not taken
            for size in (str(MAX_FILE_BYTES + 1), "9" * 30, "-1", "abc"):
                reply = await client.post(
                    "/runs/files",
                    headers=headers(**{"Content-Length": size}),
                    content=chunks(1, taken=taken),
                )
                assert reply.status_code == 413 and not taken
            # 작게 알리고 더 보내면 한도를 넘는 조각에서 멈춘다.
            reply = await client.post(
                "/runs/files",
                headers=headers(**{"Content-Length": "10"}),
                content=chunks(50, taken=taken),
            )
            assert reply.status_code == 413 and reply.json() == {"detail": TOO_LARGE}
            assert len(taken) == MAX_FILE_BYTES // (1024 * 1024) + 1
            assert not list(tmp_path.iterdir())

    asyncio.run(scenario())


def test_refused_files_and_requests(tmp_path):
    async def scenario():
        async with router_client(LocalBlobs(tmp_path)) as (client, current):

            async def status(content=b"data", **changes):
                reply = await client.post(
                    "/runs/files", headers=headers(**changes), content=content
                )
                return reply.status_code

            assert await status(media_type="video/mp4") == 415
            assert await status(media_type="application/pdf") == 415
            assert await status(content=b"%PDF-1.7 broken", media_type="application/pdf") == 422
            assert await status(content=b"") == 422
            assert await status(media_type="Text/Plain; charset=utf-8") == 201
            assert await status(file_id="not-a-uuid") == 422
            assert (await client.delete("/runs/files/not-a-uuid")).status_code == 422
            missing = {key: value for key, value in headers().items() if key != "X-File-Id"}
            reply = await client.post("/runs/files", headers=missing, content=b"data")
            assert reply.status_code == 422
            current.storage.blobs = None
            assert await status() == 404
            assert (await client.delete(f"/runs/files/{uuid4()}")).status_code == 404

    asyncio.run(scenario())


def test_waiting_uploads_do_not_read_their_bodies(tmp_path, monkeypatch):
    async def scenario():
        opened, release = asyncio.Event(), asyncio.Event()

        async def slow():
            yield b"a"
            opened.set()
            await release.wait()

        async with router_client(LocalBlobs(tmp_path), slots=1) as (client, _):
            sized = headers(**{"Content-Length": "1"})
            first = asyncio.create_task(client.post("/runs/files", headers=sized, content=slow()))
            await opened.wait()
            taken = []
            waiting = headers(**{"Content-Length": "1"})
            second = asyncio.create_task(
                client.post("/runs/files", headers=waiting, content=chunks(1, 1, taken))
            )
            await asyncio.sleep(0.05)
            assert not taken
            release.set()
            assert [(await first).status_code, (await second).status_code] == [201, 201]

            # 본문을 보내다 멈춘 연결이 자리를 계속 차지하지 못한다.
            monkeypatch.setattr(file_api, "IDLE_SECONDS", 0.05)
            release.clear()
            stuck = await client.post(
                "/runs/files", headers=headers(**{"Content-Length": "1"}), content=slow()
            )
            assert stuck.status_code == 408
            assert (
                await client.post("/runs/files", headers=headers(), content=b"a")
            ).status_code == 201

    asyncio.run(scenario())


def test_slow_upload_is_accepted_while_it_makes_progress(tmp_path, monkeypatch):
    async def slow():
        for _ in range(6):
            await asyncio.sleep(0.1)
            yield b"a"

    async def scenario():
        async with router_client(LocalBlobs(tmp_path)) as (client, _):
            sized = {"Content-Length": "6"}
            monkeypatch.setattr(file_api, "IDLE_SECONDS", 0.4)
            reply = await client.post("/runs/files", headers=headers(**sized), content=slow())
            assert reply.status_code == 201
            # 조금씩 계속 보내도 업로드 자리를 끝없이 쓰지는 못한다.
            monkeypatch.setattr(file_api, "BODY_SECONDS", 0.25)
            reply = await client.post("/runs/files", headers=headers(**sized), content=slow())
            assert reply.status_code == 408

    asyncio.run(scenario())
    # 앱은 600초까지 기다린다. 약한 이동 통신에서도 10MB를 끝까지 보낼 수 있어야 한다.
    assert MAX_FILE_BYTES * 8 / 600 <= 150_000


@pytest.mark.parametrize(
    ("encoded", "expected"),
    [
        (quote("계약서 최종.pdf"), "계약서 최종.pdf"),
        # macOS는 한글을 자모로 나눠 보낸다.
        ("%E1%84%80%E1%85%A1.txt", "가.txt"),
        ("..%2F..%2Fetc%2Fpasswd", "passwd"),
        ("C%3A%5Cfolder%5Cnote.txt", "note.txt"),
        ("a%0D%0Ab%00%09c.txt", "a b c.txt"),
        ("photo%E2%80%AEgpj.exe", "photogpj.exe"),
        ("%FF%FE", file_api.UNNAMED),
        ("..", file_api.UNNAMED),
        ("%20%2F", file_api.UNNAMED),
        (None, file_api.UNNAMED),
        ("a" * 300 + ".docx", "a" * 115 + ".docx"),
        ("a" * 300, "a" * 120),
    ],
)
def test_file_name(encoded, expected):
    assert file_api.file_name(encoded) == expected


def test_support_needs_a_blob_store_and_an_openai_model(monkeypatch):
    def support(blobs):
        storage = SimpleNamespace(blobs=blobs)
        return file_api.support(SimpleNamespace(state=SimpleNamespace(storage=storage)))

    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    for model, expected in (("openai", FileSupport()), ("luna", FileSupport()), ("nova", None)):
        monkeypatch.setenv("HEARTS_MAIN_MODEL", model)
        assert support(object()) == expected
        assert support(None) is None
    assert file_api.support(SimpleNamespace(state=SimpleNamespace())) is None


@pytest.fixture
def local(monkeypatch, tmp_path):
    from .api_helpers import local_client

    monkeypatch.setenv("HEARTS_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    for key in ("RUNTIME_DATABASE_URL", "HEARTS_FILES_BUCKET", "HEARTS_LLM_MODELS"):
        monkeypatch.delenv(key, raising=False)
    with local_client() as client:
        yield client


def test_playground_registers_the_routes_and_reports_support(local, monkeypatch, tmp_path):
    support = local.get("/config").json()["attachments"]
    assert support == FileSupport().model_dump(mode="json")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    assert local.get("/config").json()["attachments"] is None

    file_id = uuid4()
    reply = local.post("/runs/files", headers=headers(file_id), content=b"hello")
    assert reply.status_code == 201 and reply.headers["cache-control"] == "no-store"
    assert local.delete(f"/runs/files/{file_id}").status_code == 204
    reply = local.post("/runs/files", headers=headers(), content=iter([b"hello"]))
    assert reply.status_code == 411
    reply = local.post("/runs/files", headers=headers(), content=b"a" * (MAX_FILE_BYTES + 1))
    assert (reply.status_code, reply.json()) == (413, {"detail": TOO_LARGE})
    # 앱이 안내를 그대로 보여 줄 수 있게 문자열로 답하고 입력한 값을 되돌려 주지 않는다.
    reply = local.post("/runs/files", headers=headers("private-id"), content=b"hello")
    assert reply.status_code == 422 and isinstance(reply.json()["detail"], str)
    assert "private-id" not in reply.text


def test_upload_records_only_allowed_metadata_including_early_refusals(local):
    from app.playground import scope_for

    records = RunRecords(None)
    local.app_state["storage"] = replace(local.app_state["storage"], records=records)
    file_id = uuid4()
    sent = headers(file_id, "PRIVATE-NAME.txt")
    path = "/runs/files"
    body = b"PRIVATE-BODY"
    assert local.post(path, headers=sent, content=body).status_code == 201
    assert records._queue.empty()

    records._agreed[consent_prefix(scope_for("local", "local"))] = datetime.now(UTC)
    assert local.post(path, headers=sent, content=body).status_code == 201
    assert local.post(path, headers=sent, content=b"PRIVATE-OTHER").status_code == 409
    assert local.post(path, headers=sent, content=iter([body])).status_code == 411
    invalid = headers("PRIVATE-ID", media_type="PRIVATE-TYPE")
    assert local.post(path, headers=invalid, content=body).status_code == 422
    assert local.delete(f"{path}/{file_id}").status_code == 204

    rows = records._queue._queue
    saved, conflict, length, invalid = rows
    assert all(row.kind == "attachment" and row.started_at <= row.at for row in rows)
    assert len({row.run_id for row in rows}) == 4
    assert saved.data["status"] == "stored" and saved.data["size"] == len(body)
    assert saved.data["media_type"] == "text/plain" and saved.data["input_type"] == "file"
    assert all(row.data["file_id"] == str(file_id) for row in (saved, conflict, length))
    assert conflict.data["reason"] == "conflict" and length.data["reason"] == "length_required"
    assert invalid.data["reason"] == "invalid_file_id" and invalid.data["file_id"] is None
    assert "PRIVATE" not in str(rows)


def test_upload_never_picks_up_consent_granted_while_reading(tmp_path):
    async def scenario():
        async with router_client(LocalBlobs(tmp_path)) as (client, current):
            records = current.storage.records = RunRecords(None)
            owner = consent_prefix(current.scope)

            async def change_consent(agree):
                if agree:
                    records._agreed[owner] = datetime.now(UTC)
                else:
                    records._agreed.pop(owner, None)
                yield b"hello"

            for agree in (True, False):
                reply = await client.post(
                    "/runs/files",
                    headers=headers(**{"Content-Length": "5"}),
                    content=change_consent(agree),
                )
                assert reply.status_code == 201
                assert records._queue.empty()

    asyncio.run(scenario())


def test_playground_without_a_blob_store(client):
    assert client.get("/config").json()["attachments"] is None
    assert client.post("/runs/files", headers=headers(), content=b"a").status_code == 404


def test_api_keys_separate_owners(proxy, engine, monkeypatch, tmp_path):
    from .api_helpers import issue, shared_client

    monkeypatch.setenv("HEARTS_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    with shared_client(proxy) as client:
        mine = {"X-API-Key": issue(client)["api_key"]}
        other = {"X-API-Key": issue(client, "dev2")["api_key"]}
        assert client.get("/api/config", headers=mine).json()["attachments"]["version"] == 1
        file_id = uuid4()
        sent = headers(file_id)
        assert client.post("/api/runs/files", headers=sent, content=b"a").status_code == 401
        reply = client.post("/api/runs/files", headers=sent | mine, content=b"a")
        assert reply.status_code == 201
        path = f"/api/runs/files/{file_id}"
        assert client.delete(path, headers=other).status_code == 404
        assert client.delete(path, headers=mine).status_code == 204
        paths = client.app.openapi()["paths"]
        assert {"/api/runs/files", "/api/runs/files/{file_id}"} <= paths.keys()


@pytest.mark.parametrize("both", [True, False])
def test_wrong_storage_settings_stop_the_server(monkeypatch, tmp_path, both):
    from app.runtime.checkpoint import open_storage

    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv("HEARTS_FILES_BUCKET", "fictional-files")
    monkeypatch.setenv("HEARTS_FILES_DIR", str(tmp_path) if both else "")

    async def scenario():
        with pytest.raises(RuntimeError, match="HEARTS_FILES_BUCKET"):
            async with open_storage():
                pass

    asyncio.run(scenario())


async def expire(storage, *file_ids):
    async with storage.store.conn.connection() as conn:
        await conn.execute(
            "UPDATE store SET value = jsonb_set(value, '{expires_at}', "
            "to_jsonb('2026-01-01T00:00:00Z'::text)) WHERE key = ANY(%s)",
            ([str(file_id) for file_id in file_ids],),
        )


async def stored(storage, *keys):
    async with storage.store.conn.connection() as conn:
        found = await conn.execute(
            "SELECT key, ttl_minutes, expires_at FROM store WHERE key = ANY(%s)",
            ([str(key) for key in keys],),
        )
        return {row["key"]: row for row in await found.fetchall()}


@pytest.mark.runtime_db
def test_postgres_keeps_files_until_their_own_sweep(reopen, monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTS_FILES_DIR", str(tmp_path))
    owner = new_scope()
    old, kept, broken = uuid4(), uuid4(), uuid4()

    async def scenario():
        async with reopen() as storage:
            mine = files_for(storage, owner)
            for file_id in (old, kept):
                await mine.add(file_id, "메모.txt", "text/plain", b"hello")
            await mine.send([old, kept], "함께 쓴 글")
            await mine.describe(kept, "짧은 설명")
            # 일반 TTL 정리가 기록만 지우지 못하게 저장소의 만료 시각을 비운다.
            for row in (await stored(storage, old, kept)).values():
                assert row["ttl_minutes"] is None and row["expires_at"] is None
        async with reopen() as storage:
            mine = files_for(storage, owner)
            assert {file.file_id for file in await mine.recent()} == {old, kept}
            assert (await mine.get(kept)).summary == "짧은 설명"
            await expire(storage, old)
            assert [file.file_id for file in await mine.recent()] == [kept]
            assert len(list(tmp_path.iterdir())) == 2
            # 형식을 알 수 없는 기록은 원본을 찾을 수 없으므로 남기고 알린다.
            await storage.store.aput(
                (NAMESPACE, *mine.namespace[1:]),
                str(broken),
                {"expires_at": "2026-01-01T00:00:00Z"},
                index=False,
                ttl=None,
            )
            with pytest.raises(RuntimeError, match="첨부 기록"):
                await storage.store.sweep_ttl()
            assert (await stored(storage, old, kept, broken)).keys() == {str(kept), str(broken)}
            assert [path.name for path in tmp_path.iterdir()] == [(await mine.get(kept)).blob]
            await storage.store.adelete(mine.namespace, str(broken))
            assert await mine.delete(kept)
            assert not list(tmp_path.iterdir())

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_postgres_sweep_deletes_the_original_first_and_retries(reopen, monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTS_FILES_DIR", str(tmp_path))
    file_id, item = uuid4(), str(uuid4())

    async def scenario():
        async with reopen() as storage:
            mine = files_for(storage, new_scope())
            await mine.add(file_id, "메모.txt", "text/plain", b"hello")
            await expire(storage, file_id)
            await storage.store.aput(("temporary",), item, {}, ttl=0.0001, index=False)
            await asyncio.sleep(0.05)

            async def broken(name):
                raise BlobError("가상 장애")

            with monkeypatch.context() as patch:
                patch.setattr(storage.blobs, "delete", broken)
                with pytest.raises(BlobError):
                    await storage.store.sweep_ttl()
            # 원본 저장소가 멈춰도 다른 정리는 끝나고, 원본을 찾을 기록은 남는다.
            assert (await stored(storage, file_id, item)).keys() == {str(file_id)}
            assert len(list(tmp_path.iterdir())) == 1

            # 다른 연결이 고치는 중인 기록은 원본도 건드리지 않고 다음으로 넘긴다.
            async with storage.store.conn.connection() as conn, conn.transaction():
                await conn.execute("SELECT 1 FROM store WHERE key=%s FOR UPDATE", (str(file_id),))
                await storage.store.sweep_ttl()
                assert len(list(tmp_path.iterdir())) == 1
            await storage.store.sweep_ttl()
            assert not await stored(storage, file_id) and not list(tmp_path.iterdir())

    asyncio.run(scenario())
