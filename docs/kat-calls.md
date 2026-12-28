# Hearts 전화 대행

KAT Cloud 발신 에이전트가 한국어 여성 음성으로 통화한다. 모델은 Gemini 4 Live이고 통화는 최대 180초다. 녹음, 받아쓰기, 자동 재발신은 끈다. KAT가 첫마디에 프로젝트 이름과 AI임을 알리므로 콘솔 프로젝트 이름도 확인한다.

## 설정과 발신

1. 프로젝트의 `.env`에 `KAT_API_KEY`만 넣는다. 키는 목록 조회, 에이전트 생성, 발신, 조회, 종료 권한이 필요하다. 키를 비우면 전화 API와 버튼이 비활성화된다.
2. 프로젝트 루트에서 아래 명령으로 실행한다. 별도 작업 폴더에서 기존 저장소의 설정을 쓰려면 `--env-file`에 그 파일의 경로를 지정한다.
3. [Playground](http://127.0.0.1:8017/)에서 **전화 준비**를 누른다. 받는 전화번호와 부탁할 일을 입력하고 **초안 만들기**을 누른다. 미리 써 둔 메시지는 통화 목적에 채워진다. 여기까지는 대화 모델이나 KAT를 호출하지 않는다.
4. 번호를 확인하고 필요하면 목적, 조건, 제한을 수정한다. **전화 걸기**를 누르면 최초로 KAT에 접속한다. 실제 통화료가 발생할 수 있다. 거절하거나 5분이 지나면 이 승인안으로 전화할 수 없다. 브라우저를 닫아도 발신은 취소되지 않는다. 끊기 버튼으로 종료를 요청하고 종료 상태를 확인한다.

```bash
uv run --locked --env-file .env uvicorn app.playground:app --host 127.0.0.1 --port 8017 --no-proxy-headers
```

첫 승인 시 키에 연결된 프로젝트와 기본 발신 채널을 조회하고 전용 에이전트를 생성한다. 설정이 같으면 재사용하고, 기존 에이전트를 수정하지 않는다. 프롬프트, 결과 수신 주소 또는 인증값 변경 시 새 에이전트를 만든다. 이전 버전은 KAT 콘솔에서 관리한다. KAT 프로젝트의 에이전트 한도는 20개다.

## Hearts 호출 흐름

- 전화 후 웹 조회까지 요청하려면 OpenAI 또는 Bedrock 모드에서 두 작업을 한 메시지로 보낸다. `make_phone_call`을 요청하면 Playground에 전화 초안이 표시되고 [같은 실행](interfaces.md#선택-기능--kat-전화-대행)이 승인을 기다린다. 실행당 한 번만 발신할 수 있다. 입력한 번호와 메시지, 통화 결과 요약은 선택한 대화 모델에 전달될 수 있다.
- **전화 준비** 버튼이나 `POST /phone-calls`로 직접 만든 승인안은 독립된 전화 요청으로 처리한다. `phone_number`와 `objective`는 필수이고 `conditions`, `restrictions`는 선택이다. 010, 070, 02와 국내 지역번호를 지원한다. 0507, 15XX, 해외 번호나 빈 번호는 거절한다. 서버는 공백과 하이픈 등을 제거하고 +82를 0으로 바꾼 번호를 승인안에 저장한다. 번호를 바꾸려면 취소하고 새 승인안을 만든다.
- 수동 전화는 `POST /phone-calls/{id}/decision`에 `{"approve":true}` 또는 `{"approve":false}`를 보낸다. 서버가 보관한 요청을 한 번만 처리한다. 발신에는 승인안 ID를 중복 방지 키로 사용한다. 응답 유실 시 새로 걸지 말고 KAT 세션을 먼저 확인한다.
- `GET /phone-calls/{id}`로 상태와 업무 결과를 조회한다. `POST /phone-calls/{id}/end`로 강제 종료를 요청한다. `finished`가 참이면 조회를 멈춘다. `COMPLETED`는 전화가 끝났다는 의미다. `result`가 없으면 예약 여부 등은 미확인이다.
- Agent Loop에서는 `POST /runs/{run_id}/decision`에 `approval_id`와 `approve`를 보낸다. 채팅 초안은 30분, 수동 초안은 5분 동안 유효하다.
- 두 경로 모두 **전화 걸기**를 누를 때 `edits`에 수정한 `objective`, `conditions`, `restrictions`를 함께 보낼 수 있다. 번호를 바꾸거나 취소할 때 수정값을 보내면 422를 반환한다. 생략한 값은 유지한다.
- Agent Loop는 승인 후 서버에서 최대 5분간 발신 준비와 통화 종료를 기다린다. 결과 수신을 설정했으면 `COMPLETED` 뒤에도 최대 5초간 같은 통화의 결과를 기다린다. 시간 초과나 결과 누락 시 모델에 `outcome: unknown`을 전달한다. 자동 재발신은 하지 않는다. 통화를 기다리는 동안에는 동시 실행 한도 8건에 포함되고, 승인을 기다리는 동안에는 포함되지 않는다.
- 공용 개발 API에는 `/api` 경로와 Hearts 개인 키를 사용한다. 승인 및 조회는 요청과 동일한 사용자 범위에서만 가능하다. 서버 설정은 그 서버의 인증된 사용자들에게 공통 적용된다. 단일 프로세스에서 최대 100건을 관리한다. [실행 상태 저장](development.md#실행-상태-저장)을 설정하면 재시작 후에도 승인 대기와 통화 결과 확인을 이어 간다. 발신 응답을 저장하기 전에 서버가 종료되면 다시 걸지 않고 결과 미확인으로 처리하므로 KAT 콘솔에서 확인한다. 설정하지 않으면 재시작 시 기록이 사라진다.

## 선택 사항 · 녹음 없이 업무 결과 받기

KAT_API_KEY만 있으면 통화 상태, 종료 사유를 조회할 수 있다. 예약 결과나 문의 답변도 받으려면 서버가 외부에서 접근 가능한 HTTPS 주소를 제공해야 한다.

- `KAT_RESULT_URL`에 외부에서 접근 가능하고 인증서가 유효한 서버의 `https://…/kat/result`를 넣고, `KAT_RESULT_SECRET`에 별도 난수(예: `openssl rand -hex 32`)를 넣는다. 로컬 테스트 시에는 해당 POST 경로만 프록시한다. 전체 로컬 Playground를 공개하지 않는다.
- 설정 후 서버를 다시 시작한다. 최초 승인 때 KAT의 HTTP 도구로 `report_result`를 등록한다. 비밀값은 해당 도구의 Bearer 인증에만 쓴다. KAT API 키 또는 Hearts 인증 키를 재사용하지 않는다. 별도의 웹훅 등록은 필요 없다.
- 도구가 통화 중 보고한 `outcome`과 `summary`를 승인안·에이전트·통화 기록 ID와 대조해 돌려준다. 상대가 먼저 끊거나 보고가 없으면 결과를 추정하지 않는다. 업무 결과는 AI가 보고한 내용이므로 외부 예약 시스템에서 독립 검증된 값은 아니다.

### 결과 저장과 재전송

`POST /kat/result`는 통화별로 상태 조회와 결과 저장을 순서대로 처리한다. 저장소에 결과가 남은 것을 확인한 뒤 조회 화면과 대기 중인 Agent에 공개한다.

| 응답 | 처리 방법 |
| --- | --- |
| `200` | 처음 저장했거나 같은 통화에 동일한 결과가 이미 저장돼 있다. 중복 보고로 실행이 다시 시작되거나 보관 기한이 연장되지 않는다. |
| `503` 또는 응답 유실 | 같은 작업 ID, 통화 기록 ID, 멱등 키와 내용으로 결과만 다시 보낸다. 저장 응답이 끊긴 경우 서버가 저장소에서 먼저 확인한다. |
| `409` | 이미 받은 결과와 내용이 다르다. 처음 저장한 결과를 유지한다. |
| `404` | 보관 중인 통화가 없거나 에이전트·통화 기록 ID가 일치하지 않는다. |

PostgreSQL을 사용하면 서버 재시작 후 저장된 결과로 같은 실행을 이어 간다. 저장 전에 중단됐다면 결과를 다시 받아야 한다. 종료 상태가 먼저 도착한 경우 위의 5초 대기 시간이 지나면 업무 결과를 미확인으로 처리한다. 뒤늦은 보고로 이미 끝난 실행을 다시 열거나 전화를 다시 걸지 않는다.

[KAT API](https://katcloud.kr/docs/api) · [Gemini 4 Live 설정](https://katcloud.kr/blog/gemini-4-live-ai-phone-agent) · [공식 예약 대행 예제](https://katcloud.kr/use-cases/restaurant-reservation-agent)


## 예약 제안에서 가능한 시간만 문의하기

[공용 API 시연 설정](../app/interaction/booking_demo.py)은 키 소유자 한 명의 기기와 예약 권한이 없는 팀원 한 명을 연결한다. 일반 배포에서는 꺼져 있다. 실제 병원 번호를 사용하지 않는다. 모델 지시문만으로는 통화 중 예약 확정을 막을 수 없다.

### 설정

- 기존 공용 API 키 인증과 KAT 결과 수신을 설정한다. `HEARTS_BOOKING_DEMO_OWNER`는 개발 키의 소유자 이름, `HEARTS_BOOKING_DEMO_NUMBER`는 수신에 동의한 팀원의 시연 번호, `HEARTS_BOOKING_DEMO_DB`는 시연 전용 SQLite 파일의 절대 경로다. 한 프로세스만 실행한다. 실행·통화 복원에는 기존 `RUNTIME_DATABASE_URL`도 필요하다.
- iOS 개발 기기에 보낼 때는 `HEARTS_DEMO_APNS_TEAM_ID`, `HEARTS_DEMO_APNS_KEY_ID`, `HEARTS_DEMO_APNS_TOPIC`(앱 번들 ID), `HEARTS_DEMO_APNS_KEY_FILE`(서버에서 읽을 수 있는 저장소 외부의 서명 키 파일 경로)을 함께 지정한다. 네 값을 모두 비우면 알림을 저장하고 전송하지 않는다. [APNs 개발 환경](https://developer.apple.com/documentation/usernotifications/sending-notification-requests-to-apns)만 사용한다. HTTP 200은 Apple의 접수 상태다.
- Compose에서는 [시연 설정](../deploy/booking-demo.yml)을 기본 파일에 겹쳐 쓴다. 전용 DB 경로는 설정에 들어 있다. 키 파일은 컨테이너 사용자 10001이 읽을 수 있게 준비한다. `docker compose -f docker-compose.yml -f deploy/booking-demo.yml config --quiet`으로 서버 시작 없이 구성을 검사할 수 있다. 기존 프록시를 쓴다면 [Nginx 예시](../deploy/playground.nginx.conf.example)의 `/api/` 허용 목록과 `/kat/result` 경로도 적용한다.

### 서버 동작

1. `PUT /api/devices/{device_id}`로 iOS 토큰을 등록하고 `DELETE`로 해제한다. `POST /api/notifications`는 한 시간 이내의 `치과`, `건강검진` 또는 두 키워드만 받는다. 응답은 202와 `event_id`, `proposal_ids`다. 같은 요청을 보내면 같은 ID를 반환하고 같은 요청 ID에 다른 내용을 보내면 409를 반환한다.
2. 키워드에는 예약 시각이 없어 한국 시간 수신일 기준으로 가상의 내일 오후 3시 치과·팀 회의 또는 내일까지인 검진 기한을 사용한다. `Proposals`가 충돌과 기한을 판단한다. 첫 푸시에는 제안 ID를 담고 `GET /api/proposals/{proposal_id}`로 시연 표시가 있는 문구를 돌려준다. 제안과 발신 마감은 최대 30분이다.
3. `POST /api/proposals/{proposal_id}/check`부터 기존 [예약 승인 API](notification-contracts.md)를 쓴다. 확인과 거절은 발신하지 않는다. `inquire_only` 승인 후 지점·연락처·팀원 번호와 중단·마감을 다시 검사한다. 이름·생년월일 제공, 예약 확정과 일정 변경은 허용하지 않는다.
4. 서버가 같은 `PhoneService`에 승인된 발신, `POST /kat/result`와 복원을 연결한다. 발신 접수 후 `pending`을 반환한다. 통화 종료(`COMPLETED`)와 같은 기록 ID의 보고가 모두 확인돼야 결과를 갱신한다. 응답이 유실돼도 원래 통화만 조회한다. 승인과 결과 푸시는 ID를 사용하며 앱은 인증된 API로 최신 상태를 읽는다. [외부 통신을 대체한 통합 시험](../tests/runtime/test_demo_inquiries.py)

문의 전용 도구는 `operationId`, `outcome`, `alternatives`만 보낸다. 결과는 `ANSWERED`, `ALTERNATIVE`, `DECLINED`, `NEEDS_USER`, `UNKNOWN` 중 하나다. 후보는 시간대를 포함한 ISO 8601 시각을 최대 8개까지 허용한다. 후보가 없으면 빈 배열을 보내며 `ALTERNATIVE`에는 최소 한 개가 필요하다. 확정 보고와 자유 요약은 400으로 거절한다.

도구 응답 유실이나 5xx에는 같은 인자로 결과만 한 번 더 보내도록 요청한다. 실제 재전송은 보장되지 않는다. 이미 저장한 문의 보고와 멱등 키 또는 내용이 다르면 409로 거절한다.

## 공용 개발 서버에 처음 적용할 때

1. 서울 리전 EC2에서 `hearts-dev`를 선택하고 Session Manager 셸에 접속한다. 서버 파일 수정과 Nginx 재로드에 sudo 권한이 필요하다. 포트 전달만 허용된 계정으로는 실행할 수 없다.
2. [설정 스크립트](../deploy/kat-setup.sh) 전체를 셸에 붙여넣는다. 표시된 주소가 앱에서 쓰는 서버와 일치하면 입력 안내에 따라 KAT 키 값만 붙여넣고 Enter를 누른다. 명령줄이나 PR에 키를 적지 않는다.
3. 스크립트는 기존 `/opt/hearts/.env`의 PLAYGROUND_HOST로 결과 주소를 만들고 전용 난수를 생성한다. 기존 환경 파일과 프록시 설정을 백업한 뒤 전화 경로를 추가하고 Nginx를 검사해 재로드한다. KAT 설정이 이미 있거나 대상 서버를 특정하지 못하면 중단한다. 설정이 다르면 [Nginx 예시](../deploy/playground.nginx.conf.example)의 전화 경로를 기존 서버 블록에 직접 반영한다. 기존 IP, 인증서와 인증 설정은 유지한다.
4. [dev 배포](development.md#개발-서버-배포)로 API 컨테이너를 새 설정으로 실행한다. 이미 머지했다면 GitHub Actions에서 Backend CI → Run workflow → dev를 실행한다. 설정 스크립트 자체는 API를 재배포하지 않는다.

### 발신 없이 확인하기

- iOS에서 기존 개인 키로 `GET /api/config`를 호출해 `phone_enabled`가 true인지 확인한다.
- `POST /api/phone-calls`에 `{"phone_number":"01000000000","objective":"연동 확인"}`을 보내 `reporting`이 true인지 확인한다. 이어서 `POST /api/phone-calls/{id}/decision`에 `{"approve":false}`를 보낸다.
- 외부에서 인증 없이 `POST https://<서버 주소>/kat/result`에 빈 JSON을 보내면 401과 `결과 인증 실패`가 나와야 한다. 실제 KAT 인증과 통화 성공은 이 검사만으로 확인되지 않는다.

iOS는 승인 후 같은 개인 키로 `GET /api/phone-calls/{id}`를 조회한다. `finished`가 true일 때 `result.outcome`과 `result.summary`를 표시한다. 예를 들어 `ALTERNATIVE`와 “오후 7시는 만석이고 8시에는 두 명 가능”을 받으면 대안으로 표시한다. 예약이 확정됐다고 표시하지 않는다. `result`가 null이면 업무 결과는 미확인이다.
