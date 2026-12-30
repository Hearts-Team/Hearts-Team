---
scope: 개인 일정과 마감에서 예약 시간을 문의하는 공용 API 및 예약 확정과 변경을 위한 공통 규격 예시
status: 2026-12-27 팀 검토용 초안. 합의 전이며 API 배포나 실기기 검증을 뜻하지 않음
authority: 제안한 필드와 타입은 app/contracts/notification.py 및 booking 계열 모듈, 호출은 app/contracts/interfaces.py가 기준이다. 현재 서비스 동작은 기존 라우터와 docs/interfaces.md를 따른다
read_when: 알림 수신, 선제 제안, 예약 승인, 전화 결과와 일정 반영을 연결할 때
---

# 알림으로 예약 시간 문의하기

**확인해보기는 조사만 한다. 사용자가 문의를 승인한 뒤에만 전화한다.** 공용 서버는 예약 확정, 변경, 취소, 본인 정보 제공 및 일정 수정을 허용하지 않는다. 서버가 허용한 [시험 번호](kat-calls.md#시험-번호에만-예약-확정하기)에만 예약 확정과 변경 전화를 걸고, 변경이 확정된 본인 일정의 시각을 옮긴다.

[공용 서버 설정](kat-calls.md#예약-제안에서-가능한-시간만-문의하기)과 [개인 일정 등록](developer-api.md#개인-일정과-마감)을 먼저 확인한다. 서버는 사용자별 DB 원본에서 제안을 만들고 승인과 [결과 갱신](reusable-actions.md#종료-판정과-결과-갱신)을 처리한다. 아래 치과·검진 예시의 본인 정보 제공을 포함한 예약 확정과 일정 변경은 공통 규격 시험에서만 다룬다.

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
| 신규 | `PUT /api/devices/{device_id}` | `DeviceRegistration` | 204. 설치별 UUID, 플랫폼과 선택적 토큰 등록. [순번](#수신과-전달)이 늦거나, 같은 순번으로 다른 등록을 보내면 409 |
| 신규 | `DELETE /api/devices/{device_id}` | 없음. 선택적인 쿼리 `sequence` | 204. 로그아웃, 수신 철회 시 해제. 순번이 늦으면 409 |
| 신규 | `POST /api/notifications` | `IncomingNotification` | 202 `{"event_id":"<UUID>","proposal_ids":[]}`. 제안 ID 목록은 비어 있을 수 있음 |
| 신규 | `GET /api/proposals` | 없음 | 200. 원본과 기한이 유효하고 보류·해결되지 않은 본인의 `Proposal[]` |
| 신규 | `GET /api/proposals/{proposal_id}` | 없음 | 200 `Proposal`. 이미 확인을 시작했거나, 만료되었거나, 원본이 바뀐 제안은 409. 확인을 시작했다면 `GET /api/pending`이나 같은 제안의 `check`로 진행 중인 실행을 찾음 |
| 신규 | `PUT /api/proposals/{proposal_id}` | `ProposalInquiry` | 200. `inquiry_needed`가 있는 제안에 문의처와 희망 시간을 더하고, 문의할 수 있는 새 `Proposal`을 반환. 등록할 수 없는 값은 422이며 고쳐서 다시 보낼 수 있음. [앞선 확정 전화와 겹치는 희망 시간](kat-calls.md#시험-번호에만-예약-확정하기)도 같음 |
| 신규 | `POST /api/proposals/{proposal_id}/check` | `ProposalCheck` | 202 `{"run_id":"<UUID>"}`. `GET /api/runs/{run_id}`로 조회 |
| 신규 | `GET /api/pending` | 없음 | 200. 버전 2는 `BookingApprovalView[]`, 기존 형식은 `BookingApproval[]`. 현재 사용자의 유효한 예약 승인만 반환 |
| 신규 | `POST /api/runs/memory/answers` | `PreferenceAnswer` | 204. [오늘의 친해지기 답](interfaces.md#오늘의-친해지기-답-기억하기)을 기억에 저장 |
| 확장 | `POST /api/runs/{run_id}/decision` | 예약에는 `BookingDecision`, 나머지는 기존 `DecideRun` | 200 `RunView`. 결정 접수이지 예약 완료가 아님 |
| 확장 | `GET /api/runs/{run_id}` | 없음 | 200 `RunView`. 버전 2의 승인 상태는 `booking_state`, 종료 결과는 `result_version`과 선택 필드 `booking_result`로 제공 |
| 확장 | `GET /api/runs/{run_id}/events` | 없음 | SSE의 마지막 `result`에 조회와 같은 `RunView` 제공 |

기존 실행 조회, SSE, 추가 질문과 취소는 [실행 API](interfaces.md)를 따른다. `/answer`는 승인이 아니다. `check`는 `Task.source="proactive"`로 시작한다. 입력 문장을 사용자 지시로 실행하지 않는다. 별도의 수동 전화 API로 새 발신을 만들지 않는다.

### 수신과 전달

- `device_id`는 등록한 설치의 ID다. 앱은 알림 하나를 처음 전송할 때 `request_id`를 만들고 재전송 때 유지한다. `check`는 별도 요청 ID를 쓴다. 서버는 소유자와 요청 종류별로 같은 ID와 같은 본문에는 기존 응답을, 다른 본문에는 409를 반환한다. 여러 기기가 같은 제안을 눌러도 제안 한 건에 실행 한 건만 만든다.
- 로그아웃 전에 보낸 등록이 해제보다 늦게 도착하면 로그아웃한 휴대폰에 알림이 갈 수 있다. 앱은 `device_id`와 같은 곳에 순번을 저장하고, 등록과 해제를 구분하지 않고 새 요청마다 1씩 늘려 `sequence`로 보낸다. 보내기 전에 저장해야 앱이 중간에 꺼져도 같은 순번을 다른 요청에 쓰지 않는다. 등록은 본문에, 해제는 `?sequence=3`처럼 쿼리에 넣는다. 응답을 받지 못해 같은 요청을 다시 보낼 때는 순번을 유지한다. 로그아웃은 응답을 받을 때까지 다시 보낸다. 해제가 끝내 도착하지 않으면 서버는 등록된 기기로 본다. 다른 사용자로 로그인해도 순번을 이어 쓴다. 순번이 없는 요청은 도착한 순서대로 처리한다. 휴대폰 시각은 되돌아갈 수 있어 순번으로 쓰지 않는다.
- 서버는 이미 처리한 요청보다 순번이 작으면 적용하지 않고 409를 반환한다. 순번이 같은 등록은 사용자, 플랫폼, 토큰이 모두 같은 재전송만 받고, 하나라도 다르면 409를 반환한다. 순번이 같은 등록과 해제는 해제를 나중 요청으로 본다. 본문은 `{"detail":"…","sequence":20}`이며 `sequence`는 마지막으로 처리한 순번이다. 그 뒤에 새 요청을 만든 옛 요청이면 버린다. 앱이 만든 가장 최근 요청이 409를 받았다면 백업 복원 등으로 순번이 뒤처진 것이다. 받은 값에 1을 더해 저장하고 다시 보낸다. 로그아웃도 이렇게 다시 보내야 기기가 해제된다. 받은 값이 상한인 2의 53제곱 - 1이면 더 늘릴 수 없다. 앱은 그 순번으로 기존 `device_id`를 해제해 토큰을 지운 뒤, `device_id`를 새로 만들고 순번을 1부터 센다. 지금 등록되어 있지 않은 사용자의 해제 요청은 기기를 바꾸지 않고, 그 사용자가 먼저 보낸 등록만 막는다.
- 서버는 순번을 메모리에만 둔다. 서버를 다시 켜면 잊으므로, 켜기 전에 보낸 옛 등록이 켠 뒤에 도착하면 막지 못한다. 해제한 기기가 다시 등록되거나, 다른 사용자가 쓰는 기기의 주인이 바뀔 수 있다. 서버를 여러 프로세스로 나누면 순번을 DB로 옮겨야 한다.
- 앱에서 사용자가 허용한 출처의 필요한 부분만 `excerpt`로 보낸다. 전체 본문, 인증번호, 사적인 대화는 보내지 않는다. 발췌와 출처는 로그와 저장된 원인 이벤트에 넣지 않는다.
- `calendar_event_id`와 선택적인 `calendar_revision`으로 원본을 지정한다. ID가 없으면 문의처를 등록한 일정의 전체 제목을 발췌에서 찾고, 발췌에 적힌 날짜나 시각이 그 일정과 다르면 다른 예약으로 본다. `치과 예약`과 `아이 치과 예약`처럼 서로 들어 있는 제목이 여럿인데 적힌 시각으로도 하나로 정할 수 없거나, 지정한 원본에 연락처·희망 시간이 부족하면 422, 지정한 버전이 다르면 409다. 해당하는 일정이 없거나 희망 시간이 남지 않았으면 [발췌에서 업무명과 시각을 읽는다](#등록하지-않은-일을-읽을-때). 기기 등록과 원본은 본인 것만 조회한다. 전화번호는 해당 원본에서 다시 읽는다.
- `Proposal`은 표시용이다. 서버는 `proposal_id`에 소유자, 근거 `event_id`, 충돌 일정 또는 마감, 해결 여부를 연결한다. 문자 재전송과 **다른 문자로 같은 예약을 또 알리는 경우**를 구분한다. 이미 처리했거나 유효기간이 지났으면 새 제안을 보내지 않는다.
- `pushes`는 전송 서비스에 넘기는 공통 참조다. `proposal`은 `proposal_id`로 제안을 조회하고, `approval`은 `GET /api/pending`에서 `approval_id`로 찾고, `result`는 `run_id`로 결과를 조회한다. `mail`은 [새 메일 판단 시험](developer-api.md#새-메일-판단-시험)의 알림이며 `GET /api/runs/mail-notices/{reference_id}`로 문구를 조회한다. 인증 후 필요한 내용만 표시한다. 오래된 알림이 새 상태를 덮지 않는다. 외부 푸시에 원문, 이름, 생년월일, 전화번호를 싣지 않는다.
- iPhone은 [단축어 알림 자동화](https://support.apple.com/en-us/149045)와 [미리 등록한 버튼](https://developer.apple.com/documentation/usernotifications/declaring-your-actionable-notification-types), Android는 알림 접근 허용과 [FCM 데이터 메시지](https://firebase.google.com/docs/cloud-messaging/android/receive)를 기준으로 검토한다. Android에는 문구 없이 참조만 높은 우선순위로 보낸다. 앱이 서버를 조회해 알림과 버튼을 만들고, 조회하지 못하면 공통 문구만 띄운다. 백그라운드 조회가 실패하면 민감한 내용이나 실행 버튼 없이 앱에서 확인하도록 안내한다. 푸시 도착은 완료의 증거가 아니다.

### 등록하지 않은 일을 읽을 때

문의처를 등록한 일정이 없어도 겹친 예약과 급한 마감을 먼저 알린다. 구현은 [notices.py](../app/integration/notices.py)와 [booking.py](../app/interaction/booking.py)에 있다.

1. 인증번호가 적힌 글, `(광고)`로 시작하는 글, 날짜, 시각, 기한을 말하지 않는 글은 모델에 보내지 않고 202와 빈 제안 목록으로 답한다. 날짜나 시각이 없어도 아래의 희망 시간이 남지 않은 일정을 알리는 글이면 제안한다.
2. 나머지에서 번호, 주소, 금액, 비밀번호, 이름을 지우고 모델이 업무명과 시각을 읽는다. 모델이 답한 시각은 발췌에 적힌 표현과 맞을 때만 쓴다. '하루 남았습니다', 'D-1', '12월까지', '이번 달 마지막 날까지', '연내'도 받은 날을 기준으로 맞춰 본다. '31일 자정까지'와 '31일 24시까지'는 모델이 31일 0시로 답해도 그날의 끝으로 본다. 모델이 답하지 못하면 아무것도 저장하지 않고 503으로 답하므로, 앱은 같은 `request_id`로 다시 보낸다.
3. 읽은 일을 본인의 Hearts 일정과 비교한다. 겹치거나 마감이 하루 앞이면(전날이 주말이면 앞의 금요일부터) 제안을 만들고, 아직 이르면 다음 확인 시각을 저장한다. 알림을 받은 뒤부터 마감 전까지 같은 이름의 일정이 있거나 글이 마감 전으로 잡힌 예약을 알리면 마감으로 재촉하지 않는다. 일정의 이름이 글에서 읽은 이름과 같거나 끝에 '예약'만 더 붙었을 때(띄어쓰기는 무시) 같은 일로 본다. 예약이 취소됐거나 다시 예약하라는 글이면 일정에 그 방문이 남아 있어도 마감을 알린다. 기한이 바뀌었다는 글에서 새 마감을 읽으면 같은 이름으로 다시 확인하려던 앞의 마감은 알리지 않는다. 이미 알린 것까지 세어 그런 마감이 여럿이면 어느 것이 바뀌었는지 몰라 모두 알린다. '신청하면 7일 연장됩니다'처럼 바꾸는 방법, 조건, 대상만 알리는 글과 '이미 연장하셨거나 반납하신 경우'처럼 이미 바꾼 사람에게 덧붙이는 말은 기한이 바뀐 글로 보지 않는다. '7일 연장됩니다'처럼 끝맺지 않은 말은 그 뒤에 새 마감의 날짜가 적혀 있을 때만 바뀐 글로 본다. 문의처 없이 글에서 읽은 마감에만 적용하고, 이미 만든 제안은 닫지 않는다. 판단이 25초를 넘으면 202로 먼저 답하고 뒤에서 이어 간다. 이때 제안은 푸시나 `GET /api/proposals`로 확인한다.
4. 문의처를 모르므로 제안 조회에 `inquiry_needed`(업무명, 시작 또는 마감, 끝나는 시각도 물어야 하는지)가 함께 온다. 이 제안의 `check`는 409다. 겹친 일정이나, 그 예약을 적어 둔 본인 일정을 옮기거나 지우면 목록에서 빠진다. 본인 일정을 옮기거나 지운 동안 같은 시각의 안내가 또 오면(문의처를 등록한 뒤에도) 해결한 일로 보아 알리지 않는다. 문의처가 없던 제안은 그 뒤에 일정을 원래 시각으로 되돌려도 다시 알리지 않고, 문의처를 등록한 예약은 되돌린 뒤의 안내가 부르는 이름이 일정의 이름과 통하고 여전히 겹치면 다시 알린다. 그런 안내가 오기 전에 되돌리거나, 같은 시각에 같은 이름이나 안내가 부르는 이름으로 다시 적었으면 해결한 일이 아니다. 그사이 다른 알림이 와서 제안이 닫혔어도, 다음 안내에서 여전히 겹치면 다시 알린다.
5. 앱은 번호와 희망 시간을 물어 `PUT /api/proposals/{proposal_id}`로 보낸다. 알림에 적힌 번호는 앱에서만 꺼내 보여 주고, 사용자가 맞는지 확인한 것만 보낸다. 서버는 문자 속 번호를 쓰지 않는다. 본인 일정에 같은 예약이 있으면 그 일정에, 없으면 새 일정에 저장한다. 시작하는 때가 같고 이름이 통하거나 모델이 같은 일이라고 답한 일정이 하나뿐일 때 같은 예약으로 본다. 모델이 답한 일정이면 겹친다는 제안과 `inquiry_needed`의 업무명도 그 일정의 이름으로 하고, 그 일정에 문의처가 있어도 쓰지 않고 사용자에게 다시 받는다. 이미 제안한 일인지 볼 때는 문자가 부른 이름도 함께 견준다. `ends_at`은 시작한 뒤 24시간 안이어야 한다. 알림과 일정 중 더 이른 마감을 표시하고 그때까지 끝나는 희망 시간만 받는다. 서버가 [문의를 허용한 번호](booking-pilot.md#시험-전-확인)가 아니면 저장하지 않고 422로 알려, 같은 화면에서 번호를 고칠 수 있게 한다. 옮길 예약 자신을 포함해 본인 일정과 겹치지 않는 미래의 희망 시간이 없거나 저장 도중 마지막 희망 시간이 지나면 422이고 기존 일정과 문의처는 그대로 둔다. 끝나는 시각을 알고 보니 겹치지 않으면 일정만 저장하고 제안을 닫은 뒤 409로 답한다.
6. 응답의 새 `proposal_id`로 `check`를 요청한다. 앞의 제안은 닫히고 새 제안은 푸시로 다시 알리지 않는다. 같은 본문을 다시 보내면 같은 제안을, 다른 본문이면 409를 반환한다. 확인을 맡기지 않은 채 첫 희망 시간이 지나 제안이 끝났으면, 같은 `PUT`을 다시 보내 남은 희망 시간이나 고친 내용으로 새 제안을 받는다. 그사이 예약이나 겹친 일정을 옮기거나 지웠으면 일정을 쓰지 않고 409로 답한다. 번호나 희망 시간을 고치려면 일정에서 고친 뒤 그 `calendar_event_id`로 알림을 보낸다.
7. 앞 제안이 답 없이 끝난 뒤 같은 일의 새 제안이 나왔으면, 앞 제안으로 보낸 `PUT`은 본문이 같아도 일정을 쓰지 않고 409로 답한다. 앱은 `GET /api/proposals`에서 새 제안을 찾아 이어 간다. 새 제안도 답 없이 끝났으면 앞 제안에서 이어 갈 수 있다. 단, 앞 제안의 확인이 전화 없이 끝나 보류가 풀린 뒤 이름이 다른 글로 나온 새 제안은 같은 일인지 알 수 없어, 앞 제안으로 보낸 `PUT`을 받는다.

Google 캘린더에만 있는 일정과는 비교하지 않는다. 문의처를 등록했지만 희망 시간이 남지 않은 일정의 이름이 있으면, 글에서 다른 시각을 읽었을 때는 그 시각으로, 아니면 일정에 적힌 이름과 시각으로 판단한다. 날짜나 시각이 없는 글이면 글은 모델에 보내지 않고, 마감이거나 겹치는지 확실하지 않을 때만 일정의 이름으로 알릴 일인지 묻는다. 원래 시각이 다시 적힌 글은 옮겼다는 알림일 수 있어 모델이 읽는다. 희망 시간이 남은 일정도 '31일 15시에서 3일 10시로 변경되었습니다'처럼 옮겼다는 글에 다른 날짜나 시각이 함께 적혀 있으면 모델이 읽어, 새 시각이면 그 시각으로 판단하고 읽지 못하면 원래 일정에 잇는다. 마감만 적어 둔 일정이면 다른 시각이 적힌 글도 모델이 읽어, 예약한 시각이면 마감이 아니라 그 시각의 충돌을 본다. 적힌 시각이 접수 시간이면 적어 둔 마감에 잇는다. 확인번호처럼 인증 값일지 모르는 수가 든 글은 시각이 있어도 모델에 보내지 않고, 적어 둔 시각으로 판단한다. 인증번호를 보내는 글, `(광고)`로 시작하는 글, 예약이 취소됐다는 글은 이름이 같아도 등록한 일정에 잇지 않는다. 취소하면서 새 시각을 함께 알렸을 때만 그 시각으로 판단한다. 앞서 만든 제안을 닫지는 않는다.

예약 시각이 바뀌었다는 안내가 와도 앞의 제안을 닫지 않는다. 옮긴 것인지 다른 예약인지 확실하지 않기 때문이다. 사용자는 [승인 카드에 적힌 예약](developer-api.md#제안함)을 보고 옛 제안을 거절한다. 겹친 일정은 옮기지 않고 이름만 고쳐도 제안이 목록에서 빠지며, 여전히 겹치면 다음 안내가 올 때 다시 알린다.

## 서버에서 지킬 약속

**알릴 때.** 공용 서버는 원본의 ID와 버전으로 다른 일정을 구분한다. 겹친 시간대나 마감·첫 희망 시각을 기준으로 안내하고, 아직 이르면 다음 확인 시각을 저장한다. 알림의 글에서 읽은 업무명·시작·마감은 `NotificationFacts`로 전달한다.

**확인할 때.** Runtime은 전화 대상, 빈 시간, 기한, 캘린더 권한과 결과 수신 가능 여부만 확인한다. 발신과 쓰기는 금지한다. 번호가 불분명하면 추측하지 않는다. 처리할 수 없으면 이유와 대안을 알린다. 서버는 `approval_id`에 `run_id`, 소유자, 승인 시각 제한, 표시한 조건, 연락처 참조와 캘린더 대상을 묶어 고정한다. 조건이 바뀌면 기존 승인을 닫는다. 다시 제안하려면 새 승인이 필요하다.

| 버튼 | `BookingDecision` | 허용하는 일 |
| --- | --- | --- |
| 가능한 시간만 물어보기 | `approve: true`, `option_id: "inquire_only"` | 전화로 시간만 문의. 개인 식별 정보 제공, 확정과 캘린더 쓰기 금지 |
| 전화해서 확정 | `approve: true`, `option_id: "confirm_within_limits"` | 표시한 상대와 정보, `allowed_windows`, `calendar_effect` 안에서만 실행 |
| 거절 | `approve: false`, `option_id` 생략 | 발신과 쓰기 없이 끝냄 |

**승인할 때.** 범위는 시작을 포함하고 끝을 제외한다. 소요 시간을 알면 전체 예약이 들어가야 한다. 현재 승인 ID, 소유자, 만료, 대상과 조건을 다시 검사한다. 두 기기에서 누르면 첫 결정만 기록한다. 404는 실행 없음 또는 권한 없음, 409는 잘못된 승인 ID·이미 처리·만료·조건 변경, 422는 잘못된 선택이나 `edits` 제출(`null` 포함)이다. 실행 자리가 가득 차면 승인과 거절 모두 429를 반환하고 기존 기한을 유지한다.

**실행할 때.** 한 승인에 포함한 전화와 캘린더 변경에 각각 다른 `operation_id`를 사용한다. 복구 때는 원래 ID를 유지한다. 전화는 기존 [KAT 발신과 결과 대조](kat-calls.md)를, 일정은 [실행권과 원본 재조회](runtime-actions.md)를 따른다. `BookingCalendar`는 기존 `CalendarIntegration`을 확장한다. 변경은 승인한 계정, 일정 ID와 [원본 버전](https://developers.google.com/workspace/calendar/api/guides/version-resources)을 조건으로 한다. 생성은 원본 버전 대신 미리 정한 고유 일정 ID로 확인한다. 변경이 실패해도 임의로 새 일정을 만들지 않는다.

**결과를 알릴 때.** `BookingResult`는 KAT 원문이 아니다. [KAT 도구](https://katcloud.kr/docs/api#agent-tool-api)의 시각 문자열을 서버에서 검증한다. 통화가 끝나도 보고가 없거나 확정 시각을 모르면 `UNKNOWN`이다. 범위 밖 제안은 `ALTERNATIVE`로 돌려주고 다시 승인받는다. `CONFIRMED`는 상대의 명시적 확정을 보고받았다는 뜻이지 예약 시스템을 별도로 조회했다는 뜻은 아니다. [일정 생성](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert)에 필요한 종료 시각이 없으면 승인한 길이가 있는 경우에만 계산한다. 캘린더에 실패하면 `CONFIRMED`와 `calendar: "failed"`를 함께 알린다. 반영 여부를 모르면 `calendar: "unknown"`으로 알리고 재조회한다. 어느 경우에도 자동으로 다시 전화하지 않는다.

## 예약 인터페이스와 가상 대역

예약 외 업무에는 [도구와 승인 규격 재사용 기준](reusable-actions.md)을 적용한다. 제안과 알림 인계는 [proactivity.py](../app/contracts/proactivity.py), 원본 조회 실패와 전송 결과는 [operations.py](../app/contracts/operations.py)에서 정의한다. 기존 `booking.py` 경로에서도 가져올 수 있다.

[네 Protocol](../app/contracts/interfaces.py)은 제공자가 선택해서 구현한다. 기존 예약 결정, 일반 도구, 외부 푸시 규격은 유지한다. 아래 대역은 프로세스 안에서 가상 시계와 가상 원본을 사용한다. 공용 서버, 실제 앱, KAT와 캘린더에는 연결되지 않는다.

| 제공자 | 호출 규격 | 가상 대역 |
| --- | --- | --- |
| Interaction | [전화 조건과 근거](../app/contracts/booking.py) · `BookingPhone.assess`로 한 선택의 지원 범위를 조회한다. `invoke`는 승인한 전화를 걸고 `recover`는 원래 통화만 조회한다. | [FakeBookingPhone](../mocks/interaction.py) |
| Integration | [계정·대상과 일정](../app/contracts/booking.py) · `BookingResources.list_accounts`, `inspect_target`으로 원본을 확인한다. 전용 발신부만 `resolve_contact`를 사용한다. 일정 변경은 `update_guarded`를 거친다. | [FakeBookingResources](../mocks/integration.py) |
| Proactivity | [제안과 알림 인계](../app/contracts/booking.py) · `ProposalSupport.inspect`로 근거를 읽고 `hold`로 재안내를 보류한다. `NotificationHandoff.submit`과 `lookup`으로 승인·결과의 접수를 대조한다. | [FakeProposalSupport와 FakeNotificationHandoff](../mocks/proactivity.py) |
| Memory | 기존 [OperationStore의 최초 결과와 재조회](runtime-actions.md#memory)를 사용한다. 취향은 검증한 본인 답이 `Context.memories`에 있을 때만 해당 업무의 후보 정렬에 참고한다. | [FakeOperationStore](../mocks/memory.py) |

### 앱에 선택지를 표시할 때

[표시 형식](../app/contracts/booking.py)의 `BookingApprovalView`가 기존 승인안을 감싼다. `allowed_options`에는 실제 허용 선택만 넣는다. 거절은 항상 별도다. 문의만 가능한 카드에는 개인 정보, 확정 마감, 일정 반영이 없다. `accepts`는 ID와 선택지만 대조한다. 소유권·현재 대기·만료·최초 결정 저장은 Runtime에서 검사해야 한다.

거절도 제출할 수 있으므로 `accepts`가 참이어도 발신할 수 없다. 표시 전에는 선택마다 `ApprovedCall.matches_view`와 지원 여부를 확인한다. 결정 뒤에는 `matches_choice`로 승인 여부·선택·표시한 구간·마감·허용 항목을 대조한다. 승인 입력 기한은 발신 마감 이내로 둔다. 일정 반영을 제시하려면 새 예약에도 적용되는 전체 길이와 쓰기 마감이 필요하다. 예약만 하는 검진 예시는 일정 약속이 없다.

`reason`은 최초 제시 `initial`, 발신 전 조건 변경 `changed`, 미진입이 확인된 같은 전화의 재확인 `reconfirm`, 기존 예약 유지가 확인된 후 다른 시간으로 다시 전화할 `alternative`를 구분한다. 재확인은 같은 전화와 기존 선택 하나를 유지한다. 다른 시간에 대한 승인은 새 전화 작업과 새 승인 ID가 필요하다.

대안의 경우 `FakeCallAccess.bind(..., previous_report=...)`에 직전 전화의 검증된 보고를 전달한다. `supports_alternative`는 원래 예약 유지와 실제로 제시받은 범위 밖 시간, 같은 예약·지점·서비스를 확인한다. 새 시간의 충돌을 다시 검사하고 사용자가 새 조건을 승인하기 전에는 다시 전화할 수 없다.

`BookingViewState`는 이전 `latest_decision`과 새 `current`를 분리한다. 앱은 목록과 상세에서 같은 실행의 `view_version`을 비교해 늦은 응답을 버린다. 최초 결정 응답은 저장된 시점, 이후 조회는 최신 시점을 기준으로 한다.

[공용 라우터](../app/runtime/router.py)에서는 `X-Hearts-Booking-View: 2` 형식을 지원한다. 제안 확인, 결정 제출과 조회마다 이 헤더를 한 번씩 보내고 성공 응답의 같은 헤더를 확인한다. 서버의 [OpenAPI 예시](../app/runtime/check_openapi.py)에는 대기 목록, 승인 결정과 캘린더 반영 실패 결과가 있다. 인증 후에도 원본 저장소를 사용할 수 없으면 503을 반환한다.

- 버전 2에서 `GET /api/pending`은 `BookingApprovalView[]`, `GET /api/runs/{run_id}`는 `booking_state`에 `BookingViewState`를 반환한다. 목록의 각 승인안과 상세의 `current`에서 `allowed_options`에 있는 선택만 표시한다. 제안 확인 실행의 일반 `approval`은 비워 둔다.
- `POST /api/runs/{run_id}/decision`의 200 응답에서 `booking_state.latest_decision`으로 저장된 승인 ID와 승인 여부, 승인 시 선택 ID를 확인한다. 응답이 끊기거나 503을 받으면 먼저 같은 실행을 조회한다. 저장 여부를 확인하는 동안에는 상세와 목록도 503을 반환할 수 있다.
- [실행부가 준비되지 않은 경우](reusable-actions.md#승인-후-전화와-일정-변경)에도 새 확인과 승인, 대기 목록·상세가 503을 반환할 수 있다. 기존 버튼을 잠그고 조회로 최신 상태를 확인한다. 승인 요청을 자동으로 반복하지 않는다. 사용자는 이미 받은 유효한 승인 ID로 거절할 수 있다.
- 승인 후 작업을 진행하는 동안 `running`으로 표시한다. 전화를 건 뒤 통화가 끝날 때까지도 `running`이고 `message`는 "전화를 걸었고 답을 기다리고 있어요."다. 결과와 결과 알림은 통화가 끝난 뒤에 온다. 다만 통화가 끝나기 전에 취소했거나, 서버가 재시작했거나, 발신 접수를 확인하지 못했으면 상세 조회에는 `cancelled`나 `failed`와 확인하지 못했다는 결과가 먼저 보인다. 이때 결과 알림은 [원래 통화의 재조회가 끝난 뒤](reusable-actions.md#알림-인계와-제안-해결)에 오고, 답을 확인하면 [같은 실행의 결과가 갱신된다](#앱에서-결과를-표시할-때). `verification_pending`은 결과 확인 중인 상태다. [종료 결과](#앱에서-결과를-표시할-때)가 저장될 때까지 예약 변경이나 일정 반영을 완료로 안내하지 않는다.
- 헤더가 없으면 목록의 `BookingApproval`과 상세의 `booking_approval`에는 두 선택과 한 마감으로 표현할 수 있는 최초 승인만 보인다. 선택 제한·소요 시간·별도 마감이 필요한데 최초 접수에서 버전 2를 지원하지 않았다면 승인을 열지 않고 종료한다.
- 버전 2가 필요한 승인안에 `approve: true`를 제출할 때도 이 헤더가 필요하다. 없거나 중복되면 409를 반환하고 대기를 유지한다. 같은 소유자가 현재 승인 ID로 명시적으로 거절할 때는 헤더가 없어도 된다. 헤더는 지원 형식만 나타내며 사용자가 실제로 화면을 읽었는지는 확인할 수 없다.

입력된 결정이 있는 실행에서 `initial`이나 `changed`로 버튼을 다시 열 수 없다. 두 응답이 같은 실행의 것인지 먼저 확인한다. `incoming.compare_to(previous, run_id=...)`는 최신 응답이면 `replace`, 과거 또는 동일 응답이면 `ignore`, 같은 버전의 상충이면 `refresh`를 반환한다. 상충 시 버튼을 잠그고 상세를 다시 조회한다.

### 선택한 범위를 실행할 때

- `확인해보기`는 조회만 허용한다. 조회 실패는 `BookingReadError`의 `not_found`, `revoked`, `incomplete`, `unavailable`로 구분한다. 충돌 일정과 변경할 일정을 따로 식별한다. `target_ref`는 동일 예약을 나타내며 일정의 수정 버전이 바뀌어도 유지한다.
- `CallSupport.allows`는 제한 강제와 결과 입증을 따로 검사한다. 두 버튼을 보여 주려면 문의와 확정을 각각 평가한다. 강제할 수 없는 선택은 표시하지 않는다. 재검사는 처음 표시한 선택에 한정한다. 확정만 제시했다면 문의 지원 조회가 실패해도 확정을 막지 않고, 나중에 문의가 가능해져도 같은 승인안에 추가하지 않는다. 이미 사용자가 고른 확정을 문의로 바꾸지 않는다.
- 전화 작업 P의 `Action.arguments`에는 선택한 `ApprovedCall.model_dump(mode="json")`만 넣는다. `DisclosurePermission`은 별도 보관소가 제공하는 본인·출처·제공처·용도·허용·기한의 근거다. 실제 개인정보는 넣지 않는다. 승인 전에 필수 근거가 없으면 확정 선택을 닫는다. 문의에는 예약 키나 정보 참조를 전달하지 않는다.
- [FakeCallAccess](../mocks/booking_access.py)의 `bind`는 저장한 선택과 P를 연결한다. Runtime은 결정 저장 시각을 `decided_at`으로 넘긴다. 입력 기한은 이 시각으로 확인하고 발신 마감은 실제 전송 직전에 다시 검사한다. 전용 발신부의 가상 수신처를 해당 P에만 등록하고 `FakeBookingPhone(..., authorize=access)`로 연결한다. 발신과 `await phone.can_confirm(...)` 직전에 원래 대상·연락처 버전과 정보 허용을 다시 대조한다. 번호 버전이 충돌하거나 다음 조회가 기한 안에 불가능하면 확정하지 않는다.
- `CallEvidence.from_result(action, result)`는 바깥 ID와 제공자가 확인한 최종 보고의 `operation_id`를 함께 확인한다. 한 가상 제공자의 `report_ref`는 원래 P에 고정한다. `DeadlineProof`는 P·보고 참조·버전·마감과 증빙 참조를 묶는다. 같은 버전의 모순은 미확인으로 보존한다. 거절은 `failed`, 대안·추가 확인은 `partial`, 판단 불가와 보고 대기는 `unknown`이다. [전화 결과 규칙](interfaces.md)을 따른다.
- `meets_deadline`은 마감 상한만 대조한다. `confirmed_window`는 원래 P와 대상·변경 종류·전체 구간을 확인하고 실제 확정 시각이 발신 진입부터 관측까지의 범위에 있거나 해당 버전의 기한 증명이 있어야 구간을 준다. 위반 보고는 보존한다. 모델에는 검증한 뒤 `for_model()`로 추린 사실만 사용한다. 일반 도구 응답에 내부 참조를 그대로 넣지 않는다.
- 예약 변경이 확인되면 승인한 기존 일정의 변경을 검토한다. 통화가 끝나기를 기다리는 공용 서버는 이미 대조한 확정 구간으로 직접 한 번 요청하므로, 모델이 멈췄거나 다르게 답해도 일정이 옛 시각에 남지 않는다. 기다리지 않는 구성에서는 모델이 새 요청을 해야 한다. 누가 요청하든 아래의 검사는 같다. `TargetCandidate.matches_update`로 대상·두 시각을 대조하고 P와 다른 작업 C에 원래 계정·일정·버전을 고정한다. 최초 선점자만 재검사 후 `update_guarded(c, expected_target_ref=승인_당시_예약키, gate=...)`를 호출한다. 조회 시 새로 얻은 예약 키로 대체하지 않는다. [공통 실행기](../app/runtime/executor.py)의 `ResourceActions`는 전송 응답이 성공이어도 미확정으로 기록한다. 쓰기 마감, 원본 참조 만료, 대상 확인 만료, 확정 구간의 시작 중 가장 이른 시각 전에만 전송한다.
- `verify(c)`의 대상과 변경된 버전, 시작과 종료를 대조한다. `checked_at`이 C 진입부터 서버의 응답 관측까지에 포함되고 조회 권한과 기한이 유효해야 반영 완료로 표시한다. 최초 조회와 복구 모두 응답 반영 전에 계정 연결과 조회 기한을 다시 검사한다. 확인할 수 없으면 `calendar: "unknown"`으로 남긴다.
- `DispatchGate`는 기다림을 마친 전송부가 전송 직전에 검사한다. 중단되거나 마감 정각에 이르면 보내지 않는다. `not_sent`는 실제 차단을 입증한 경우만 사용한다. `RecheckPolicy`의 조회 기한·최소 간격·최대 횟수 안에서 같은 작업을 읽는다. 최초 원본 대조도 1회로 센다.

### 앱에서 결과를 표시할 때

제안 확인이 끝나면 본인만 상세 조회와 SSE의 마지막 `result`에서 같은 결과를 받는다. 같은 `run_id`의 첫 공개 결과는 `result_version=1`이다. 원본 재조회로 표시할 결과가 바뀔 때만 `result_version`과 버전 2의 `booking_state.view_version`이 함께 오른다. 이미 끝난 실행에 다시 구독하면 최신 결과를 한 번 받고 연결이 닫힌다. 늦게 도착한 결과 알림은 같은 실행을 다시 조회하고 이전 버전으로 화면을 되돌리지 않는다. 결과는 실행이 끝난 뒤 [약 2시간 동안만](privacy.md#저장하는-정보) 조회할 수 있고, 늦게 갱신돼도 늘어나지 않는다. 그 뒤에는 상세 조회가 404이고 제안함에서도 사라지며, 결과 푸시도 그때까지만 보낸다.

`message`와 `result_preview`를 표시한다. `booking_result`가 있으면 `summary`가 `message`와 같고, 예약 결과 `outcome`과 캘린더 반영 `calendar`를 따로 읽는다. 발신 전 거절이나 이미 해결된 제안처럼 통화 결과가 없으면 `booking_result`를 생략한다.

제안 확인 접수 시 404·409·503을 받으면 실행 결과로 표시하지 않는다. 202로 접수한 실행이 승인 전에 끝나면 기존 `message`를 사용한다. 실행이 보관된 동안 같은 제안을 새 요청 ID로 눌러도 기존 결과를 돌려준다. 앱이 내부 사유를 해석하거나 재실행 버튼을 만들 필요는 없다.

| 승인 전 확인한 사실 | 안내와 상태 |
| --- | --- |
| 기존 예약 변경에서 유효한 대상 조회가 `missing` | 캘린더에서 옮길 일정을 찾지 못했다는 사실과 기존 예약 확인 방법을 알린다. `failed` |
| 최초 승인 전 조회 권한 회수가 명시적으로 확인됨 | 승인 대기나 결정 직전에도 기존 버튼을 닫고 계정 연결과 권한을 확인하도록 안내한다. 원본을 찾지 못한 경우와 구분한다. `failed` |
| 원본이나 통화 지원 여부를 조회하는 중 시간 초과나 일시 장애로 가능한 방식을 확인하지 못함 | 확인이 끝났으며 급한 예약은 예약처에 직접 문의하도록 안내한다. `failed` |
| 마지막 유효한 조회에서 후보 시간대에 다른 일정이 겹침 | 현재 조건으로는 제안할 수 없다고 안내한다. 모든 시간이 불가능하다고 단정하거나 임의로 시간대를 좁히지 않는다. `failed` |
| 첫 발신 전 일정 반영을 약속할 만큼 모델·도구 호출 여유가 남지 않음 | 처리 한도로 승인 요청 전에 중단했고 전화와 일정 변경이 없었음을 안내한다. `failed` |
| 확정만 명시적으로 미지원 | 문의가 가능하면 별도 문의 승인만 허용한다. 승인 제안 없이 끝나면 직접 연락을 안내한다. `failed` |
| 문의와 확정 모두 명시적으로 미지원 | 지원 여부 확인을 마쳤고 전화와 변경은 없었다고 알린다. 직접 연락을 안내한다. `completed` |
| 근거가 불충분하거나 기한이 지남 | 예약 부재나 권한 회수로 단정하지 않는다. 확인할 수 없었다고 알린다. `failed` |

통화에 진입했다면 아래 결과를 사용한다. 대안 제안에서 호출 한도에 도달하면 첫 통화에서 확인된 대안을 보존하고 재발신하지 않는다. 대안이나 재확인을 기다리던 중 권한이 회수되면 대안과 함께 재발신하지 않았다는 사실과 계정 재연결 방법을 안내한다. 통화 후 `NEEDS_USER`는 부분 실패로 종료하고 예약처에 필요한 정보와 현재 예약 상태를 직접 확인하도록 안내한다. 새 질문을 열거나 추가 정보를 제공하거나 다시 전화하지 않는다.

| 확인한 사실 | `status` | `booking_result.outcome` / `calendar` |
| --- | --- | --- |
| 기존 예약 변경과 일정의 두 시각이 일치 | `completed` | `CONFIRMED` / `updated` |
| 예약 확정, 일정 반영 약속 없음 | `completed` | `CONFIRMED` / `not_requested` |
| 예약 확정, 약속한 일정 변경을 보내지 않았거나 실패가 확인됨 | `partial_failed` | `CONFIRMED` / `failed` |
| 예약 확정, 일정 변경 후 반영 여부 불명 | `partial_failed` | `CONFIRMED` / `unknown` |
| 문의에만 답을 받음 | `completed` | `ANSWERED` / `not_requested` |
| 다른 시간 제안이나 추가 확인이 필요해 종료 | `partial_failed` | `ALTERNATIVE` 또는 `NEEDS_USER` / `not_requested` |
| 상대가 거절했거나 처리 여부 불명 | `failed` | `DECLINED` 또는 `UNKNOWN` / `not_requested` |
| 상대가 받지 않았거나 통화 중이어서 연결되지 않음 | `failed` | `UNKNOWN` / `not_requested`. `summary`에 연결되지 않아 하지 못한 일을 적는다 |

승인이나 답변을 기다릴 때는 이 표를 적용하지 않는다. 사용자가 실행을 중지해 `cancelled`로 끝나도 이미 확인한 예약과 일정의 결과는 함께 표시한다. 실행 중지를 예약 취소로 안내하지 않는다.

### 재안내와 결과 알림

`problem_ref`는 원래 문제와 그 재안내를 묶는다. `basis_revision`은 판단 근거가 바뀌었는지 비교한다. `hold`는 접수·미확인 상태의 재안내를 막고 원래 실행의 재검사는 유지한다. 기한이 지나거나 조건이 바뀌거나 조회에 실패해 확인이 끝났고 전화가 나가지 않았다고 확인되면 보류를 풀고 그 제안을 닫는다. 승인한 뒤 발신 전에 멈췄거나, 전화했지만 상대가 받지 않았거나 통화 중이거나 수신을 거절해 말하지 못한 경우도 같다. 다음 알림에서 같은 일을 새 `problem_ref`로 다시 제안한다. 단, 같은 일정의 고치기 전 제안을 맡은 채면 이미 전화했을 수 있으므로 다시 제안하지 않는다. 사용자가 거절하거나 중지한 확인, 처리할 방법이 없다고 확인한 일, 상대와 연결됐거나 연결됐는지 모르는 전화의 보류는 풀지 않는다. 이력이 불완전하면 신규 접수를 보류한다. `resolve`는 원래 문제가 해소됐거나 승인 범위 안에서 기존 예약의 변경이나 새 예약이 확정된 경우에만 호출한다. 연결을 확인할 수 없으면 `StaleProblem`으로 중단한다. 처리한 마감은 같은 일정의 제목, 문의처, 희망 시간을 고쳐 다시 알려도 제안하지 않으며, 응답은 `proposal_ids`가 빈 202다. 처리하는 동안 고친 일정으로 이미 만든 제안도 `resolve`할 때 함께 해결로 적는다. 확인을 맡긴 제안은 그대로 둔다. 예약처가 예약을 취소해 같은 마감으로 다시 잡아야 하면 새 일정으로 등록한다.

신규 접수는 `inspect` 후 `ProposalEvidence.can_start(now)`로 확인한다. `problem_started_at`은 재안내가 와도 늦춰지지 않는다. 최초 시점부터 현재까지 이력이 없으면 `unknown`으로 보류한다. 새 이력이 완전해지면 다시 평가하되 접수·미확인·해결 기록은 유지한다. 접수 저장 시점에도 Runtime이 같은 소유자와 문제의 기존 접수를 대조해야 한다.

승인 알림은 소유 범위와 승인 ID로, 결과 알림은 소유 범위와 실행 ID 및 양의 `result_version`으로 구별한다. `accepted`는 서버가 전달을 맡은 시점이다. 응답 유실은 같은 키로 조회한다. 이전 알림이 `unknown`이면 재전송과 새 버전 인계를 보류한다. `not_accepted`가 확인되면 최신 버전만 인계한다. `rejected`는 재시도하지 않는다. 공개 결과 갱신과 푸시 전송은 독립적이다.

등록 시 `lookup_until`과 `supports_updates`를 확인한다. 결과 버전 1이 이미 접수됐다면 갱신을 지원할 때만 결과 버전 2를 인계한다. 대역에서 `settle(scope, key, "accepted", attempt=1)`로 지연 응답을 주입한다. 이 번호는 같은 키의 첫 시도부터 세고 외부 푸시에 넣지 않는다. 승인과 결과는 `submit / lookup`으로 인계하며 같은 알림에 기존 `send`를 함께 호출하지 않는다.

[별도 인계 모듈](../app/runtime/check_delivery.py)은 저장을 확인한 현재 승인과 최신 결과만 대상으로 삼는다. 승인·결과·제안 해결마다 시도 ID를 먼저 저장하고, 중단 뒤 접수 여부부터 대조한다. 미접수가 확인된 같은 알림은 기한 안에서 최초 시도를 포함해 최대 3회 제출한다.

승인 알림을 처음 제출하거나 재제출할 때 모두 같은 승인 ID와 최신 권한·원본·기한을 확인한다. 실행부나 조회가 일시적으로 중단되면 제출 횟수를 쓰지 않고 앱 접속 없이도 다시 검사한다. 결정 제출과 겹쳐 건너뛴 인계는 결정이 저장되지 않은 것으로 확인되면 남은 대기에서 다시 검사한다. 결과의 접수 여부와 별개로 기존 예약 변경이 확인됐다면 일정 반영에 실패해도 원래 제안만 해결한다. 앱의 조회와 SSE 구독은 인계를 시작하지 않는다.

### 가상 자료로 연결하기

[앱용 승인 표시](../examples/notifications/booking/dental-view.json)는 `BookingApprovalView` 하나다. [치과의 서버 근거](../examples/notifications/booking/dental-evidence.json)와 [검진의 서버 근거](../examples/notifications/booking/checkup-evidence.json)는 입력 종류별 예시를 모은 파일이다. 앱에 통째로 보내지 않는다. 진료 30분은 가상 예약 원본이 보장한다.

```python
import json
from datetime import datetime
from pathlib import Path

from app.contracts import BookingApprovalView
from app.contracts.booking import ApprovedCall, CallSupport

root = Path("examples/notifications/booking")
view = BookingApprovalView.model_validate_json((root / "dental-view.json").read_text())
sample = json.loads((root / "dental-evidence.json").read_text())
now = datetime.fromisoformat("2030-04-08T10:20:00+09:00")
for request_key, support_key in [("inquiry_call", "inquiry_support"), ("approved_call", "support")]:
    call = ApprovedCall.model_validate(sample[request_key])
    support = CallSupport.model_validate(sample[support_key])
    assert call.matches_view(view) and support.allows(call.requirements, now)
```

[네 파트의 호출 예](../tests/test_booking_protocols.py)에서 확정 마감 1초 전에 변경된 예약의 보고가 마감 뒤에 도착하는 경우를 대조한다. `uv run --locked pytest -q tests/test_booking_protocols.py::test_dental_contracts_share_the_original_target_and_report`로 확인한다. 실제 발화 전 제한, 저장 내구성, 휴대폰 전달은 별도 검증이 필요하다.

## 구현 전에 확인할 것

- **Runtime과 Interaction** · 실제 통화 중 범위 밖 확정 발화를 막을 수 있는지 시험한다. 사후 결과 검증만으로 막을 수 없다. 보장할 수 없으면 문의만 허용한다. 지금은 [시험 번호](kat-calls.md#시험-번호에만-예약-확정하기)에만 확정을 열었다.
- **Interaction과 Proactivity:** 두 기기에서 잠금 상태, 앱이 닫힌 상태, 푸시 지연과 순서 역전, 다른 기기의 중복 승인, 놓친 요청 복구를 시험한다. 첫 알림까지의 시간을 재고 동기화 허용 지연을 정한다.
- **Integration과 Memory:** 실제 개인정보를 쓰기 전 수집 대상과 기기 내 필터, 발췌의 외부 전송과 폐기, 계정 연결과 해제, 승인 기록의 보관 기간을 합의한다. 구현 PR에서 [개인정보 처리 현황](privacy.md)을 갱신한다.


## Android 예약 알림

계정에서 먼저 제안하기와 예약 알림을 켜고 Android 알림 접근을 따로 허용한다. 예전 연결은 치과 예약과 건강검진 마감만 허용한다. 검진 예약까지 포함하려면 예약 알림 연결을 끊고 새 범위에 동의해 다시 연결한다. 푸시 토큰 없이도 기기 등록과 [제안함 조회](developer-api.md#제안함)가 가능하다.

일반 계정에서는 지원하는 문자 앱의 새 알림에서 종류와 한국 시각 하나만 추린다. 예를 들어 다음은 `POST /api/notifications`의 가상 요청이다. 재전송할 때 최초 수신 시각과 요청 ID를 유지한다.

```json
{
  "device_id": "11111111-1111-4111-8111-111111111111",
  "request_id": "22222222-2222-4222-8222-222222222222",
  "occurred_at": "2026-12-30T09:00:00+09:00",
  "source": "hearts-android-v1.messages",
  "excerpt": "건강검진 예약 2026-12-31 10:00"
}
```

- [시연 계정](development.md#공용-서버에서-android-시연-준비하기)은 `GET /api/config`의 `booking.demo_notices`가 `true`인 기존 로그인 계정이다. 이 계정에서 예약 알림을 새로 연결하면 같은 앱의 **가상 검진센터**가 보내는 Android 알림만 감지한다. 메시지 앱의 알림과 Hearts의 제안 알림은 읽지 않는다. 앱 메뉴에서만 여는 **가상 검진센터** 화면에서 **검진 알림 띄우기**를 누르면 Android에 원본 알림 하나만 등록한다. 서버를 호출하거나 감지 함수를 직접 부르지 않는다. Android가 수신 서비스에 전달한 뒤에만 위 발췌를 만들며, `source`는 `hearts-android-v1.demo`다. 서버는 지정한 계정과 회차가 아니면 이 출처를 404로 거절하고 `건강검진 예약`만 받는다. 반대로 시연 계정의 `hearts-android-v1.messages`도 404로 거절한다. 문자 알림을 다시 쓰려면 서버의 시연 설정을 비운 뒤 예약 알림을 다시 연결한다. 출처는 시연을 구별할 뿐 충돌 판단이나 발신 승인을 대신하지 않는다.
- `excerpt`는 `치과 예약`, `건강검진 예약`, `건강검진 마감` 중 하나에 공백과 `YYYY-MM-DD HH:mm`을 붙인다. 예약은 `starts_at`, 마감은 `deadline`이다. 수신 직후부터 367일 이내의 유효한 미래 시각만 받는다. 기기 발췌에 일정 ID·버전을 붙이거나 형식이 다르면 자유문 판독 없이 422다. 광고·인증번호·여러 날짜·시각 없는 예약은 기기에서 제외하고 원문·제목·발신자·번호를 보내지 않는다.
- 검진 예약은 본인의 [Hearts 일정](developer-api.md#개인-일정과-마감) 중 공백을 뺀 제목이 `건강검진예약`이고 시작 시각이 같은 한 건만 연결한다. 원본이 모호하거나 `inquiry` 또는 빈 희망 시간이 없으면 새 일정을 만들거나 문자에서 번호를 찾지 않는다. 검진 자체를 제외한 다른 일정과 겹쳐야 제안한다. 202의 `proposal_ids`가 비어 있을 수 있다.
- 잠금 화면에는 검진·충돌 일정·전화번호를 표시하지 않는다. 알림을 열면 같은 제안을 다시 조회한다. `booking_check`(확인해보기)는 원본 버전, 충돌, 빈 시간과 문의 가능 여부만 확인한다. 서버가 `HEARTS_BOOKING_INQUIRY_NUMBERS`에 명시한 번호만 허용한다. 미설정·빈 목록·불일치이면 검진 문의를 열지 않는다. `HEARTS_KAT_CONFIRM_NUMBERS`에 있더라도 이 경로에서는 확정할 수 없다.
- 본인의 새 승인 카드에서 문의처·번호·빈 시간·기한을 확인한다. `booking_decline`은 발신하지 않는다. `booking_inquire_only`(처리하기)로 승인해야 한 번만 시간 문의를 한다. 이름·생년월일을 제공하지 않고 예약과 일정도 바꾸지 않는다. 원본 변경이나 충돌 해소 후 옛 카드를 재사용하지 않는다.
- 통화 진행 표시는 결과가 아니다. 서버는 같은 작업의 통화 ID, 종료 상태와 결과 보고를 대조한다. 앱은 [실행 결과](#앱에서-결과를-표시할-때)의 `booking_result.outcome`과 `alternatives`를 확인한다. 통화가 끝나도 일치하는 보고가 없으면 `UNKNOWN`이다. 새로 전화하지 않는다.

## iPhone 예약 알림

1. 동의한 설치 ID와 증가하는 순번으로 기기를 등록한다. 토큰은 선택 항목이다. APNs 사용 시 개발 서명에는 sandbox를 지정한다. 발송 범주는 hearts.booking.proposal, hearts.booking.approval, hearts.booking.result다.
2. 단축어의 발신자 제한을 먼저 적용한다. 본문은 기기에서 처리한다. 발췌 예시는 ‘치과 예약 2027-01-14 15:00’과 ‘건강검진 마감 2027-01-14 23:59’다. 출처는 hearts-ios-v1.messages 또는 허용된 앱의 식별값이다. 예약 시각은 한국 시간이다. 날짜만 있는 검진 마감은 해당 날짜의 23시 59분이다.
3. 이 출처는 서버에서 두 양식 이외의 발췌를 422로 거절한다. 자유문 판독을 거치지 않는다. 일정과의 관계를 판단하는 기존 처리에는 정규화된 사실이 쓰인다. 형식 검사는 발신자 인증을 대신하지 않는다.
4. 최초 수신 시각과 요청 UUID를 유지해 재시도한다. 같은 기기에서 같은 시각과 업무가 한 시간 이내에 반복되면 전송하지 않는다. 접수 ID는 제안이 생겼다는 보장이 아니다. 앱 복귀와 제안함 조회 때 최신 목록을 읽는다.
5. 예약 시간 선호 질문 UUID는 76ba0ce4-3273-589f-9e5b-7c659cd1df75다. 기억 기능을 켠 사용자에게 첫 답은 오전 10시 30분, 둘째 답은 오후 2시 30분부터 다음 7일 안에 마감 전 비어 있는 30분 구간을 찾아 제안한다. 답을 삭제하거나 원본이 없으면 선호를 적용하지 않는다.
6. 일반 전화는 가능한 시간만 묻는다. 제안함은 허용된 시험 번호에서만 이름·생년월일 제공 없는 확정 선택을 표시한다. 기존 일정 이동을 포함하면 그 범위와 기한을 함께 표시한다. 서버가 허용한 `confirm_within_limits`에 한해 최신 승인 카드로 `booking_confirm_within_limits`를 보낼 수 있다. 별도 동의가 필요한 예약처 및 Google 연동은 [시범 연결](booking-pilot.md)을 참조한다.
