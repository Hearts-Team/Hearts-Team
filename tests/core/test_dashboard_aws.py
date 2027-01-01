"""AWS 연결 없이 SDK 요청 규격과 관리자 응답 경계를 확인한다."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import yaml
from botocore.exceptions import ClientError, NoCredentialsError
from botocore.session import get_session
from botocore.stub import Stubber
from botocore.validate import validate_parameters
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import dashboard_aws

PATH = "/runs/dashboard/aws"


def _client(view=True, *, manage_keys=False, actor=None):
    app = FastAPI()
    actor = actor or uuid4()

    @app.middleware("http")
    async def auth(request, call_next):
        request.state.can_manage_keys = manage_keys
        request.state.scope = SimpleNamespace(user_id=actor)
        if view is not None:
            request.state.can_view_dashboard = view
        return await call_next(request)

    app.include_router(dashboard_aws.router)
    return TestClient(app)


@pytest.fixture
def aws(monkeypatch):
    for key in (
        "HEARTS_DASHBOARD_EC2_INSTANCE",
        "HEARTS_DASHBOARD_EBS_VOLUME",
        "HEARTS_DASHBOARD_BEDROCK_MODEL",
        "HEARTS_FILES_BUCKET",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HEARTS_DASHBOARD_AWS", "1")
    monkeypatch.setenv("AWS_REGION", "ap-northeast-2")
    session = Mock()
    clients = {
        "logs": Mock(spec_set=["filter_log_events", "close"]),
        "cloudwatch": Mock(spec_set=["get_metric_data", "close"]),
    }
    session.return_value.client.side_effect = lambda service, **kwargs: clients[service]
    clients["logs"].filter_log_events.return_value = {"events": []}
    clients["cloudwatch"].get_metric_data.side_effect = _metrics
    monkeypatch.setattr(dashboard_aws.boto3, "Session", session)
    return session, clients["logs"], clients["cloudwatch"]


def test_real_boto_clients_without_network(monkeypatch):
    # 실제 SDK의 클라이언트를 만들고 HTTP 전송만 Stubber에서 차단한다.
    monkeypatch.setenv("HEARTS_DASHBOARD_AWS", "1")
    monkeypatch.setenv("AWS_REGION", "ap-northeast-2")
    monkeypatch.delenv("HEARTS_FILES_BUCKET", raising=False)
    session = dashboard_aws.boto3.Session(
        aws_access_key_id="test", aws_secret_access_key="test", region_name="ap-northeast-2"
    )
    metrics = session.client("cloudwatch", config=dashboard_aws._CONFIG)
    logs = session.client("logs", config=dashboard_aws._CONFIG)
    clients = {"logs": logs, "cloudwatch": metrics}
    monkeypatch.setattr(session, "client", lambda name, **kw: clients[name])
    monkeypatch.setattr(dashboard_aws.boto3, "Session", lambda **kw: session)
    with Stubber(metrics) as metric_api, Stubber(logs) as log_api:
        metric_api.add_response("get_metric_data", {"MetricDataResults": []})
        log_api.add_response("filter_log_events", {"events": []})
        response = _client().get(PATH)
        assert response.status_code == 200
        assert response.json()["metrics"]["status"] == "partial"
        assert response.json()["logs"]["status"] == "ok"
        metric_api.assert_no_pending_responses()
        log_api.assert_no_pending_responses()


def _metrics(**params):
    model = get_session().get_service_model("cloudwatch")
    validate_parameters(params, model.operation_model("GetMetricData").input_shape)
    return {
        "MetricDataResults": [
            {
                "Id": row["Id"],
                "Label": "private-label",
                "Timestamps": [params["StartTime"]],
                "Values": [0.25],
                "StatusCode": "Complete",
            }
            for row in params["MetricDataQueries"]
        ]
    }


def _record():
    return {
        "schema": "hearts.run.v1",
        "at": datetime.now(UTC).isoformat(),
        "run_id": str(uuid4()),
        "task_id": str(uuid4()),
        "segment_id": str(uuid4()),
        "sequence": 1,
        "stage": "tool",
        "status": "failed",
        "call_id": str(uuid4()),
        "parent_call_id": str(uuid4()),
        "tool_name": "browser_use",
        "tool_outcome": "failed",
        "error_code": "TIMEOUT",
        "duration_ms": 300,
    }


@pytest.mark.parametrize("view", [None, False, 1, "true"])
def test_key_management_does_not_authorize_dashboard(aws, view):
    session, _, _ = aws
    response = _client(view, manage_keys=True).get(PATH, params={"hours": 999})
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    session.assert_not_called()


def test_opt_in_before_aws(aws, monkeypatch):
    session, _, _ = aws
    monkeypatch.delenv("HEARTS_DASHBOARD_AWS")
    result = _client().get(PATH).json()
    assert not result["enabled"]
    assert result["metrics"] == {"status": "disabled", "series": []}
    assert result["logs"] == {"status": "disabled", "events": [], "truncated": False}
    session.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        {"hours": 25},
        {"hours": 0},
        {"run_id": "private-input"},
        {"region": "private-input"},
        {"filterPattern": "private-input"},
        {"logGroupName": "private-input"},
        {"days": 0},
        {"days": 6},
        {"days": 31},
        {"days": 1, "hours": 1},
        {"hours": 1, "cursor": "a" * 32},
        {"hours": 1, "step": "task"},
        {"days": 1, "cursor": "private-input"},
        {"days": 1, "step": "private-input"},
        {"days": 1, "run_id": str(uuid4()), "step": "task"},
    ],
)
def test_no_custom_queries_or_validation_echo(aws, params):
    session, _, _ = aws
    response = _client().get(PATH, params=params)
    assert response.status_code == 422 and response.headers["cache-control"] == "no-store"
    assert "private-input" not in response.text
    session.assert_not_called()


def test_metric_scopes_and_periods(aws, monkeypatch):
    session, _, cloudwatch = aws
    monkeypatch.setenv("HEARTS_DASHBOARD_EC2_INSTANCE", "i-private")
    monkeypatch.setenv("HEARTS_DASHBOARD_EBS_VOLUME", "vol-private")
    monkeypatch.setenv("HEARTS_DASHBOARD_BEDROCK_MODEL", "private-model")
    monkeypatch.setenv("HEARTS_FILES_BUCKET", "private-bucket")
    response = _client().get(PATH, params={"hours": 24})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    session.assert_called_once_with(region_name="ap-northeast-2")
    assert "private" not in response.text
    metrics = response.json()["metrics"]
    assert metrics["status"] == "ok"
    assert {row["service"] for row in metrics["series"]} == {
        "Logs",
        "EC2",
        "EBS",
        "Bedrock",
        "S3",
        "ECR",
    }
    assert all(row["points"][0]["value"] == 0.25 for row in metrics["series"])
    frequent, daily = [call.kwargs for call in cloudwatch.get_metric_data.call_args_list]
    assert frequent["EndTime"] - frequent["StartTime"] == timedelta(hours=24)
    assert len(frequent["MetricDataQueries"]) * (24 * 12 + 1) <= frequent["MaxDatapoints"]
    by_name = {
        q["MetricStat"]["Metric"]["MetricName"]: q["MetricStat"]["Metric"]["Dimensions"]
        for q in frequent["MetricDataQueries"]
    }
    assert by_name["VolumeReadBytes"] == [{"Name": "VolumeId", "Value": "vol-private"}]
    assert by_name["VolumeAvgReadLatency"] == [
        {"Name": "VolumeId", "Value": "vol-private"},
        {"Name": "InstanceId", "Value": "i-private"},
    ]
    assert {
        (
            q["MetricStat"]["Metric"]["Namespace"],
            q["MetricStat"]["Metric"]["Dimensions"][0]["Value"],
        )
        for q in frequent["MetricDataQueries"]
    } == {
        ("AWS/Logs", "/hearts/dev/runtime"),
        ("AWS/ECR", "hearts-dev"),
        ("AWS/EC2", "i-private"),
        ("AWS/EBS", "vol-private"),
        ("AWS/Bedrock", "private-model"),
    }
    assert daily["EndTime"] - daily["StartTime"] == timedelta(days=3)
    for request, period in [(frequent, 300), (daily, 86400)]:
        assert request["ScanBy"] == "TimestampAscending"
        assert all(q["MetricStat"]["Period"] == period for q in request["MetricDataQueries"])
    assert {
        q["MetricStat"]["Metric"]["Dimensions"][1]["Value"] for q in daily["MetricDataQueries"]
    } == {
        "StandardStorage",
        "AllStorageTypes",
    }


def test_latest_matching_trace_bounded_filtered_and_redacted(aws):
    _, logs, _ = aws
    event = _record()
    key = str(uuid4())
    records = [
        event,
        event,
        {
            **event,
            "sequence": 2,
            "model_id": "private",
            "error_code": "private",
            "tool_name": "private",
        },
        {**event, "sequence": 3, "stage": "private"},
        {**event, "sequence": 4, "extra": "private"},
        {**event, "sequence": 5, "run_id": str(uuid4())},
        {**event, "sequence": 7, "key_id": key},
        {**event, "sequence": 2**63},
        {
            **event,
            "sequence": 6,
            "status": "completed",
            "tool_outcome": "succeeded",
            "error_code": None,
        },
    ]
    logs.filter_log_events.side_effect = [
        {"events": [], "nextToken": "private-token-1"},
        {
            "events": [{"message": json.dumps(row)} for row in records],
            "nextToken": "private-token-2",
        },
        {"events": [{"message": "private"}], "nextToken": "private-token-3"},
    ]
    response = _client().get(PATH, params={"run_id": event["run_id"], "errors_only": True})
    assert (
        "private" not in response.text
        and key not in response.text
        and event["task_id"] not in response.text
    )
    result = response.json()["logs"]
    assert result["status"] == "partial" and result["truncated"]
    first, second = result["events"]
    assert first["call_id"] == event["call_id"] and first["error_code"] == "TIMEOUT"
    assert second["model_id"] == second["error_code"] == second["tool_name"] == "other"
    assert logs.filter_log_events.call_count == 3
    model = get_session().get_service_model("logs")
    for call in logs.filter_log_events.call_args_list:
        params = call.kwargs
        validate_parameters(params, model.operation_model("FilterLogEvents").input_shape)
        assert params["logGroupName"] == "/hearts/dev/runtime" and params["logStreamNames"] == [
            "api"
        ]
        assert not params["unmask"] and not params["startFromHead"] and params["limit"] == 100
        assert params["endTime"] - params["startTime"] == 6 * 3600 * 1000
        assert event["run_id"] in params["filterPattern"] and "failed" in params["filterPattern"]


def test_aws_errors_are_local_to_each_source_and_never_echoed(aws):
    _, logs, cloudwatch = aws
    logs.filter_log_events.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "private"}}, "FilterLogEvents"
    )
    response = _client().get(PATH)
    assert "private" not in response.text
    logs.close.assert_called_once_with()
    cloudwatch.close.assert_called_once_with()
    assert response.json()["logs"]["status"] == "denied"
    assert response.json()["metrics"]["status"] == "ok"
    logs.filter_log_events.side_effect = None
    logs.filter_log_events.return_value = {"events": [{"message": json.dumps(_record())}]}
    cloudwatch.get_metric_data.side_effect = NoCredentialsError()
    result = _client().get(PATH).json()
    assert result["metrics"] == {"status": "denied", "series": []}
    assert result["logs"]["status"] == "ok" and len(result["logs"]["events"]) == 1


def test_invalid_region_and_concurrent_limit_never_contact_aws(aws, monkeypatch):
    session, _, _ = aws
    client = _client()
    monkeypatch.setenv("AWS_REGION", "private-input/invalid")
    response = client.get(PATH)
    assert response.json()["logs"]["status"] == "unconfigured"
    assert "private-input" not in response.text
    monkeypatch.setenv("AWS_REGION", "ap-northeast-2")
    with dashboard_aws._SLOTS, dashboard_aws._SLOTS:
        response = client.get(PATH)
        assert response.status_code == 429
        assert response.headers["cache-control"] == "no-store"
    session.assert_not_called()


def test_partial_pages_and_unavailable_bucket_keep_valid_results(aws, monkeypatch):
    _, logs, cloudwatch = aws
    monkeypatch.setenv("HEARTS_FILES_BUCKET", "private-bucket")
    failure = ClientError(
        {"Error": {"Code": "ServiceUnavailableException", "Message": "private"}}, "GetMetricData"
    )
    data = {
        "MetricDataResults": [
            {"Id": "m0", "StatusCode": "Complete", "Timestamps": [datetime.now(UTC)], "Values": [0]}
        ]
    }
    cloudwatch.get_metric_data.side_effect = [data, failure]
    logs.filter_log_events.side_effect = [
        {"events": [{"message": json.dumps(_record())}], "nextToken": "private-next"},
        failure,
    ]
    response = _client().get(PATH)
    assert "private" not in response.text
    result = response.json()
    assert result["logs"]["status"] == result["metrics"]["status"] == "partial"
    assert result["logs"]["truncated"] and len(result["logs"]["events"]) == 1
    assert result["metrics"]["series"][0]["points"][0]["value"] == 0
    assert result["metrics"]["series"][1]["points"] == []


def test_read_stack_grants_only_seoul_telemetry_to_host():
    template = Path(__file__).resolve().parents[2] / "deploy" / "dashboard-read.yml"
    stack = yaml.safe_load(template.read_text(encoding="utf-8"))
    role = stack["Parameters"]["HostRoleName"]
    assert "Default" not in role
    assert re.fullmatch(role["AllowedPattern"], "hearts-dev-HostRole-abc123")
    assert not re.fullmatch(role["AllowedPattern"], "hearts-dev-DeployRole-abc123")
    (policy,) = stack["Resources"].values()
    assert policy["Type"] == "AWS::IAM::RolePolicy"
    assert policy["Properties"]["RoleName"] == {"Ref": "HostRoleName"}
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    grants = {entry["Action"]: entry for entry in statements}
    assert len(statements) == 2 and all(s["Effect"] == "Allow" for s in statements)
    metrics = grants["cloudwatch:GetMetricData"]
    assert metrics["Resource"] == "*"
    assert metrics["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-northeast-2"}}
    assert grants["logs:FilterLogEvents"]["Resource"] == {
        "Fn::Sub": "arn:${AWS::Partition}:logs:ap-northeast-2:${AWS::AccountId}:log-group:/hearts/dev/runtime:*"
    }


@pytest.mark.parametrize("days", [1, 7, 14, 30])
def test_days_start_at_kst_midnight_with_no_metrics(aws, days, monkeypatch):
    _, logs, metrics = aws
    clock = Mock()
    clock.now.return_value = datetime(2026, 1, 31, 15, 3, 1, tzinfo=UTC)
    monkeypatch.setattr(dashboard_aws, "datetime", clock)
    result = _client().get(PATH, params={"days": days}).json()
    assert result["days"] == days and "hours" not in result and "metrics" not in result
    assert result["logs"]["step"] is None and result["logs"]["cursor"] is None
    args = logs.filter_log_events.call_args.kwargs
    expected = datetime(2026, 1, 31, 15, tzinfo=UTC) - timedelta(days=days - 1)
    assert args["startTime"] == int(expected.timestamp() * 1000)
    assert args["endTime"] == int(clock.now.return_value.timestamp() * 1000)
    assert args["startFromHead"] is False
    metrics.get_metric_data.assert_not_called()


def test_days_sdk_paging_pins_window_and_never_returns_aws_token(monkeypatch):
    monkeypatch.setenv("HEARTS_DASHBOARD_AWS", "1")
    monkeypatch.setenv("AWS_REGION", "ap-northeast-2")
    session = dashboard_aws.boto3.Session(
        aws_access_key_id="test", aws_secret_access_key="test", region_name="ap-northeast-2"
    )
    logs = session.client("logs", config=dashboard_aws._CONFIG)
    monkeypatch.setattr(session, "client", lambda name, **kw: {"logs": logs}[name])
    monkeypatch.setattr(dashboard_aws.boto3, "Session", lambda **kw: session)
    before = datetime(2026, 1, 31, 14, 59, tzinfo=UTC)
    clock = Mock()
    clock.now.side_effect = [before, before + timedelta(minutes=2)]
    monkeypatch.setattr(dashboard_aws, "datetime", clock)
    event = _record()
    params = {"days": 7, "run_id": event["run_id"]}
    expected = {
        "logGroupName": "/hearts/dev/runtime",
        "logStreamNames": ["api"],
        "startTime": int(datetime(2026, 1, 24, 15, tzinfo=UTC).timestamp() * 1000),
        "endTime": int(before.timestamp() * 1000),
        "filterPattern": '{ $.schema = "hearts.run.v1" && $.run_id = "' + event["run_id"] + '" }',
        "limit": 100,
        "unmask": False,
        "startFromHead": False,
    }
    client = _client()
    with Stubber(logs) as api:
        for i in range(4):
            item = dict(event, sequence=4 - i, at=(before - timedelta(seconds=i)).isoformat())
            page = {"events": [] if i == 1 else [{"message": json.dumps(item)}]}
            if i != 3:
                page["nextToken"] = f"private-next-{i + 1}"
            args = {"nextToken": f"private-next-{i}"} if i else {}
            api.add_response("filter_log_events", page, expected | args)
        response = client.get(PATH, params=params)
        assert response.status_code == 200 and "private-next" not in response.text
        first = response.json()["logs"]
        assert first["truncated"] and re.fullmatch(r"[A-Za-z0-9_-]{32}", first["cursor"])
        assert [e["sequence"] for e in first["events"]] == [4, 2]
        older = client.get(PATH, params=params | {"cursor": first["cursor"]}).json()
        assert older["observed_at"] == before.isoformat()
        assert not older["logs"]["truncated"] and older["logs"]["cursor"] is None
        assert [e["sequence"] for e in older["logs"]["events"]] == [1]
        api.assert_no_pending_responses()


@pytest.mark.parametrize(
    "step,actual,fields",
    [
        ("llm.chat", "llm.chat", {"stage": "llm", "role": "chat"}),
        ("llm.mobile_use", "llm.mobile_plan", {"stage": "llm", "role": "mobile_plan"}),
        ("llm.mobile_route", "llm.tool_select", {"stage": "llm", "role": "tool_select"}),
        ("tool.inspect_booking", "tool.other", {"stage": "tool", "tool_name": "other"}),
        ("tool.public_data", "tool.public_data", {"stage": "tool", "tool_name": "public_data"}),
        ("task", "task", {"stage": "task"}),
    ],
)
def test_days_step_is_filtered_upstream_and_checked_locally(aws, step, actual, fields):
    _, logs, _ = aws
    valid = _record() | fields
    logs.filter_log_events.return_value = {
        "events": [{"message": json.dumps(r)} for r in (valid, _record())]
    }
    result = _client().get(PATH, params={"days": 14, "step": step, "errors_only": True}).json()
    assert result["logs"]["step"] == actual
    assert [e["run_id"] for e in result["logs"]["events"]] == [valid["run_id"]]
    pattern = logs.filter_log_events.call_args.kwargs["filterPattern"]
    assert all(f'$.{key} = "{value}"' in pattern for key, value in fields.items())
    assert "inspect_booking" not in pattern and "failed" in pattern


def test_cursor_is_bound_to_actor_filters_and_region_and_expires(aws, monkeypatch):
    session, logs, _ = aws
    monkeypatch.setattr(dashboard_aws, "_cursors", {})
    now = Mock(return_value=100.0)
    monkeypatch.setattr(dashboard_aws, "monotonic", now)
    logs.filter_log_events.side_effect = [{"nextToken": f"private-{i}"} for i in range(3)]
    client = _client()
    query = {"days": 7, "step": "llm.mobile_use", "errors_only": True}
    cursor = client.get(PATH, params=query).json()["logs"]["cursor"]
    assert cursor
    params = query | {"cursor": cursor}
    session.reset_mock()
    for choices in ({"days": 1}, {"step": "llm.shopping"}, {"errors_only": False}):
        assert client.get(PATH, params=params | choices).status_code == 410
    assert _client().get(PATH, params=params).status_code == 410
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert client.get(PATH, params=params).status_code == 410
    monkeypatch.setenv("AWS_REGION", "ap-northeast-2")
    now.return_value += 300
    expired = client.get(PATH, params=params)
    assert expired.status_code == 410 and expired.headers["cache-control"] == "no-store"
    assert cursor not in expired.text and not dashboard_aws._cursors
    session.assert_not_called()


def test_days_limit_cache_eviction_and_stalled_pagination(aws, monkeypatch):
    _, logs, _ = aws
    monkeypatch.setattr(dashboard_aws, "_cursors", {})
    monkeypatch.setattr(dashboard_aws, "_CURSOR_LIMIT", 1)
    event = _record()

    def page(index):
        return {
            "events": [
                {"message": json.dumps(dict(event, sequence=100 * index + n))}
                for n in range(1, 101)
            ],
            "nextToken": f"private-{index}",
        }

    logs.filter_log_events.side_effect = [
        *(page(index) for index in range(6)),
        {"nextToken": "private-5"},
    ]
    params = {"days": 1, "run_id": event["run_id"]}
    client = _client()
    first = client.get(PATH, params=params).json()["logs"]
    assert first["truncated"] and len(first["events"]) == 300
    second = client.get(PATH, params=params | {"cursor": first["cursor"]}).json()["logs"]
    assert second["truncated"] and len(second["events"]) == 300
    assert len(dashboard_aws._cursors) == 1
    assert client.get(PATH, params=params | {"cursor": first["cursor"]}).status_code == 410
    assert (
        client.get(
            PATH, params={"days": 1, "run_id": str(uuid4()), "cursor": second["cursor"]}
        ).status_code
        == 410
    )
    last = client.get(PATH, params=params | {"cursor": second["cursor"]}).json()["logs"]
    assert last["truncated"] and last["cursor"] is None and last["status"] == "partial"


def test_aws_expired_token_is_not_exposed(aws):
    _, logs, _ = aws
    logs.filter_log_events.side_effect = [
        *({"nextToken": f"private-{n}"} for n in range(3)),
        ClientError(
            {"Error": {"Code": "InvalidParameterException", "Message": "private-2"}},
            "FilterLogEvents",
        ),
    ]
    client = _client()
    cursor = client.get(PATH, params={"days": 1}).json()["logs"]["cursor"]
    response = client.get(PATH, params={"days": 1, "cursor": cursor})
    assert response.status_code == 410 and "private" not in response.text
