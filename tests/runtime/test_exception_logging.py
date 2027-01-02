"""실제 서버 출력과 백그라운드 오류에서 합성 원문이 빠지는지 확인한다."""

import asyncio
import io
import logging
import secrets
import socket

import httpx
import pytest
import uvicorn
from uvicorn.logging import DefaultFormatter

from app.main import create_app

PRIVATE = "synthetic-private-content"


@pytest.fixture
def server_output(monkeypatch, caplog):
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(DefaultFormatter("%(levelprefix)s %(message)s", use_colors=False))
    for name in ("uvicorn.error", "asyncio"):
        caplog.set_level(logging.INFO, logger=name)
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "handlers", [handler])
        monkeypatch.setattr(logger, "propagate", False)
        monkeypatch.setattr(logger, "filters", [])
    return output


def test_shared_uvicorn_hides_chained_exception(monkeypatch, server_output):
    async def broken():
        try:
            raise ValueError(PRIVATE + "-prompt")
        except ValueError as cause:
            raise RuntimeError(PRIVATE + "-answer") from cause

    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    monkeypatch.setenv("PLAYGROUND_HOST", "192.0.2.10")
    monkeypatch.setenv("PLAYGROUND_PROXY_KEY", secrets.token_hex(32))
    for key in ("RUNTIME_DATABASE_URL", "DEVELOPER_KEYS_DATABASE_URL", "HEARTS_BROWSER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("app.main.health", broken)
    config = uvicorn.Config(create_app(), log_config=None, access_log=False, ws="none")

    async def request():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            server = uvicorn.Server(config)
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    return await client.get(f"http://127.0.0.1:{sock.getsockname()[1]}/health")
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, timeout=5)

    response = asyncio.run(request())
    assert response.status_code == 500
    assert PRIVATE not in response.text
    output = server_output.getvalue()
    assert PRIVATE not in output and "Traceback" not in output
    assert output.count("UVICORN_ERROR RuntimeError") == 1


def test_background_and_preformatted_errors(server_output):
    create_app()
    create_app()

    async def background():
        asyncio.get_running_loop().call_exception_handler(
            {"message": PRIVATE, "exception": ValueError(PRIVATE), "context": PRIVATE}
        )

    asyncio.run(background())
    logger = logging.getLogger("uvicorn.error")
    # Starlette가 시작·종료 예외를 이미 문자열로 만든 뒤 Uvicorn에 전달한다.
    logger.error("Traceback (most recent call last):\n" + PRIVATE)
    logger.error("Application startup failed. Exiting.")
    logger.error("%s", PRIVATE, exc_info=type(PRIVATE, (Exception,), {})(PRIVATE), stack_info=True)
    logger.warning("safe warning")
    output = server_output.getvalue()
    assert PRIVATE not in output and "Traceback" not in output and "Stack (" not in output
    assert "ASYNCIO_ERROR ValueError" in output
    assert "UVICORN_ERROR startup_failed" in output
    assert output.count("UVICORN_ERROR other") == 2
    assert "safe warning" in output


@pytest.mark.parametrize("entrypoint", ["local", "preview"])
def test_standalone_servers_hide_exception_groups(entrypoint, server_output):
    if entrypoint == "local":
        from fastapi import FastAPI

        from app.playground import install_playground

        install_playground(FastAPI(), shared=False)
    else:
        from app.interaction.computer_use.api import create_api

        create_api(None, {secrets.token_hex(32)}, expires=0)

    error = ExceptionGroup(PRIVATE, [KeyError(PRIVATE), RuntimeError(PRIVATE)])
    logging.getLogger("uvicorn.error").error(PRIVATE, exc_info=error)
    output = server_output.getvalue()
    assert "UVICORN_ERROR ExceptionGroup" in output
    assert PRIVATE not in output
