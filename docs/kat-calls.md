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

- 전화해 달라고 말하지 않아도, 업체나 기관에 물어보거나 요청해야 끝나는 일이면 대화 모델이 [전화 대행을 제안한다](memory-requirements.md#변형-장면). 번호를 모르면 묻고, 어느 주문이나 예약인지 분명하지 않으면 그것부터 묻는다. 제안을 받아들여도 전화 초안을 승인하기 전에는 발신하지 않는다.
- 전화 후 웹 조회까지 요청하려면 OpenAI 또는 Bedrock 모드에서 두 작업을 한 메시지로 보낸다. `make_phone_call`을 요청하면 Playground에 전화 초안이 표시되고 [같은 실행](interfaces.md#선택-기능--kat-전화-대행)이 승인을 기다린다. 실행당 한 번만 발신할 수 있다. 입력한 번호와 메시지, 통화 결과 요약은 선택한 대화 모델에 전달될 수 있다.
- **전화 준비** 버튼이나 `POST /phone-calls`로 직접 만든 승인안은 독립된 전화 요청으로 처리한다. `phone_number`와 `objective`는 필수이고 `conditions`, `restrictions`는 선택이다. 010, 070, 02와 국내 지역번호를 지원한다. 0507, 15XX, 해외 번호나 빈 번호는 거절한다. 서버는 공백과 하이픈 등을 제거하고 +82를 0으로 바꾼 번호를 승인안에 저장한다. 번호를 바꾸려면 취소하고 새 승인안을 만든다.
- 수동 전화는 `POST /phone-calls/{id}/decision`에 `{"approve":true}` 또는 `{"approve":false}`를 보낸다. 서버가 보관한 요청을 한 번만 처리한다. 발신에는 승인안 ID를 중복 방지 키로 사용한다. 응답 유실 시 새로 걸지 말고 KAT 세션을 먼저 확인한다.
- `GET /phone-calls/{id}`로 상태와 업무 결과를 조회한다. `POST /phone-calls/{id}/end`로 강제 종료를 요청한다. `finished`가 참이면 조회를 멈춘다. `COMPLETED`는 전화가 끝났다는 의미다. `result`가 없으면 예약 여부 등은 미확인이다.
- 일반 전화는 통화 중에 보고가 먼저 와도 `result`를 비워 둔다. 같은 작업과 통화 기록의 보고를 받고 오류 없이 `COMPLETED`로 끝났을 때만 보고 내용을 표시한다. 보고가 있는데 통화가 실패하거나 취소되면 `result.outcome`은 `UNKNOWN`이고 요약 대신 중복 요청 주의 안내를 표시한다. 이 경우 실제 처리 여부를 먼저 확인한다.
- Agent Loop에서는 `POST /runs/{run_id}/decision`에 `approval_id`와 `approve`를 보낸다. 채팅 초안은 30분, 수동 초안은 5분 동안 유효하다.
- 두 경로 모두 **전화 걸기**를 누를 때 `edits`에 수정한 `objective`, `conditions`, `restrictions`를 함께 보낼 수 있다. 번호를 바꾸거나 취소할 때 수정값을 보내면 422를 반환한다. 생략한 값은 유지한다.
- 발신 접수 뒤 `FAILED`나 `CANCELED`로 끝난 통화는 끊기기 전에 상대가 요청을 처리했을 수도 있다. 보고가 없으면 `result`는 비워 두고 `error`에 처리 여부를 모른다고 표시한다. 예약이 바뀌었는지, 그대로인지 단정하지 말고 다시 요청하기 전에 확인한다.
- Agent Loop는 승인 후 최대 5분간 발신 준비와 통화 종료를 기다린다. 결과 수신을 설정했으면 `COMPLETED` 뒤에도 최대 5초간 같은 통화의 결과를 기다린다. 시간 초과나 정상 종료 후 결과 누락, 발신 접수 뒤의 실패·취소는 [업무 결과 미확인](interfaces.md#도구-실행과-업무-결과)으로 모델에 전달한다. 자동 재발신은 하지 않는다. 통화를 기다리는 동안에는 동시 실행 한도 8건에 포함되고, 승인을 기다리는 동안에는 포함되지 않는다.
- 하루 발신 한도: 사용자마다 하루(한국 시간) 10통, 서버 전체 하루 100통이다. `HEARTS_KAT_DAILY_CALLS`, `HEARTS_KAT_DAILY_CALLS_TOTAL`로 바꾸고 0이면 발신하지 않는다. 수동 전화, Agent Loop 전화, 예약 시간 문의 모두 KAT 접속 직전에 센다. 한도를 넘으면 승인은 소진되고 KAT에 접속하지 않으며 `error`에 사유를 적는다. 예약 문의는 `not_sent`와 사유 `denied`로 끝난다. 발신 준비 중 KAT 오류로 실패해도 한 통으로 센다. 센 수는 통화 기록과 따로 실행 상태 저장소에 이틀 보관하므로 통화 기록이 지워지거나 재시작해도 유지된다. `MAX_CALLS` 100건은 동시에 관리하는 통화 수이며 하루 한도와 다르다.
- 공용 개발 API에는 `/api` 경로와 Hearts 개인 키를 사용한다. 승인 및 조회는 요청과 동일한 사용자 범위에서만 가능하다. 서버 설정은 그 서버의 인증된 사용자들에게 공통 적용된다. 단일 프로세스에서 기본 100건까지 받는다. 결과 보고를 기다리는 통화와 아직 처리 중인 결정은 자리를 비우려고 지우지 않는다. 비울 자리가 없거나 구버전에서 이미 한도를 넘겼으면 새 요청에는 429를 반환한다. 기존 통화는 원래 기한까지 조회하며 복원만으로 재발신하지 않는다. [실행 상태 저장](development.md#실행-상태-저장)을 설정하면 재시작 후에도 승인 대기와 통화 결과 확인을 이어 간다. 발신 응답을 저장하기 전에 서버가 종료되면 다시 걸지 않고 결과 미확인으로 처리하므로 KAT 콘솔에서 확인한다. 설정하지 않으면 재시작 시 기록이 사라진다.

## 선택 사항 · 녹음 없이 업무 결과 받기

KAT_API_KEY만 있으면 통화 상태, 종료 사유를 조회할 수 있다. 예약 결과나 문의 답변도 받으려면 서버가 외부에서 접근 가능한 HTTPS 주소를 제공해야 한다.

- `KAT_RESULT_URL`에 외부에서 접근 가능하고 인증서가 유효한 서버의 `https://…/kat/result`를 넣고, `KAT_RESULT_SECRET`에 별도 난수(예: `openssl rand -hex 32`)를 넣는다. 로컬 테스트 시에는 해당 POST 경로만 프록시한다. 전체 로컬 Playground를 공개하지 않는다.
- 설정 후 서버를 다시 시작한다. 최초 승인 때 KAT의 HTTP 도구로 `report_result`를 등록한다. 비밀값은 해당 도구의 Bearer 인증에만 쓴다. KAT API 키 또는 Hearts 인증 키를 재사용하지 않는다. 별도의 웹훅 등록은 필요 없다.
- 도구가 통화 중 보고한 `outcome`과 `summary`를 승인안·에이전트·통화 기록 ID와 대조해 돌려준다. 상대가 먼저 끊거나 보고가 없으면 결과를 추정하지 않는다. 업무 결과는 AI가 보고한 내용이므로 외부 예약 시스템에서 독립 검증된 값은 아니다.

### 결과 저장과 재전송

`POST /kat/result`는 통화별로 상태 조회와 결과 저장을 순서대로 처리한다. 저장소에 결과가 남은 것을 확인한 뒤 통화 종료 상태와 대조해 공개한다. 같은 통화의 상태 조회가 겹치면 각 요청의 보관 기한을 확인하고, 그 요청이 들어온 뒤 시작해 성공한 KAT 조회만 공유한다. 종료 요청은 합치지 않는다.

| 응답 | 처리 방법 |
| --- | --- |
| `200` | 처음 저장했거나 같은 통화에 동일한 결과가 이미 저장돼 있다. 중복 보고로 실행이 다시 시작되거나 보관 기한이 연장되지 않는다. |
| `503` 또는 응답 유실 | 같은 작업 ID, 통화 기록 ID, 멱등 키와 내용으로 결과만 다시 보낸다. 저장 응답이 끊긴 경우 서버가 저장소에서 먼저 확인한다. |
| `409` | 이미 받은 결과와 내용이 다르다. 처음 저장한 결과를 유지한다. |
| `404` | 보관 중인 통화가 없거나 에이전트·통화 기록 ID가 일치하지 않는다. |

PostgreSQL을 사용하면 서버 재시작 후 저장된 결과로 같은 실행을 이어 간다. 저장 전에 중단됐다면 결과를 다시 받아야 한다. 종료 상태가 먼저 도착한 경우 위의 5초 대기 시간이 지나면 업무 결과를 미확인으로 처리한다. 뒤늦은 보고로 이미 끝난 실행을 다시 열거나 전화를 다시 걸지 않는다.

[KAT API](https://katcloud.kr/docs/api) · [Gemini 4 Live 설정](https://katcloud.kr/blog/gemini-4-live-ai-phone-agent) · [공식 예약 대행 예제](https://katcloud.kr/use-cases/restaurant-reservation-agent)


## 예약 제안에서 가능한 시간만 문의하기

[공용 API](notification-contracts.md#앱과-서버의-http-약속)에서 본인 일정과 마감을 읽어 문의할 수 있는 시간을 확인한다. 모델이 통화 중 확정 범위를 강제할 수 없어서 승인 선택지는 `inquire_only`와 거절이다. 예약 확정·변경·취소, 개인정보 제공, 캘린더 변경을 허용하지 않는다.

### 설정

1. [실행 DB 계정](development.md#실행-상태-저장)을 준비하고 [마이그레이션](../migrations/README.md)을 적용한다. 예약 제안과 기기·푸시는 해당 DB의 `public.proactivity_*`, 일정·실행·통화는 같은 DB의 `runtime`에 둔다. 실행 서버는 한 프로세스로 운용한다. [Nginx 예시](../deploy/playground.nginx.conf.example)의 일정·기기·알림·제안·승인 경로 및 `/kat/result`를 반영한다.
2. 기존 대화 모델과 [KAT 결과 수신](#선택-사항--녹음-없이-업무-결과-받기)에 필요한 `KAT_API_KEY`, `KAT_RESULT_URL`, `KAT_RESULT_SECRET`을 설정한다. `GET /api/config`의 `booking`에서 제안 저장소 연결 여부 `proposals`, 문의 설정 여부 `inquiry`, 전송 설정이 있는 `push_platforms`를 확인한다. 이 값은 외부 인증이나 실제 전송 성공을 보장하지 않는다.
3. 기기 푸시를 쓴다면 Compose의 `HEARTS_PUSH_CREDENTIALS_DIR`에 키 파일만 든 저장소 밖 전용 디렉터리의 절대 경로를 지정한다. API 사용자 10001이 읽을 수 있도록 하고 키 원문을 환경 변수나 저장소에 넣지 않는다. 컨테이너 안의 경로는 `/run/hearts-push`다. [환경 변수 예시](../.env.example)를 참고한다.
   - iOS는 `HEARTS_APNS_TEAM_ID`, `HEARTS_APNS_KEY_ID`, `HEARTS_APNS_TOPIC`(앱 번들 ID), `HEARTS_APNS_KEY_FILE`(서명 키 경로)을 설정한다. [APNs](https://developer.apple.com/documentation/usernotifications/sending-notification-requests-to-apns)의 기본 환경은 `production`이다. 개발 기기 전용 서버에서만 `HEARTS_APNS_ENVIRONMENT=sandbox`를 지정한다.
   - Android는 발송 권한이 있는 서비스 계정 JSON 경로를 `HEARTS_FCM_KEY_FILE`로 지정한다. [FCM HTTP v1](https://firebase.google.com/docs/cloud-messaging/send/v1-api)에 필요한 짧은 수명의 [OAuth 접근 토큰](https://developers.google.com/identity/protocols/oauth2/service-account)만 발급한다. [등록이 해제된 토큰](https://firebase.google.com/docs/cloud-messaging/error-codes)은 지운다.

### 서버 동작

1. `PUT /api/devices/{device_id}`에 설치별 UUID와 플랫폼을 등록한다. 푸시에 동의하지 않으면 `push_token`을 생략한다. 로그아웃하면 같은 경로에 `DELETE`를 보낸다. 두 요청에 [순번](notification-contracts.md#수신과-전달)을 넣으면 늦게 도착한 옛 등록이 해제한 기기를 되살리지 않는다. 푸시가 없어도 `GET /api/proposals`와 `GET /api/pending`에서 조회할 수 있다.
2. [개인 일정](developer-api.md#개인-일정과-마감)에 실제 시간·수신처·번호·문의 구간을 등록한다. `POST /api/notifications`에 설치 ID, 요청 ID, 출처, 수신 시각, 최소 발췌를 보낸다. 일정 ID와 버전을 함께 보내면 같은 제목이 여러 개여도 원본을 지정할 수 있다. 일정 ID가 없으면 문의처와 희망 시간을 등록한 미래 일정의 전체 제목을 발췌에서 대조한다. 일치하는 일정이 없거나, 이름은 같지만 적힌 날짜나 시각이 다르거나, 희망 시간이 남지 않았으면 [발췌에서 업무명과 시각을 읽어](notification-contracts.md#등록하지-않은-일을-읽을-때) 제안만 하고 문의는 하지 않는다. 제목을 구분할 수 없으면 422, 지정한 버전이 바뀌면 409로 응답한다. 발췌의 전화번호를 쓰지 않는다.
3. 같은 소유자에게 속한 다른 일정과 시간이 겹치거나 마감 또는 첫 희망 시간이 가까워지면 제안을 만든다. 먼 마감은 임박해지는 날(마감이나 첫 희망 시간의 전날)의 한국 시각 오전 9시를 다음 확인 시각으로 DB에 저장하고 30초마다 도래한 항목을 확인한다. 재시작 뒤에도 처음 저장한 모든 희망 구간을 다시 대조해 미래의 빈 시간만 제안한다. 아직 제안 전이고 남은 구간이 전부 차 있으면 마지막 후보 시작 전까지 최대 5분 간격으로 재확인한다. 제안한 뒤에는 후보를 바꾸지 않는다. 보류 중인 제안, 원본이 바뀌거나 충돌이 해소된 제안은 목록에서 제외한다. 같은 요청 ID와 다른 본문은 409다.
4. `X-Hearts-Booking-View: 2`를 보내 `POST /api/proposals/{proposal_id}/check`부터 [승인 API](notification-contracts.md#앱과-서버의-http-약속)를 사용한다. 조회와 거절은 발신하지 않는다. 승인 후에도 발신 직전까지 원본 버전, 충돌, 희망 시간, 수신 번호, 중단과 마감을 다시 검사한다.
5. KAT 발신 접수 직후에는 결과를 기다리는 중이다. 원래 통화의 종료와 같은 기록 ID에 대한 보고를 모두 확인한 뒤 결과를 갱신한다. 응답이 유실돼도 새로 발신하지 않는다. 푸시에는 참조 정보만 담고, iPhone에는 공통 안내를 더한다. 토큰을 나중에 등록하거나 장애 후 재시도할 때는 유효한 제안, 현재 승인 대기와 최신 결과만 보낸다. 전송을 수락한 기기는 같은 알림의 재시도에서 제외한다. 소유자·기기·알림·버전별로 한 전송기만 맡는다. 외부 전송에는 최대 15초를 쓰며, 시간 초과나 중단으로 접수 여부를 모르면 맡은 시각에서 30초가 지난 뒤에만 다시 시도한다. 전송처가 거절하면 [이유에 따라](#푸시가-오지-않을-때) 간격을 정하고, 알림이 만료되면 다시 보내지 않는다. 이미 접수했지만 기록하지 못한 경우 중복될 수 있다. 푸시를 받으면 원본의 최신 상태를 조회한다. [통합 시험](../tests/runtime/test_booking_inquiries.py)은 실제 PostgreSQL과 네트워크 경계의 테스트 대역을 사용한다.

문의 전용 도구는 `operationId`, `outcome`, `alternatives`만 보낸다. 결과는 `ANSWERED`, `ALTERNATIVE`, `DECLINED`, `NEEDS_USER`, `UNKNOWN` 중 하나다. 후보는 시간대를 포함한 ISO 8601 시각을 최대 8개까지 허용한다. 후보가 없으면 빈 배열을 보내며 `ALTERNATIVE`에는 최소 한 개가 필요하다. 후보 없이 `ANSWERED`만 받으면 답변은 받았으나 가능한 시각은 확인되지 않았다고 표시한다. 확정 보고와 자유 요약은 400으로 거절한다.

확정 전화의 보고는 `operationId`, `outcome`, `booking`, `start`, `end`, `alternatives`로 따로 정했다. 확정을 승인한 통화에서만 받고, 문의 통화에 오면 400으로 거절한다. [확정 전용 에이전트](../app/integration/connectors/kat.py)는 날짜와 시각을 다시 읽어 주고 상대가 분명히 그렇다고 답했을 때만 확정으로 보고하도록 지시받는다. 이 제한은 지시문이므로 코드로 막히지 않는다. 지금 서버는 확정 전화를 걸지 않으므로 이 에이전트를 만들지도, 이 보고를 받지도 않는다. 처음 걸 때 KAT 프로젝트의 에이전트 한도 20개 가운데 하나를 더 쓴다.

- `outcome`은 `CONFIRMED`, `ALTERNATIVE`, `DECLINED`, `NEEDS_USER`, `UNKNOWN` 중 하나다. `booking`은 상대가 승인한 예약을 찾았는지를 `MATCHED`, `MISMATCHED`, `UNKNOWN`으로 적는다.
- 시각은 `+09:00`이 붙은 것만 받는다. 모르는 시각은 빈 문자열이다. `start`와 `end`는 `CONFIRMED`에만, `alternatives`는 `ALTERNATIVE`에만 적는다. 섞인 보고는 확정으로 짐작하지 않고 400으로 돌려보내며, 저장하지 않았으므로 고쳐서 다시 보낼 수 있다.
- 승인한 구간을 벗어난 확정도 200으로 저장한다. 성사로 볼지는 결과를 만들 때 정한다. 보고를 처음 받은 시각은 보고와 따로 저장해 같은 보고의 재전송이 409가 되지 않게 한다.

도구 응답 유실이나 5xx에는 같은 인자로 결과만 한 번 더 보내도록 요청한다. 실제 재전송은 보장되지 않는다. 이미 저장한 문의 보고와 멱등 키 또는 내용이 다르면 409로 거절한다.

### 푸시가 오지 않을 때

서버 로그의 `푸시 전송 실패 (플랫폼, HTTP 상태, 오류 코드), 처리: 결과`를 확인한다. 전송처가 접수하면 남기지 않는다. 남기는 값의 범위는 [실행 로그](privacy.md#실행-로그)를 참고한다.

- 오류 코드의 뜻은 [APNs](https://developer.apple.com/documentation/usernotifications/handling-notification-responses-from-apns), [FCM](https://firebase.google.com/docs/cloud-messaging/error-codes), [Google 토큰 발급](https://developers.google.com/identity/protocols/oauth2/service-account) 문서에 있다. 문서에 없는 코드는 `other`다.
- HTTP 상태가 `-`이면 응답을 받지 못했다. `network`는 연결 실패나 끊김, `timeout`은 시간 초과, `signing`은 서명 실패, `expired`와 `token_format`은 보내기 전 검사에서 멈춘 경우다. `bad_response`는 성공 응답의 내용을 읽지 못한 경우다.
- `푸시 처리 실패 (예외 종류)`와 `푸시 확인 실패 (예외 종류)`는 예상하지 못한 오류다. 그 기기나 이번 확인만 건너뛰고 계속 보낸다.

| 처리 | 이유 | 서버의 동작 |
| --- | --- | --- |
| `config` | 서명 키, 권한, 앱 번들 ID, 서버 시각의 오류 | `ERROR`로 남기고 그 플랫폼의 전송을 10분간 멈춘다. 멈춤은 메모리에만 두므로 설정을 고치고 서버를 다시 켜면 바로 보낸다. |
| `retry` | 429, 5xx, 그 밖의 일시적인 오류 | 첫 간격부터 두 배씩 최대 30분까지 늘리고 0~25%를 무작위로 더한다. 첫 간격은 APNs 5xx가 15분, 429가 1분, 나머지는 30초다. APNs의 서명 토큰 갱신 제한은 20분이다. 전송처가 `Retry-After`를 보내면 그 시간을 따르되 30초보다 짧게 기다리거나 알림 만료를 넘기지 않는다. |
| `rejected` | 다시 보내도 거절될 요청 또는 다른 앱의 토큰 | 이 기기에는 이 알림을 다시 보내지 않는다. 토큰은 남기고 다음 알림은 보낸다. |
| `invalid` | 등록이 해제됐거나 잘못된 기기 토큰 | 토큰을 지운다. |
| `unknown` | 시간 초과, 연결 끊김, 읽을 수 없는 성공 응답 | 맡은 시각에서 30초 뒤에 다시 보낸다. |

간격은 알림을 맡은 뒤 지난 시간으로 정하므로 서버를 다시 켜도 이어진다. 늦게 등록한 기기는 첫 실패부터 길게 기다릴 수 있다. 앱이 새 토큰을 등록하거나 다시 로그인하면 `retry`와 `rejected`로 미룬 알림을 바로 다시 보낸다. 같은 토큰을 다시 등록하는 것만으로는 앞당기지 않는다. 기준은 [APNs](https://developer.apple.com/documentation/usernotifications/handling-notification-responses-from-apns)와 [FCM](https://firebase.google.com/docs/cloud-messaging/scale-fcm) 문서를 따른다.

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
