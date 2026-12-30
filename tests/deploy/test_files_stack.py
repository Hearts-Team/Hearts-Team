"""첨부 파일 버킷이 공개되지 않고 API에 필요한 권한만 주는지 AWS 없이 검사한다."""

from pathlib import Path

import pytest
import yaml

from app.contracts.files import RETENTION_DAYS, UNSENT_MINUTES

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


class Template(yaml.SafeLoader):
    """!Ref, !Sub, !GetAtt는 적힌 문자열 그대로 읽는다."""


Template.add_multi_constructor("!", lambda loader, _, node: loader.construct_scalar(node))


@pytest.fixture(scope="module")
def stack():
    # ASCII가 아니면 한국어 Windows의 AWS CLI가 템플릿을 읽지 못한다.
    return yaml.load((DEPLOY / "files.yml").read_text(encoding="ascii"), Template)


def test_bucket_is_private_encrypted_and_never_keeps_deleted_versions(stack):
    bucket = stack["Resources"]["Files"]
    properties = bucket["Properties"]
    assert all(properties["PublicAccessBlockConfiguration"].values())
    assert set(properties["PublicAccessBlockConfiguration"]) == {
        "BlockPublicAcls",
        "BlockPublicPolicy",
        "IgnorePublicAcls",
        "RestrictPublicBuckets",
    }
    (encryption,) = properties["BucketEncryption"]["ServerSideEncryptionConfiguration"]
    assert encryption["ServerSideEncryptionByDefault"] == {"SSEAlgorithm": "AES256"}
    # 버전, 객체 잠금, 복제가 있으면 지운 원본이 남는다.
    assert not {"VersioningConfiguration", "ObjectLockEnabled", "ReplicationConfiguration"} & set(
        properties
    )
    # 파일이 남은 버킷은 S3가 삭제를 거부한다. Retain이면 관리하지 않는 버킷에 원본이 남는다.
    assert bucket["DeletionPolicy"] == bucket["UpdateReplacePolicy"] == "Delete"


def test_lifecycle_only_removes_files_the_api_should_have_deleted(stack):
    rules = stack["Resources"]["Files"]["Properties"]["LifecycleConfiguration"]["Rules"]
    assert all(rule["Status"] == "Enabled" for rule in rules)
    # 원본 이름에는 접두사가 없다. 규칙에 접두사를 두면 지우지 못하는 파일이 생긴다.
    assert not any("Prefix" in rule for rule in rules)
    (expire,) = [rule for rule in rules if "ExpirationInDays" in rule]
    # 올린 뒤 보내기까지의 시간을 더해도 서버가 지우기 전에 먼저 지우지 않는다.
    assert expire["ExpirationInDays"] * 24 * 60 >= RETENTION_DAYS * 24 * 60 + UNSENT_MINUTES
    assert expire["ExpirationInDays"] == RETENTION_DAYS + 1
    assert any("AbortIncompleteMultipartUpload" in rule for rule in rules)


def test_only_the_host_role_can_put_get_and_delete_files(stack):
    # 권한은 이 버킷의 정책에만 둔다. 실행 중인 hearts-dev 스택의 역할은 바꾸지 않는다.
    assert {r["Type"] for r in stack["Resources"].values()} == {
        "AWS::S3::Bucket",
        "AWS::S3::BucketPolicy",
    }
    statements = stack["Resources"]["FilesPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    (deny,) = [s for s in statements if s["Effect"] == "Deny"]
    assert deny["Principal"] == "*" and deny["Action"] == "s3:*"
    assert deny["Resource"] == ["Files.Arn", "${Files.Arn}/*"]
    assert deny["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    (allow,) = [s for s in statements if s["Effect"] == "Allow"]
    assert allow["Principal"] == {"AWS": "HostRoleArn"}
    assert set(allow["Action"]) == {"s3:PutObject", "s3:GetObject", "s3:DeleteObject"}
    assert allow["Resource"] == "${Files.Arn}/*"


def test_plan_script_only_creates_a_change_set():
    script = (DEPLOY / "plan-files.sh").read_text(encoding="ascii")
    assert "create-change-set" in script and "deploy/files.yml" in script
    assert "execute-change-set" not in script
