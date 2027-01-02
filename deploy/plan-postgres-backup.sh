#!/usr/bin/env bash
# Create a change set only. Run from the repository root.
set -euo pipefail
export AWS_REGION=ap-northeast-2 AWS_PAGER=""
stack=hearts-dev-postgres-backup
mode=${1:?specify CREATE or UPDATE}
[[ $mode == CREATE || $mode == UPDATE ]]
resources=$(aws cloudformation describe-stack-resources --stack-name hearts-dev)
physical() {
  jq -er --arg id "$1" '.StackResources[] | select(.LogicalResourceId==$id) | .PhysicalResourceId' <<< "$resources"
}
host=$(physical DevHost)
role=$(aws iam get-role --role-name "$(physical HostRole)" --query Role.Arn --output text)
params=$(jq -n --arg host "$host" --arg role "$role" --rawfile script deploy/postgres-backup.sh \
  '[{ParameterKey:"InstanceId",ParameterValue:$host},
    {ParameterKey:"HostRoleArn",ParameterValue:$role},
    {ParameterKey:"BackupScript",ParameterValue:$script}]')
id=$(aws cloudformation create-change-set --stack-name "$stack" --change-set-type "$mode" \
  --change-set-name "postgres-$(date -u +%Y%m%d-%H%M%S)" --parameters "$params" \
  --template-body file://deploy/postgres-backup.yml --query Id --output text)
echo "$id"
aws cloudformation wait change-set-create-complete --change-set-name "$id"
aws cloudformation describe-change-set --change-set-name "$id" \
  --query 'Changes[].ResourceChange.[Action,LogicalResourceId,ResourceType,Replacement]' --output table
