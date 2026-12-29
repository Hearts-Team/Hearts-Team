"""Wait for HeartsDevDeploy and report timings without publishing SSM command output."""

import json
import os
import re
import subprocess
import time
from datetime import datetime

POLL_SECONDS = 2
TIMEOUT_SECONDS = 450
SERVER_STAGES = {
    "locked": "배포 잠금",
    "image": "기존 버전 확인 및 이미지 준비",
    "compose": "브라우저 격리 설정 및 Compose 확인",
    "db": "PostgreSQL 기동 확인",
    "stores": "키 DB와 원장 검사",
    "services": "API와 브라우저 기동 및 상태 확인",
    "done": "이전 버전 보관 및 정리",
}
SERVICE_STAGES = {
    "stop": "종료 신호 → 종료",
    "replace": "종료 → 새 컨테이너 시작",
    "ready": "시작 → 상태 검사 통과",
}


def timestamp(value):
    # AWS CLI supports both Unix timestamps and ISO 8601.
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def report(invocation, elapsed, observed):
    plugins = invocation.get("CommandPlugins") or []
    plugin = (
        plugins[0]
        if len(plugins) == 1
        else next((p for p in plugins if p.get("Name") == "deploy"), {})
    )
    requested = timestamp(invocation.get("RequestedDateTime"))
    start = timestamp(plugin.get("ResponseStartDateTime"))
    end = timestamp(plugin.get("ResponseFinishDateTime"))
    rows = ["### SSM 배포 시간", "", "| 구간 | 소요 시간 |", "| --- | ---: |"]

    def interval(label, begin, finish):
        if begin is not None and finish is not None and finish >= begin:
            rows.append(f"| {label} | {finish - begin:.2f}초 |")

    interval("러너에서 대기한 전체 시간", 0, elapsed)
    interval("명령 접수 → 서버 실행 시작", requested, start)
    interval("서버 실행", start, end)
    interval("서버 종료 → 러너 결과 확인", end, observed)

    # Never copy arbitrary output to the job summary. Older documents may have no marks.
    output = plugin.get("Output") or ""
    marks = {
        key: float(value)
        for key, value in re.findall(
            r"(?m)^DEPLOY_AT ([a-z]+) ([0-9]{1,12}(?:\.[0-9]{1,6})?)$", output
        )
    }
    previous = "start"
    for key, label in SERVER_STAGES.items():
        interval("서버 실행 중 · " + label, marks.get(previous), marks.get(key))
        previous = key

    # These intervals overlap across containers. Only accept one observation
    # per stage, bounded by the measured Compose window.
    if "stores" in marks and "services" in marks:
        window = marks["services"] - marks["stores"]
        for service, name in (("api", "API"), ("browser", "브라우저")):
            for stage, label in SERVICE_STAGES.items():
                values = re.findall(
                    rf"(?m)^DEPLOY_SERVICE {service} {stage} ([0-9]{{1,6}})ms$", output
                )
                if len(values) == 1 and int(values[0]) <= round(window * 1000):
                    interval(f"{name} · {label}", 0, int(values[0]) / 1000)

    # app.deploy_check prints only a fixed stage name here.
    if failed := re.search(r"(?m)^DEPLOY_CHECK_FAILED ([a-z_]{1,40})\r?$", output):
        rows += [
            "",
            f"배포 전 저장소 검사 실패: `{failed[1]}`. "
            "확인할 항목은 docs/development.md의 '배포 전 저장소 검사'에 있습니다.",
        ]
    return "\n".join(rows) + "\n"


def query(command, instance, remaining):
    result = subprocess.run(
        [
            "aws",
            "ssm",
            "list-command-invocations",
            "--command-id",
            command,
            "--instance-id",
            instance,
            "--details",
            "--query",
            "CommandInvocations[0]",
            "--output",
            "json",
        ],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        timeout=remaining,
    )
    # The command may not be visible to ListCommandInvocations immediately.
    return json.loads(result.stdout.strip() or "null") or {}


def wait(command, instance):
    started = time.monotonic()
    deadline = started + TIMEOUT_SECONDS
    invocation = {}
    try:
        while (poll := time.monotonic()) < deadline:
            try:
                invocation = query(command, instance, deadline - poll)
            except subprocess.TimeoutExpired:
                break
            status = invocation.get("Status")
            if status == "Success":
                return
            if status not in (None, "Pending", "InProgress", "Delayed"):
                raise SystemExit(f"SSM command {command}: {status}")
            # Count CLI latency towards both the poll interval and the total budget.
            time.sleep(max(0, min(poll + POLL_SECONDS, deadline) - time.monotonic()))
        raise SystemExit(f"Timed out waiting for SSM command {command} after {TIMEOUT_SECONDS}s")
    finally:
        summary = report(invocation, time.monotonic() - started, time.time())
        print(summary, end="")
        if path := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(path, "a") as out:
                out.write(summary)


if __name__ == "__main__":
    wait(os.environ["COMMAND_ID"], os.environ["INSTANCE"])
