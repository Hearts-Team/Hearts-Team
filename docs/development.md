# 개발 시작하기

## 브랜치

저장소를 복제한 뒤 최신 dev에서 담당 작업을 시작합니다. 예시는 실행 엔진 작업입니다.

```bash
git clone https://github.com/Hearts-Team/Hearts-Team.git
cd Hearts-Team
git switch dev
git pull --ff-only
git switch -c feature/runtime
```

각 담당자는 `feature/interaction`, `feature/integration`, `feature/memory`, `feature/proactivity`, `feature/runtime` 중 자기 영역에 맞는 이름을 사용합니다. 작업 브랜치에서 dev로 PR을 열고 통합한 뒤 dev에서 main으로 반영합니다.

## Python으로 실행

Python 3.12 이상과 uv를 사용합니다. CI에서는 Python 3.13으로 검사합니다.

```bash
uv sync --locked
uv run uvicorn app.main:app --reload
```

[API 문서](http://127.0.0.1:8000/docs)에서 상태 확인 요청을 실행할 수 있습니다.
Docker 방식은 [README](../README.md)를 참고하세요. 두 방식 모두 기본 포트는 8000입니다.

## 테스트

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
```

의존성을 추가할 때는 `uv add`를 사용하고 `pyproject.toml`과 `uv.lock`을 함께 반영합니다.

`dev`와 `main`에는 직접 푸시하지 않고 PR을 엽니다. 비공개 저장소에서 GitHub Free 조직은
이 규칙을 강제할 수 없으므로 병합 전에 `check`, `Gitleaks`, `Docker`가 모두 통과했는지 확인합니다.
`Docker`는 이미지를 빌드하고 `/health` 응답과 PostgreSQL의 `SELECT 1`을 따로 확인합니다.
API에서 DB로 연결하는 검사는 아닙니다.
`Gitleaks`는 PR의 각 커밋을 검사하므로 마지막 커밋에서만 키를 삭제해도 검사는 실패합니다.
실제 키를 올렸다면 즉시 폐기하고 재발급한 뒤 PR의 커밋 이력에서도 제거합니다.

## 선택 사항인 PostgreSQL

현재 상태 확인 API에는 DB가 필요하지 않습니다. 로컬 DB가 필요한 경우에만 다음 절차로 시작합니다.

1. .env 파일이 없으면 .env.example을 .env로 복사하고 POSTGRES_PASSWORD에 로컬 전용 비밀번호를 입력합니다.
2. `docker compose --profile db up -d db`로 PostgreSQL을 실행합니다.
3. `docker compose --profile db ps`로 상태를 확인합니다. 기본 주소는 127.0.0.1:5433, 사용자와 DB 이름은 모두 agent입니다.
4. `docker compose --profile db down`으로 종료합니다. 데이터는 볼륨에 남습니다.

.env 파일과 실계정 인증 정보는 Git에 추가하지 않습니다.

## 개발 서버 배포

`dev`에 푸시하면 Docker 검사에서 같은 커밋의 API 이미지와 `docker-compose.yml`로
배포 스크립트를 실행합니다. 세 검사가 통과하면 이미지를 서울 리전의 비공개 ECR에 올리고
이미지 다이제스트, Compose 원본(Base64), 파일의 SHA-256을 SSM `HeartsDevDeploy`에 전달합니다.
Compose만 바뀌어도 이 절차를 거치며 SSM 문서를 매번 수정할 필요는 없습니다.
`main`과 PR은 배포하지 않습니다. 최신 `dev`를 다시 배포하려면 Actions에서
`Backend CI` → `Run workflow` → `dev`를 선택합니다.

EC2에서 파일 해시와 Compose 구성, API 이미지 일치 여부를 확인하고 `/opt/hearts/docker-compose.yml`을 교체합니다.
환경 변수는 서버의 `/opt/hearts/.env`에서 읽습니다. 이 파일과 Nginx 설정은 배포 대상에서 제외합니다.
Compose 원본은 Actions 아티팩트와 SSM 명령에 남습니다. 비밀값은 변수로 참조하고,
호스트에 영향을 주는 볼륨 마운트, 포트, 실행 권한 변경은 머지 전에 검토합니다.
API 기동이나 상태 확인에 실패하면 이전 Compose 파일과 이미지로 복구를 시도하고 배포는 실패로 표시합니다.
PostgreSQL은 교체하지 않습니다. 볼륨은 같은 서버에서 유지되지만 백업이 아니므로
서버를 교체하거나 삭제하기 전에 데이터를 따로 보존합니다. 서버에서 `down --volumes`를 실행하지 않습니다.

### 기존 서버 전환

기존 문서가 `Digest`만 받는 서버는 첫 배포 전에 한 번 변경 세트를 만듭니다.
기존 VPC, 서브넷, OIDC 설정은 유지합니다. 배포가 진행 중일 때는 전환하지 않습니다.

```bash
aws cloudformation deploy --region ap-northeast-2 --stack-name hearts-dev \
  --template-file deploy/dev.yml --capabilities CAPABILITY_IAM --no-execute-changeset \
  --parameter-overrides RolloutScript="$(cat deploy/rollout.sh)"
```

CloudFormation에서 `DeployCommand`의 문서 내용 변경을 확인합니다. 이 문서를 참조하는
`DeployRole`이 함께 표시되면 참조 외에 권한이 추가되거나 역할이 교체되는지 확인합니다.
예상 밖의 변경이 있으면 실행을 보류합니다. EC2 교체가 표시되면 `UbuntuImage`가 기존 AMI와 같은지 확인합니다.
PR 검사를 통과하고 `dev` 배포가 끝난 뒤, 머지 직전에 변경 세트를 실행하고 `UPDATE_COMPLETE`를 확인합니다.
아래 명령으로 기본 문서에 `Digest`, `ComposeBase64`, `ComposeSha256`이 모두 있는지 확인한 뒤
새 워크플로를 `dev`에서 실행합니다. 기존 워크플로와 새 문서는 입력이 달라 함께 사용할 수 없습니다.

```bash
aws ssm describe-document --region ap-northeast-2 --name HeartsDevDeploy \
  --document-version '$DEFAULT' --query 'Document.Parameters[].Name'
```

이후 `deploy/rollout.sh`나 `deploy/dev.yml`을 수정하면 변경 세트를 다시 검토합니다.

### 새 서버 생성

인프라 담당자는 서울 리전의 인터넷 연결이 가능한 서브넷과 해당 VPC를 지정합니다.
계정에 GitHub OIDC 공급자가 있으면 `ExistingOidcProviderArn`에 해당 ARN을 지정합니다.

```bash
aws cloudformation deploy --region ap-northeast-2 --stack-name hearts-dev \
  --template-file deploy/dev.yml --capabilities CAPABILITY_IAM --no-execute-changeset \
  --parameter-overrides VpcId="$VPC_ID" SubnetId="$SUBNET_ID" \
    ExistingOidcProviderArn="${OIDC_ARN:-}" \
    RolloutScript="$(cat deploy/rollout.sh)"
```

변경 세트를 검토하고 실행한 뒤 SSM에서 서버의 `cloud-init status --wait` 성공을 확인합니다.
GitHub Actions 저장소 변수에 스택 출력 `InstanceId`를 `DEV_INSTANCE_ID`로,
마지막으로 `DeployRoleArn`을 `AWS_DEPLOY_ROLE_ARN`으로 설정하면 배포가 활성화됩니다.
저장소를 이전하면 먼저 `deploy/dev.yml`의 OIDC `sub` 조건을 새 소유자와 저장소에 맞춥니다.

SSM 포트 전달 권한과 Session Manager 플러그인이 있는 팀원은 아래 터널을 열고
다른 터미널에서 `curl http://127.0.0.1:18000/health`로 확인합니다.

```bash
aws ssm start-session --region ap-northeast-2 --target "$DEV_INSTANCE_ID" \
  --document-name AWS-StartPortForwardingSession \
  --parameters 'portNumber=8000,localPortNumber=18000'
```

## 공용 Playground

현재 구성은 EC2 한 대에서 HTTPS를 처리하는 Nginx와 Docker API 한 프로세스를 사용합니다.
팀원은 `https://<공인 IPv4>`에서 개인 API 키로 로그인합니다. 로컬용 `app.playground:app`은 그대로 유지합니다.

```text
팀원 브라우저 → HTTPS 443 → Nginx → 127.0.0.1:8000 → FastAPI 키 검증 및 세션 발급
```

### 서버 설정

1. [Nginx 예시](../deploy/playground.nginx.conf.example)의 문서용 IP와 인증서 경로를 교체합니다.
   서버 IP 인증서와 자동 갱신을 준비합니다. [개발 스택](../deploy/dev.yml)의 `PublicHttpsIngress`는
   모든 IPv4 주소에서 TCP 443 접속을 허용합니다. 적용 전에 관리자 경로의 Basic 인증과
   API 키 검증을 확인하세요. `/health`는 인증 없이 조회할 수 있습니다.
   SSH, HTTP, API 8000과 DB 포트는 외부에 열지 않습니다. 호스트의 API 포트를 바꾸면 `proxy_pass`도 맞춥니다.
2. [Nginx Basic 인증](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) 파일 `/etc/nginx/hearts.htpasswd`에
   관리자 계정을 등록합니다. 일반 팀원에게는 Basic 계정이 필요하지 않습니다. 이름은 영문, 숫자, 점, 밑줄, @, +, - 조합으로 최대 128자입니다.
   파일이 없을 때만 `htpasswd -cB /etc/nginx/hearts.htpasswd dev1`로 만듭니다. 기존 관리자는 그대로 사용할 수 있습니다.
   비밀번호 파일은 Nginx만 읽을 수 있도록 제한합니다. AWS 계정 비밀번호를 사용하지 마세요.
3. 서버에서 `openssl rand -hex 32`로 프록시 키를 한 번 생성합니다. 아래 두 파일의 키 자리에 같은 값을 넣습니다.
   개인 키 로그인에는 [키 DB 설정](developer-api.md#서버에-처음-적용할-때)이 필요합니다. 기존 `/opt/hearts/.env`의 DB 설정은 보존하고 두 파일 모두 root만 읽을 수 있게 관리합니다.
   실제 키를 저장소, 브라우저, 공유 문서에 넣지 않습니다.

```dotenv
# /opt/hearts/.env
PLAYGROUND_MODE=shared
PLAYGROUND_HOST=192.0.2.10
PLAYGROUND_PROXY_KEY=<생성한 소문자 64자리 hex 값>
```

```nginx
# /etc/nginx/hearts-proxy-key.conf
proxy_set_header X-Hearts-Proxy-Key "<동일한 키>";
```

4. `nginx -t`로 설정을 검사합니다. 프록시는 관리자 경로에서만 Basic 사용자 이름을 전달합니다. 팀원 경로에서는 사용자 헤더를 제거하고 세션 쿠키를 전달합니다.
   앱은 지정한 Host와 프록시 정보, POST의 Origin을 검사합니다. SSE는 프록시 버퍼링을 끕니다.
5. [기존 서버 전환](#기존-서버-전환)을 마친 뒤 `dev`를 배포하고 Nginx 설정을 적용합니다.
   서버의 `.env`만 바꿨을 때도 Actions에서 최신 `dev`를 다시 배포해 변경한 환경 변수를 적용합니다.
   `GET /health`는 기존 Docker 상태 검사를 위해 앱 내부에서 인증을 생략합니다. 프록시를 통과하지 않은 Playground 요청은 403입니다.

### Swagger 자동 갱신

공용 개발 서버의 `/docs`에서 **Authorize**에 개인 키를 입력합니다. 문서 조회에는 키가 필요 없습니다.
Nginx는 기존 Swagger UI 정적 파일을 제공하고 `/openapi.json` 요청을 API 컨테이너의
`/_hearts/openapi.json`으로 전달합니다. 프록시 설정은 [Nginx 예시](../deploy/playground.nginx.conf.example)를 따릅니다.
구버전 이미지로 복귀하면 기존 정적 명세를 제공하며 응답에 `X-Hearts-Schema: legacy`가 표시됩니다.

공용 앱은 시작할 때 개발자 키로 보호하는 `/api` 라우터에서만 명세를 생성합니다.
요청·응답 모델과 경로를 수정하면 다음 배포부터 반영됩니다. 새 URL을 추가할 때는
Nginx의 외부 호출 허용 목록도 함께 검토하세요. 관리자 경로는 공개 명세에 포함하지 않습니다.

GitHub Actions 저장소 변수 `DEV_PUBLIC_HOST`에는 인증서와 일치하는 공인 IPv4만 지정합니다.
Docker 작업이 빌드한 이미지에서 명세를 읽고, Deploy dev 작업은 SSM 배포 후 `/docs`와
`/openapi.json`을 확인합니다. 키 순서를 정렬한 JSON의 SHA-256이 다르면 작업이 실패합니다.
배포 후 비교 실패는 자동 롤백을 실행하지 않습니다. 이때는 Nginx 경로와 구버전 응답 헤더를 확인하세요.

### 개발자별 API 키

[개발자 API 설정](developer-api.md)에 따라 키를 등록합니다. 기존 키를 그대로 사용하며 DB 변경은 필요 없습니다.
이미 운영 중인 서버에서는 새 API를 먼저 배포하고 [Nginx 예시](../deploy/playground.nginx.conf.example)를 반영하세요.
Nginx는 CI/CD 배포 대상에서 제외되어 있습니다. 기존 설정으로는 브라우저에 Basic 로그인 창이 계속 표시됩니다.
앱과 Postman은 기존대로 `/api`에 키를 전달합니다.

### 기존 공용 서버에서 Bedrock 활성화

서울 리전의 팀 프로젝트 ID를 로컬 `.env`에 `BEDROCK_PROJECT_ID=proj_...` 형식으로 저장합니다.
저장소 루트에서 아래 명령을 실행하면 기존 스택 파라미터를 유지하고 변경 세트만 생성합니다.

```bash
(
  set -eu
  project_id=$(sed -nE 's/^BEDROCK_PROJECT_ID=(proj_[A-Za-z0-9_-]+)$/\1/p' .env)
  test -n "$project_id" || { echo 'Check BEDROCK_PROJECT_ID in .env' >&2; exit 1; }
  aws cloudformation deploy --profile hearts --region ap-northeast-2 --stack-name hearts-dev \
    --template-file deploy/dev.yml --capabilities CAPABILITY_IAM --no-execute-changeset \
    --parameter-overrides BedrockProjectId="$project_id"
)
```

- `HostRole`에 지정한 프로젝트와 [Ergo 글로벌 추론 프로필](https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html)용 `bedrock:InvokeModel` 권한이 추가됩니다. 글로벌 추론은 해외에서 처리될 수 있습니다.
- `DevHost`는 IMDSv2를 유지하고 [컨테이너용 응답 홉 제한](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instancedata-data-retrieval.html)을 2로 조정합니다. 같은 EC2에서 메타데이터에 접근할 수 있는 다른 컨테이너도 호스트 역할을 사용할 수 있습니다.
- 실행 전에 변경 세트에서 `DevHost`의 변경이 `MetadataOptions`에 한정되는지 확인합니다. AMI 변경이나 인스턴스 교체가 보이면 실행을 보류합니다.
- `UPDATE_COMPLETE` 이후 EC2의 `/opt/hearts/.env`에 같은 `BEDROCK_PROJECT_ID`를 지정하고 최신 `dev`를 다시 배포합니다. CloudFormation은 서버의 환경 파일을 수정하지 않습니다. 개인 AWS 키나 프로필은 전달하지 않습니다.
- `BedrockProjectId`를 빈 값으로 지정하면 이 템플릿의 Bedrock 권한이 제거되고 홉 제한이 1로 복원됩니다. 새 스택의 기본값도 빈 값입니다.

### 운영 범위

- 서버 모드 기본값은 `off`입니다. `shared`에서 IP나 키 형식이 잘못되면 기동을 중단합니다.
  끌 때는 `PLAYGROUND_MODE=off`로 변경하고 API 컨테이너를 재생성합니다.
- Playground의 기본 선택은 Bedrock입니다. `BEDROCK_PROJECT_ID`를 비워 두었다면 화면에서 Mock을 선택해 확인합니다.
- 프로세스가 사용자별 Scope와 실행 이력을 메모리에 보관합니다. 워커 1개로 실행하세요. 재시작하면 이력과 웹 세션이 사라집니다.
  팀원이 같은 계정을 공유하면 실행 권한도 공유됩니다. 서버 전체 동시 실행 한도는 4개이며 비용 상한은 없습니다.

### 공용 브라우저 배포

공용 실행 경로는 `/runs`입니다. 개인 테스트 API `/preview/tasks`와 별개입니다. `PLAYGROUND_MODE=shared`와 Bedrock이 설정된 dev 서버에 배포할 때 같은 이미지 다이제스트로 API와 브라우저 워커를 실행합니다. 기존 워커가 없는 Compose도 배포할 수 있습니다.

- 처음에는 위의 기존 서버 전환 절차로 `deploy/dev.yml`과 `RolloutScript`를 함께 갱신합니다. 기존 문서와 매개변수 이름은 동일합니다. 이후에는 dev 머지 시 CI가 이미지와 Compose를 검증하고 자동 배포합니다. PR에서는 서버를 변경하지 않습니다.
- 새 브라우저 포함 이미지를 내려받기 전에 containerd 파일시스템에 2,200MiB 이상이 있는지 확인합니다. 이는 초기 배포를 위한 보수적인 기준이며 Docker가 실제로 사용하는 용량은 캐시와 레이어 공유에 따라 달라집니다. 여유가 부족하면 기존 컨테이너를 유지하고 배포가 실패합니다. 서버에서 이미지나 볼륨을 자동 삭제하지 않습니다.
- 워커는 별도 포트를 열지 않습니다. API가 제공하는 Unix 소켓에 공개 HTTPS 트래픽만 전달합니다. CI는 샌드박스에서 Chromium을 실행하고 화면을 캡처합니다. 배포 시 워커와 API 상태를 확인하고 실패하면 이전 Compose와 이미지로 복귀를 시도합니다.
- 배포 후 Bedrock 모드에서 실행 설정의 `browser_use`와 웹 조회 예시를 확인합니다. 브라우저가 없어도 로컬 기본 모드와 Mock은 동작합니다.
- 요청당 상위 모델 10회, 전체 도구 10회입니다. 최종 답변을 위한 모델 호출이 남아 있어야 도구를 실행합니다. 웹 도구 1회당 행동 10단계, 내부 모델 판단 7회, 대기 포함 120초입니다. 워커는 한 번에 세션 하나를 처리합니다. 한도는 `app/core/config.py`에서 관리합니다.
