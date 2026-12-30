"""공용 서버에서 원본 요청 경로를 중복 기록하지 않고 출력 용량을 제한한다."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from uvicorn.main import main

ROOT = Path(__file__).resolve().parents[2]


def test_nginx_access_log_only_uses_bounded_request_labels():
    config = (ROOT / "deploy/playground.nginx.conf.example").read_text(encoding="utf-8")
    assert re.findall(r"(?m)^\s*access_log\s+([^;]+);", config) == [
        "/var/log/nginx/access.log hearts_private"
    ]
    fmt = re.search(r"log_format hearts_private escape=json\s+([^;]+);", config)
    assert fmt and set(re.findall(r"\$\w+", fmt[1])) == {
        "$time_iso8601",
        "$hearts_method",
        "$hearts_route",
        "$status",
        "$request_time",
        "$body_bytes_sent",
    }
    for source, label, default in [
        ("request_method", "hearts_method", "OTHER"),
        ("uri", "hearts_route", "other"),
    ]:
        mapping = re.search(rf"map \${source} \${label} \{{([^}}]+)\}}", config)
        assert mapping and f"default {default};" in mapping[1]
        for rule in mapping[1].split(";"):
            if rule.strip():
                assert re.fullmatch(r"[a-zA-Z]+", rule.split()[-1])

    # 첨부 파일 ID가 든 경로도 다른 실행 요청과 같은 이름으로만 남는다.
    (runs,) = re.findall(r"~(\S+) runs;", config)
    file_id = "00000000-0000-4000-8000-000000000001"
    for path in ("/api/runs/files", f"/api/runs/files/{file_id}", f"/runs/files/{file_id}"):
        assert re.match(runs, path)


def test_compose_passes_every_documented_phone_setting():
    # Compose는 적어 둔 변수만 넘긴다. 빠지면 .env에 적은 값이 경고 없이 무시된다.
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    names = re.findall(r"(?m)^(?:# )?((?:HEARTS_)?KAT_\w+)=", example)
    assert {"KAT_API_KEY", "HEARTS_KAT_DAILY_CALLS"} <= set(names)
    assert [name for name in names if f'{name}: "${{{name}:-}}"' not in compose] == []


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker Compose 필요")
def test_compose_limits_and_uvicorn_access_log(monkeypatch):
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            "docker-compose.yml",
            "--profile",
            "db",
            "--profile",
            "browser",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    services = json.loads(result.stdout)["services"]
    for name in ("api", "db"):
        assert services[name]["logging"] == {
            "driver": "json-file",
            "options": {"max-size": "10m", "max-file": "3"},
        }
    assert services["browser"]["logging"]["options"] == {"max-size": "1m", "max-file": "2"}
    monkeypatch.setenv("UVICORN_ACCESS_LOG", services["api"]["environment"]["UVICORN_ACCESS_LOG"])
    with main.make_context("uvicorn", ["app.main:app"]) as context:
        assert context.params["access_log"] is False
