# 공용 PostgreSQL 백업과 복구

서울 리전의 `hearts-dev-postgres-backup` 스택이 매일 **한국 시간 03:00**에
SSM State Manager로 [백업 스크립트](../deploy/postgres-backup.sh)를 실행합니다.
생성·변경 직후에도 실행합니다. EC2가 꺼져 있거나 SSM이 연결되지 않으면 백업이 누락될 수 있습니다.
정상 실행 간격은 하루이며, 마지막 성공 이후의 데이터는 복구할 수 없습니다.

- `agent` DB에서 [실행 상태](development.md#실행-상태-저장)를 담은 `runtime` 스키마와 기기·제안·알림을 담은 `public.proactivity_*`, 연결한 외부 계정의 암호화한 토큰을 담은 `public.oauth_connections`의 데이터를 빼고 PostgreSQL 16의 `pg_dump -Fc`로 저장합니다. DB 계정 자체와 비밀번호, 서버의
  `.env`, Nginx 설정은 포함되지 않습니다. 파일에는 개인 키 해시가 있으므로 외부에 공유하지 않습니다.
- 비공개 S3 버킷의 `agent/` 아래에 UTC 시각과 임의 접미사를 붙여 저장합니다.
  SSE-S3 암호화와 HTTPS를 사용합니다. EC2 역할에는 새 덤프 생성과 읽기만 허용합니다.
  S3 수명 주기 규칙은 7일 후 만료 대상으로 지정합니다. 정확히 168시간에 삭제된다는 보장은 없습니다.
  스택 삭제 시 버킷은 남으며 만료 규칙은 계속 작동합니다.
- 파일을 다시 내려받아 원본과 바이트 단위로 비교합니다. DB와 같은 이미지로 네트워크와 볼륨을
  분리한 일회용 컨테이너에서 복원합니다. Alembic 버전과 키 건수, 활성 건수를 출력하고
  `hearts_keys`로 조회 및 컬럼 권한 검사를 수행합니다. 새 `runtime` 스키마에 전용 역할
  `hearts_runtime`으로 테이블을 만들고 지웁니다. 덤프에 이전 `runtime`이 있으면 스키마 생성이
  실패해 검증도 중단됩니다. 덤프와 검증용 컨테이너는 종료 시 정리합니다.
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
docker exec "$target" psql -X -U agent -d agent -v ON_ERROR_STOP=1 \
  -c 'CREATE ROLE hearts_keys NOLOGIN' -c 'CREATE ROLE hearts_runtime NOLOGIN'
docker exec -i "$target" pg_restore -U agent -d agent --exit-on-error --single-transaction < "$file"
docker exec "$target" psql -X -U agent -d agent -v ON_ERROR_STOP=1 \
  -c 'CREATE SCHEMA runtime AUTHORIZATION hearts_runtime' \
  -c 'TABLE alembic_version' -c 'SET ROLE hearts_keys' -c 'SELECT count(*) FROM developer_keys'
```

3. 기존 `runtime`이 발견되거나 `public.proactivity_*`, `public.oauth_connections` 표에 데이터가 남아 있으면 중단합니다. 외부 계정은 사용자가 다시 연결합니다. 예약 관련 표 정의와 [실행 계정 권한](../migrations/README.md)은 유지합니다. 새 스키마가 비어 있는 상태에서 백업 이후 폐기된 키를
   대조하고 다시 비활성화합니다. 이전 승인 대기·통화 기록을 가져오지 않습니다.
4. 새 DB에 관리자로 접속해 `\password hearts_keys`와 `\password hearts_runtime`으로 서로 다른
   비밀번호를 설정한 뒤 `ALTER ROLE hearts_keys LOGIN;`과 `ALTER ROLE hearts_runtime LOGIN;`을
   실행합니다. [키 DB](developer-api.md)와 [실행 상태 저장](development.md#실행-상태-저장)을 참고해
   `DEVELOPER_KEYS_DATABASE_URL`과 `RUNTIME_DATABASE_URL`에 각 전용 역할의 새 주소를 지정합니다.
5. 외부 트래픽과 실제 발신을 차단하고 복구 대상 API 한 개를 공용 모드로 시작합니다.
   `/health`가 200이고 복구 환경의 유효한 키로 `/api/config`가 200인지 확인합니다.
   아래 두 건수가 모두 0이어야 합니다. 테이블이 없으면 메모리 모드 기동 여부와 DB 주소를 확인합니다.
   복원 검증이 끝난 뒤에만 수동으로 전환합니다.

```bash
docker exec "$target" psql -X -U agent -d agent -v ON_ERROR_STOP=1 \
  -c 'SELECT count(*) FROM runtime.store' -c 'SELECT count(*) FROM runtime.checkpoints'
```

## 백업 정책 자동 배포

[Backend CI](../.github/workflows/ci.yml)의 [복구 시험](../tests/deploy/postgres-backup.sh)은
가짜 S3와 합성 데이터로 정상 복구와 손상된 파일 거부를 검사합니다. 새 PostgreSQL에 같은 덤프를
복원하고 전용 계정으로 FastAPI를 기동해 상태 응답, 테스트 키 인증과 사용 시각 갱신, 빈 실행
저장소를 확인합니다. 이 앱 기동 시험은 CI에서만 실행합니다. 정기 백업은 격리 DB까지만 확인합니다.
PR과 `main`에서는 AWS를 변경하지 않습니다.

모든 `dev` 배포에서 API 교체 전에 복구 결과를 확인합니다. 일반 푸시와 `auto_merge_sha`를 지정한
자동 머지 배포는 마지막 성공한 `dev` 푸시 이후 백업 정책에 변경이 없으면 변경 세트를 만들지 않습니다.
마지막 성공한 `dev` 푸시 이후 `deploy/postgres-backup.sh`, `deploy/postgres-backup.yml`,
[자동 적용 코드](../deploy/backup_ci.py) 중 하나라도 바뀌면 앱 배포 전에 기존
`hearts-dev-postgres-backup` 스택에 UPDATE 변경 세트를 만듭니다. 이전 성공 기록이 없거나
비교할 수 없는 경우와 `auto_merge_sha`를 비운 `Backend CI → Run workflow → dev` 수동 실행에서는
항상 정책을 확인합니다.

- 기존 `DailyBackup`의 실행 명령·일정과 `Backups`의 수명 주기만 제자리에서 수정할 수 있습니다.
  만료 기간을 줄이면 기존 덤프도 더 빨리 만료될 수 있습니다. SSM 명령은 호스트에서 높은 권한으로
  실행되므로 두 파일 모두 머지 전에 검토합니다. 스크립트는 4,096바이트 이내로 유지하고 비밀값을 넣지 않습니다.
- 버킷 삭제·교체, 교체 여부가 불확실한 변경, 버킷 정책 또는 대상 변경이 하나라도 포함되면
  전체 변경 세트를 실행하지 않고 앱 배포도 중지합니다. Actions 로그의 `Reviewing` 뒤에 있는
  변경 세트 ARN으로 확인합니다. 의도하지 않은 변경은 코드를 수정해 다시 배포합니다.
- 현재 SSM 연결 버전과 대상 EC2에서 스택의 마지막 변경 이후 시작한 최신 실행을 검사합니다.
  허용 시간은 **25시간 이내**입니다. 일일 주기에 1시간의 지연을 허용하며 S3의 7일 보관 기간과
  별도로 판단합니다. Run Command가 성공하고 종료 코드가 0이며 지정된 버킷에 업로드한 덤프와
  검사한 덤프가 같고 마지막 줄이 `Restore verified`여야 합니다.
- 정책이 그대로일 때 기록이 없거나 25시간을 넘기면 SSM에 새 백업과 복원 검증을 한 번 요청합니다.
  진행 중인 실행은 기다립니다. 최신 실행이 실패하면 과거 성공으로 대체하지 않습니다.
  일정이나 명령을 변경하면 SSM이 새로 실행하고, 수명 주기만 변경하면 CI가 한 번 실행합니다.
  5초 간격으로 최대 100회 확인해 새 결과가 없으면 배포를 중단합니다.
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
