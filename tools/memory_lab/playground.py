"""기억을 켠 로컬 Playground를 시험 전용 DB로 켜고, 끄고, 처음 상태로 되돌린다."""

import argparse
import fcntl
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import TextIO

import httpx

from tools.memory_lab import db

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "memory-playground"
START_SECONDS = 60
STOP_SECONDS = 30


def server_env(url: str) -> dict[str, str]:
    """모델 설정은 그대로 넘긴다. 실제 전화를 거는 KAT 설정과 서버 주소를 바꾸는 설정은 뺀다."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KAT_", "UVICORN_"))}
    return env | {"HEARTS_MEMORY": "1", "RUNTIME_DATABASE_URL": url}


def lock(file: TextIO, seconds: float = 0) -> bool:
    """서버가 잠금을 물려받으므로 잠기지 않았으면 서버도 꺼져 있다."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)


def stop_server(file: TextIO) -> None:
    file.seek(0)
    if not (pid := file.read()):
        raise db.LabError("다른 명령이 실행 중입니다. 끝난 뒤 다시 실행하세요.")
    with suppress(ProcessLookupError):  # 다른 명령이 방금 끝냈을 수 있다.
        os.kill(int(pid), signal.SIGTERM)
    if not lock(file, STOP_SECONDS):
        raise db.LabError(
            f"서버(PID {pid})가 아직 끝나지 않았습니다. 잠시 뒤 다시 실행하고, "
            "계속 끝나지 않으면 이 프로세스를 직접 종료하세요."
        )


def start_server(file: TextIO, url: str, port: int) -> None:
    command = [sys.executable, "-m", "uvicorn", "tools.memory_lab.panel:create_app", "--factory"]
    command += ["--host", "127.0.0.1", "--port", str(port), "--no-proxy-headers"]
    command += ["--timeout-graceful-shutdown", "5"]
    with open(STATE / "server.log", "w") as log:
        server = subprocess.Popen(
            command,
            cwd=ROOT,
            env=server_env(url),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            pass_fds=[file.fileno()],
        )
    try:
        file.write(str(server.pid))
        file.flush()
        wait_ready(server, port)
    except BaseException:
        server.terminate()
        server.wait()
        file.truncate(0)  # 끝난 서버의 PID를 다른 명령이 종료하지 않게 한다.
        raise


def wait_ready(server: subprocess.Popen, port: int) -> None:
    deadline = time.monotonic() + START_SECONDS
    while server.poll() is None and time.monotonic() < deadline:
        try:
            config = httpx.get(f"http://127.0.0.1:{port}/config", trust_env=False).json()
            ready = config["memory_enabled"] and not config["phone_enabled"]
        except httpx.TransportError:
            time.sleep(0.2)
            continue
        except (ValueError, KeyError, TypeError) as error:
            raise db.LabError(f"{port} 포트에서 다른 프로그램이 응답했습니다.") from error
        if ready:
            return
        raise db.LabError("기억이 꺼져 있거나 전화가 켜져 있어 서버를 종료했습니다.")
    raise db.LabError(f"서버를 시작하지 못했습니다. 기록을 확인하세요: {STATE / 'server.log'}")


def check_port(port: int) -> None:
    try:
        socket.create_server(("127.0.0.1", port)).close()
    except OSError as error:
        raise db.LabError(f"{port} 포트를 쓸 수 없습니다. --port로 바꾸세요.") from error


def run(command: str, port: int) -> str:
    if command != "down" and (url := os.getenv("RUNTIME_DATABASE_URL", "").strip()):
        db.check_url(url)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE / "server.pid", "a+") as file:
        if not lock(file):
            if command == "up":
                raise db.LabError("이미 켜져 있거나 다른 명령이 실행 중입니다.")
            stop_server(file)
        file.truncate(0)
        if command == "up":
            check_port(port)
            start_server(file, db.start(STATE), port)
            return (
                f"켰습니다: http://127.0.0.1:{port}/\n"
                "가상 정보만 입력하세요. OpenAI나 Bedrock 모드에서는 입력과 저장된 기억이 "
                "모델 제공자에게 전송되고 요금이 듭니다."
            )
        if command == "down":
            db.stop(STATE)
            return "껐습니다. 저장한 기억은 reset을 실행할 때까지 남습니다."
        if not db.remove(STATE):
            return "이 작업 폴더에 지울 시험 DB가 없습니다."
        return "시험 DB를 지웠습니다. up을 실행하면 빈 상태로 시작합니다."


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="시험 DB와 Playground를 켠다")
    up.add_argument("--port", type=int, default=8020)
    commands.add_parser("down", help="끄고 기억은 남긴다")
    commands.add_parser("reset", help="켜져 있으면 끄고 시험 DB를 지운다")
    args = parser.parse_args(argv)
    try:
        print(run(args.command, getattr(args, "port", 0)))
    except db.LabError as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        print("중단했습니다. 같은 명령을 다시 실행할 수 있습니다.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
