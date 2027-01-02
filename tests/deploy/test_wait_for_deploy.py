"""Check the deployment deadline and summary without contacting AWS."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from deploy import wait_for_deploy as ssm


def test_service_events_pair_by_container_and_report_only_observed_intervals(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/sh
case "$*" in
  'compose --profile browser config --format json') echo '{"name":"hearts"}' ;;
  'events --since 101 --until 109 --format json --filter type=container --filter label=com.docker.compose.project=hearts') cat events ;;
  *) exit 1 ;;
esac
"""
    )
    docker.chmod(0o700)
    (tmp_path / "services.time").write_text("101 109\n")

    def event(service, container, action, at, oneoff="False"):
        attributes = {
            "com.docker.compose.service": service,
            "com.docker.compose.oneoff": oneoff,
            "signal": "15" if action == "kill" else "",
            "name": "private",
        }
        return json.dumps(
            {
                "Actor": {"ID": container, "Attributes": attributes},
                "timeNano": at * 10**9,
                "Action": action,
            }
        )

    events = [
        event("api", "old", "kill", 101),
        event("browser", "old-worker", "kill", 101),
        event("browser", "other", "die", 102),
        event("api", "check", "die", 102, "True"),
        event("api", "old", "die", 103),
        event("browser", "worker", "start", 103),
        event("api", "new", "start", 104),
        event("browser", "worker", "health_status: healthy", 106.5),
        event("api", "new", "health_status: healthy", 108),
    ]
    (tmp_path / "events").write_text("\n".join(events))
    script = Path(ssm.__file__).with_name("service-timing.sh")
    result = subprocess.run(
        ["bash", script, "services.time"],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == [
        "DEPLOY_SERVICE api stop 2000ms",
        "DEPLOY_SERVICE api replace 1000ms",
        "DEPLOY_SERVICE api ready 4000ms",
        "DEPLOY_SERVICE browser ready 3500ms",
    ]
    output = (
        "DEPLOY_AT stores 101\nDEPLOY_AT services 109\n"
        + result.stdout
        + "DEPLOY_SERVICE browser stop 300ms\nDEPLOY_SERVICE browser stop 400ms\n"
        "DEPLOY_SERVICE browser replace 9999ms\nDEPLOY_SERVICE api ready 123"
    )
    summary = ssm.report({"CommandPlugins": [{"Output": output}]}, 10, 110)
    assert "API와 브라우저 기동 및 상태 확인 | 8.00초" in summary
    assert "API · 종료 신호 → 종료 | 2.00초" in summary
    assert "API · 종료 → 새 컨테이너 시작 | 1.00초" in summary
    assert "API · 시작 → 상태 검사 통과 | 4.00초" in summary
    assert "브라우저 · 시작 → 상태 검사 통과 | 3.50초" in summary
    assert summary.count("브라우저 ·") == 1


def test_poll_cadence_and_server_timings(monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0.5, 2, 2.5, 4, 4.5]
    clock.time.return_value = 105
    monkeypatch.setattr(ssm, "time", clock)
    invocation = {
        "Status": "Success",
        "RequestedDateTime": 100,
        "CommandPlugins": [
            {
                "Name": "deploy",
                "ResponseStartDateTime": "1970-01-01T00:01:41+00:00",
                "ResponseFinishDateTime": 104,
                "Output": "private log\nDEPLOY_AT stores 102.25\nDEPLOY_AT services 103.75\n",
            }
        ],
    }
    run = Mock(
        side_effect=[
            SimpleNamespace(stdout=json.dumps(row))
            for row in (None, {"Status": "InProgress"}, invocation)
        ]
    )
    monkeypatch.setattr(ssm.subprocess, "run", run)

    ssm.wait("command", "instance")

    assert [call.args[0] for call in clock.sleep.call_args_list] == [1.5, 1.5]
    assert [call.kwargs["timeout"] for call in run.call_args_list] == [450, 448, 446]
    assert "--details" in run.call_args.args[0]
    report = summary.read_text()
    assert "| 서버 실행 | 3.00초 |" in report
    assert "서버 종료 → 러너 결과 확인 | 1.00초" in report
    assert "API와 브라우저 기동 및 상태 확인 | 1.50초" in report
    assert "private log" not in report


def test_failed_store_check_names_only_the_stage():
    output = "DEPLOY_AT db 1.5\npassword=secret\nDEPLOY_CHECK_FAILED booking_database\n"
    plugin = {"Name": "deploy", "Output": output}
    report = ssm.report({"Status": "Failed", "CommandPlugins": [plugin]}, 1, 2)
    assert "`booking_database`" in report
    assert "secret" not in report


def test_failure_or_deadline_stops_deployment(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 1, 0, 449, 449.5, 450, 450]
    monkeypatch.setattr(ssm, "time", clock)
    query = Mock(side_effect=[{"Status": "Failed"}, {"Status": "Delayed"}])
    monkeypatch.setattr(ssm, "query", query)

    with pytest.raises(SystemExit, match="Failed"):
        ssm.wait("command", "instance")
    with pytest.raises(SystemExit, match="450s"):
        ssm.wait("command", "instance")
    query.assert_called_with("command", "instance", 1)
    clock.sleep.assert_called_once_with(0.5)
