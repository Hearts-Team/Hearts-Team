# 문자 알림과 예약처 시범 연결

기본 설정은 기존 전화 문의까지만 지원한다. 상단 전화 초안, 예약 시간 문의, 예약처 확정, 캘린더 변경은 서로 다른 동작이다. KAT 전화에는 이름과 생년월일을 제공하지 않는다. `HEARTS_KAT_CONFIRM_NUMBERS`에 등록한 시험 번호에 한해 서버가 허용한 경우 제안함에서 ‘전화해서 확정’을 선택할 수 있다. 신규 예약은 캘린더에 추가하지 않는다. 기존 일정을 옮기는 경우 ‘전화로 변경 확정 후 기존 일정 이동’으로 표시하며, 변경이 확인된 뒤 기한 안에 해당 일정 한 건만 옮긴다. 아래 확정 단계는 전화로 문의한 뒤 별도 예약처 API에서 시간을 하나 선택하는 방식이다. 실제 예약처의 호환성은 별도로 확인해야 한다.

## 시험 전 확인

1. 운영 사용자와 분리한 시험 계정을 준비한다. API 키를 본인 기기에만 저장한다. `GET /api/config`에서 `inbox.lab=false`, `booking.proposals=true`를 확인한다. 개인 일정 API에 한국 시간 기준 내일 15시부터 16시까지 팀 회의를 만든다. [클라이언트 계약](interfaces.md#iphone-예약-알림과-제안함)을 참조한다.
2. 개발용 iPhone의 푸시 서명은 development다. `HEARTS_APNS_ENVIRONMENT=sandbox`, `HEARTS_APNS_TOPIC=app.hearts.ios`, `HEARTS_APNS_TEAM_ID`, `HEARTS_APNS_KEY_ID`, `HEARTS_APNS_KEY_FILE`을 함께 설정한다. `booking.push_platforms`에서 ios를 확인한다. 서명과 토큰 등록만으로 도착 여부를 판단하지 않는다.
3. [KAT 발신 설정](kat-calls.md)에 따라 `KAT_API_KEY`, `KAT_RESULT_URL`, `KAT_RESULT_SECRET`을 설정한다. 시범 서버에는 `HEARTS_BOOKING_INQUIRY_NUMBERS`에 동의받은 팀원 번호만 쉼표로 구분해 등록한다. 확정을 허용한 번호도 이 목록에 있어야 전화할 수 있다. 빈 값은 발신 차단이다. 미설정 시 기존 공용 서버의 사용자 확인 번호 정책이 유지된다. `booking.inquiry`와 콜백 도달 여부를 확인한다.
4. `HEARTS_MEMORY=1`에서 본인이 질문에 답한 경우에만 검진 후보에 선호 시간을 적용한다. [문자 예시와 복구](notification-contracts.md#iphone-예약-알림)를 참조한다.
5. 문의처와 시간을 저장한 뒤 받은 최신 제안을 확인한다. 팀원에게 한 번만 문의하고 결과 보고에 포함된 시각이 승인한 구간의 시작과 일치할 때만 다음 단계의 선택지를 만든다. 범위 밖의 시간은 자동 확정하지 않는다.

## 선택한 예약처 연결

한 계정의 일정 한 건만 연결한다. 사용자 동의와 예약처의 승인된 인터페이스가 모두 필요하다. 아래 계약은 Hearts에서 구현한 요청 형식이다. 임의의 병원이나 KAT가 이 API를 지원한다고 가정하지 않는다.

서버 밖 비밀 저장소가 제공하는 절대 경로의 JSON 파일을 서버 계정만 읽을 수 있게 한다. `HEARTS_BOOKING_PARTNER_FILE`로 지정하고 서버를 시작한다. Compose는 기본 파일에 `docker-compose.booking.yml`을 추가한다. 실제 사용자 정보나 키를 프로젝트 또는 로그에 쓰지 않는다.

| 필드 | 용도 |
| --- | --- |
| owner | 인증된 user_id, assistant_id, account_id가 일치하는 Scope |
| source_id, source_revision | Hearts 일정의 event_id, revision. 문의처를 저장했다면 갱신된 원본을 사용한다. |
| destination, number | 승인한 문의처 이름과 허용 목록에 등록된 번호 |
| origin, clinic, token | 예약처와 합의한 HTTPS 호스트, 지점 ID 및 제한된 접근 토큰 |
| name, expires_at | 전달에 동의한 이름과 시각대가 포함된 동의 만료 시각 |
| birthday | 신규 검진에만 필요한 생년월일. 치과 변경에는 지정하지 않는다. |
| original_reservation | 변경할 때 예약처에서 지정한 기존 예약의 참조 |
| google | 변경할 때만 계정 account_id, 원본 event_id와 etag, 해당 계정의 유효한 token을 지정한다. |

서버는 Google 계정의 기본 캘린더에서 원본 ID와 버전, 시각을 대조하고 후보 구간이 비었는지 조회한다. Hearts의 원본과 Google 원본은 사전에 대응시켜야 한다. 전체 Google 일정을 Hearts로 복제하지 않는다. 시범 설정은 단기 토큰을 전제로 하며 만료 시 새로 연결해야 한다.

## 예약처 요청과 재조회

- `PUT /v1/clinics/{clinic}/reservations/{operation_id}`로 한 번만 요청한다. Bearer 인증에는 예약처 토큰을 쓰고 Idempotency-Key에는 경로와 같은 작업 ID를 쓴다. 본문은 mode, person, window, terms, expires_at을 전달한다. 변경이면 original_reservation을 포함한다. person에는 변경 시 name만, 신규 검진에는 name과 date_of_birth를 보낸다.
- 예약처는 같은 작업 ID를 중복 실행하지 않고 만료, 지점, 대상, 시간과 전달 항목을 집행해야 한다. `GET`으로 같은 경로를 읽는다. 응답은 operation_id, receipt_id, clinic, window, status, recorded_at, terms를 포함한다. confirmed 또는 declined만 허용한다. 요청과 어긋난 응답은 미확인으로 유지한다. 예약처의 조건 집행을 검증하지 못한 경우 연결을 사용하지 않는다.
- Google 일정은 별도 승인과 별도 작업 ID를 쓴다. 기존 일정 원본 버전, 빈 시간과 연락처를 다시 확인하고 `If-Match`를 사용한다. 저장 응답을 잃어도 재조회 결과의 작업 ID와 실제 시각을 확인한다. 조회가 불가능하면 미확인으로 유지하며 다시 전화하지 않는다. 신규 검진은 캘린더에 쓰지 않는다.

## 인수 기록

앱 실행 중, 백그라운드, 종료, 기기 잠금 각각에서 기기 수신, 서버 접수, 제안 생성, 푸시 수신 시각과 잠금 해제 후 전송 여부를 기록한다. 문자 본문, 번호, 인증키와 실제 환자 정보는 기록하지 않는다. 모의 성공은 실기기 수신이나 실예약 성공으로 집계하지 않는다.
