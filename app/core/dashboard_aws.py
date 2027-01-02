"""관리자가 정해진 CloudWatch 지표와 실행 로그 표본만 읽는다."""

import os
import re
import secrets
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import isfinite
from threading import BoundedSemaphore, Lock
from time import monotonic
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    PartialCredentialsError,
)
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import logging as run_log
from .budget import KST
from .metrics import ANSWERS, STEPS

router = APIRouter()
# deploy/runtime_logs.py가 쓰는 한 스트림만 조회한다.
_GROUP = "/hearts/dev/runtime"
_STREAM = "api"
_HEADERS = {"Cache-Control": "no-store"}
_CONFIG = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
# 느린 AWS 호출들이 API의 공용 작업 스레드를 전부 점유하지 않도록 한다.
_SLOTS = BoundedSemaphore(2)


class _Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: int = Field(default=6, ge=1, le=24)
    days: int | None = None
    step: str | None = None
    run_id: UUID | None = None
    errors_only: bool = False
    cursor: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{32}$")


# 한 프로세스의 제한된 메모리에만 보관한다. 이벤트나 요청 원문은 넣지 않는다.
type _Binding = tuple[UUID, str, int, UUID | None, bool, str | None]


@dataclass(frozen=True, slots=True)
class _Cursor:
    binding: _Binding
    observed_at: datetime
    expires: float
    token: str = field(repr=False)


_CURSOR_TTL = 300
_CURSOR_LIMIT = 256
_cursors: dict[str, _Cursor] = {}
_cursor_lock = Lock()


def _prune(now: float):
    # 삽입 순서가 만료 순서다. 다시 읽어도 만료 시각은 연장하지 않는다.
    while _cursors:
        oldest = next(iter(_cursors))
        if _cursors[oldest].expires > now:
            break
        del _cursors[oldest]


def _remember(binding: _Binding, observed_at: datetime, token: str) -> str:
    with _cursor_lock:
        now = monotonic()
        _prune(now)
        if len(_cursors) >= _CURSOR_LIMIT:
            del _cursors[next(iter(_cursors))]
        handle = secrets.token_urlsafe(24)
        _cursors[handle] = _Cursor(binding, observed_at, now + _CURSOR_TTL, token)
        return handle


def _resume(binding: _Binding, handle: str) -> _Cursor | None:
    with _cursor_lock:
        _prune(monotonic())
        item = _cursors.get(handle)
        return item if item and item.binding == binding else None


def _expired():
    return JSONResponse({"detail": "처음부터 다시 조회해 주세요."}, 410, headers=_HEADERS)


class _Event(run_log._Fields):
    """앱의 단계·상태·ID·수치 검증을 그대로 적용한 뒤 응답 필드를 별도로 제한한다."""

    schema_id: str = Field(alias="schema")
    at: AwareDatetime
    tool_name: str | None = None
    model_id: str | None = None
    error_code: str | None = None


_FIELDS = {
    "run_id",
    "segment_id",
    "sequence",
    "stage",
    "status",
    "call_id",
    "parent_call_id",
    "call_index",
    "step",
    "role",
    "tool_outcome",
    "attempt",
    "input_tokens",
    "output_tokens",
    "cost_nano_usd",
    "duration_ms",
    "wait_ms",
    "sdk_ms",
}
_LABELS = {
    "tool_name": run_log._TOOLS | {"public_data", "other"},
    "model_id": run_log._MODELS | {"other"},
    "error_code": run_log._CODES | {"unknown", "other"},
}
_ERRORS = (
    "failed",
    "warning",
    "deferred",
    "exhausted",
    "throttled",
    "queue_timeout",
    "interrupted",
)
_TOOL_ERRORS = ("failed", "partial")
_ROLES = {step: role for (role, _), step in ANSWERS.items()}


def _step_fields(step: str | None) -> dict[str, str]:
    """진단 기록에는 응답 형식과 상세 도구명이 없어 집계보다 넓은 범위가 될 수 있다."""
    if step is None:
        return {}
    stage, _, name = step.partition(".")
    if stage == "llm":
        return {"stage": stage, "role": _ROLES.get(step, name)}
    if stage == "tool":
        return {"stage": stage, "tool_name": name if name in _LABELS["tool_name"] else "other"}
    return {"stage": stage}


def _event(message, query):
    if not isinstance(message, str) or len(message) > 4096:
        return None
    try:
        item = _Event.model_validate_json(message)
        if item.schema_id != run_log.SCHEMA or item.key_id is not None:
            return None
        if query.run_id and query.run_id != item.run_id:
            return None
        if query.errors_only and not (
            item.error_code or item.status in _ERRORS or item.tool_outcome in _TOOL_ERRORS
        ):
            return None
        event = item.model_dump(mode="json", include=_FIELDS, exclude_none=True)
        if any(isinstance(n, (int, float)) and n >= 2**63 for n in event.values()):
            return None
        event["at"] = item.at.astimezone(UTC).isoformat()
        for key, allowed in _LABELS.items():
            value = getattr(item, key)
            if value is not None:
                event[key] = value if value in allowed else "other"
        return event
    except (ValueError, OverflowError):
        # 잘못된 레코드와 검증 오류에는 개인 정보가 들어갈 수 있다.
        return None


def _failure(error):
    if isinstance(error, (NoCredentialsError, PartialCredentialsError)):
        return "denied"
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code")
        if code in {
            "AccessDenied",
            "AccessDeniedException",
            "ExpiredToken",
            "InvalidClientTokenId",
            "UnrecognizedClientException",
        }:
            return "denied"
        if code == "ResourceNotFoundException":
            return "unconfigured"
    return "unavailable"


def _logs(session, query, now, fields, token=None):
    if query.days:
        midnight = now.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
        start = midnight - timedelta(days=query.days - 1)
    else:
        start = now - timedelta(hours=query.hours)
    conditions = [f'$.schema = "{run_log.SCHEMA}"']
    conditions.extend(f'$.{key} = "{value}"' for key, value in fields.items())
    if query.run_id:
        conditions.append(f'$.run_id = "{query.run_id}"')
    if query.errors_only:
        tests = [f'$.status = "{s}"' for s in _ERRORS]
        tests.extend(f'$.tool_outcome = "{s}"' for s in _TOOL_ERRORS)
        conditions.append("(" + " || ".join([*tests, "$.error_code = *"]) + ")")
    params = dict(
        logGroupName=_GROUP,
        logStreamNames=[_STREAM],
        startTime=int(start.timestamp() * 1000),
        endTime=int(now.timestamp() * 1000),
        filterPattern="{ " + " && ".join(conditions) + " }",
        startFromHead=False,
        limit=100,
        unmask=False,
    )
    events = {}
    status = "ok"
    truncated = False
    used = set()
    try:
        with closing(session.client("logs", config=_CONFIG)) as client:
            for _ in range(3):
                if token:
                    used.add(token)
                    params["nextToken"] = token
                page = client.filter_log_events(**params)
                rows = page.get("events", [])
                if not isinstance(rows, list):
                    status, token = "partial", None
                    break
                for row in rows[: params["limit"]]:
                    event = _event(row.get("message"), query) if isinstance(row, dict) else None
                    if event is None or any(event.get(k) != v for k, v in fields.items()):
                        status = "partial"
                        continue
                    key = event["run_id"], event["segment_id"], event["sequence"]
                    events.setdefault(key, event)
                # 빈 페이지에도 다음 토큰이 올 수 있다. 마지막 페이지의 토큰으로 잘림을 표시한다.
                token = page.get("nextToken")
                truncated = bool(token)
                if not token:
                    token = None
                    break
                if not isinstance(token, str) or len(token) > 8192 or token in used:
                    status, token = "partial", None
                    break
    except (BotoCoreError, ClientError) as error:
        if query.cursor and not truncated and isinstance(error, ClientError):
            if error.response.get("Error", {}).get("Code") == "InvalidParameterException":
                raise _ExpiredCursor from None
        status = "partial" if events else _failure(error)
        # 같은 요청의 다음 쪽이 실패했을 때만 마지막 성공 지점부터 이어서 읽는다.
        if not truncated:
            token = None
    return {"status": status, "truncated": truncated, "events": list(events.values())}, token


class _ExpiredCursor(Exception):
    pass


# CloudWatch가 돌려주는 Label, 차원값, 오류 본문은 응답에 포함하지 않는다.
_EC2 = (
    ("CPUUtilization", "Average", "Percent"),
    ("CPUCreditBalance", "Average", "Count"),
    ("CPUCreditUsage", "Sum", "Count"),
    ("StatusCheckFailed", "Maximum", "Count"),
    ("InstanceEBSIOPSExceededCheck", "Maximum", "Count"),
    ("InstanceEBSThroughputExceededCheck", "Maximum", "Count"),
    ("NetworkIn", "Sum", "Bytes"),
    ("NetworkOut", "Sum", "Bytes"),
)
_EBS = (
    ("VolumeQueueLength", "Average", "Count"),
    ("VolumeReadOps", "Sum", "Count"),
    ("VolumeWriteOps", "Sum", "Count"),
    ("VolumeReadBytes", "Sum", "Bytes"),
    ("VolumeWriteBytes", "Sum", "Bytes"),
)
_ATTACHMENT = (
    ("VolumeAvgReadLatency", "Average", "Milliseconds"),
    ("VolumeAvgWriteLatency", "Average", "Milliseconds"),
    ("VolumeAvgIOPS", "Average", "Ops/s"),
    ("VolumeAvgThroughput", "Average", "KiB/s"),
    ("VolumeIOPSExceededCheck", "Maximum", "Count"),
    ("VolumeThroughputExceededCheck", "Maximum", "Count"),
    ("VolumeStalledIOCheck", "Maximum", "Count"),
)
_BEDROCK = (
    ("Invocations", "Sum", "Count"),
    ("InvocationLatency", "p95", "Milliseconds"),
    ("InvocationThrottles", "Sum", "Count"),
    ("InvocationClientErrors", "Sum", "Count"),
    ("InvocationServerErrors", "Sum", "Count"),
    ("InputTokenCount", "Sum", "Count"),
    ("OutputTokenCount", "Sum", "Count"),
    ("CacheReadInputTokenCount", "Sum", "Count"),
    ("CacheWriteInputTokenCount", "Sum", "Count"),
    ("EstimatedTPMQuotaUsage", "Sum", "Count"),
)
_LOGS = (("IncomingLogEvents", "Sum", "Count"), ("IncomingBytes", "Sum", "Bytes"))


def _groups():
    yield "Logs", {"LogGroupName": _GROUP}, _LOGS
    yield "ECR", {"RepositoryName": "hearts-dev"}, (("RepositoryPullCount", "Sum", "Count"),)
    if instance := os.getenv("HEARTS_DASHBOARD_EC2_INSTANCE", "").strip():
        yield "EC2", {"InstanceId": instance}, _EC2
    if volume := os.getenv("HEARTS_DASHBOARD_EBS_VOLUME", "").strip():
        yield "EBS", {"VolumeId": volume}, _EBS
        if instance:
            yield "EBS", {"VolumeId": volume, "InstanceId": instance}, _ATTACHMENT
    if model := os.getenv("HEARTS_DASHBOARD_BEDROCK_MODEL", "").strip():
        yield "Bedrock", {"ModelId": model}, _BEDROCK


def _storage(bucket):
    yield (
        "S3",
        {"BucketName": bucket, "StorageType": "StandardStorage"},
        (("BucketSizeBytes", "Average", "Bytes"),),
    )
    yield (
        "S3",
        {"BucketName": bucket, "StorageType": "AllStorageTypes"},
        (("NumberOfObjects", "Average", "Count"),),
    )


def _read_metrics(client, groups, start, now, period):
    queries = []
    series = {}
    for service, dimensions, metrics in groups:
        for name, statistic, unit in metrics:
            key = f"m{len(queries)}"
            series[key] = dict(
                service=service,
                name=name,
                statistic=statistic,
                unit=unit,
                period_seconds=period,
                points=[],
            )
            queries.append(
                {
                    "Id": key,
                    "MetricStat": {
                        "Metric": {
                            "Namespace": "AWS/" + service,
                            "MetricName": name,
                            "Dimensions": [{"Name": k, "Value": v} for k, v in dimensions.items()],
                        },
                        "Period": period,
                        "Stat": statistic,
                    },
                }
            )
    result = client.get_metric_data(
        MetricDataQueries=queries,
        StartTime=start,
        EndTime=now,
        ScanBy="TimestampAscending",
        MaxDatapoints=10000,
    )
    complete = set()
    for row in result.get("MetricDataResults", []):
        key = row["Id"]
        if key not in series:
            continue
        if row.get("StatusCode") == "Complete":
            complete.add(key)
        for at, value in zip(row.get("Timestamps", []), row.get("Values", [])):
            if isfinite(value):
                series[key]["points"].append({"at": at.astimezone(UTC).isoformat(), "value": value})
    partial = len(complete) != len(series) or bool(result.get("NextToken"))
    return list(series.values()), partial


def _metrics(session, query, now):
    status, series = "ok", []
    try:
        with closing(session.client("cloudwatch", config=_CONFIG)) as client:
            start = now - timedelta(hours=query.hours)
            series, partial = _read_metrics(client, _groups(), start, now, 300)
            # 일별 지표는 사용자가 고른 시간이 짧아도 최근 게시분을 볼 수 있게 따로 조회한다.
            if bucket := os.getenv("HEARTS_FILES_BUCKET", "").strip():
                daily, incomplete = _read_metrics(
                    client, _storage(bucket), now - timedelta(days=3), now, 86400
                )
                series.extend(daily)
                partial |= incomplete
            if partial:
                status = "partial"
    except (BotoCoreError, ClientError) as error:
        status = "partial" if series else _failure(error)
    return {"status": status, "series": series}


@router.get("/runs/dashboard/aws", include_in_schema=False)
def dashboard_aws(request: Request):
    # 동기 SDK는 FastAPI의 작업 스레드에서만 호출한다.
    if getattr(request.state, "can_view_dashboard", False) is not True:
        return JSONResponse({"detail": "대시보드 조회 권한이 필요합니다."}, 403, headers=_HEADERS)
    try:
        if len(request.query_params) != len(request.query_params.multi_items()):
            raise ValueError
        query = _Query.model_validate(dict(request.query_params))
        if "days" in request.query_params:
            if (
                request.query_params["days"] not in {"1", "7", "14", "30"}
                or "hours" in request.query_params
            ):
                raise ValueError
            if query.step is not None and (query.step not in STEPS or query.run_id):
                raise ValueError
        elif query.cursor or query.step is not None:
            raise ValueError
    except ValueError:
        return JSONResponse({"detail": "조회 조건을 확인해 주세요."}, 422, headers=_HEADERS)

    now = datetime.now(UTC)
    region = os.getenv("AWS_REGION", "").strip() or "ap-northeast-2"
    enabled = os.getenv("HEARTS_DASHBOARD_AWS") == "1"
    status = "disabled"
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+){1,3}-[0-9]", region):
        region = ""
        status = "unconfigured" if enabled else "disabled"
    token = None
    fields = _step_fields(query.step)
    if query.days:
        actor = getattr(getattr(request.state, "scope", None), "user_id", None)
        if not isinstance(actor, UUID):
            return JSONResponse({"detail": "대시보드 인증이 필요합니다."}, 403, headers=_HEADERS)
        binding = (actor, region, query.days, query.run_id, query.errors_only, query.step)
        if query.cursor:
            previous = _resume(binding, query.cursor)
            if not previous:
                return _expired()
            now, token = previous.observed_at, previous.token
    if enabled and region:
        if not _SLOTS.acquire(blocking=False):
            return JSONResponse({"detail": "잠시 후 다시 조회하세요."}, 429, headers=_HEADERS)
        try:
            session = boto3.Session(region_name=region)
            if not query.days:
                metrics = _metrics(session, query, now)
            logs, token = _logs(session, query, now, fields, token)
            status = "ok"
        except _ExpiredCursor:
            return _expired()
        except BotoCoreError as error:
            status = _failure(error)
        finally:
            _SLOTS.release()
    if status != "ok":
        token = None
        metrics = {"status": status, "series": []}
        logs = {"status": status, "truncated": False, "events": []}
    body = dict(enabled=enabled, region=region, observed_at=now.isoformat(), logs=logs)
    if query.days:
        logs["cursor"] = _remember(binding, now, token) if token else None
        logs["step"] = ".".join(fields.values()) or None
        body["days"] = query.days
    else:
        body.update(hours=query.hours, metrics=metrics)
    return JSONResponse(body, headers=_HEADERS)
