"""Exercise the deployment boundary without AWS credentials or network calls."""

from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, Mock

import pytest
from botocore.exceptions import WaiterError

from deploy import backup_ci

NOW = datetime(2026, 12, 25, 19, tzinfo=UTC)


def change(bucket=False, **overrides):
    name = "LifecycleConfiguration" if bucket else "Parameters"
    return {
        "Type": "Resource",
        "ResourceChange": {
            "LogicalResourceId": "Backups" if bucket else "DailyBackup",
            "ResourceType": "AWS::S3::Bucket" if bucket else "AWS::SSM::Association",
            "Action": "Modify",
            "Replacement": "False",
            "Scope": ["Properties"],
            "Details": [
                {"Target": {"Attribute": "Properties", "Name": name, "RequiresRecreation": "Never"}}
            ],
            **overrides,
        },
    }


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setattr(backup_ci.time, "sleep", lambda _: None)
    monkeypatch.setattr(backup_ci, "datetime", Mock())
    backup_ci.datetime.now.return_value = NOW
    cfn, ssm = Mock(), Mock()
    stack = {
        "StackId": "stack",
        "StackStatus": "UPDATE_COMPLETE",
        "Parameters": [{"ParameterKey": "InstanceId", "ParameterValue": "host"}],
        "Outputs": [
            {"OutputKey": "BackupBucket", "OutputValue": "bucket"},
            {"OutputKey": "AssociationId", "OutputValue": "association"},
        ],
        "ChangeSetId": "plan",
        "LastUpdatedTime": NOW - timedelta(days=14),
    }
    cfn.describe_stacks.return_value = {"Stacks": [stack]}
    cfn.create_change_set.return_value = {"Id": "plan", "StackId": "stack"}
    cfn.describe_change_set.return_value = {
        "ChangeSetId": "plan",
        "StackId": "stack",
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE",
        "Changes": [change()],
    }
    ssm.describe_association.return_value = {"AssociationDescription": {"AssociationVersion": "2"}}
    ssm.describe_association_executions.return_value = {
        "AssociationExecutions": [
            {
                "AssociationVersion": "2",
                "ExecutionId": "run",
                "CreatedTime": NOW - timedelta(hours=1),
                "Status": "Success",
            }
        ]
    }
    ssm.describe_association_execution_targets.return_value = {
        "AssociationExecutionTargets": [
            {
                "ResourceId": "host",
                "Status": "Success",
                "OutputSource": {"OutputSourceId": "command", "OutputSourceType": "RunCommand"},
            }
        ]
    }
    ssm.list_command_invocations.return_value = {
        "CommandInvocations": [
            {
                "Status": "Success",
                "CommandPlugins": [
                    {
                        "Status": "Success",
                        "ResponseCode": 0,
                        "Output": (
                            "Uploaded s3://bucket/agent/key.dump\n"
                            "Checking s3://bucket/agent/key.dump\nRestore verified\n"
                        ),
                    }
                ],
            }
        ]
    }
    return cfn, ssm


@pytest.mark.parametrize(
    "unsafe",
    [
        {"Action": "Remove", "PolicyAction": "Retain"},
        {"Action": "Remove"},
        {"Action": "Add"},
        {"Replacement": "True"},
        {"Replacement": "Conditional"},
        {"Replacement": None},
        {"PolicyAction": "ReplaceAndRetain"},
        {"ResourceType": "AWS::S3::BucketPolicy"},
        {"Scope": ["Properties", "DeletionPolicy"]},
        {"Details": []},
        {
            "Details": [
                {
                    "Target": {
                        "Attribute": "Properties",
                        "Name": "BucketName",
                        "RequiresRecreation": "Never",
                    }
                }
            ]
        },
        {
            "Details": [
                {
                    "Target": {
                        "Attribute": "Properties",
                        "Name": "LifecycleConfiguration",
                        "RequiresRecreation": "Conditionally",
                    }
                }
            ]
        },
    ],
)
def test_one_unsafe_bucket_change_blocks_the_entire_plan(aws, unsafe):
    cfn, ssm = aws
    cfn.describe_change_set.return_value["Changes"].append(change(bucket=True, **unsafe))
    with pytest.raises(ValueError, match="Manual review"):
        backup_ci.deploy(cfn, ssm, "host")
    cfn.execute_change_set.assert_not_called()
    ssm.start_associations_once.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [{"NextToken": "more"}, {"StackId": "other"}, {"ChangeSetId": "other"}, {"Changes": []}],
)
def test_incomplete_or_unrelated_plan_never_runs(aws, invalid):
    cfn, ssm = aws
    cfn.describe_change_set.return_value.update(invalid)
    with pytest.raises(ValueError):
        backup_ci.deploy(cfn, ssm, "host")
    cfn.execute_change_set.assert_not_called()


@pytest.mark.parametrize("bucket_only", [True, False])
def test_only_the_reviewed_update_runs_and_restore_is_checked(aws, bucket_only):
    cfn, ssm = aws
    if bucket_only:
        cfn.describe_change_set.return_value["Changes"] = [change(bucket=True)]
    backup_ci.deploy(cfn, ssm, "host")
    request = cfn.create_change_set.call_args.kwargs
    assert request["ChangeSetType"] == "UPDATE"
    assert request["Parameters"][0] == {"ParameterKey": "InstanceId", "UsePreviousValue": True}
    assert request["ChangeSetName"].startswith("backup-ci-")
    ref = {"StackName": "stack", "ChangeSetName": request["ChangeSetName"]}
    cfn.get_waiter.return_value.wait.assert_any_call(**ref, WaiterConfig=ANY)
    cfn.describe_change_set.assert_called_once_with(**ref)
    cfn.execute_change_set.assert_called_once_with(**ref)
    if bucket_only:
        ssm.start_associations_once.assert_called_once_with(AssociationIds=["association"])
    else:
        ssm.start_associations_once.assert_not_called()
    ssm.list_command_invocations.assert_called_once_with(
        CommandId="command", InstanceId="host", Details=True
    )


@pytest.fixture
def unchanged(aws):
    cfn, ssm = aws
    cfn.get_waiter.return_value.wait.side_effect = WaiterError(
        name="ChangeSetCreateComplete",
        reason="FAILED",
        last_response={
            "StackId": "stack",
            "ChangeSetId": "plan",
            "Status": "FAILED",
            "StatusReason": "The submitted information didn't contain changes.",
        },
    )
    return cfn, ssm


def test_no_change_checks_restore_without_executing(unchanged):
    cfn, ssm = unchanged
    run = ssm.describe_association_executions.return_value["AssociationExecutions"][0]
    run["CreatedTime"] = NOW - timedelta(hours=25)
    backup_ci.deploy(cfn, ssm, "host")
    name = cfn.create_change_set.call_args.kwargs["ChangeSetName"]
    cfn.delete_change_set.assert_called_once_with(StackName="stack", ChangeSetName=name)
    cfn.execute_change_set.assert_not_called()
    ssm.start_associations_once.assert_not_called()
    ssm.list_command_invocations.assert_called_once()


@pytest.mark.parametrize("age", [timedelta(days=10), timedelta(hours=25, seconds=1), None])
def test_no_change_refreshes_missing_or_expired_backup_once(unchanged, age):
    cfn, ssm = unchanged
    history = ssm.describe_association_executions
    run = history.return_value["AssociationExecutions"][0]
    old = [{**run, "CreatedTime": NOW - age}] if age else []
    new = {**run, "ExecutionId": "new", "CreatedTime": NOW}
    history.side_effect = [
        {"AssociationExecutions": old},
        {"AssociationExecutions": old},
        {"AssociationExecutions": [*old, {**new, "Status": "InProgress"}]},
        {"AssociationExecutions": [*old, new]},
    ]
    backup_ci.deploy(cfn, ssm, "host")
    cfn.execute_change_set.assert_not_called()
    ssm.start_associations_once.assert_called_once_with(AssociationIds=["association"])
    ssm.describe_association_execution_targets.assert_called_once_with(
        AssociationId="association", ExecutionId="new"
    )
    ssm.list_command_invocations.assert_called_once()


def test_regular_push_checks_restore_without_a_change_set(aws):
    cfn, ssm = aws
    backup_ci.deploy(cfn, ssm, "host", update_policy=False)
    cfn.create_change_set.assert_not_called()
    ssm.start_associations_once.assert_not_called()
    ssm.list_command_invocations.assert_called_once()


def test_regular_push_rejects_a_future_timestamp(aws):
    cfn, ssm = aws
    run = ssm.describe_association_executions.return_value["AssociationExecutions"][0]
    run["CreatedTime"] = NOW + timedelta(days=1)
    with pytest.raises(RuntimeError, match="future"):
        backup_ci.deploy(cfn, ssm, "host", update_policy=False)
    ssm.start_associations_once.assert_not_called()


def test_stale_success_alone_never_passes_even_after_request(aws):
    cfn, ssm = aws
    run = ssm.describe_association_executions.return_value["AssociationExecutions"][0]
    run["CreatedTime"] = NOW - timedelta(days=10)
    with pytest.raises(TimeoutError):
        backup_ci.deploy(cfn, ssm, "host", update_policy=False)
    cfn.create_change_set.assert_not_called()
    ssm.start_associations_once.assert_called_once()
    ssm.list_command_invocations.assert_not_called()


def test_no_change_waits_for_running_backup_and_rejects_failure(unchanged):
    cfn, ssm = unchanged
    history = ssm.describe_association_executions
    run = history.return_value["AssociationExecutions"][0]
    current = {**run, "ExecutionId": "current", "CreatedTime": NOW}
    history.side_effect = [
        {"AssociationExecutions": [run, {**current, "Status": status}]}
        for status in ("Pending", "InProgress", "Failed")
    ]
    with pytest.raises(RuntimeError, match="current: Failed"):
        backup_ci.deploy(cfn, ssm, "host")
    ssm.start_associations_once.assert_not_called()
    ssm.list_command_invocations.assert_not_called()


def test_no_change_never_deletes_an_unrelated_plan(aws):
    cfn, ssm = aws
    cfn.get_waiter.return_value.wait.side_effect = WaiterError(
        name="ChangeSetCreateComplete",
        reason="FAILED",
        last_response={
            "StackId": "stack",
            "ChangeSetId": "other",
            "Status": "FAILED",
            "StatusReason": "The submitted information didn't contain changes.",
        },
    )
    with pytest.raises(WaiterError):
        backup_ci.deploy(cfn, ssm, "host")
    cfn.delete_change_set.assert_not_called()
    cfn.execute_change_set.assert_not_called()


def test_access_denied_is_not_an_empty_change_set(aws):
    cfn, ssm = aws
    cfn.get_waiter.return_value.wait.side_effect = WaiterError(
        name="ChangeSetCreateComplete",
        reason="AccessDenied",
        last_response={"Error": {"Code": "AccessDenied"}},
    )
    with pytest.raises(WaiterError):
        backup_ci.deploy(cfn, ssm, "host")
    cfn.delete_change_set.assert_not_called()
    cfn.execute_change_set.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        {"Output": "Uploaded s3://bucket/agent/key.dump"},
        {
            "Output": (
                "Uploaded s3://bucket/agent/a.dump\n"
                "Checking s3://bucket/agent/b.dump\nRestore verified"
            )
        },
        {"ResponseCode": 1},
        {"Status": "Failed"},
    ],
)
def test_failed_restore_blocks_deployment_even_if_ssm_reports_success(aws, invalid):
    cfn, ssm = aws
    invocation = ssm.list_command_invocations.return_value["CommandInvocations"][0]
    invocation["CommandPlugins"][0].update(invalid)
    with pytest.raises(RuntimeError, match="restore verification"):
        backup_ci.deploy(cfn, ssm, "host")


@pytest.mark.parametrize(
    "stale", [{"CreatedTime": NOW - timedelta(minutes=2)}, {"AssociationVersion": "1"}]
)
def test_previous_success_cannot_verify_an_update(aws, stale):
    cfn, ssm = aws
    cfn.describe_stacks.return_value["Stacks"][0]["LastUpdatedTime"] = NOW - timedelta(minutes=1)
    stale = {"CreatedTime": NOW, **stale}
    ssm.describe_association_executions.return_value["AssociationExecutions"][0].update(stale)
    with pytest.raises(TimeoutError):
        backup_ci.deploy(cfn, ssm, "host")
    ssm.start_associations_once.assert_not_called()
