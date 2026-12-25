"""같은 실행의 SSE 두 개 중 하나만 끊고, 마지막으로 받은 음성 조각 다음부터 다시 읽는다."""

import asyncio
import base64
import json
import socket
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import uvicorn
from langchain_core.messages import AIMessageChunk

from app.interaction import voice
from app.playground import app
from app.runtime import checkpoint, runs

from .test_approval import script, use


@asynccontextmanager
async def clients():
    # TestClient는 응답이 끝날 때까지 모으므로 실제 소켓으로 전송 중 연결을 끊는다.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with (
                httpx.AsyncClient(base_url=url, trust_env=False) as first,
                httpx.AsyncClient(base_url=url, trust_env=False) as second,
            ):
                yield first, second
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)


async def frames(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    fields = {}
    async for line in response.aiter_lines():
        if not line:
            if "data" in fields:
                fields["data"] = json.loads(fields["data"])
                yield fields
            fields = {}
        elif not line.startswith(":"):
            key, value = line.split(": ", 1)
            fields[key] = value


async def through_audio(stream):
    batch = []
    async for frame in stream:
        batch.append(frame)
        if frame.get("event") == "audio":
            return batch
    pytest.fail("다음 음성 조각을 받기 전에 SSE가 종료됐습니다.")


@pytest.mark.parametrize("cancel", [False, True], ids=["completed", "cancelled"])
def test_reconnect_during_audio(monkeypatch, cancel):
    first, second, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    closed = asyncio.Event()
    chunks = [bytes([n]) * voice.CHUNK_BYTES for n in (1, 2, 3)]

    async def answer(*args, **kwargs):
        yield AIMessageChunk(content="가상 안내입니다.")
        await finish.wait()

    class Audio(httpx.AsyncByteStream):
        async def __aiter__(self):
            for ready, chunk in zip((first, second, finish), chunks, strict=True):
                await ready.wait()
                yield chunk

        async def aclose(self):
            closed.set()

    model = script("안내")
    model.astream = answer
    use(monkeypatch, model)
    monkeypatch.setattr(runs.public_tools, "select", AsyncMock(return_value=[]))
    for key in ("RUNTIME_DATABASE_URL", "HEARTS_MEMORY", "HEARTS_BROWSER"):
        monkeypatch.delenv(key, raising=False)
    speech = Mock(return_value=httpx.Response(200, stream=Audio()))
    speech_client = httpx.AsyncClient(
        base_url="https://speech.invalid", transport=httpx.MockTransport(speech)
    )
    monkeypatch.setattr(voice, "_speech_client", lambda: speech_client)
    storage = checkpoint.memory_storage()
    monkeypatch.setattr(checkpoint, "memory_storage", lambda: storage)
    delete = storage.saver.adelete_thread

    async def slow_cleanup(thread_id):
        # 취소 후 DB 정리 중 마지막 음성 조각이 도착해도 새 이벤트를 보내면 안 된다.
        finish.set()
        await closed.wait()
        await delete(thread_id)

    if cancel:
        monkeypatch.setattr(storage.saver, "adelete_thread", slow_cleanup)

    async def scenario():
        async with clients() as (a, b):
            body = {"message": "가상 안내", "mode": "bedrock", "voice": True}
            start = await a.post("/runs", json=body)
            path = "/runs/" + start.raise_for_status().json()["run_id"]
            url = path + "/events"
            async with a.stream("GET", url) as live:
                stream = frames(live)
                async with b.stream("GET", url) as interrupted:
                    first.set()
                    history = await through_audio(stream)
                    prefix = await through_audio(frames(interrupted))
                    assert history == prefix

                second.set()
                history.extend(await through_audio(stream))
                assert (await a.get(path)).json()["status"] == "running"
                if cancel:
                    assert (await a.post(path + "/cancel")).json()["status"] == "cancelled"
                headers = {"Last-Event-ID": prefix[-1]["id"]}
                async with b.stream("GET", url, headers=headers) as resumed:
                    if not cancel:
                        finish.set()
                    replay = prefix + [frame async for frame in frames(resumed)]
                    history.extend([frame async for frame in stream])
            assert replay == history
            assert [int(f["id"]) for f in history[:-1]] == list(range(1, len(history)))
            result = (await a.get(path)).raise_for_status().json()
            assert history[-1] == {"event": "result", "data": result}
            assert result["status"] == ("cancelled" if cancel else "completed")
            events = [f.get("event") or f["data"]["event_type"] for f in history]
            assert events[-2:] == ["task_" + result["status"], "result"], events
            assert events.count("sentence") == events.count("result") == 1
            audio = [f["data"] for f in history if f.get("event") == "audio"]
            assert [base64.b64decode(item["audio"]) for item in audio] == (
                chunks[:2] if cancel else chunks
            )
            assert events.count("audio_end") == (0 if cancel else 1)
            assert closed.is_set() and speech_client.is_closed
            model.ainvoke.assert_awaited_once()
            speech.assert_called_once()

    asyncio.run(asyncio.wait_for(scenario(), 12))
