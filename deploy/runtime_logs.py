"""공용 EC2에서 API의 공통 진단 이벤트만 CloudWatch Logs로 전송한다."""

import asyncio
import hashlib
import json
import math
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

GROUP = "/hearts/dev/runtime"
STREAM = "api"
CURSOR = Path("/var/lib/hearts-diagnostics/since")
SECOND = 1_000_000_000
# 앱과 독립적으로 배포한다. 누락된 허용값은 tests/deploy/test_runtime_logs.py에서 확인한다.
LABELS = {
    "schema": {"hearts.run.v1"},
    "stage": frozenset(
        (
            "task model tool llm approval clarification plan action verify checkpoint cleanup "
            "activity settlement budget memory memory_load memory_write public_select speech "
            "phone_dial phone_result_wait device_response_wait "
            "search_api_wait public_api_wait calendar_api_wait slot_reacquire_wait "
            "scheduler collect mail_classify mail_group mail_compare check_time decision_7c"
        ).split()
    ),
    "status": frozenset(
        (
            "started completed failed cancelled suspended restored resumed waiting "
            "approved rejected expired answered reopened recovering interrupted deferred "
            "queue_timeout throttled stopped warning exhausted"
        ).split()
    ),
    "role": frozenset(
        (
            "agent chat tool_select answer reason synthesize memory_select memory_extract "
            "browser_plan mobile_plan mail_classify mail_group mail_compare mail_summary "
            "phone_draft propose notice_read"
        ).split()
    ),
    "tool_outcome": {"succeeded", "partial", "failed", "unknown"},
    "tool_name": frozenset(
        (
            "browser_use find_nearby_places get_schedule make_phone_call other public_data "
            "show_current_location show_on_map update_calendar_event web_search"
        ).split()
    ),
    "model_id": frozenset(
        (
            "apac.amazon.nova-lite-v1:0 global.amazon.ergo-1.0 "
            "global.amazon.nova-2-lite-v1:0 gpt-6-luna gpt-6.1-terra other"
        ).split()
    ),
    "error_code": frozenset(
        (
            "BEDROCK_THROTTLED BUDGET_EXCEEDED MODEL_UNAVAILABLE OPENAI_ACCESS OPENAI_QUOTA "
            "OPENAI_THROTTLED QUEUE_TIMEOUT RETRY_EXHAUSTED SAVE_FAILED CLEANUP_FAILED STEP_STOP "
            "API_HTTP_ERROR API_NETWORK_ERROR API_RESPONSE_ERROR "
            "TIMEOUT background daily invalid_estimate key_daily ledger_unavailable other "
            "period_changed policy_unavailable reservation_mismatch run unknown "
            "unknown_price_or_limit user_daily "
            "model_handoff device_receipt_unknown device_empty_screen server_sensitive_screen "
            "server_unknown_target server_wrong_action server_repeated_action "
            "server_validation_failed server_handoff system_model_error system_no_decision "
            "system_command_limit system_time_limit"
        ).split()
    ),
}
IDS = {"task_id", "run_id", "segment_id", "call_id", "parent_call_id"}
POSITIVE = {"sequence", "call_index", "step"}
COUNTS = {"attempt", "input_tokens", "output_tokens", "cost_nano_usd"}
TIMES = {"duration_ms", "wait_ms", "sdk_ms"}
REQUIRED = {"schema", "at", "task_id", "run_id", "segment_id", "sequence", "stage", "status"}
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
UTC_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{6})?\+00:00", re.ASCII)
LINE = re.compile(
    rb"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d{9})Z (?:INFO|WARNING): +"
    rb'(\{"schema":"hearts\.run\.v1",.*\})\n'
)


def allowed(key, value):
    if key in LABELS:
        return type(value) is str and value in LABELS[key]
    if key in IDS:
        return type(value) is str and UUID.fullmatch(value)
    if key == "at":
        return type(value) is str and UTC_TIME.fullmatch(value)
    if key in COUNTS or key in POSITIVE:
        return type(value) is int and (1 if key in POSITIVE else 0) <= value < 2**63
    if key in TIMES:
        return type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value)
    return False


def parse(line):
    """원본 행, 일반 출력, 알 수 없는 필드와 키 가명은 전송하지 않는다."""
    if len(line) > 4096 or (m := LINE.fullmatch(line)) is None:
        return None
    try:
        record = json.loads(m[3])
        if not REQUIRED <= record.keys() or not all(allowed(k, v) for k, v in record.items()):
            return None
        seconds = int(datetime.fromisoformat(m[1].decode() + "Z").timestamp())
        return seconds * SECOND + int(m[2]), json.dumps(record, separators=(",", ":"))
    except (ValueError, RecursionError, OverflowError):
        return None


def put(batch):
    result = subprocess.run(
        [
            "aws",
            "logs",
            "put-log-events",
            "--region",
            "ap-northeast-2",
            "--log-group-name",
            GROUP,
            "--log-stream-name",
            STREAM,
            "--log-events",
            "file:///dev/stdin",
            "--output",
            "json",
            "--no-cli-pager",
        ],
        input=json.dumps(batch).encode(),
        capture_output=True,
        timeout=45,
        check=True,
    )
    if json.loads(result.stdout).get("rejectedLogEventsInfo"):
        raise RuntimeError("rejected events")


def save(since, sent=()):
    # 기존 전송기도 since를 읽을 수 있게 숫자 형식을 유지한다. 위치는 마지막에 교체한다.
    temp = CURSOR.with_suffix(".tmp")
    temp.write_text(json.dumps([since, sorted(sent)]))
    temp.replace(CURSOR.with_suffix(".sent"))
    temp.write_text(str(since))
    temp.replace(CURSOR)


def position():
    """마지막 전송 성공 시각과 바로 그 시각에 이미 보낸 이벤트의 지문만 복원한다."""
    if not CURSOR.exists():
        return 0, set()
    since = int(CURSOR.read_text())
    try:
        stamp, sent = json.loads(CURSOR.with_suffix(".sent").read_text())
        if stamp == since and isinstance(sent, list):
            return since, set(sent)
    except (FileNotFoundError, ValueError, TypeError):
        pass
    # 구버전은 마지막 시각 + 1을 저장했다. 교체 도중 중단된 경우에도 누락보다 재전송이 낫다.
    return max(0, since - 1), set()


def fingerprint(message):
    record = json.loads(message)
    key = f"{record['segment_id']}:{record['sequence']}"
    return hashlib.sha256(key.encode()).hexdigest()


def flush(rows):
    if not rows:
        return
    rows.sort(key=lambda row: row[0])
    since, sent = position()
    batch = []
    size = 0
    for stamp, message in rows:
        key = fingerprint(message)
        if stamp == since and key in sent:
            continue
        ms = stamp // 1_000_000
        # JSON은 ASCII만 사용한다. CloudWatch는 건당 26바이트를 더한다.
        cost = len(message) + 26
        if batch and (size + cost > 1_048_576 or ms - batch[0]["timestamp"] >= 86_400_000):
            put(batch)
            save(since, sent)
            batch = []
            size = 0
        # 같은 시각이 다음 묶음까지 이어지면 앞서 성공한 지문도 유지한다.
        if stamp > since:
            since = stamp
            sent.clear()
        if stamp == since:
            sent.add(key)
        batch.append({"timestamp": ms, "message": message})
        size += cost
    if batch:
        put(batch)
        save(since, sent)
    rows.clear()


async def collect(reader):
    rows = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                line = await reader.readline()
        except ValueError:
            # StreamReader가 너무 긴 일반 출력 행을 버린다.
            continue
        except TimeoutError:
            flush(rows)
            deadline = loop.time() + 3
            continue
        if not line:
            flush(rows)
            return
        if event := parse(line):
            rows.append(event)
        if len(rows) >= 500 or loop.time() >= deadline:
            flush(rows)
            deadline = loop.time() + 3


async def main():
    # Compose 파일과 비밀값을 읽지 않고 현재 API 컨테이너만 찾는다.
    cid = (
        subprocess.check_output(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                "label=com.docker.compose.project=hearts",
                "--filter",
                "label=com.docker.compose.service=api",
            ],
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
        .decode()
        .strip()
    )
    if not re.fullmatch("[a-f0-9]{12,64}", cid):
        raise RuntimeError("no single api")
    if not CURSOR.exists():
        save(time.time_ns())
    # 14일보다 오래된 이벤트는 PutLogEvents에서 거절된다.
    since, _ = position()
    since = max(since, time.time_ns() - (14 * 86400 - 300) * SECOND)
    seconds, nanos = divmod(since, SECOND)
    process = await asyncio.create_subprocess_exec(
        "docker",
        "logs",
        "--follow",
        "--timestamps",
        "--since",
        f"{seconds}.{nanos:09}",
        cid,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        limit=1024 * 1024,
    )
    try:
        await collect(process.stdout)
        if await process.wait():
            raise RuntimeError("docker logs")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        # CLI 오류나 유효성 검사 예외에도 원문과 자격 증명이 포함될 수 있다.
        raise SystemExit("Runtime diagnostic forwarding failed") from None
