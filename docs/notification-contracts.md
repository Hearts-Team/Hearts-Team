---
scope: 치과 예약 변경과 건강검진 신규 예약을 알림에서 처리할 때 앱과 서버, 서버 모듈 사이의 규격
status: 2026-12-27 팀 검토용 초안. 합의 전이며 API 배포나 실기기 검증을 뜻하지 않음
authority: 제안한 필드와 타입은 app/contracts/notification.py, 호출은 app/contracts/interfaces.py가 기준이다. 현재 서비스 동작은 기존 라우터와 docs/interfaces.md를 따른다
read_when: 알림 수신, 선제 제안, 예약 승인, 전화 결과와 일정 반영을 연결할 때
---

# 알림으로 예약하기: 공통 규격 제안

**`확인해보기`는 조사만 한다. 다음 알림에서 사용자가 고른 범위 안에서만 전화한다.** 예약을 확정했는지와 캘린더에 반영했는지는 따로 알린다.

이 PR은 [Pydantic 모델](../app/contracts/notification.py), [Python Protocol](../app/contracts/interfaces.py), 예시와 검증 테스트를 제공한다. 기존 API, 저장소, 외부 전송은 바꾸지 않는다. 아래의 **신규** 경로와 **확장** 필드는 지금 서버에 보내지 않는다.

## 담당별로 가져다 쓸 것

| 담당 | 먼저 연결할 것 | 확인할 사례 |
| --- | --- | --- |
| 안도현 · Interaction | `IncomingNotification` 전송, `PushNotification` 수신, `BookingApproval` 표시와 `BookingDecision` 전송 | iPhone과 Android에서 알림을 눌러도 앱 화면을 열지 않고 끝나는가? |
| 윤진훈 · Integration | `NotificationIngestion`, `BookingCalendar` | 일정이 바뀐 뒤 옛 승인으로 덮어쓰지 않는가? |
| 유종건 · Proactivity | `ProposalService`, `NotificationService` | 즉시 알려야 할 충돌과 마감을 찾고 광고와 해결된 일에는 조용한가? |
| 김현광 · Runtime | `BookingRuntime`, `BookingResult` | 문의와 확정을 구분하고 재시작 후에도 같은 전화가 다시 나가지 않는가? |
| 조진근 · Memory | `PreferenceStore`, 기존 `Context`와 `OperationStore` | 취향은 후보에만 반영하고 같은 변경의 실행권은 한 번만 주는가? |

### 예시를 읽는 법

- [치과 예약 변경](../examples/notifications/dental.json): 4월 9일 오후 3시 팀 회의와 별도의 치과 일정이 이미 있다. 11일 오후와 12일 오전 중에서 12일 오전 11시로 옮긴다. 회의가 아니라 **치과 일정**을 수정한다.
- [건강검진 신규 예약](../examples/notifications/checkup.json): 26일 밸런스 게임에서 오전을 골랐다. 30일에 다음 날 마감 문자를 받으면 바로 제안한다. 31일 오전 10시 30분 예약만 확정하고 캘린더에는 쓰지 않는다.

파일의 최상위 키는 **각 요청과 응답을 나누는 예시용 이름**이다. 파일 전체를 전송하지 않는다. 예를 들어 앱의 첫 요청 본문은 `notification`, 두 번째 알림에서 선택한 본문은 `decision`이다. 모두 가상 자료이며 전화번호는 발신용이 아니다.

```python
import json
from pathlib import Path
from app.contracts import BookingDecision, IncomingNotification

scene = json.loads(Path("examples/notifications/dental.json").read_text(encoding="utf-8"))
notice = IncomingNotification.model_validate(scene["notification"])
decision = BookingDecision.model_validate(scene["decision"])
print(decision.model_dump_json(exclude_none=True))
```

모델의 `model_json_schema()`로 앱 개발에 쓸 JSON Schema를 얻는다. 실제 라우터에 연결한 뒤에는 [공용 OpenAPI](developer-api.md)를 쓴다. 두 예시는 `uv run --locked pytest -q tests/test_notification_contracts.py`로 확인한다.

## 앱과 서버의 HTTP 약속

공용 개발 API 기준이다. 기존 인증으로 서버가 `Scope`를 정한다. 본문에 사용자 ID, 계정 ID, 권한을 받지 않는다. UUID는 문자열, 시각은 `2030-04-12T11:00:00+09:00`처럼 시간대가 있는 RFC 3339 문자열이다. 단축어에 공용 API 키를 넣지 않는다.

| 구분 | 요청 | 본문 | 성공 응답 |
| --- | --- | --- | --- |
| 신규 | `PUT /api/devices/{device_id}` | `DeviceRegistration` | 204. 설치별 UUID에 현재 토큰 연결 |
| 신규 | `DELETE /api/devices/{device_id}` | 없음 | 204. 로그아웃, 수신 철회 시 해제 |
| 신규 | `POST /api/notifications` | `IncomingNotification` | 202 `{"event_id":"<UUID>"}`. 수신 기록 후 반환. 제안이 없을 수도 있음 |
| 신규 | `GET /api/proposals/{proposal_id}` | 없음 | 200 `Proposal` |
| 신규 | `POST /api/proposals/{proposal_id}/check` | `ProposalCheck` | 202 `{"run_id":"<UUID>"}`. `GET /api/runs/{run_id}`로 조회 |
| 신규 | `GET /api/pending` | 없음 | 200 `BookingApproval[]`. 현재 사용자의 유효한 예약 승인만 반환 |
| 신규 | `POST /api/preferences/answers` | `PreferenceAnswer` | 204. 서버가 발급한 질문과 선택지를 대조 |
| 확장 | `POST /api/runs/{run_id}/decision` | 예약에는 `BookingDecision`, 나머지는 기존 `DecideRun` | 200 `RunView`. 결정 접수이지 예약 완료가 아님 |
| 확장 | `GET /api/runs/{run_id}` | 없음 | 200 `RunView`. 예약일 때 `booking_approval` 또는 `booking_result`로 해당 모델 제공 |

기존 실행 조회, SSE, 추가 질문과 취소는 [실행 API](interfaces.md)를 따른다. `/answer`는 승인이 아니다. `check`는 `Task.source="proactive"`로 시작한다. 입력 문장을 사용자 지시로 실행하지 않는다. 별도의 수동 전화 API로 새 발신을 만들지 않는다.

### 수신과 전달

- `device_id`는 등록한 설치의 ID다. 앱은 알림 하나를 처음 전송할 때 `request_id`를 만들고 재전송 때 유지한다. `check`는 별도 요청 ID를 쓴다. 서버는 소유자와 요청 종류별로 같은 ID와 같은 본문에는 기존 응답을, 다른 본문에는 409를 반환한다. 여러 기기가 같은 제안을 눌러도 제안 한 건에 실행 한 건만 만든다.
- 시연은 선택한 문자 앱과 가상 발신자만 허용한다. `excerpt`는 판단에 필요한 발췌다. 전체 본문, 인증번호, 친구 대화는 보내지 않는다. `repr=False`는 저장과 로그를 차단하지 않는다. 원문을 로그나 `Event.payload`에 복사하지 않는다. `Event`에는 `source`, `event_type="notification_received"`, 수신 시각과 중복 식별 근거를 두고 `payload`에는 아래 `NotificationFacts`만 담는다. 판단에 실패하면 지어내지 않는다.
- `NotificationFacts` 예: `{"subject":"가상치과 예약","starts_at":"2030-04-09T15:00:00+09:00"}`. `subject`는 짧은 업무명이다. 연락처는 `resource_id`로 소유자 범위 안에서 다시 확인한다. 시연에서는 미리 등록한 가상 기관과 팀원 번호만 사용한다. 발췌에 포함된 번호만 믿고 발신하지 않는다.
- `Proposal`은 표시용이다. 서버는 `proposal_id`에 소유자, 근거 `event_id`, 충돌 일정 또는 마감, 해결 여부를 연결한다. 문자 재전송과 **다른 문자로 같은 예약을 또 알리는 경우**를 구분한다. 이미 처리했거나 유효기간이 지났으면 새 제안을 보내지 않는다.
- `pushes`는 전송 서비스에 넘기는 공통 참조다. `proposal`은 `proposal_id`로 제안을 조회하고, `approval`은 `GET /api/pending`에서 `approval_id`로 찾고, `result`는 `run_id`로 결과를 조회한다. 인증 후 필요한 내용만 표시한다. 오래된 알림이 새 상태를 덮지 않는다. 외부 푸시에 원문, 이름, 생년월일, 전화번호를 싣지 않는다.
- iPhone은 [단축어 알림 자동화](https://support.apple.com/en-us/149045)와 [미리 등록한 버튼](https://developer.apple.com/documentation/usernotifications/declaring-your-actionable-notification-types), Android는 알림 접근 허용과 [FCM 데이터 메시지](https://firebase.google.com/docs/cloud-messaging/android/receive)를 기준으로 검토한다. 백그라운드 조회가 실패하면 민감한 내용이나 실행 버튼 없이 앱에서 확인하도록 안내한다. 푸시 도착은 완료의 증거가 아니다.

## 서버에서 지킬 약속

**알릴 때.** Integration은 `IncomingNotification`을 한 번 해석해 `Event`로 넘긴다. `NotificationFacts`의 `starts_at`은 예약 시작이고 `deadline`은 일을 마쳐야 할 기한이다. Proactivity는 미리 동기화한 `CalendarSnapshot`과 비교한다. 조회 기간 밖이거나 동기화 실패라면 빈 시간으로 취급하지 않는다. 건강검진은 마감이 임박하면 수신 시 판단한다. 취향은 본인의 `PreferenceAnswer`에서 `Context.memories`로 전달한다. 선호 시간은 승인 범위가 아니다.

**확인할 때.** Runtime은 전화 대상, 빈 시간, 기한, 캘린더 권한과 결과 수신 가능 여부만 확인한다. 발신과 쓰기는 금지한다. 번호가 불분명하면 추측하지 않는다. 처리할 수 없으면 이유와 대안을 알린다. 서버는 `approval_id`에 `run_id`, 소유자, 승인 시각 제한, 표시한 조건, 전화번호와 캘린더 대상을 묶어 고정한다. 조건이 바뀌면 새 승인안을 만든다.

| 버튼 | `BookingDecision` | 허용하는 일 |
| --- | --- | --- |
| 가능한 시간만 물어보기 | `approve: true`, `option_id: "inquire_only"` | 전화로 시간만 문의. 개인 식별 정보 제공, 확정과 캘린더 쓰기 금지 |
| 전화해서 확정 | `approve: true`, `option_id: "confirm_within_limits"` | 표시한 상대와 정보, `allowed_windows`, `calendar_effect` 안에서만 실행 |
| 거절 | `approve: false`, `option_id` 생략 | 발신과 쓰기 없이 끝냄 |

**승인할 때.** 범위는 시작을 포함하고 끝을 제외한다. 소요 시간을 알면 전체 예약이 들어가야 한다. 현재 승인 ID, 소유자, 만료, 대상과 조건을 다시 검사한다. 앱이 전화번호나 시간을 덮어쓰는 `edits`는 받지 않는다. 기존 `approve: true`만으로 예약 승인을 대신할 수 없다. 두 기기에서 누르면 첫 결정만 기록한다. 404는 대상 없음 또는 권한 없음, 409는 이미 처리 또는 만료, 422는 잘못된 선택이다. 응답 유실과 503에는 먼저 같은 실행을 조회한다.

**실행할 때.** 한 승인에 포함한 전화와 캘린더 변경에 각각 다른 `operation_id`를 사용한다. 복구 때는 원래 ID를 유지한다. 전화는 기존 [KAT 발신과 결과 대조](kat-calls.md)를, 일정은 [실행권과 원본 재조회](runtime-actions.md)를 따른다. `BookingCalendar`는 기존 `CalendarIntegration`을 확장한다. 변경은 승인한 계정, 일정 ID와 [원본 버전](https://developers.google.com/workspace/calendar/api/guides/version-resources)을 조건으로 한다. 생성은 원본 버전 대신 미리 정한 고유 일정 ID로 확인한다. 변경이 실패해도 임의로 새 일정을 만들지 않는다.

**결과를 알릴 때.** `BookingResult`는 KAT 원문이 아니다. [KAT 도구](https://katcloud.kr/docs/api#agent-tool-api)의 시각 문자열을 서버에서 검증한다. 통화가 끝나도 보고가 없거나 확정 시각을 모르면 `UNKNOWN`이다. 범위 밖 제안은 `ALTERNATIVE`로 돌려주고 다시 승인받는다. `CONFIRMED`는 상대의 명시적 확정을 보고받았다는 뜻이지 예약 시스템을 별도로 조회했다는 뜻은 아니다. [일정 생성](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert)에 필요한 종료 시각이 없으면 승인한 길이가 있는 경우에만 계산한다. 캘린더에 실패하면 `CONFIRMED`와 `calendar: "failed"`를 함께 알린다. 반영 여부를 모르면 `calendar: "unknown"`으로 알리고 재조회한다. 어느 경우에도 자동으로 다시 전화하지 않는다.

## 구현 전에 확인할 것

- **Runtime:** 기존 한 `Action`의 승인을 예약 한 건의 전화와 조건부 일정 반영에 어떻게 연결할지 검토한다. 통화 중 범위 밖 확정 발화를 막을 수 있는지 시험한다. 사후 결과 검증만으로 막을 수 없다. 보장할 수 없으면 문의만 허용한다.
- **Interaction과 Proactivity:** 두 기기에서 잠금 상태, 앱이 닫힌 상태, 푸시 지연과 순서 역전, 다른 기기의 중복 승인, 놓친 요청 복구를 시험한다. 첫 알림까지의 시간을 재고 동기화 허용 지연을 정한다.
- **Integration과 Memory:** 실제 개인정보를 쓰기 전 수집 대상과 기기 내 필터, 발췌의 외부 전송과 폐기, 계정 연결과 해제, 승인 기록의 보관 기간을 합의한다. 구현 PR에서 [개인정보 처리 현황](privacy.md)을 갱신한다.
