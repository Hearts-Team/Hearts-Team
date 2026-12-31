# 데이터베이스 변경 이력

저장소 루트에서 `uv sync --locked` 후 실행한다. 마이그레이션은 운영자 전용이며
웹 서버가 시작될 때 자동으로 실행하지 않는다.

- 직접 연결할 때는 관리자용 `MIGRATION_DATABASE_URL`을 작업 셸에만 설정하고
  `uv run alembic upgrade head`, `uv run alembic check`를 실행한다.
- 공용 서버의 첫 설치에서는 [개발자 API 설정](../docs/developer-api.md)에 따라
  SQL을 로컬에서 생성한 다음 SSM에서 적용할 수 있다.
- 새 리비전은 `uv run alembic revision -m "변경 내용"`으로 만든다.
  `--autogenerate`를 쓸 때는 env.py에 모든 관리 대상 테이블을 포함하고 생성된 SQL을 검토한다.

`0001_developer_keys`를 다운그레이드하면 키 등록 정보가 삭제된다.
일시 중지할 때는 개발자 키 DB 연결 설정을 비우고 API만 재배포한다.

`0002_proactivity_store`는 기기·제안·푸시, `0003_proactivity_problems`는 제안의 원인과 보류 기록, `0004_booking_delivery`는 알림 중복 확인·재검토와 기기별 수신 접수 기록을 추가한다. 푸시를 허용하지 않은 기기는 토큰을 비워 둔다. `0005_device_claims`는 전송 중인 기기별 시도를 별도 표에 기록한다. 기존 접수 내역은 옮기거나 바꾸지 않는다. `0006_oauth_connections`는 연결한 외부 계정의 암호화한 갱신 토큰을 보관하고, `hearts_runtime` 역할이 있으면 읽기와 쓰기 권한을 준다. 내리면 모든 연결이 지워져 사용자가 다시 연결해야 한다. 토큰을 저장하기 전에 [백업 스크립트](../deploy/postgres-backup.sh)의 `public.oauth_connections` 데이터 제외를 먼저 서버에 반영한다. `0008_gmail_watch`는 `public.oauth_connections`에 Gmail 주소의 HMAC과 마지막으로 읽은 위치를 넣을 빈 열 두 개를 더한다. 이전 버전의 서버도 그대로 동작한다. 내리면 다음 신호 신청 때 다시 채우지만 그 사이에 온 메일은 읽지 않는다. `0009_mail_notices`는 새 메일로 알린 내용의 암호문을 담을 `public.proactivity_mail_notices`를 만들고, `hearts_runtime` 역할이 있으면 읽기와 쓰기 권한을 준다. 이전 버전의 서버도 그대로 동작한다. 이 표가 없으면 Gmail 연결을 켠 새 서버는 배포 전 검사를 통과하지 못하므로 먼저 적용한다. 내리면 저장한 알림이 모두 지워진다.

### 공용 서버에 예약 문의를 반영하는 순서

1. 기존 개발자 키 DB와 같은 DB에 [실행 계정과 스키마](../docs/development.md#실행-상태-저장)를 준비한다. [백업 스크립트](../deploy/postgres-backup.sh)의 `runtime` 제외와 `public.proactivity_*` 데이터 제외를 먼저 반영한다. 해제한 기기, 과거 승인과 알림을 복원하지 않는다. 표 정의와 권한은 백업한다.
2. `SELECT version_num FROM alembic_version`으로 현재 버전을 확인한다. `0001_developer_keys`라면 `uv run --locked alembic upgrade 0001_developer_keys:head --sql`로 증분 SQL을 생성한다. 이미 다른 리비전을 적용했다면 시작 버전을 해당 값으로 바꾼다. 빈 DB에서만 `uv run --locked alembic upgrade head --sql`을 쓴다.
3. 관리자가 SQL을 검토하고 해당 DB에서 `psql -X -v ON_ERROR_STOP=1`로 적용한다. 일반 실행 계정에는 마이그레이션 권한을 주지 않는다. `0004`와 `0005`는 기존 `hearts_runtime` 역할이 있을 때 아래 권한을 준다. 나중에 계정을 만든 경우 관리자가 별도로 적용한다.

```sql
GRANT USAGE ON SCHEMA public TO hearts_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON
  public.proactivity_devices, public.proactivity_proposals, public.proactivity_pushes,
  public.proactivity_receipts, public.proactivity_device_acceptance,
  public.proactivity_device_claims TO hearts_runtime;
```

4. 새 API 이미지의 [배포 전 검사](../app/deploy_check.py)에서 `booking_database` 통과를 확인한다. [KAT와 기기 설정](../docs/kat-calls.md#예약-제안에서-가능한-시간만-문의하기)을 적용하고 개인 키로 `GET /api/config`와 `GET /api/proposals`를 확인한다.

애플리케이션을 이전 버전으로 돌릴 때는 DB를 유지한다. `0005`를 내리면 전송 중인 시도 기록이 사라진다. 전송기를 먼저 멈추고 30초 이상 기다려 미확인 전송의 재시도 기한이 지난 뒤에만 내린다. 접수 여부를 확인하지 못한 알림은 중복될 수 있다. `0004`를 내리면 토큰 없는 등록과 접수·재검토·기기별 이력이 삭제된다. `0003`을 내리면 제안 간 관계와 보류 기록이 사라지고 `0002`를 내리면 기기·제안·푸시 기록이 삭제된다.

### 공개 가입 계정의 키 삭제

`0007_social_key_erasure`는 키와 Runtime이 같은 DB를 사용할 때 적용한다. `alembic upgrade 0006_oauth_connections:head --sql`을 검토해 관리자 권한으로 실행한다. 기존 행은 변경하지 않는다. 함수의 실행 권한은 PUBLIC에서 회수하며 키 저장소에 대한 일반 삭제 권한을 주지 않는다. 나중에 실행 역할을 만들면 `GRANT EXECUTE ON FUNCTION public.erase_iris_keys(text,text) TO hearts_runtime`을 적용한다. Runtime의 신고 전용 표는 다른 Runtime 저장소와 함께 서버 시작 때 생성된다.
