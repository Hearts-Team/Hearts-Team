# 공용 개발 서버 API 키

브라우저는 기존 Nginx Basic 인증으로 Playground를 사용한다. 개발자는 Postman,
로컬 스크립트 등에서 발급받은 키를 `X-API-Key` 헤더로 보낸다. IP 접근 제한은 동일하다.
개발자 키는 개인별로 전달하고 앱 소스, 배포 바이너리, URL, 공유 문서에 넣지 않는다.

| 경로 | 필요한 인증 |
| --- | --- |
| `GET /health` | 없음 |
| `/`, `/config`, `/runs`와 하위 경로 | 기존 Playground Basic 인증 |
| `/developer/keys`와 하위 경로 | 지정한 Nginx 관리자 계정만 허용 |
| `/api/config`, `/api/runs`와 하위 경로 | 개인별 API 키 |

## 호출 예시

Postman에서는 Authorization의 API Key 유형에 이름 `X-API-Key`를 지정하고 Header에 추가한다.
다음 Bash 예시는 키를 화면이나 명령 기록에 남기지 않고 Mock 요청을 보낸다.

```bash
base=https://192.0.2.10  # 공용 서버 주소로 교체
read -rsp '개발자 키 입력 ' key
printf '\n'
printf 'X-API-Key: %s\n' "$key" | curl -sS --fail-with-body -H @- \
  -H 'Content-Type: application/json' \
  -d '{"message":"월요일 일정 알려줘","mode":"mock"}' "$base/api/runs"
unset key
```

[기존 실행 API](interfaces.md#playground-실행-api)와 요청·응답 형식은 동일하다.
202 응답의 `run_id`로 조회, 이벤트 구독, 취소할 때도 매 요청에 키를 넣는다.
SSE는 헤더를 보낼 수 있는 클라이언트로 구독한다. 브라우저의 기본 EventSource에 키를 쿼리로 붙이지 않는다.
API 클라이언트는 Origin을 생략할 수 있으며, 전송한다면 서버와 같은 HTTPS Origin이어야 한다.
`mode`를 생략하면 기본값인 `bedrock`으로 실행한다. 서버에 Bedrock 설정이 필요하며 추론 비용이 발생할 수 있다. AWS 호출 없이 테스트하려면 예시처럼 `"mode": "mock"`을 명시한다.

- 키 누락, 오류, 만료, 폐기는 401이다. 프록시 또는 Origin 검증 실패는 403이다.
- 다른 개발자나 Playground에서 시작한 실행은 404다. 같은 개발자 식별자로 발급한 키는 API 기록을 공유한다.
- 모든 실행은 기존 프로세스의 동시 실행 한도와 보관 정책을 공유한다. DB에는 실행 원문을 저장하지 않는다.
- DB 오류는 503으로 응답한다. Playground와 상태 확인에는 키 DB가 필요하지 않다.

## 서버에 처음 적용할 때

공용 모드와 HTTPS 프록시를 먼저 구성한다. 관리자 계정과 DB 설정을 넣기 전까지는 웹 관리가 꺼져 있다.
키 기능을 켜기 위해 서버의 DB 관리자 비밀번호를 API에 전달하지 않는다.

1. 첫 설치 시 로컬 저장소 루트에서 `uv run alembic upgrade 0001_developer_keys --sql`로
   SQL을 생성한다. EC2의 `/opt/hearts`에서 `sudo docker compose --profile db exec -T db psql -v ON_ERROR_STOP=1 -U agent -d agent`
   에 해당 SQL을 표준 입력으로 전달한다. 이미 Alembic을 적용한 DB는 [마이그레이션 안내](../migrations/README.md)를 따른다.
2. EC2에서 `sudo docker compose --profile db exec db psql -U agent -d agent`로 접속해 전용 역할을 만든다.
   비밀번호는 별도로 생성한 URL 안전 난수로 설정한다. 관리자 계정과 다른 값을 사용한다.

```sql
CREATE ROLE hearts_keys LOGIN;
\password hearts_keys
GRANT USAGE ON SCHEMA public TO hearts_keys;
GRANT SELECT, INSERT, UPDATE (last_used_at, revoked_at) ON developer_keys TO hearts_keys;
```

3. 서버의 `/opt/hearts/.env`에 다음 값을 추가한다. 아래 두 값은 예시다.
   실제 URL은 서버에만 보관한다. 관리자를 비워 두면 이미 등록된 키로 API만 사용할 수 있다.

```dotenv
DEVELOPER_KEYS_DATABASE_URL=postgresql+psycopg://hearts_keys:<전용비밀번호>@db/agent
DEVELOPER_KEYS_ADMIN=<개인별 Basic 계정 중 관리자 한 명의 아이디>
```

4. 새 Compose 및 API 이미지로 [개발 서버를 배포](development.md#개발-서버-배포)한다.
   [Nginx 예시](../deploy/playground.nginx.conf.example)의 허용 경로와 프록시 헤더 설정을 반영한다.
   현재 서버의 IP, 인증서, Basic 인증 파일, 내부 프록시 키 경로는 유지한다.
   `sudo nginx -t && sudo systemctl reload nginx` 후 웹 미인증 401과 API 키 누락 401을 각각 확인한다.
   Nginx는 API 경로에서 클라이언트가 보낸 사용자 헤더를 지우고 서버 전용 프록시 키를 덮어쓴다.
   기존 Nginx 설정만으로는 새 경로에 접근할 수 없다.

## 관리자가 발급하고 회수하는 방법

- **일괄 준비** — 로컬에서 `uv run python -m deploy.issue_keys ../private-keys dev01 dev02`를 실행한다.
  기존 폴더와 Git 저장소 내부 경로는 거부한다. 소유자 전용 새 폴더에 개인별 `*.hearts-key`와
  해시만 포함한 `register.hearts-keys.sql`을 만든다. 서버에는 등록 SQL만 1단계의 psql 명령으로 적용한다.
  같은 SQL의 재실행은 이미 등록된 키를 연장하거나 재활성화하지 않는다.
  새 파일을 다시 생성하면 별개의 키가 추가되므로 기존 키는 명시적으로 폐기한다.
- **개별 관리** — 관리자는 Playground의 **실행 설정 → 팀 API 키**에서 개발자 식별자를 입력해 발급한다.
  식별자는 개인마다 고유하게 정하고 재사용하지 않는다. 같은 사람의 키를 교체할 때만 같은 이름을 사용한다.
  최초 응답에서만 원문을 볼 수 있다. 목록에는 발급일, 마지막 인증 시각, 만료일, 폐기 상태가 표시된다.
  웹에서 한 개발자에게 동시에 활성 키를 5개까지 발급할 수 있다.
- **전달** — 각자에게 본인의 키만 개별 전달하고 원문 파일은 안전하게 보관하거나 전달 후 제거한다.
  일반 팀원은 관리자 화면과 발급·폐기 API에 접근할 수 없다. 운영자가 생성한 SQL과 키 파일은 Git에서 제외한다.
- **회수** — 유효 기간은 등록일부터 30일이다. 퇴사·유출 시 관리자 화면에서 해당 키를 폐기한다.
  Basic 계정을 제거해도 API 키는 별도로 폐기해야 한다. 폐기는 새 요청부터 적용되며 이미 시작된 실행과 SSE 연결은 자동 중단되지 않는다.
  DB에는 키 원문 대신 난수 키의 SHA-256 해시를 저장한다. 원문을 잃어버렸다면 폐기하고 새로 발급한다.
