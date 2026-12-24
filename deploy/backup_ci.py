"""Apply an in-place update to the existing dev backup stack before deploying the API."""

import os
import time
from pathlib import Path
from uuid import uuid4

import boto3
from botocore.exceptions import WaiterError

STACK = "hearts-dev-postgres-backup"
REGION = "ap-northeast-2"
DEPLOY = Path(__file__).resolve().parent
# No IAM, bucket policies, resource creation/removal, or changes to the backup target.
ALLOWED = {
    ("Backups", "AWS::S3::Bucket"): {"LifecycleConfiguration"},
    ("DailyBackup", "AWS::SSM::Association"): {"Parameters", "ScheduleExpression"},
}


def validate(plan, stack_id, change_id):
    """Fail closed. Never execute a subset of a change set or a different change set."""
    if (
        plan.get("StackId") != stack_id
        or plan.get("ChangeSetId") != change_id
        or plan.get("Status") != "CREATE_COMPLETE"
        or plan.get("ExecutionStatus") != "AVAILABLE"
        or plan.get("NextToken")
        or not plan.get("Changes")
    ):
        raise ValueError("Incomplete or unavailable backup change set")
    changed = set()
    for change in plan["Changes"]:
        resource = change.get("ResourceChange", {})
        name = resource.get("LogicalResourceId")
        kind = resource.get("ResourceType")
        allowed = ALLOWED.get((name, kind))
        details = resource.get("Details")
        if (
            change.get("Type") != "Resource"
            or not allowed
            or resource.get("Action") != "Modify"
            or resource.get("Replacement") != "False"
            or resource.get("PolicyAction")
            or resource.get("Scope") != ["Properties"]
            or not details
            or any(
                target.get("Attribute") != "Properties"
                or target.get("Name") not in allowed
                or target.get("RequiresRecreation") != "Never"
                for target in (detail.get("Target", {}) for detail in details)
            )
        ):
            raise ValueError(
                f"Manual review required for {name} ({kind}): "
                f"action={resource.get('Action')}, replacement={resource.get('Replacement')}"
            )
        changed.add(name)
    return changed


def verify_restore(ssm, association, instance, bucket, since):
    """Only accept the current association version, target and actual restore output."""
    version = ssm.describe_association(AssociationId=association)["AssociationDescription"][
        "AssociationVersion"
    ]
    for _ in range(100):
        runs = ssm.describe_association_executions(AssociationId=association, MaxResults=50)
        latest = max(
            (
                run
                for run in runs["AssociationExecutions"]
                if run["AssociationVersion"] == version and run["CreatedTime"] >= since
            ),
            key=lambda run: run["CreatedTime"],
            default=None,
        )
        if latest is None or latest["Status"] in {"Pending", "InProgress"}:
            time.sleep(5)
            continue
        if latest["Status"] != "Success":
            raise RuntimeError(f"Backup execution {latest['ExecutionId']}: {latest['Status']}")
        targets = ssm.describe_association_execution_targets(
            AssociationId=association, ExecutionId=latest["ExecutionId"]
        )
        (target,) = targets["AssociationExecutionTargets"]
        source = target["OutputSource"]
        if (
            targets.get("NextToken")
            or target["ResourceId"] != instance
            or target["Status"] != "Success"
            or source["OutputSourceType"] != "RunCommand"
        ):
            raise RuntimeError("Unexpected backup execution target")
        command = ssm.list_command_invocations(
            CommandId=source["OutputSourceId"], InstanceId=instance, Details=True
        )
        (invocation,) = command["CommandInvocations"]
        (plugin,) = invocation["CommandPlugins"]
        lines = plugin["Output"].strip().splitlines()
        if (
            invocation["Status"] != "Success"
            or not lines
            or not lines[0].startswith(f"Uploaded s3://{bucket}/agent/")
            or lines[-1] != "Restore verified"
        ):
            raise RuntimeError("Missing successful backup upload or restore verification")
        print(f"Backup execution {latest['ExecutionId']}: Restore verified")
        return
    raise TimeoutError("No matching successful backup execution")


def deploy(cfn, ssm, instance):
    (stack,) = cfn.describe_stacks(StackName=STACK)["Stacks"]
    parameters = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    if (
        not instance
        or parameters["InstanceId"] != instance
        or stack.get("RoleARN")
        or stack["StackStatus"]
        not in {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"}
    ):
        raise RuntimeError("Check backup stack status, target and execution role before continuing")

    stack_id = stack["StackId"]
    association, bucket = outputs["AssociationId"], outputs["BackupBucket"]
    script = (DEPLOY / "postgres-backup.sh").read_text()
    if not 0 < len(script.encode()) <= 4096:
        raise ValueError("BackupScript must be 1–4096 bytes")
    # Keep the short name for IAM's cloudformation:ChangeSetName condition.
    # Check the immutable change set ARN separately before acting on a plan.
    ref = {"StackName": stack_id, "ChangeSetName": f"backup-ci-{uuid4().hex}"}
    created = cfn.create_change_set(
        **ref,
        ChangeSetType="UPDATE",
        TemplateBody=(DEPLOY / "postgres-backup.yml").read_text(),
        Parameters=[
            {"ParameterKey": "InstanceId", "UsePreviousValue": True},
            {"ParameterKey": "HostRoleArn", "UsePreviousValue": True},
            {"ParameterKey": "BackupScript", "ParameterValue": script},
        ],
        ResourceTypes=["AWS::SSM::Association", "AWS::S3::Bucket", "AWS::S3::BucketPolicy"],
    )
    print(f"Reviewing {created['Id']}", flush=True)
    try:
        cfn.get_waiter("change_set_create_complete").wait(
            **ref, WaiterConfig={"Delay": 5, "MaxAttempts": 36}
        )
    except WaiterError as exc:
        failure = exc.last_response or {}
        if (
            failure.get("StackId") != stack_id
            or failure.get("ChangeSetId") != created["Id"]
            or failure.get("Status") != "FAILED"
            or not failure.get("StatusReason", "").startswith(
                "The submitted information didn't contain changes"
            )
        ):
            raise
        cfn.delete_change_set(**ref)
        print("No backup changes. Checking the last restore for the current configuration.")
        since = stack.get("LastUpdatedTime") or stack["CreationTime"]
    else:
        plan = cfn.describe_change_set(**ref)
        changed = validate(plan, stack_id, created["Id"])
        cfn.execute_change_set(**ref)
        cfn.get_waiter("stack_update_complete").wait(
            StackName=stack_id, WaiterConfig={"Delay": 15, "MaxAttempts": 52}
        )
        (updated,) = cfn.describe_stacks(StackName=stack_id)["Stacks"]
        if updated["ChangeSetId"] != created["Id"] or updated["StackStatus"] != "UPDATE_COMPLETE":
            raise RuntimeError("The expected backup change set did not finish")
        since = updated["LastUpdatedTime"]
        # State Manager runs a modified association immediately. Lifecycle-only updates do not.
        if "DailyBackup" not in changed:
            ssm.start_associations_once(AssociationIds=[association])
    verify_restore(ssm, association, instance, bucket, since)


if __name__ == "__main__":
    deploy(
        boto3.client("cloudformation", region_name=REGION),
        boto3.client("ssm", region_name=REGION),
        os.environ["DEV_INSTANCE_ID"],
    )
