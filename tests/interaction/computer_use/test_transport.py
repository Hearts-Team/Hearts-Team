"""The relay between Chromium and the network. No outside connection is made."""

import asyncio

import pytest

from app.interaction.computer_use import transport


async def ask(directory, request: bytes) -> bytes:
    async with await transport.start_egress(directory):
        reader, writer = await asyncio.open_unix_connection(directory / "egress.sock")
        writer.write(request)
        await writer.drain()
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        return answer


@pytest.fixture
def no_network(monkeypatch):
    async def refuse(*args, **kwargs):
        raise AssertionError("nothing may be fetched")

    monkeypatch.setattr(transport.asyncio, "open_connection", refuse)
    monkeypatch.setattr(transport, "public_address", refuse)


def test_a_plain_http_page_is_sent_back_to_https_without_a_fetch(tmp_path, no_network):
    request = (
        b"GET http://shop.example.invalid/a/?q=1 HTTP/1.1\r\nHost: shop.example.invalid\r\n\r\n"
    )
    head = asyncio.run(ask(tmp_path, request)).split(b"\r\n")
    assert head[0].startswith(b"HTTP/1.1 307")
    assert b"Location: https://shop.example.invalid/a/?q=1" in head


@pytest.mark.parametrize(
    "line",
    [
        b"POST http://shop.example.invalid/ HTTP/1.1",
        b"GET http://127.0.0.1/ HTTP/1.1",
        b"GET http://localhost/ HTTP/1.1",
        b"GET http://shop.example.invalid:8080/ HTTP/1.1",
        b"GET http://user@shop.example.invalid/ HTTP/1.1",
        b"CONNECT shop.example.invalid:80 HTTP/1.1",
    ],
)
def test_other_plain_requests_are_still_refused(tmp_path, no_network, line):
    assert asyncio.run(ask(tmp_path, line + b"\r\n\r\n")).startswith(b"HTTP/1.1 403")
