# 공용 개발 서버 API 키

브라우저에서 공용 서버의 `/`을 열고 기존 개인 API 키를 입력한다. Postman과 로컬 스크립트에서는
같은 키를 `X-API-Key` 헤더로 보낸다. 기존 팀원은 키를 다시 발급받을 필요가 없다.
개발자 키는 개인별로 전달하고 앱 소스, 배포 바이너리, URL, 공유 문서에 넣지 않는다.

| 경로 | 필요한 인증 |
| --- | --- |
| `GET /health` | 없음 |
| `/` 및 정적 파일 | 로그인 전에는 로그인 화면 제공 |
| `POST /login` | `X-API-Key` 헤더와 같은 출처의 Origin |
| `/config`, `/runs`와 하위 경로 | 웹 세션 쿠키 |
| `GET /runs/usage/team` | 팀 사용량 조회용으로 지정한 키의 웹 세션만 허용 |
| `GET /runs/metrics`, `GET /api/runs/metrics` | 로그인한 팀원 모두 허용. [기능별 합계](team-metrics.md)이며 사람별 수치는 없음 |
| `/admin/` | Nginx Basic 인증. 키 관리는 지정한 관리자만 허용 |
| `/developer/keys`와 하위 경로 | 지정한 Nginx 관리자 계정만 허용 |
| `/api/` 아래 설정·실행·첨부 파일·개인 일정·기기·알림·제안·승인 대기 | 개인별 API 키 |
| `POST /api/auth/{apple,kakao}/nonce` | 일회용 로그인 난수 발급 |
| `POST /api/auth/{apple,kakao}` | 서명된 ID 토큰으로 공개 계정의 개인 API 키 발급 |
| `POST /api/auth/google` | Google ID 토큰. 기존 팀원과 공개 가입이 허용된 계정에 개인 API 키 발급 ([앱의 Google 로그인](#앱의-google-로그인)) |
| `GET`·`PUT`·`DELETE /api/connections/gmail` | Gmail 연결 상태, 연결, 끊기 ([앱의 Gmail 연결](#앱의-gmail-연결)) |
| [`/api/widgets`와 하위 경로](interfaces.md#채팅-위젯) | 개인별 API 키. Runtime PostgreSQL 미설정 시 503 |

로그인하면 서버가 난수 세션 쿠키(`Secure`, `HttpOnly`, `SameSite=Strict`)를 발급한다.
브라우저의 로컬 저장소에 원문 키를 저장하지 않는다. 오른쪽 위 **로그아웃**을 누르면 `POST /logout`으로 해당 세션만 종료한다.
세션은 발급 후 8시간이 지나거나 API가 재시작되면 만료된다. 한 프로세스에서 512개를 넘기면 가장 오래된 세션부터 제거한다.
웹 요청마다 로그인에 쓴 키의 유효성을 확인한다. 웹과 직접 API 호출의 실행 기록은 서로 분리된다.

[모바일 탐색](mobile-use.md)은 개인 API 키로 기본 제공됩니다. 앱은 모바일 실행마다 `X-Mobile-Token`을 추가로 보냅니다. 웹 로그인과 일반 실행에는 필요 없습니다.

Android는 `POST /api/runs/shopping-step`에 사용자 요청, 쓱닷컴의 현재 화면에서 읽은 상품과 검색 조건, 행동 기록, 남은 상세 조회 횟수를 보냅니다. 모델이 고른 [다음 행동](interfaces.md#쓱닷컴-비교의-다음-행동) 하나와 화면에 표시할 설명(`note`)을 받습니다. `X-API-Key`만 쓰고 `X-Mobile-Token`은 보내지 않습니다. 실행을 만들지 않으므로 `run_id`가 없고, 호출할 때마다 모델 비용이 발생할 수 있습니다. `add`는 사용자가 따로 승인한 상품에만 허용되며 응답 자체는 승인이 아닙니다.

## Python 클라이언트

저장소 루트의 `.env`에 아래 한 줄을 추가한다. 등호 뒤에는 발급받은 개인 키 원문만 넣는다.
실제 키는 `.env.example`이나 Git에 저장하지 않는다.

```dotenv
HEARTS_API_KEY=
```

첫 명령은 인증만 확인한다. 두 번째는 서버의 기본 설정으로 개인 일정을 조회한다.
질문을 넣고 `--mock`을 생략하면 서버 기본 모델의 추론 비용이 발생할 수 있다.

```bash
uv run --locked python -m examples.hearts_api
uv run --locked python -m examples.hearts_api "오늘 내 일정을 알려줘."
```

`--mock`도 공용 서버에 접속한다. 실행 이벤트(SSE)는 표준 출력으로, 후속 요청 안내와 오류는 표준 오류로 보낸다.
예를 들어 `--mock "일정 알려줘"`로 요일 선택을 요청받으면 종료 코드가 3이다.

| 종료 코드 | 의미 | 다음 행동 |
| --- | --- | --- |
| `0` | 인증 확인 성공 또는 최종 `result.status`가 `completed` | 결과 확인 |
| `1` | 인증·요청 오류 또는 `failed`, `partial_failed`, `cancelled` | HTTP 상태나 최종 결과 확인 |
| `3` | 추가 질문 또는 승인 대기 | 표시된 실행을 같은 키로 조회하고 현재 질문은 `/answer`, 승인·거절은 `/decision`으로 응답 |
| `4` | SSE가 끊기거나 최종 상태를 확인할 수 없음 | 새 실행을 만들지 말고 `GET /api/runs/{run_id}`로 확인 |

입력 대기 시 예제는 구독만 종료한다. 실행을 취소하거나 자동 승인하지 않는다.
답변이나 결정을 보낸 뒤에는 같은 실행을 다시 조회한다.

다음 Python 예제도 [자동 선택 조건](development.md#자동-선택)에 따라 서버에서 직접 답하거나 모델을 호출한다. 모델이 조회하면 질문과 일정 조회 결과가 모델 제공자에게 전송되고 비용이 발생할 수 있다.

```python
from uuid import uuid4

from examples.hearts_api import hearts_client

with hearts_client() as client:
    body = {"message": "오늘 내 일정을 알려줘.", "request_id": str(uuid4())}
    run = client.post("/api/runs", json=body).raise_for_status().json()
    result = client.get(f"/api/runs/{run['run_id']}").raise_for_status().json()
    print(result["status"])
```

응답을 받지 못하거나 503을 받은 뒤 다시 보낼 때는 위에서 만든 `body`를 그대로 사용한다.
새 작업에는 새 UUID를 쓴다. [접수와 재전송 범위](interfaces.md#playground-실행-api)를 참고한다.

클라이언트를 만들 때 환경 변수 `HEARTS_API_KEY`를 우선하고, 없으면 저장소 루트의 `.env`에서 읽는다.
실행, 조회, SSE 구독, 취소 요청에 모두 `X-API-Key`를 자동으로 넣는다. 키를 교체하면 클라이언트를 다시 만든다.
이 설정은 로컬 Python 클라이언트에만 적용된다. 공용 Playground 로그인과 Preview의 Bearer 인증은 별도다.

## API 키별 모델 사용량

Playground의 **실행 설정 → 내 API 키 사용량**에서 오늘, 최근 7일, 최근 30일을 선택한다.
같은 키로 시작한 웹과 API 실행을 합산한다. 발급 이름이 같아도 새 키는 별도로 집계한다.
Swagger의 `GET /api/runs/usage`도 현재 인증한 키의 합계만 반환한다. `days`는 한국 시간으로 오늘을 포함한 1~30일이며 생략하면 30일이다.

```python
from examples.hearts_api import hearts_client

with hearts_client() as client:
    usage = client.get("/api/runs/usage", params={"days": 7}).raise_for_status().json()
    print(usage["total"]["total_tokens"], usage["total"]["estimated_cost_usd"])
    if budget := usage.get("daily_budget"):
        print(budget["status"], budget["remaining_usd"])
    for model in usage["models"]:
        print(model["model_id"], model["input_tokens"], model["output_tokens"])
```

일일 한도가 있으면 선택한 기간과 별도로 오늘의 예산을 확인할 수 있다. Playground는 해당 답변 아래에 [예산 경고와 차단 사유](interfaces.md#일일-예산-안내)를 표시한다.

### 팀 사용량 읽기

서버에서 [조회 권한을 지정한 키](#팀-사용량-조회-권한-설정)로 `/`에 로그인하면 **실행 설정**에
**내 API 키 사용량**과 **팀 API 키 사용량**이 함께 표시된다. 팀 화면에서 오늘, 최근 7일, 최근 30일의
팀 전체·키별·모델별 합계를 확인할 수 있다. 키 발급·폐기와 다른 사용자의 활동·실행 조회 권한은 없다.

웹 세션의 `GET /runs/usage/team?days=7`은 팀 집계와 함께 각 키의 표시 이름, 발급 ID 앞 8자, 사용량을 반환한다.
`days`는 개인 조회와 같은 1~30일이고 기본값은 30일이다. 같은 키로 직접 호출하는 `/api`와 Swagger에는
팀 조회 경로가 없다. 개인 조회에서 본인 키의 예산을 확인할 수 있다. 팀 조회 전용 화면에는 예산을 표시하지 않는다.

### Basic 관리자

지정 관리자는 `/admin/`에서 **실행 설정 → 팀 API 키 사용량**을 연다.
서버 전체 예산 아래에서 **백그라운드 · 오늘 예산 (한국 시간)**의 한도·사용액·예약액·잔액을 확인할 수 있다.
서버 한도가 있으면 백그라운드 사용액은 서버 전체에 이미 포함된다. 두 잔액 중 작은 금액이 백그라운드 호출에 쓸 수 있는 상한이다.
기간을 바꾸면 개인 키로 시작한 요청의 사용량을 다시 집계한다. [일일 예산](interfaces.md#일일-예산-안내)은 오늘 기준으로 유지된다.

`GET /admin/developer/keys?usage_days=7`은 팀 합계, 모델 합계, 키 목록을 반환한다.
`keys[]`의 `id`는 키 관리 화면의 발급 ID다. 폐기·만료된 키와 사용하지 않은 키도 포함한다.
`usage_days`를 생략하면 기존 키 관리 목록만 반환한다. [항목별 계산 기준](interfaces.md#api-키별-사용량-조회)과 [보관 방식](privacy.md#키별-사용량)을 참고한다.

## 개인 일정과 마감

일정 원본은 기존 `RUNTIME_DATABASE_URL`의 PostgreSQL에 저장합니다. `X-API-Key`로 인증한 소유자별로 분리되며 Basic 관리자나 웹 세션의 실행과 섞이지 않습니다. 같은 소유자의 `POST /api/runs`에서 날짜를 물으면 해당 일정을 조회할 수 있습니다.

1. 항목마다 UUID를 발급해 `PUT /api/calendar/events/{event_id}`에 `title`과 `window` 또는 `deadline`을 보냅니다. `window`는 `start`와 `end`, `deadline`은 시각 하나입니다. 모든 시각에 시간대를 명시하세요.
2. 문의가 필요한 경우에만 `inquiry`에 수신처 이름 `destination`, 발신 가능한 국내 번호 `phone_number`, 시간순으로 겹치지 않는 희망 구간 `windows` 1~6개를 넣습니다. 저장 후 [등록한 기기에서 알림을 전송](notification-contracts.md#앱과-서버의-http-약속)합니다. 발신은 제안 확인 후 사용자 승인이 필요합니다.
3. `GET /api/calendar/events?start=2034-04-15T15:00:00Z&end=2034-04-16T15:00:00Z`는 해당 구간과 겹치는 일정과 구간 내 마감을 돌려줍니다. 그날의 항목이 없으면 빈 목록, DB에 연결할 수 없으면 503입니다.
4. `GET /api/calendar/events/{event_id}`에서 받은 `revision`을 수정 시 `expected_revision`으로 본문에 추가해 전체 항목을 다시 보냅니다. 삭제 시에는 `DELETE /api/calendar/events/{event_id}?revision=...`을 사용합니다. 409이면 최신 원본을 다시 읽으세요. 사용자가 승인한 [예약 변경 전화](kat-calls.md#시험-번호에만-예약-확정하기)가 확정되면 서버가 시작과 종료를 옮기며 버전도 바뀝니다. 삭제한 ID를 새 항목에 재사용하지 마세요.

```json
{
  "title": "도예 수업",
  "window": {"start": "2034-04-16T09:00:00+09:00", "end": "2034-04-16T10:00:00+09:00"}
}
```

## 제안함

`GET /api/config`에 `inbox`가 있을 때만 요청합니다. 개인 API 키로 인증합니다. `lab`은 시험 상점과 예약처를 사용할 수 있는지, `live_model`은 실험 자료를 OpenAI로 전송하는지 나타냅니다. 공용 서버에서는 두 값이 모두 `false`입니다.

- `GET /api/runs/inbox`: `cards`와 다음 조회까지의 초 `refresh_after`를 반환합니다. `null`이면 자동 조회하지 않습니다. 각 카드에는 `id`, `kind`, `title`, `message`, `details`와 `actions`가 있습니다. 버튼에는 `action`, `label`, `style`이 있습니다. 서버는 예약 제안, 추가 질문, 시간 문의 승인과 결과를 구분합니다.
- `reference_id`는 제안이면 `proposal_id`, 승인이면 `approval_id`, 진행·결과면 `run_id`입니다. 알림을 열 때 본인 목록을 다시 읽고 해당 참조와 현재 카드가 일치할 때만 버튼을 보여 줍니다. 옛 카드로 동작을 보내거나 알림을 누른 것만으로 승인하지 않습니다.
- 승인 카드의 `details` 첫 줄은 `도울 일: `과 제안의 문장입니다. 예약 시각이 바뀌어 비슷한 제안이 둘일 때 어느 예약인지 구별합니다. 확정까지 맡길 수 있으면 확정이 첫 버튼이고 `style`이 `primary`입니다. 이때 시간만 문의하면 답을 들은 뒤 다시 전화하지 않는다고 함께 적습니다. 확정할 수 없으면 시간 문의가 `primary`입니다.
- 서버가 검진 일정과 허용 번호를 다시 확인한 시간 문의 전용 승인 카드에만 `checkup_call`이 있습니다. `run_id`(UUID)는 진행·결과 카드의 `reference_id`와 대조하고 `destination`(예: `가상 검진센터 · 끝 0000`)은 통화 화면에 표시합니다. 승인 카드의 `reference_id`는 그대로 `approval_id`입니다. `checkup_call`은 발신 명령이나 접수 증거가 아닙니다.
- `booking_stage`는 진행 중이거나 같은 통화를 재확인 중일 때만 올 수 있습니다. `checking`은 승인 전 조건 확인, `calling`은 발신 접수·연결 중, `in_call`은 통화 중, `reporting`은 통화 종료 후 결과 확인 중입니다. 필드가 없으면 단계를 추정하지 않습니다. [건강검진 예약 문의](notification-contracts.md#android-예약-알림)는 확인과 발신 승인을 구분합니다.
- 예약 카드에 `inquiry_needed`가 있으면 문의 조건 확인 버튼 대신 문의처와 희망 시간을 받습니다. `subject`, `starts_at`, `deadline`, `ends_at`은 [알림에서 읽은 내용](notification-contracts.md#등록하지-않은-일을-읽을-때)입니다. 카드 ID가 아닌 `inquiry_needed.proposal_id`로 `PUT /api/proposals/{proposal_id}`를 보내고 제안함을 다시 조회합니다. 저장은 전화 승인이 아닙니다.
- `POST /api/runs/inbox/actions`: `request_id`(새 UUID), `target_id`(카드 ID), `action`(표시한 버튼 값)을 보냅니다. 신청서 검토는 신청 승인이 아니고, 문의 승인은 예약이나 일정 변경 승인이 아닙니다. 화면에 없던 선택지는 실행할 수 없습니다.
- `POST /api/runs/inbox/photo`: [휴대폰 시험 서버](../tools/phone_lab/README.md)에서 `style=photo`일 때만 위 두 UUID와 `consent: true`, `image`(최대 43,008바이트 JPEG의 표준 Base64)를 보냅니다. 원본 파일, 위치, 글과 답장은 제외합니다. 일반 메시지에는 사진을 넣지 않습니다.

두 POST 모두 `Content-Length`를 포함한 64 KiB 이하 JSON 요청입니다. 성공하면 최신 목록을 반환합니다. 응답을 놓치면 먼저 조회하고 같은 내용만 같은 `request_id`로 다시 보냅니다. 대상이 바뀌었거나 같은 ID를 다른 요청에 썼으면 409입니다. 사진 분석은 전송 전에 요청을 기록합니다. 결과를 받지 못했을 때 같은 요청이나 이전 카드로 분석을 반복하지 않고 409를 반환합니다. 새 카드를 확인한 뒤 다시 결정합니다.

## 채팅에 파일 첨부하기

`GET /api/config`의 `attachments`가 `null`이 아닐 때만 사용합니다. 파일을 하나씩 올린 뒤 그 ID를 `files`에 넣어 메시지를 보냅니다. 지원하는 형식, 한도와 오류는 [채팅 첨부](interfaces.md#채팅-첨부)를 따릅니다. 메시지를 보내면 파일의 내용이 OpenAI로 전송되고 모델 비용이 발생합니다. 시험할 때는 가상 자료만 씁니다.

| 요청 | 동작 |
| --- | --- |
| `POST /api/runs/files` | 파일 한 개를 올리고 201로 `file_id`, `name`, `media_type`, `size`, `expires_at`을 받습니다. |
| `POST /api/runs` | 본문의 `files`에 올린 ID를 1~5개 넣습니다. `message`는 그대로 필수입니다. |
| `DELETE /api/runs/files/{file_id}` | 보내지 않기로 한 파일을 지웁니다. 204이며 이미 없으면 404입니다. |

```python
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from examples.hearts_api import hearts_client

photo = Path("receipt.jpg")
file_id = str(uuid4())
with hearts_client() as client:
    if not client.get("/api/config").raise_for_status().json().get("attachments"):
        raise SystemExit("이 서버는 파일을 받지 않습니다.")
    headers = {
        "Content-Type": "image/jpeg",
        "X-File-Id": file_id,
        "X-File-Name": quote(photo.name),
    }
    client.post("/api/runs/files", content=photo.read_bytes(), headers=headers).raise_for_status()
    body = {"message": "이 영수증의 합계가 얼마야?", "files": [file_id], "request_id": str(uuid4())}
    run = client.post("/api/runs", json=body).raise_for_status().json()
    print(run["run_id"])
```

응답을 받지 못했으면 업로드는 같은 `X-File-Id`와 같은 내용으로, 메시지는 같은 `body`로 다시 보냅니다.

## 호출 예시

Postman에서는 Authorization의 API Key 유형에 이름 `X-API-Key`를 지정하고 Header에 추가한다.
다음 Bash 예시는 키를 화면이나 명령 기록에 남기지 않고 서버의 기본 설정으로 일정을 조회한다. 모델 호출에는 비용이 발생할 수 있다.

```bash
base=https://192.0.2.10  # 공용 서버 주소로 교체
read -rsp '개발자 키 입력 ' key
printf '\n'
printf 'X-API-Key: %s\n' "$key" | curl -sS --fail-with-body -H @- \
  -H 'Content-Type: application/json' \
  -d '{"message":"오늘 내 일정을 알려줘."}' "$base/api/runs"
unset key
```

[기존 실행 API](interfaces.md#playground-실행-api)와 요청·응답 형식은 동일하다.
202 응답의 `run_id`로 조회, 이벤트 구독, 취소할 때도 매 요청에 키를 넣는다.
접수·조회 응답과 SSE 최종 결과에는 [실행 미리보기](interfaces.md#실행-미리보기)가 포함된다. 진행 상황은 `GET /api/runs/{run_id}`의 `progress_preview`에서 확인한다.

종료 후에는 [내 활동](interfaces.md#내-활동)을 `GET /api/runs/activities`로 조회하고 `DELETE /api/runs/activities/{activity_id}`로 한 건씩 삭제한다. 실행 ID와 활동 ID는 서로 다르다. 앱의 여러 최종 사용자가 같은 개발자 키를 공유하면 서버가 이들을 구분할 수 없다. 사용자별 인증이 필요하다.
SSE는 헤더를 보낼 수 있는 클라이언트로 구독한다. 브라우저의 기본 EventSource에 키를 쿼리로 붙이지 않는다.
API 클라이언트는 Origin을 생략할 수 있으며, 전송한다면 서버와 같은 HTTPS Origin이어야 한다.
`mode`를 생략하면 서버의 [기본 대화 모델](../README.md#hearts-agent-playground)을 사용한다. `GET /api/config`의 `default_mode`가 `openai`이면 `openai_model`, `bedrock`이면 `bedrock_model`을 확인한다. `openai_auto`가 참이면 [작업별 모델 선택](development.md#자동-선택)을 사용한다. 이때도 요청의 `mode` 값은 `openai`다. `mode`를 직접 지정할 수도 있다. 두 모드 모두 서버에서 인증을 관리하며 추론 요금이 발생할 수 있다. 모델을 호출하지 않는 연결 시험은 `"mode": "mock"`을 명시한다.

SSE에서 `clarification`을 받으면 같은 키로 `GET /api/runs/{run_id}`를 조회한다. `waiting_clarification`이면 [추가 질문](interfaces.md#추가-질문)에 따라 `POST /api/runs/{run_id}/answer`에 `question_id`와 `option_id` 또는 `text`를 보낸다. 이후에는 기존 실행의 이벤트를 계속 구독한다.
답변 요청의 응답이 끊기거나 503이면 같은 실행을 다시 조회한다. 조회도 503이면 조회만 재시도하고, 기존 질문 ID가 여전히 답변 대기 중일 때만 다시 답한다.

SSE에서 `approval`을 받으면 같은 키로 `GET /api/runs/{run_id}`를 조회한다. 도구가 [공통 승인 데이터](interfaces.md#공통-승인-카드)를 제공하면 `approval.preview`에서 확인할 수 있다. 기존 [전화 초안](interfaces.md#선택-기능--kat-전화-대행)은 `approval.action.arguments`에서 읽는다. 승인할 때는 `POST /api/runs/{run_id}/decision`에 `approval_id`, `approve: true`와 선택 항목인 `edits`를 함께 보낸다. 거절할 때는 `approval_id`와 `approve: false`만 보낸다. 기존 SSE 연결에서 후속 도구 실행과 최종 답변을 받는다.

앱에서 음성 출력을 켜려면 `POST /api/runs`에 `{"message":"화요일 일정 알려줘","voice":true,"voice_character":"woman"}`을 보내고
`GET /api/runs/{run_id}/events`를 구독한다. 음성 인식은 기기에서 처리한다.
OpenAI와 Bedrock 모드에서는 [자막과 Eleven v4 음성](interfaces.md#음성-출력)을 받는다. 첫 문장은 바로 보내고 이후에는 최대 세 문장씩 묶는다. 추가 추론 및 합성 비용이 발생할 수 있다.
`voice_character`는 `woman`(기본값) 또는 `man`이다. ElevenLabs 키는 서버에서만 관리한다.
`voice`를 생략하거나 `false`로 보내면 기존 텍스트 응답을 받는다.

- 키 누락, 오류, 만료, 폐기는 401이다. 프록시 또는 Origin 검증 실패는 403이다.
- 다른 개발자나 Playground에서 시작한 실행은 404다. 같은 개발자 식별자로 발급한 키는 API 기록을 공유한다.
- 모든 실행은 기존 프로세스의 동시 실행 한도와 보관 정책을 공유한다. [실행 상태 저장](development.md#실행-상태-저장)을 설정하면 끝나지 않은 실행의 대화와 도구 결과를 DB에 저장하고, 실행이 끝나면 지운다.
- DB 오류는 503으로 응답한다. 상태 확인과 Basic 인증을 거친 관리자 화면의 실행 기능은 키 DB를 조회하지 않는다.

## 서버에 처음 적용할 때

공용 모드와 HTTPS 프록시를 먼저 구성한다. 기존 프록시는 [실행 경로 설정](development.md#실행-경로-설정)에 따라
웹·관리자·개발자 API의 세 `runs` 그룹을 한 번만 설정한다. 이후 하위 동작은 FastAPI에 등록한다.
위젯을 연결할 때는 [Nginx 예시](../deploy/playground.nginx.conf.example)의 `/api/` 그룹에 추가한 위젯 경로도 호스트에 반영한다.
관리자 계정과 DB 설정을 넣기 전까지는 웹 관리가 꺼져 있다.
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
   실제 URL은 서버에만 보관한다. 관리자를 비워 두면 이미 등록된 키로 웹과 API를 사용하며 웹 키 관리는 꺼진다.

```dotenv
DEVELOPER_KEYS_DATABASE_URL=postgresql+psycopg://hearts_keys:<전용비밀번호>@db/agent
DEVELOPER_KEYS_ADMIN=<개인별 Basic 계정 중 관리자 한 명의 아이디>
```

4. [실행 전용 계정](development.md#실행-상태-저장)을 준비하고 [공용 서버 마이그레이션](../migrations/README.md)에 따라 남은 SQL과 권한을 적용한다.
5. 새 Compose 및 API 이미지로 [개발 서버를 배포](development.md#개발-서버-배포)한다.
   [Nginx 예시](../deploy/playground.nginx.conf.example)의 허용 경로와 프록시 헤더 설정을 반영한다.
   현재 서버의 IP, 인증서, Basic 인증 파일, 내부 프록시 키 경로는 유지한다.
   `sudo nginx -t && sudo systemctl reload nginx` 후 새 시크릿 창에서 `/`이 로그인 화면(200)을 표시하는지 확인한다.
   인증 없이 `/config`, `/admin/`, `/api/config`를 요청하면 각각 401이어야 한다. 로그인 후 Mock으로 실행과 로그아웃을 확인한다.
   Nginx는 API 경로에서 클라이언트가 보낸 사용자 헤더를 지우고 서버 전용 프록시 키를 덮어쓴다.
   기존 Nginx 설정만으로는 새 경로에 접근할 수 없다.

## 팀 사용량 조회 권한 설정

기본값은 꺼짐이다. 운영자가 승인한 활성 키 **한 개**의 발급 기록을 확인하고 서버의 `/opt/hearts/.env`에
`HEARTS_TEAM_USAGE_KEY_ID`를 설정한다. 발급 기록이나 `developer_keys.id`에서 확인한 하이픈 포함 UUID 전체를 사용한다.
원문 키, 인증 해시, 소유자 이름, 화면의 짧은 ID는 사용할 수 없다. 실제 값은 저장소와 공유 문서에 남기지 않는다.

- 설정을 추가·교체하거나 비운 뒤 [API 컨테이너를 재생성](development.md#개발-서버-배포)한다. 기존 웹 세션은 다시 로그인해야 한다.
  기존 세 가지 `runs` 경로를 사용하는 서버는 Nginx 변경이나 DB 마이그레이션이 필요 없다.
- 지정한 키로 로그인해 개인·팀 메뉴를 확인하고 일반 키에는 개인 메뉴만 표시되는지 확인한다.
  팀 조회는 로그인하지 않으면 401, 권한 없는 웹 세션이면 403을 반환한다.
- 키 폐기·만료 시 다음 요청부터 세션이 거부된다. 같은 이름으로 발급한 다른 키에 권한이 자동으로 넘어가지 않는다.
  팀 조회 권한만 회수하려면 설정을 비우고 API에 반영한다. 기존 Basic 관리자의 권한은 독립적으로 유지된다.

## 관리자가 발급하고 회수하는 방법

- **일괄 준비** — 로컬에서 `uv run python -m deploy.issue_keys ../private-keys dev01 dev02`를 실행한다.
  기존 폴더와 Git 저장소 내부 경로는 거부한다. 소유자 전용 새 폴더에 개인별 `*.hearts-key`와
  해시만 포함한 `register.hearts-keys.sql`을 만든다. 서버에는 등록 SQL만 1단계의 psql 명령으로 적용한다.
  같은 SQL의 재실행은 이미 등록된 키를 연장하거나 재활성화하지 않는다.
  새 파일을 다시 생성하면 별개의 키가 추가되므로 기존 키는 명시적으로 폐기한다.
- **개별 관리** — 관리자는 `/admin/`에서 Basic 인증 후 **실행 설정 → 팀 API 키 관리**에서 개발자 식별자를 입력해 발급한다.
  식별자는 개인마다 고유하게 정하고 재사용하지 않는다. 같은 사람의 키를 교체할 때만 같은 이름을 사용한다.
  최초 응답에서만 원문을 볼 수 있다. 목록에는 발급일, 마지막 인증 시각, 만료일, 폐기 상태가 표시된다.
  웹에서 한 개발자에게 동시에 활성 키를 5개까지 발급할 수 있다.
- **전달** — 각자에게 본인의 키만 개별 전달하고 원문 파일은 안전하게 보관하거나 전달 후 제거한다.
  일반 팀원은 관리자 화면과 발급·폐기 API에 접근할 수 없다. 운영자가 생성한 SQL과 키 파일은 Git에서 제외한다.
- **회수** — 유효 기간은 등록일부터 30일이다. 퇴사·유출 시 관리자 화면에서 해당 키를 폐기한다.
  Basic 계정을 제거해도 API 키는 별도로 폐기해야 한다. 폐기는 새 요청부터 적용되며 이미 시작된 실행과 SSE 연결은 자동 중단되지 않는다.
  DB에는 키 원문 대신 난수 키의 SHA-256 해시를 저장한다. 원문을 잃어버렸다면 폐기하고 새로 발급한다.

## 앱의 Google 로그인

앱이 키를 붙여 넣는 대신 Google 계정으로 로그인해 개인 API 키를 받는다. 설정하지 않으면 경로가 열리지 않는다. [구현](../app/integration/google_login.py)

```text
앱: Google 로그인(openid email) → ID 토큰
  POST /api/auth/google {"id_token": "<ID 토큰>"}
서버: Google 서명·발급자·만료·대상 앱·계정 ID·이메일 확인
  기존 팀원 → 기존 키 소유자
  그 밖의 계정 → 공개 가입을 켠 경우에만 Google 계정 ID로 소유자 결정
  200 → 기존 키 발급과 같은 응답(api_key, developer, expires_at …)
  401 → 토큰 확인 실패 · 403 → 이메일 미확인 또는 가입 불가
```

- 앱은 받은 `api_key`를 기기의 안전한 저장소(iOS Keychain, Android Keystore)에 두고 이후 요청에 `X-API-Key`로 보낸다. 키는 30일 뒤 만료되며 그때 다시 Google로 로그인한다.
- 활성 키가 5개인 상태에서 다시 로그인하면 그 소유자의 가장 오래된 키를 폐기하고 새 키를 준다.
- 키를 새로 받아도 `GET /api/config`의 `user_id`는 같다. 앱은 이 값으로 기기에 저장한 설정을 이어 쓴다.
- 서버 설정(`/opt/hearts/.env`):
  - `HEARTS_GOOGLE_CLIENT_IDS`: Google Cloud `hearts-dev`의 iOS 클라이언트 ID와 웹 클라이언트 ID(쉼표 구분). Android 앱의 ID 토큰은 앱에 넣은 웹 클라이언트 ID를 `aud`로 쓰므로, Android 클라이언트(패키지 이름·SHA-1 등록용) ID는 넣지 않아도 된다.
  - `HEARTS_GOOGLE_LOGIN_ALLOW`: `이메일=키 소유자 이름` 목록(쉼표 구분). 소유자 이름은 관리자가 발급하던 이름과 같게 두어야 같은 실행 기록을 본다.
  - `HEARTS_GOOGLE_SIGNUP=1`이면 목록에 없는 계정도 첫 로그인 때 개인 키를 받는다. 이때 목록은 생략할 수 있다. 기본값 `0`은 등록된 팀원에게만 발급한다. 설정을 바꾸면 API 컨테이너를 다시 만든다.
  - 공개 가입자는 이메일이 바뀌어도 같은 Google 계정이면 같은 기록을 본다. 기존 팀원 연결은 우선하므로 목록을 유지하고 공개 가입자의 이메일을 다른 소유자에 연결하지 않는다. 공개 가입자에게는 웹과 API 모두 팀 통계 조회를 허용하지 않는다. 일반 전화에는 팀원과 같은 [발신 규칙](kat-calls.md#hearts-호출-흐름)을 적용한다.
  - 공개 가입을 끄면 목록 밖 계정에 새 키를 발급하지 않는다. 이미 발급된 키는 만료 또는 폐기될 때까지 유효하다. 전체 일일 예산은 그대로 적용되며 개인 한도는 같은 소유자의 모든 키를 합산한다.
- 기존 프록시를 쓴다면 [Nginx 예시](../deploy/playground.nginx.conf.example)의 `/api/auth/google` 블록을 적용한다. 로그인과 같은 요청 제한을 쓴다.
- Google Cloud 사용자 유형은 외부로 설정한다. [기본 로그인](https://support.google.com/cloud/answer/15549945?hl=ko)은 `openid email`만 요청하므로 테스트 모드에서도 테스트 사용자 등록이 필요 없다. 캘린더 읽기는 별도로 권한을 요청한다.

## 앱의 Apple 및 카카오 로그인

서버에서 `HEARTS_APPLE_CLIENT_ID`에 iOS 번들 ID, `HEARTS_KAKAO_CLIENT_ID`에 OpenID Connect를 켠 네이티브 앱 키를 각각 지정하면 해당 제공자에 한해 공개 가입을 받는다. 기본값은 닫힘이다. Nginx 예시의 네 경로도 반영한다.

1. `POST /api/auth/apple/nonce` 또는 `POST /api/auth/kakao/nonce`로 받은 `nonce`를 그대로 로그인 요청에 넣는다. 서버 한 프로세스에서 5분간 유효하고, 재시작하거나 만료되면 처음부터 다시 한다.
2. 같은 제공자의 `POST /api/auth/apple` 또는 `POST /api/auth/kakao`에 `id_token` 한 필드만 JSON으로 보낸다. 액세스 토큰은 받지 않는다. 잘못된 토큰과 이미 사용한 난수는 401이다.
3. 성공하면 Google과 같은 형식의 개인 키를 받는다. 제공자별로 계정이 분리된다. 같은 제공자의 같은 계정은 같은 기록으로 돌아온다. 이메일로 팀원 권한을 주지 않는다.

## 앱의 Gmail 연결

앱이 Google 동의 화면을 띄우고, 받은 1회용 인증 코드를 서버에 넘긴다. 서버가 코드를 갱신 토큰으로 바꿔 [암호화해 보관](privacy.md#저장하는-정보)한다. 동의 화면이 앱으로 돌아오므로 서버 도메인이 없어도 된다. 웹 화면에서는 연결할 수 없다. [구현](../app/integration/gmail_connection.py)

```text
앱: gmail.metadata 또는 gmail.readonly 동의 → 인증 코드
  PUT /api/connections/gmail {"code": "...", "code_verifier": "... (iOS만)"}
    200 {"status": "connected"} · 400 코드 만료, 다시 동의 · 403 메일 권한을 허락하지 않음 · 503 잠시 후 재시도
  GET /api/connections/gmail
    200 {"status": "unavailable | not_connected | connected | reconnect_required"} · 503 잠시 후 재시도
  DELETE /api/connections/gmail
    200 {"status": "not_connected", "google_access_revoked": true}
```

| 상태 | 앱이 할 일 |
| --- | --- |
| `unavailable` | 이 서버는 Gmail 연결을 쓰지 않는다. 버튼을 숨긴다 |
| `not_connected` | **Gmail 연결** 버튼을 보여 준다 |
| `connected` | **연결 끊기** 버튼을 보여 준다 |
| `reconnect_required` | "메일을 읽을 수 없으니 다시 연결해 주세요"를 보여 준다. 503과 구분한다 |

- **Android:** `AuthorizationRequest`에 메일 권한 하나와 `requestOfflineAccess(웹 클라이언트 ID, true)`를 넣고 결과의 `serverAuthCode`를 `code`로 보낸다. `code_verifier`는 보내지 않는다.
- **iOS:** 지금 로그인과 같은 방식(PKCE, `<뒤집은 클라이언트 ID>:/oauth2redirect`)으로 `access_type=offline`, `prompt=consent`를 요청한다. 앱에서 코드를 토큰으로 바꾸지 말고 `code`와 `code_verifier`를 보낸다. 코드는 한 번만 쓸 수 있다.
- `google_access_revoked`가 거짓이면 서버의 토큰은 지웠지만 Google의 철회를 확인하지 못한 것이다. [Google 계정의 연결된 앱](https://myaccount.google.com/connections)에서 지우도록 안내한다.
- Google은 철회할 때 [같은 프로젝트에 준 권한을 모두 없앤다](https://developers.google.com/identity/protocols/oauth2/native-app#tokenrevoke). Gmail을 끊으면 앱의 캘린더 연결도 다시 동의받아야 한다.
- 동의 화면이 테스트 모드이면 [갱신 토큰이 7일 뒤 만료](https://developers.google.com/identity/protocols/oauth2#expiration)되어 `reconnect_required`가 된다. 테스트 사용자로 등록한 계정만 연결할 수 있다.

서버에서 켜는 순서:

1. [DB 변경 순서](../migrations/README.md)에 따라 백업 스크립트를 먼저 바꾸고 `0006_oauth_connections`를 적용한다.
2. [개발 스택 갱신 절차](development.md#기존-서버-전환)로 `ConnectionsKey`와 `ConnectionsKeyUser`를 만든다. KMS 열쇠 하나의 비용은 [월 $1](https://aws.amazon.com/kms/pricing/)이고, 열쇠를 지우면 저장한 토큰을 모두 읽을 수 없다.
3. Google Cloud `hearts-dev`에서 Gmail API를 켜고 동의 화면에 제목과 보낸 사람만 읽을 때는 `gmail.metadata`, 본문까지 시험할 때는 `gmail.readonly`를 추가한다. 제한된 권한이라 테스트 사용자 밖으로 공개하려면 Google 심사가 필요하다.
4. `/opt/hearts/.env`에 네 값을 모두 넣는다. 일부만 넣으면 서버가 시작하지 않는다.
   - `HEARTS_GMAIL_KMS_KEY`: 2에서 만든 열쇠의 ARN
   - `HEARTS_GMAIL_WEB_CLIENT_ID`, `HEARTS_GMAIL_WEB_CLIENT_SECRET`: Android 앱이 코드를 요청할 때 쓰는 웹 클라이언트
   - `HEARTS_GMAIL_IOS_CLIENT_ID`: iOS 앱의 클라이언트
5. [Nginx 예시](../deploy/playground.nginx.conf.example)의 `/api/` 블록에 추가한 `connections/gmail` 경로를 서버에 적용한다.

### 새 메일 신호

연결한 Gmail에 메일이 오면 Google이 서버로 신호를 보내고, 서버가 제목과 보낸 사람을 읽는다. [구현](../app/integration/gmail_mail.py)

```text
연결 직후와 하루 한 번: 서버 → Gmail watch (받은편지함이 바뀌면 신호를 보내 달라는 신청, 7일 뒤 만료)
새 메일 → Google Pub/Sub → POST /gmail/push {메일 주소, 이력 번호}
  Google 서명·구독의 서비스 계정·받는 주소 확인 (틀리면 401)
  저장한 위치 다음부터 Gmail에서 읽기 → 최근 20건은 서버 메모리, 위치는 DB
  204 처리함 또는 버림 · 503 일시 장애, Google이 다시 보냄
```

- 웹 Playground에 개인 키로 로그인하고 **실행 설정 → Gmail 새 메일**을 열면 최근 메일의 제목, 보낸 사람, 도착 시각이 보인다. 같은 소유자의 키로 연결한 Gmail만 보인다. 앱용 API는 아직 없다.
- 신호가 누락되면 다음 신호나 하루 한 번의 신청 때 함께 읽는다. Gmail이 이력을 지울 만큼 오래 읽지 못했으면 그 사이의 메일은 건너뛰고 지금부터 읽는다.
- 기본값으로는 모델을 부르지 않는다. 아래 시험을 켜도 메일이나 일정을 바꾸지 않는다. 알림은 시험 대상 메일만 보낸다.

서버에서 켜는 순서. Gmail 연결을 먼저 켠다.

1. `0009_mail_notices`까지 적용한다.
2. Google Cloud `hearts-dev`에서 Pub/Sub API를 켜고 topic을 만든다. `gmail-api-push@system.gserviceaccount.com`에 그 topic의 게시 권한을 준다([Gmail 안내](https://developers.google.com/workspace/gmail/api/guides/push)).
3. [Nginx 예시](../deploy/playground.nginx.conf.example)의 `location = /gmail/push`를 서버에 적용한다.
4. `/opt/hearts/.env`에 두 값을 모두 넣고 서버를 다시 시작한다. 일부만 넣으면 시작하지 않는다.
   - `HEARTS_GMAIL_PUSH_TOPIC`: `projects/<프로젝트>/topics/<이름>`
   - `HEARTS_GMAIL_PUSH_ACCOUNT`: 신호에 서명할 서비스 계정의 이메일
5. push 구독을 만든다. 주소와 audience는 모두 `https://<PLAYGROUND_HOST>/gmail/push`이고, 인증에 4의 서비스 계정을 고른다([인증 안내](https://cloud.google.com/pubsub/docs/authenticate-push-subscriptions)). Google이 IP 주소로 된 push 주소를 받는지는 확인하지 않았다.

#### 새 메일 판단 시험

1. 새 메일 신호를 켠 서버에 `OPENAI_API_KEY`를 설정한다. 본문을 읽으려면 앱에서 `https://www.googleapis.com/auth/gmail.readonly`만 요청해 연결한다. `gmail.metadata`도 함께 받은 토큰은 Google이 본문 요청을 거절한다. 이때 본문 조회 실패가 기록되고 판단은 계속된다.
2. `HEARTS_MAIL_TRIAL_OWNER`에 개인 API 키의 소유자 이름(메일 주소나 키 원문이 아님), `HEARTS_MAIL_TRIAL_MARK`에 시험 제목에만 쓸 6자 이상의 표시를 넣고 서버를 다시 시작한다. 하나만 넣거나 표시가 너무 짧으면 배포 전 검사와 서버 시작이 실패한다. 두 값을 모두 비우면 꺼진다.
3. 그 소유자의 받은편지함에 제목에 표시가 포함된 새 메일이 오면 서버가 한 통씩 [판단](../app/proactivity/mail_run.py)한다. 표시를 아는 누구나 해당 제목으로 보낼 수 있으므로 시험용 계정과 자료만 쓴다. 제목·보낸 사람·도착 시각과, 같은 주소에서 온 메일로 이미 알린 내용(제목·도착 시각·문구)을 OpenAI에 보내며, 모델이 선택하면 해당 메일 본문(앞 8천 자까지)과 본인의 하루 일정·마감도 보낸다. 도구를 고르는 순서는 정해 두지 않는다.
4. 웹의 **Gmail 새 메일 → 새로 고침**에서 판단 중(`running`), 알림 필요(`notify`), 알리지 않음(`quiet`), 추가 질문(`question`), 실패(`failed`)와 문구를 확인한다. **판단 과정**을 펼치면 모델에 새로 보낸 메시지, 선택한 도구와 인자, 결과와 소요 시간, 최종 답변 또는 질문과 선택지를 볼 수 있다. 질문에는 이 화면에서 답할 수 없다. 실행은 대기를 포함해 최대 90초이며 [기록은 최근 메일과 함께 지운다](privacy.md#저장하는-정보).
5. [기기 푸시](kat-calls.md#설정)에 `HEARTS_FCM_KEY_FILE`을 설정했고 그 소유자의 Android 앱이 푸시 토큰을 등록했으면, `notify`와 `question`일 때 휴대폰에 알린다. 푸시에는 `kind="mail"`과 번호만 있다. 앱이 본인 키로 `GET /api/runs/mail-notices/{notice_id}`에서 문구를 읽어 알림을 만든다. 같은 메일은 한 번만 알리고 2시간이 지나면 보내지 않는다. 같은 주소에서 앞서 알린 일을 정정·변경·취소하는 메일이 오면 모델이 `replace_notice`로 옛 알림을 고른다. 새 알림은 새 번호로 보내고 응답의 `replaces`에 같은 일의 옛 번호를 모두 담는다. 앱은 새 알림을 띄우고 화면에 남은 옛 알림을 지운다. 옛 번호는 404가 되며 아직 보내지 않았으면 보내지 않는다. 다른 주소에서 온 정정은 묶지 않고 따로 알리므로 옛 알림이 함께 남을 수 있다. 정정 내용을 암호화하지 못한 채 약 36초가 지나면 옛 알림을 "메일을 직접 확인해 주세요"로 바꾼다. 문구는 [암호화해 30일 동안 저장](../app/integration/mail_notices.py)하므로 서버를 다시 켜도 조회할 수 있다. 문구와 발송 요청은 한 트랜잭션으로 저장한다. DB나 KMS 장애로 실패하면 약 13분 동안 다섯 번 더 시도한다. 그사이 서버가 꺼지면 그 알림은 보내지 못한다. Gmail을 끊거나 다시 연결했거나 30일이 지났으면 404, 지금 복호화할 수 없으면 503이다. iOS에는 아직 보내지 않는다. 서버 로그의 `mail_judgment status=…`와 `mail_notice status=queued`(다시 시도 중이면 `retry`)로 어디까지 진행됐는지 확인한다.
6. 시험 대상이 채팅에서 "그래서 어디로 가?"처럼 알림에 관해 물으면 모델이 [`get_mail_notices`](../app/runtime/mail_notices.py)로 남아 있는 알림의 문구·제목·보낸 사람·도착 시각을 조회한다. 메일 본문은 읽지 않는다. 다른 소유자의 채팅에는 이 도구가 없다. 새 메일 알림을 저장한 [같은 곳](../app/integration/mail_notices.py)에서 최신순으로 최대 20건을 읽으므로 서버를 다시 켜도 답할 수 있다. 휴대폰으로 보내기로 한 알림만 저장되므로 기기 푸시를 켜지 않은 서버에서는 조회할 것이 없다. 문구에 없는 내용, 알리지 않기로 한 메일, 30일이 지난 알림에 관해서는 답하지 못한다. DB나 KMS 장애로 읽지 못하면 알림이 없다고 하지 않고 확인하지 못했다고 답하게 한다.

### Iris의 답변 신고와 회원탈퇴

- `POST /api/answer-reports`는 인증한 개인 키로 `message_id`(앱 말풍선 UUID), `reason`(unsafe, inaccurate, privacy, offensive, other), `answer`(최대 8천 자), 선택한 `details`(500자)를 받는다. 200과 `report_id`를 확인한다. 같은 사용자의 같은 답변을 똑같이 다시 보내면 접수 번호를 돌려준다. 내용을 바꾸면 409, 24시간 동안 보관 중인 신고가 50건이면 429다.
- 관리자 Basic 인증으로 `GET /admin/developer/answer-reports`에서 오래된 미처리 신고 50개를 읽는다. 답변과 설명은 사용자가 입력한 신뢰할 수 없는 일반 텍스트로만 표시한다. 처리 후 `DELETE /admin/developer/answer-reports/{report_id}`로 지운다. 앱 키로는 읽거나 처리할 수 없다.
- `DELETE /api/account`는 개인 키와 `X-Confirm-Deletion: delete`를 요구한다. 승인한 본인의 공개 소셜 가입 계정과 API·웹 기록을 함께 지우고 204를 반환한다. 팀 관리 계정은 403, 다른 요청이나 통화가 진행 중이면 409, 영구 저장소를 확인할 수 없으면 503이다. 204 전에 완료를 표시하지 않는다. 삭제 범위는 [처리 현황](privacy.md#iris-답변-신고와-회원탈퇴)을 따른다.
- 번들 ID 전환 중에는 서버의 `HEARTS_APPLE_CLIENT_ID`를 쉼표로 구분해 설정할 수 있다. 개별 ID 토큰은 정확히 한 개의 허용된 문자열 aud를 가져야 한다.
