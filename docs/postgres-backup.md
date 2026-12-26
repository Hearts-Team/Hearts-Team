# 공용 PostgreSQL 백업과 복구

서울 리전의 `hearts-dev-postgres-backup` 스택이 매일 **한국 시간 03:00**에
SSM State Manager로 [백업 스크립트](../deploy/postgres-backup.sh)를 실행합니다.
생성·변경 직후에도 실행합니다. EC2가 꺼져 있거나 SSM이 연결되지 않으면 백업이 누락될 수 있습니다.
정상 실행 간격은 하루이며, 마지막 성공 이후의 데이터는 복구할 수 없습니다.

- `agent` DB에서 [실행 상태](development.md#실행-상태-저장)를 담은 `runtime` 스키마를 빼고 PostgreSQL 16의 `pg_dump -Fc`로 저장합니다. DB 계정 자체와 비밀번호, 서버의
  `.env`, Nginx 설정은 포함되지 않습니다. 파일에는 개인 키 해시가 있으므로 외부에 공유하지 않습니다.
- 비공개 S3 버킷의 `agent/` 아래에 UTC 시각과 임의 접미사를 붙여 저장합니다.
  SSE-S3 암호화와 HTTPS를 사용합니다. EC2 역할에는 새 덤프 생성과 읽기만 허용합니다.
  S3 수명 주기 규칙은 7일 후 만료 대상으로 지정합니다. 정확히 168시간에 삭제된다는 보장은 없습니다.
  스택 삭제 시 버킷은 남으며 만료 규칙은 계속 작동합니다.
- 파일을 다시 내려받아 원본과 바이트 단위로 비교합니다. DB와 같은 이미지로 네트워크와 볼륨을
  분리한 일회용 컨테이너에서 복원합니다. Alembic 버전과 키 건수, 활성 건수를 출력하고
  `hearts_keys`로 조회 및 컬럼 권한 검사를 수행합니다. 덤프와 검증용 컨테이너는 종료 시 정리합니다.
  임시 DB의 데이터 디렉터리는 128MiB tmpfs입니다. DB가 커지거나 역할이 추가되면 검증 설정도 조정합니다.

## 실행 확인

아래 명령은 관리 권한이 있는 로컬 셸에서 실행합니다. SSM 콘솔의 State Manager에서
`hearts-dev-postgres-backup` 실행 이력과 연결된 Run Command 출력도 확인할 수 있습니다.
**Success와 마지막 줄 Restore verified를 함께 확인**하고, 버전과 키 수가 기대와 맞는지 비교합니다.
업로드만 성공한 파일은 별도 복구 검증 전까지 신뢰하지 않습니다.

```bash
export AWS_PROFILE=hearts AWS_REGION=ap-northeast-2
stack=hearts-dev-postgres-backup
bucket=$(aws cloudformation describe-stacks --stack-name "$stack" \
  --query 'Stacks[0].Outputs[?OutputKey==`BackupBucket`].OutputValue' --output text)
aws s3api list-objects-v2 --bucket "$bucket" --prefix agent/ \
  --query 'reverse(sort_by(Contents,&LastModified))[:7].[LastModified,Key,Size]' --output table
```

## 장애 시 복구

1. 별도 복구 호스트에서 비어 있는 PostgreSQL 16 컨테이너를 준비합니다. 관리자와 새 DB 이름은
   `agent`로 하고 기존 데이터 볼륨을 연결하지 않습니다. 복원 대상이 공용 DB와 다른지 확인합니다.
2. 신뢰할 수 있는 백업의 키와 새 컨테이너 ID를 설정합니다. 아래 명령은 새 DB에서만 실행합니다.
   오류가 나면 중단하고, 실패한 복구 환경을 재사용하지 않습니다.

```bash
set -euo pipefail
umask 077
: "${bucket:?set bucket}" "${key:?set agent/...dump}" "${target:?set new container ID}"
file=$(mktemp)
trap 'rm -f "$file"' EXIT
aws s3api get-object --bucket "$bucket" --key "$key" --checksum-mode ENABLED "$file" >/dev/null
docker exec "$target" psql -X -U agent -d agent -v ON_ERROR_STOP=1 -c 'CREATE ROLE hearts_keys NOLOGIN'
docker exec -i "$target" pg_restore -U agent -d agent --exit-on-error --single-transaction < "$file"
docker exec "$target" psql -X -U agent -d agent -v ON_ERROR_STOP=1 \
  -c 'TABLE alembic_version' -c 'SET ROLE hearts_keys' -c 'SELECT count(*) FROM developer_keys'
```

3. [전용 계정 설정](developer-api.md)에 따라 새 비밀번호를 대화형으로 설정하고 LOGIN을 허용합니다.
   백업 이후 폐기된 키가 다시 활성화되지 않도록 대조한 뒤 연결 정보를 갱신합니다.
   API 인증까지 검증한 뒤 전환합니다. 자동 검증은 실제 서비스 전환이나 비밀번호 검사를 수행하지 않습니다.

## 백업 정책 자동 배포

[Backend CI](../.github/workflows/ci.yml)는 PR에서 임시 PostgreSQL과 가짜 S3로 정상 복구와
손상된 파일 거부를 검사합니다. PR과 `main`에서는 AWS를 변경하지 않습니다.

`dev` 배포 시 마지막 성공한 `dev` 푸시 이후 `deploy/postgres-backup.sh`, `deploy/postgres-backup.yml`,
[자동 적용 코드](../deploy/backup_ci.py) 중 하나라도 바뀌면 앱 배포 전에 기존
`hearts-dev-postgres-backup` 스택에 UPDATE 변경 세트를 만듭니다. 이전 성공 기록이 없거나
비교할 수 없는 경우와 `Backend CI → Run workflow → dev`로 수동 실행한 경우에도 확인합니다.

- 기존 `DailyBackup`의 실행 명령·일정과 `Backups`의 수명 주기만 제자리에서 수정할 수 있습니다.
  만료 기간을 줄이면 기존 덤프도 더 빨리 만료될 수 있습니다. SSM 명령은 호스트에서 높은 권한으로
  실행되므로 두 파일 모두 머지 전에 검토합니다. 스크립트는 4,096바이트 이내로 유지하고 비밀값을 넣지 않습니다.
- 버킷 삭제·교체, 교체 여부가 불확실한 변경, 버킷 정책 또는 대상 변경이 하나라도 포함되면
  전체 변경 세트를 실행하지 않고 앱 배포도 중지합니다. Actions 로그의 `Reviewing` 뒤에 있는
  변경 세트 ARN으로 확인합니다. 의도하지 않은 변경은 코드를 수정해 다시 배포합니다.
- 변경 적용 후 현재 SSM 연결 버전과 대상 EC2에 해당하는 새 실행에서 지정된 버킷으로 업로드하고
  `Restore verified`로 끝나는지 확인합니다. 수명 주기만 변경된 경우에는 백업을 한 번 시작합니다.
  적용할 변경이 없으면 현재 구성의 최근 실행 결과를 확인합니다.
- 복구 검증이 실패하면 API 배포를 중단합니다. 이미 완료된 스택 업데이트는 자동으로 되돌리지 않습니다.
  원인 해결 후 필요하면 State Manager에서 해당 연결을 한 번 실행하고 최신 `dev`를 다시 배포합니다.

### GitHub Actions 권한 설정

서울 리전의 [hearts-dev-ci](../deploy/one-way.yml)는 GitHub Actions에 필요한 두 리소스를 관리합니다.
백업 권한과 PR 판정 역할을 변경할 때 모두 `deploy/one-way.yml`을 사용합니다.
개발 서버와 백업 스택을 먼저 구성합니다.

| 리소스 | 사용 주체 | 권한 |
|---|---|---|
| `BackupUpdates` | [개발 서버 배포](../.github/workflows/ci.yml)의 기존 `DeployRole` | 백업 스택 변경과 복원 검증. S3 버킷 생성과 삭제는 명시적으로 거부합니다. |
| `OneWayRole` | [PR 판정](../.github/workflows/one-way.yml)의 `one-way` 환경 | 기본 프로젝트에서 Ergo를 호출합니다. 백업 정책은 연결하지 않습니다. |

기존 서울 환경은 두 리소스를 이전했으므로 다시 생성하지 않습니다.
이전 스택 이름인 `hearts-dev-postgres-backup-ci`와 `hearts-one-way`로 배포하지 않습니다.
최초 설치나 권한 변경 시 관리자가 저장소 루트에서 아래 명령으로 변경 세트를 만듭니다.
실행 전 변경 대상을 확인합니다. 백업 권한만 바꿀 때는 `BackupUpdates`만 수정하고,
역할 또는 정책이 교체·삭제되거나 예상 밖의 변경이 있으면 실행을 보류합니다.

```bash
(
  set -euo pipefail
  export AWS_PROFILE=hearts AWS_REGION=ap-northeast-2 AWS_PAGER=""
  dev=$(aws cloudformation describe-stack-resources --stack-name hearts-dev --output json)
  backup=$(aws cloudformation describe-stacks --stack-name hearts-dev-postgres-backup \
    --query 'Stacks[0].Outputs' --output json)
  role=$(jq -er '.StackResources[] | select(.LogicalResourceId=="DeployRole").PhysicalResourceId' <<< "$dev")
  host=$(jq -er '.StackResources[] | select(.LogicalResourceId=="DevHost").PhysicalResourceId' <<< "$dev")
  bucket=$(jq -er '.[] | select(.OutputKey=="BackupBucket").OutputValue' <<< "$backup")
  association=$(jq -er '.[] | select(.OutputKey=="AssociationId").OutputValue' <<< "$backup")
  aws cloudformation deploy --stack-name hearts-dev-ci \
    --template-file deploy/one-way.yml --capabilities CAPABILITY_IAM \
    --parameter-overrides DeployRoleName="$role" InstanceId="$host" \
      BackupBucket="$bucket" AssociationId="$association" --no-execute-changeset
)
```

적용 후 `BackupUpdates`가 개발 서버 배포 역할에만 연결됐는지 확인합니다.
배포에는 개발 스택 출력에 해당하는 `AWS_DEPLOY_ROLE_ARN`과 `DEV_INSTANCE_ID`를 사용합니다.
PR 판정에는 `hearts-dev-ci`의 `RoleArn` 출력을 `ONE_WAY_ROLE_ARN`으로 사용합니다.
이전 과정에서 기존 ARN은 유지됩니다. 별도 CloudFormation 서비스 역할이 연결된
백업 스택은 자동 실행 대상에서 제외합니다.

### 수동 작업과 로컬 검사

[백업 스택](../deploy/postgres-backup.yml)의 최초 생성은 `bash deploy/plan-postgres-backup.sh CREATE`,
EC2 인스턴스나 역할 교체 등은 `bash deploy/plan-postgres-backup.sh UPDATE`로 변경 세트를 만들어
관리자가 검토하고 실행합니다. 배포 역할, 대상 EC2, 버킷 또는 SSM 연결 ID가 바뀌면
위 권한 설정도 갱신합니다.

로컬에서는 `uv run --locked pytest -q tests/deploy/test_backup_ci.py`와
`uv run --locked bash tests/deploy/postgres-backup.sh`로 검사합니다.
