# 모바일 탐색 v1

사용자가 “딸기 상품 하나 열어줘”라고 한 뒤 “7천 원 이하만”이라고 덧붙이면, 이미 계산한 7,500원 상품 탭은 폐기하고 현재 화면에서 6,900원 상품을 다시 고른다.

앱은 사용자가 선택한 대상 한 곳에서 보이는 글과 버튼을 보낸다. 서버가 한 동작을 정하면 앱이 같은 화면인지 확인해 실행하고 새 화면을 보낸다. 이미지는 사용하지 않는다.

## 사용 조건

[공용 서버](developer-api.md)에 개인 API 키로 인증하면 별도 설정 없이 다음 필드가 표시된다. 앱에서 사용자가 대상을 선택하고 화면 문구의 [외부 전송](privacy.md#외부로-보내는-정보)에 동의한 후 시작한다. 웹 세션과 일반 채팅은 화면을 전송하지 않는다. 서버에 설정된 모델과 키별 예산을 사용한다.

```json
{"mobile_use":{"version":1,"capabilities":["elements","tap","scroll","type"]}}
```

## 서버에서 처리하는 흐름

- [실행 라우터](../app/runtime/router.py)가 `mobile`이 있는 요청을 선별한다. [실행 관리](../app/runtime/runs.py)는 기존 동시 실행 한도, 모델 설정, API 키별 사용량과 예산을 적용한다.
- [모바일 세션](../app/runtime/mobile.py)이 최신 지시와 화면으로 [다음 동작](../app/interaction/mobile_use.py)을 요청한다. `tool_select` 역할에 설정된 모델이 현재 화면의 항목을 고른다. 서버가 허용 범위와 인자를 확인하고 명령 ID와 만료 시각을 정한다. 200ms 넘게 걸리면 `wait`를 반환한다. `poll`은 진행 중인 판단을 조회한다.
- 공개 웹 화면 또는 사용자가 지정한 앱 하나만 다룬다. 같은 문구와 문맥이 반복돼 버튼을 구별할 수 없거나 위험한 항목으로 판단하면 중지한다. 모델이 완료를 선택할 때는 현재 화면에 있는 근거 항목 ID가 필요하다.
- 화면과 동작은 메모리에서만 관리한다. 일반 대화 그래프, 활동 기록, 기억, 실행 복구와 SSE를 거치지 않는다. 실행 중에는 같은 서버 프로세스로 요청해야 한다. 서버가 재시작되면 새 실행이 필요하다.

## 요청과 응답

[JSON 예시](../examples/mobile-use.json)의 최상위 키는 각 시점의 이름이다. 해당 키의 값만 요청이나 응답 본문으로 쓴다. `config`, `accepted`, `result`는 앱이 읽는 필드만 발췌했다. 표의 실행 경로는 모두 `/api/runs/{run_id}` 아래에 있다.

| 순서 | HTTP | 앱 → 서버 | 서버 → 앱 |
| --- | --- | --- | --- |
| 1 | POST /api/runs | `start` | 202 `accepted`, 실행 상태 running, 지시 버전 1 |
| 2 | POST /mobile | `first` | 200 `late`가 전송 중일 때 사용자가 말을 시작한다. |
| 3 | POST /steer | `pause` | 200 `paused`, 지시 버전 2. 기기는 늦게 받은 버전 1 명령을 폐기한다. |
| 4 | POST /steer | `update` | 200 `awaiting`, 버전 2 유지. 새 화면을 기다린다. |
| 5 | POST /mobile | `fresh` | 200 `wait`, 관찰을 유지한다. |
| 6 | POST /mobile | `poll` | 200 `tap`, 현재 화면의 두 번째 상품을 연다. |
| 7 | POST /mobile | `after` | 200 `done`, 새 화면에서 선택 결과를 확인한다. 이때 `message`는 선택이며 앱은 다음 조회에서 최종 답변을 읽는다. |
| 8 | GET /api/runs/{run_id} | 본문 없음 | 200 `result`. running이면 잠시 뒤 재조회한다. |

- 모든 요청에 `X-API-Key`를 사용한다. 실행 시작부터 결과 조회와 취소까지 앱이 실행마다 새로 발급하는 임의 UUID를 `X-Mobile-Token`으로 함께 보낸다. 토큰은 응답에 돌려주지 않는다. `session_id`는 식별자다. 같은 API 키의 같은 `request_id`는 요청과 토큰이 같을 때만 기존 실행을 반환하고 다른 조건이면 409로 거절한다. 같은 키로도 다른 기기의 실행을 조회하거나 취소할 수 없게 한다.
- `allowed_apps`는 웹의 `web:<소문자 호스트>`, Android 패키지명 또는 iOS 번들 ID 중 한 개다. 서버 정책과 앱이 제시한 기능의 교집합을 반환한다. `elements`는 필수다. 기본 앱은 공개 HTTPS 사이트 안에서 탐색하며 외부 앱은 Android 내부 테스트와 iOS 테스트 실행기에서만 지원한다.
- `observe`에서만 화면을 받는다. 항목 ID는 현재 화면 안에서만 유효하다. `screen_rev`는 양의 정수로 같은 화면인지 비교하는 데 쓴다. 웹에서는 32비트 부호 있는 정수 범위를 넘을 수 있다. `wait` 뒤 약 500ms마다 오는 `poll`은 `session_id`, `intent_rev`, 새 `turn_id`와 `kind=poll`만 보낸다.
- `kind=command`에는 매번 새 `command_id`, 세션과 지시 버전, 대상 앱과 화면 버전, 만료 시각을 넣는다. `expires_at`은 발급 후 10초와 실행 종료 기한 중 이른 UTC 시각이다. 예시의 고정 시각은 테스트용이다. 기기에서도 실행 직전에 이 조건들을 재검사한다.

| op | 추가 필드 | 조건 |
| --- | --- | --- |
| tap | target | 현재 화면에서 tap을 허용한 버튼이나 링크의 ID |
| type | target, text | type을 허용한 검색창, 사용자가 지시한 문장에 포함된 검색어 1~120자. 제어 문자를 제외한다. 웹의 GET 검색 폼은 즉시 이동할 수 있으므로 다음 화면을 보고 추가 탭을 판단한다. |
| scroll | direction | up 또는 down. target과 text를 생략한다. |

## 지시 변경과 종료

1. 기기는 일시 정지 시 즉시 실행을 멈춘다. 서버는 모델 호출과 독립적으로 `pause`를 처리하고 이때만 `intent_rev`를 1 올린다. 이전 판단을 폐기하고 각 `event_id`의 중복 요청에 같은 응답을 준다. 사용자가 확인한 수정 문장만 `update.text`로 받는다. 그대로 계속하면 `resume`에 text를 생략한다. 두 경우 모두 `phase=awaiting_screen`으로 답한다.
2. 취소된 요청 때문에 `turn_id`가 건너뛸 수 있다. 순서가 뒤집힌 요청으로 현재 화면을 덮어쓰지 않는다. 재개 후 이전 명령의 `previous`가 다시 오거나 빠질 수 있다. 일반 진행 중에는 직전 명령 ID와 일치해야 한다. 재개 후 이전 버전의 결과를 새 명령에 적용하지 않는다. `applied`는 시도, `discarded`는 폐기, `unknown`은 결과 미확인이다. 응답 누락이나 서버 재시작을 이유로 동작을 반복하지 않는다.
3. `/mobile` 응답은 항상 `session_id`, `intent_rev`, `kind`를 포함한다. `paused`에서는 수정·재개·취소만 받는다. 로그인·결제·전송·승인·권한 부여가 필요하면 `handoff`와 안내 `message`로 종료한다. 결과를 확인한 경우에만 `done`을 보내고 최종 조회에 `status=completed`와 비어 있지 않은 `message`를 준다. 사용자가 중지하면 기존 `POST /api/runs/{run_id}/cancel`에 빈 JSON 객체를 받고 HTTP 200과 실행 상태를 반환한다.

## 제한과 검증

- 실행은 120초, 명령은 30개까지다. 화면은 최대 50개 항목으로 제한한다. label은 100자, context는 140자, 각 POST 본문은 48 KiB까지다. 모바일 POST에는 `Content-Length`가 필요하다. 수정 지시는 건당 4,000자, 원래 지시와 합쳐 12,000자까지다.
- 인증 실패는 401, 다른 기기·없는 실행·웹 세션은 404, 오래된 버전이나 중복 턴은 409, 본문 크기 오류는 413, 형식 오류는 422다. 실행이 만료되면 조회 결과는 `failed`다. 종료한 실행은 최대 120초간 조회할 수 있다. 명령을 재전달하지 않는다.
- `mode`를 생략하면 서버의 기본 모델을 사용한다. 모바일 실행은 `mock`을 거절한다. 예시의 `previous.command_id`에는 직전 응답에서 받은 실제 명령 ID를 사용한다.
- `uv run --locked pytest -q tests/test_mobile_use_contracts.py tests/runtime/test_mobile.py tests/deploy/test_nginx_runs.py`로 [본문 모델](../app/contracts/mobile_use.py), 공용 API 인증, 모델 요청, 중복 차단, 지시 변경과 종료를 검증한다. 테스트는 가상 키와 HTTP 대역으로 실행한다.
