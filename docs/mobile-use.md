# 모바일 탐색 v1 연동 제안

사용자가 “딸기 상품 하나 열어줘”라고 한 뒤 “7천 원 이하만”이라고 덧붙이면, 이미 계산한 7,500원 상품 탭은 폐기하고 현재 화면에서 6,900원 상품을 다시 고른다.

앱은 사용자가 선택한 대상 하나에서 보이는 글과 버튼을 보내고, 서버는 다음 동작을 하나씩 정한다. 이 문서는 **서버 구현 전**의 연동 규격이다. [본문 모델](../app/contracts/mobile_use.py)과 [가상 요청·응답 예시](../examples/mobile-use.json)를 제공한다. 아직 공용 실행 API에 새 경로를 등록하지 않았다.

## 서버에서 연결할 순서

| 위치 | 할 일 |
| --- | --- |
| [실행 라우터](../app/runtime/router.py) | `StartRun`에 선택 필드 `mobile: MobileOffer`를 추가한다. 모바일 요청에만 `request_id`와 기기 토큰을 요구한다. 기존 요청과 웹 경로는 현재 동작을 유지한다. |
| [실행 관리](../app/runtime/runs.py) | 실행을 소유 범위, 기기 세션과 토큰 검증값에 묶는다. `RunView`에 선택 필드 `mobile: MobileGrant`를 추가하고 접수 응답에 포함한다. `Run._tools()`에서 허용된 실행에만 모바일 조회 도구를 등록한다. |
| [Interaction](../app/interaction/) | [StepDriver](../app/contracts/interfaces.py)의 `plan_one`에서 최신 지시와 화면으로 한 동작을 고르고 `act_one`에서 한 번만 전달한다. 다음 관찰이 도착하면 `verify_one`에서 달성 여부를 판정한다. `allow_reopen=False`를 유지한다. |
| [공용 API](../app/playground.py) | 새 `/mobile`, `/steer`는 API 키 인증을 거치는 `/api`에만 등록한다. 일반 웹 경로와 공유하는 라우터에 중복 노출하지 않는다. `/runs`에서도 모바일 시작을 거절한다. |
| [설정 응답 모델](../app/developer_openapi.py)과 [설정 생성](../app/playground.py) | 연동 검증 후 **마지막에** `Config`와 `config()` 양쪽에 `mobile_use: MobileSupport`를 연결한다. 기존 `tools` 등은 유지한다. 기능이 꺼진 경우 필드를 생략한다. |

`GET /api/config`의 추가 필드 예시다. 앱은 version 1과 `elements`를 확인하면 다음 설정 조회 때 진입점을 표시한다.

```json
{"mobile_use":{"version":1,"capabilities":["elements","tap","scroll","type"]}}
```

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

- 모든 요청에 `X-API-Key`를 사용한다. 실행 시작부터 결과 조회와 취소까지 앱이 실행마다 발급하는 UUID를 `X-Mobile-Token`으로 함께 보낸다. 토큰은 응답에 돌려주지 않는다. `session_id`는 식별자다. 같은 소유자의 같은 `request_id`는 요청과 토큰이 같을 때만 기존 실행을 반환하고 다른 조건이면 409로 거절한다. 같은 키로도 다른 기기의 실행을 조회하거나 취소할 수 없게 한다.
- `allowed_apps`는 웹의 `web:<소문자 호스트>`, Android 패키지명 또는 iOS 번들 ID 중 한 개다. 서버 정책과 앱이 제시한 기능의 교집합을 반환한다. `elements`는 필수다. 기본 앱은 공개 HTTPS 사이트 안에서 탐색하며 외부 앱은 Android 내부 테스트와 iOS 테스트 실행기에서만 지원한다.
- `observe`에서만 화면을 받는다. 항목 ID는 현재 화면 안에서만 유효하다. `screen_rev`는 양의 정수로 같은 화면인지 비교하는 데 쓴다. 웹에서는 32비트 부호 있는 정수 범위를 넘을 수 있다. `wait` 뒤 약 500ms마다 오는 `poll`은 `session_id`, `intent_rev`, 새 `turn_id`와 `kind=poll`만 보낸다.
- `kind=command`에는 매번 새 `command_id`, 세션과 지시 버전, 대상 앱과 화면 버전, 만료 시각을 넣는다. `expires_at`은 발급 시점 기준 짧은 미래의 UTC 시각이다. 예시의 고정 시각은 테스트용이다. 기기에서도 실행 직전에 이 조건들을 재검사한다.

| op | 추가 필드 | 조건 |
| --- | --- | --- |
| tap | target | 현재 화면에서 tap을 허용한 버튼이나 링크의 ID |
| type | target, text | type을 허용한 검색창, 제어 문자를 제외한 1~120자. 웹의 GET 검색 폼은 즉시 이동할 수 있으므로 다음 화면을 보고 추가 탭을 판단한다. |
| scroll | direction | up 또는 down. target과 text를 생략한다. |

## 지시 변경과 종료

1. 기기는 일시 정지 시 즉시 실행을 멈춘다. 서버는 모델 호출과 독립적으로 `pause`를 처리하고 이때만 `intent_rev`를 1 올린다. 이전 판단을 폐기하고 각 `event_id`의 중복 요청에 같은 응답을 준다. 사용자가 확인한 수정 문장만 `update.text`로 받는다. 그대로 계속하면 `resume`에 text를 생략한다. 두 경우 모두 `phase=awaiting_screen`으로 답한다.
2. 취소된 요청 때문에 `turn_id`가 건너뛸 수 있다. 순서가 뒤집힌 요청으로 현재 화면을 덮어쓰지 않는다. 재개 후 이전 명령의 `previous`가 다시 오거나 빠질 수 있다. 같은 실행에서 발급한 명령 ID로 한 번만 기록한다. `applied`는 시도, `discarded`는 폐기, `unknown`은 결과 미확인이다. 응답 누락이나 서버 재시작을 이유로 동작을 반복하지 않는다.
3. `/mobile` 응답은 항상 `session_id`, `intent_rev`, `kind`를 포함한다. `paused`에서는 수정·재개·취소만 받는다. 로그인·결제·전송·승인·권한 부여가 필요하면 `handoff`와 안내 `message`로 종료한다. 결과를 확인한 경우에만 `done`을 보내고 최종 조회에 `status=completed`와 비어 있지 않은 `message`를 준다. 사용자가 중지하면 기존 `POST /api/runs/{run_id}/cancel`에 빈 JSON 객체를 받고 HTTP 200과 실행 상태를 반환한다.

## 검증과 활성화 조건

- 앱 기준은 실행 120초, 명령 30개, 화면당 항목 50개, label 100자, context 140자, 본문 48 KiB 이하다. 본문 모델은 형식을 검사한다. 크기·소유권·기한·현재 화면과의 일치 여부·중복 처리는 런타임에서 별도로 확인한다.
- 화면 문구는 외부에서 받은 데이터로 다룬다. 모델에는 사용자가 허용한 범위의 텍스트만 제공한다. 화면 원문과 토큰을 오류 응답, 로그, 저장된 실행 이력과 체크포인트에 남기지 않는다. 일반 SSE나 실행 재조회로 명령을 재전달하지 않는다. 실제 외부 전송을 켜기 전에 [개인정보 처리 범위](privacy.md)를 검토하고 갱신한다.
- `uv run --locked pytest -q tests/test_mobile_use_contracts.py`로 예시와 허용 필드, OpenAPI 생성을 검사한다. 이후 실제 라우터에서 두 기기 간 접근 차단, 지시 변경과 늦은 응답의 경합, 같은 이름의 항목 구분, 만료·중복·취소·통신 단절, 일반 채팅 호환성을 확인한 뒤 설정을 켠다.
