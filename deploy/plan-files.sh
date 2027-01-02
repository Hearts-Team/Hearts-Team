#!/usr/bin/env bash
# Create a change set only. Run from the repository root.
set -euo pipefail
export AWS_REGION=ap-northeast-2 AWS_PAGER=""
stack=hearts-dev-files
mode=${1:?specify CREATE or UPDATE}
[[ $mode == CREATE || $mode == UPDATE ]]
name=$(aws cloudformation describe-stack-resource --stack-name hearts-dev \
  --logical-resource-id HostRole --query StackResourceDetail.PhysicalResourceId --output text)
role=$(aws iam get-role --role-name "$name" --query Role.Arn --output text)
id=$(aws cloudformation create-change-set --stack-name "$stack" --change-set-type "$mode" \
  --change-set-name "files-$(date -u +%Y%m%d-%H%M%S)" \
  --parameters "ParameterKey=HostRoleArn,ParameterValue=$role" \
  --template-body file://deploy/files.yml --query Id --output text)
echo "$id"
aws cloudformation wait change-set-create-complete --change-set-name "$id"
aws cloudformation describe-change-set --change-set-name "$id" \
  --query 'Changes[].ResourceChange.[Action,LogicalResourceId,ResourceType,Replacement]' --output table
