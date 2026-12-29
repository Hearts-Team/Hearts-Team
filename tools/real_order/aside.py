"""한 번의 Aside REPL과 통신한다. 계정 정보와 응답은 인자나 로그로 내보내지 않는다."""

import asyncio
import json
import os
import secrets


async def run_script(
    title: str, script: bytes, options: dict, *, seconds: int = 25
) -> bytes | None:
    # Aside may exit successfully after a REPL error and can print account details to stdout.
    marker = f"HEARTS_{secrets.token_hex(16)}:"
    request = json.dumps({**options, "marker": marker}).encode("ascii")
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "USER", "LANG", "WSL_INTEROP", "WSL_DISTRO_NAME", "SystemRoot")
        if key in os.environ
    }
    try:
        process = await asyncio.create_subprocess_exec(
            "aside",
            "repl",
            "--agent",
            "chatgpt",
            "--title",
            title,
            "--file",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            async with asyncio.timeout(seconds):
                output, _ = await process.communicate(
                    b"const request = " + request + b";\n" + script
                )
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
    except OSError:
        return None
    if process.returncode != 0:
        return None
    prefix = marker.encode("ascii")
    frames = [line[len(prefix) :] for line in output.splitlines() if line.startswith(prefix)]
    return frames[0] if len(frames) == 1 else None
