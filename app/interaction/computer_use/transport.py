"""The browser has no network interface. Relay only public HTTPS through a Unix socket."""

import asyncio
import ipaddress
import os
import re
import socket
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

SOCKET_DIR = Path(os.getenv("PREVIEW_SOCKET_DIR", "/run/hearts-browser"))
MAX_MESSAGE = 1024 * 1024


def valid_host(host: str) -> bool:
    # No literals, user info, zone IDs, local search suffixes or ambiguous numeric forms.
    return bool(
        len(host) <= 253
        and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
    )


def https(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            len(url) <= 2048
            and parts.scheme == "https"
            and parts.username is None
            and parts.password is None
            and parts.port in (443, None)
            and valid_host(parts.hostname or "")
            and not any(c in url for c in "\r\n\t\\")
        )
    except ValueError:
        return False


def source(url: str) -> str:
    return urlsplit(url)._replace(query="", fragment="").geturl()


async def public_address(host: str) -> str:
    if not valid_host(host):
        raise ValueError("invalid hostname")
    # Resolve once and dial the checked IPv4 address directly, including after redirects.
    _, _, records = await asyncio.to_thread(socket.gethostbyname_ex, host + ".")
    addresses = [ipaddress.IPv4Address(ip) for ip in records]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise ValueError("non-public destination")
    return str(addresses[0])


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def tunnel(reader, writer, *, upstream: Path | None = None):
    """Worker side bridges loopback to the socket. Only the controller resolves destinations."""
    remote = None
    try:
        async with asyncio.timeout(8):
            if upstream:
                other, remote = await asyncio.open_unix_connection(upstream)
            else:
                header = await reader.readuntil(b"\r\n\r\n")
                line = header.split(b"\r\n", 1)[0].decode("ascii")
                plain = re.fullmatch(r"GET http://([a-z0-9.-]+)(/[!-~]*) HTTP/1\.[01]", line)
                if plain and valid_host(plain[1]):
                    # Some HTTPS sites redirect to their own http address. Send the browser
                    # back to HTTPS. Nothing is ever fetched in plain text.
                    writer.write(
                        b"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://"
                        + (plain[1] + plain[2]).encode("ascii")
                        + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    return
                request = re.fullmatch(r"CONNECT ([a-z0-9.-]+):443 HTTP/1\.[01]", line)
                if not request:
                    raise ValueError("HTTPS CONNECT required")
                address = await public_address(request[1])
                other, remote = await asyncio.open_connection(address, 443)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
        async with asyncio.timeout(120):
            tasks = [
                asyncio.create_task(relay(reader, remote)),
                asyncio.create_task(relay(other, writer)),
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (ValueError, OSError, EOFError, asyncio.LimitOverrunError):
        if not remote:
            with suppress(OSError):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
    finally:
        if remote:
            remote.close()
        writer.close()


def enabled() -> bool:
    return os.getenv("HEARTS_BROWSER") == "1"


async def start_egress(directory: Path):
    slots = asyncio.Semaphore(48)

    async def connect(reader, writer):
        if slots.locked():
            writer.close()
            return
        async with slots:
            await tunnel(reader, writer)

    return await asyncio.start_unix_server(connect, directory / "egress.sock", limit=8192)
