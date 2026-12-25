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
    config = (ROOT / "deploy/playground.nginx.conf.example").read_text()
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
