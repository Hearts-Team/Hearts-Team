# 개인 브라우저 테스트 서버

팀의 `app.main`, DB와 배포 파이프라인은 그대로 둔다. 별도 API 프로세스를 **한 개** 띄운다. 서버가 소유자를 정하고 업무마다 기존 `AgentRuntime`에 `browser_use(target)` 한 개를 등록한다. 일반 대화는 모델이 직접 처리한다.

```text
iPhone Debug → API Gateway → Lambda 키 검사 → VPC Link → preview API
                                                     ├─ Bedrock + LangGraph
                                                     └─ Unix 소켓 → 격리 Chromium
                                                화면 JPEG ← 단계별 조회
```

## 앱과 통신

개인 빌드는 클라이언트 저장소에서 `sh ios/build-browser-preview.sh`로 만든다. 별도 번들 ID로 빌드만 수행한다. 일반 Debug 빌드의 로그인 화면과 채팅 메뉴에서도 **AWS 브라우저 연결**을 열 수 있다. 입력값은 서울 리전 API Gateway의 10자 API ID, 점, 32바이트를 Base64URL로 인코딩한 패딩 없는 43자 난수다. 키 원문은 앱 소스, 빌드, 로그, CloudFormation 파라미터와 SSM 명령에 넣지 않는다. 서버에는 SHA-256 다이제스트와 만료 시각만 전달한다. 키를 아는 사람은 같은 사용자로 접근할 수 있다.

모든 요청은 `Authorization: Bearer <key>`를 쓴다. 실습 서버의 쿠키, 대화 이력, 일일 질문 답변을 보내지 않는다. 인용을 선택한 경우에만 인용문이 입력에 포함된다.

| 요청 | 동작 |
| --- | --- |
| GET /preview/me | 인증한 사용자의 UUID와 만료 시각을 반환한다. |
| POST /preview/tasks | JSON의 `id`는 UUID, `message`는 1~1,000자다. 202로 상태를 반환한다. 보관 중인 같은 ID와 동일한 내용은 새 작업을 만들지 않는다. |
| GET /preview/tasks/{id}?after=3 | `frame`이 3보다 클 때만 `jpeg`에 새 화면을 Base64로 담는다. |
| DELETE /preview/tasks/{id} | 진행 중인 실행을 중단하고 화면을 버린다. 이미 완료된 상태는 유지한다. |

응답은 `id`, `status`, `progress`, `reply`, `url`, `frame`, `jpeg`로 구성된다. 상태는 running, completed, failed, cancelled 중 하나다. iOS의 기본 조회 간격은 700ms다. 작업은 단일 프로세스 메모리에 보관하고 완료 5분 뒤부터 30초마다 만료분을 지운다. 프로세스를 재시작하면 상태와 중복 방지 기록도 사라진다.

## 실행과 제한

- 서버 전체에서 동시에 한 작업, 한 시간에 40개, 작업당 120초가 기본이다. 상위 모델은 최대 2회 판단하고 브라우저를 한 번 호출할 수 있다. 브라우저는 최대 30단계 조작하고 20회 판단한다. 화면별로 하나의 행동 또는 최대 3개 행동의 계획을 요청한다. 이미 명확한 단일 링크는 코드로 선택한다. 모델 전송 실패나 형식 오류가 발생하면 해당 판단을 자동 재시도하지 않는다.
- 공개 HTTPS의 탐색, 네이버 검색, 링크 이동, 뒤로 가기와 스크롤을 지원한다. 모델은 번호가 붙은 링크를 선택하며 임의의 스크립트를 실행하지 않는다. 브라우저는 외부 GET과 HEAD만 허용한다. 결제, 메시지 발송, 임의 폼 제출과 원격 키보드 입력은 제공하지 않는다. GET만으로도 외부 효과가 있는 사이트가 있을 수 있으므로 공개 조회에만 사용한다.
- [Playwright의 Docker 안내](https://playwright.dev/python/docs/docker)에 따라 별도 사용자로 Chromium 샌드박스를 켠다. 브라우저 컨테이너는 직접 연결할 네트워크가 없다. 컨트롤러의 Unix 소켓 프록시가 공개 IPv4의 443번 포트에만 연결한다. DNS 응답에 비공개 주소가 하나라도 있으면 거절한다. 브라우저에 호스트 IAM 자격 증명이나 Docker 소켓을 전달하지 않는다.
- 기본 배포는 매 요청마다 새 브라우저를 연다. 사용자 계정이 확인된 별도 워커를 개발할 때만 `profiles.py`를 사용한다. 선택 의존성, 서버에서 설정한 단일 `BROWSER_PROFILE_ORIGIN`, 전용 `/profiles` 볼륨과 `/run/secrets/profile-key` 키 파일이 필요하다. 사용자, 비서, 계정, 사이트별로 암호화하고 잠근다. 현재 공개 요청의 account_id는 항상 비어 있다. 실계정 로그인은 제공하지 않는다.
- 모델이 페이지 본문과 최종 URL을 받는다. 인증 정보나 개인 식별자가 포함된 주소와 비공개 링크는 입력하지 않는다.
- 네이버 탐색 중 다음 화면을 읽지 못하면 앞서 읽은 내용까지 반환하지 못할 수 있다. 현재 워커 오류는 같은 HTTPS 주소 확인 문구로 표시된다. 별도 재현에서 Chromium 화면 캡처 실패도 관찰했다.

## 배포와 복구

1. 서울 리전의 별도 CloudFormation 스택에 [edge.yml](edge.yml)을 사용한다. 파라미터는 VPC, VPC Link 서브넷, 호스트 사설 IP와 보안 그룹, 역할 이름, 프로젝트 ID, 테스트 키 다이제스트, UTC 만료 시각이다. 스택이 기존 호스트 역할에 지정 추론 권한을 추가한다. 해당 역할을 공유하는 호스트 프로세스에도 적용된다. 만료 시각 이후에는 이 정책의 허용과 테스트 키가 모두 효력을 잃는다.
2. 먼저 현재 브라우저 모듈과 호환되는 공통 Gateway와 `app/core/browser_gateway.py`가 API 기반 이미지에 포함됐는지 확인한다. 기반 이미지에 해당 코드가 없으면 API 이미지를 먼저 갱신하고 미리보기 이미지를 다시 빌드한다. 서버의 전용 디렉터리에 이 디렉터리의 스크립트와 Dockerfile, browser-requirements.txt를 두고, `code/`에는 `app/interaction/computer_use/` 모듈만 복사한다. `sh build.sh`는 실행 중인 API 이미지 ID를 별도 태그로 참조하고 Linux amd64용 의존성과 Chromium을 추가한다. 호스트에서 x86_64, Python 3.13 기반 API 이미지, Docker, curl, python3가 필요하다.
3. `PREVIEW_HOST`, `PREVIEW_DIGEST`, `PREVIEW_EXPIRES`, `BEDROCK_PROJECT_ID`를 지정하고 `sh start.sh`를 실행한다. 외부 트래픽은 [Lambda 인증](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-lambda-authorizer.html)을 거쳐 [VPC Link](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop-integrations-private.html)로 전달된다. 원격 주소에는 API ID만 사용하고 인증 키는 앱에 별도로 입력한다. 신규 배포에서는 키 없는 요청의 401, 유효한 키로 /preview/me의 200, 일반 질문과 공개 링크 이동을 각각 확인한다.
4. `rollout.sh`는 브라우저 모듈만 교체한다. 기반 이미지가 호환되는 경우에만 새 모듈 전체를 `candidate/`에 넣고 같은 환경 변수로 `sh rollout.sh`를 실행한다. 시작 검사 실패 시 직전 코드를 복원한다. 수동 원복도 원하는 `previous-*`의 사본을 `candidate/`로 준비한 후 같은 명령으로 수행한다.
5. 테스트 종료 시 전용 디렉터리에서 `sh stop.sh`를 실행하고 개인 CloudFormation 스택만 삭제한다. API Gateway, 전용 네트워크 경로, 보안 그룹 추가 규칙, 모델 정책을 확인하고 기존 `/health`와 DB 상태를 재확인한다. 만료 자체는 접속과 모델 권한만 차단한다. 컨테이너, 이미지와 스택은 남는다. 공용 서버에서 전체 정리 명령이나 볼륨 삭제를 실행하지 않는다.

## 로컬 검증

```sh
uv sync --locked --extra browser
uv run --locked --extra browser playwright install chromium --only-shell
HEARTS_CHROMIUM_TESTS=1 uv run --locked --extra browser pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

Chromium 통합 검사는 네트워크를 가상 페이지로 대체한다. AWS 실제 서비스 검사는 별도다. 호스트의 공유 리소스가 빠듯하므로 실행 전후 메모리와 디스크 잔량을 확인한다.

### 2026-12-22 검증 기록

| 확인 항목 | 결과 |
|---|---|
| 팀 기본 의존성 (`dev` 기준 커밋 `9b87d92`) | 60개 통과. 선택 설치가 필요한 Chromium 통합 검사 2개 제외 |
| 브라우저 선택 의존성 및 로컬 Chromium | 62개 통과. 가상 쇼핑몰의 가격 변경, 계정 분리, 중단 후 이전 상태 유지, 프로필 바꿔치기 거절, 링크 별칭 포함 |
| 실서버 인증 | 키 없음 401, 잘못된 키 403, 올바른 키 200 |
| 공개 문서 링크 이동 | Playwright Python 홈페이지에서 Get started를 따라 설치 문서까지 이동. JPEG 2장과 문서 주소 반환 |
| 일반 계산 | 6 × 7에 42 반환. 브라우저 화면 0장 |
| 한글 검색 | 국립중앙박물관 홈페이지 검색. 네이버 화면 1장과 공식 주소 반환 |
| 취소 | 첫 화면을 받은 뒤 DELETE에 200 및 cancelled 반환 |
| 호출 제한 | 초기 연속 요청에서 ThrottlingException 관찰. 제한 응답의 재시도 분기를 테스트하고 최종 배포본의 세 요청이 연속 성공함을 확인 |
| AWS 원복 | 개인 테스트 컨테이너 2개와 전용 스택 리소스 15개 삭제. 임시 모델 권한과 인바운드 규칙 제거 확인. 기존 API와 DB 컨테이너는 교체 없이 정상 상태 유지 |
