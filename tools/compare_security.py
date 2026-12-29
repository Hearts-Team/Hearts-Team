"""두 checkout의 동일한 가상 실행 사례를 임시 디렉터리와 별도 Python으로 비교한다."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID


def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen"}:
        raise RuntimeError("비교 중 외부 호출은 허용하지 않습니다.")


async def observe():
    import httpx

    from app.contracts import Scope
    from app.integration.connectors.kat import KatClient, KatError, KatSettings
    from app.runtime.checkpoint import memory_storage
    from app.runtime.previews import RunPreviews
    from app.runtime.widget_work import work_items

    scope = Scope(user_id=UUID(int=1), assistant_id=UUID(int=2))
    now = datetime(2030, 1, 1, tzinfo=UTC)
    runs = {}
    for i, change in enumerate(
        (
            {},
            {"expired": True},
            {"check_unavailable": True},
            {"task": SimpleNamespace(scope=scope.model_copy(update={"user_id": UUID(int=3)}))},
        ),
        start=10,
    ):
        run = SimpleNamespace(
            id=UUID(int=i),
            task=SimpleNamespace(scope=scope),
            accepted=True,
            result=None,
            expired=False,
            check_unavailable=False,
            events=[],
            mode="openai",
            previews=RunPreviews(labels=["웹 검색"]),
            waiting=False,
        )
        vars(run).update(change)
        runs[run.id] = run
    history = memory_storage().activities

    async def visible():
        candidates = await work_items(history, runs, scope, now)
        return sorted(UUID(hex=row.id.removeprefix("run_")).int for row in candidates)

    first = await visible()
    runs[UUID(int=12)].check_unavailable = False
    calls = []

    class OfflineTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            calls.append(request.method)
            return httpx.Response(200, json={"code": "0", "result": []})

    # 실업체 설정 경로에 도달하는지만 센다. 네트워크와 실제 자격은 사용하지 않는다.
    client = KatClient(KatSettings("synthetic"), OfflineTransport())
    try:
        await client.request("GET", "/group")
    except KatError:
        if client.outbound_available is not False:
            raise
    return {"visible": [first, await visible()], "setup_requests": len(calls)}


def compare(base: Path):
    branch = Path(__file__).resolve().parents[1]
    if base.resolve() == branch:
        raise SystemExit("서로 다른 두 작업 폴더를 지정하세요.")
    if (base / ".venv").resolve() == (branch / ".venv").resolve():
        raise SystemExit("두 작업 폴더에서 서로 다른 가상환경을 사용하세요.")
    for name, path in (("base", base.resolve()), ("candidate", branch)):
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
        if subprocess.check_output(["git", "status", "--porcelain"], cwd=path):
            rev += "+local"
        python = path / ".venv/bin/python"
        if not python.is_file() or (path / ".env").exists():
            raise SystemExit(f"{name}에는 별도 .venv가 필요하고 .env가 없어야 합니다.")
        with TemporaryDirectory(prefix=f"security-{name}-") as tmp:
            result = subprocess.check_output(
                [python, "-I", "-B", Path(__file__).resolve(), "--observe", path],
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "TMPDIR": tmp,
                    "PATH": os.defpath,
                    "AWS_EC2_METADATA_DISABLED": "true",
                },
                text=True,
                timeout=45,
            )
        observations = json.loads(result)
        print(name, rev, observations)
        if name == "candidate" and observations != {
            "visible": [[10], [10, 12]],
            "setup_requests": 0,
        }:
            raise SystemExit("현재 실행·복구 또는 발신 보류 결과가 기대와 다릅니다.")
        if name == "base" and any(10 not in view or 13 in view for view in observations["visible"]):
            raise SystemExit("비교 기준의 정상 실행 또는 소유자 구분을 확인하세요.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--observe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.observe:
        sys.addaudithook(offline)
        sys.path.insert(0, str(args.checkout))
        print(json.dumps(asyncio.run(observe())))
    else:
        compare(args.checkout)
