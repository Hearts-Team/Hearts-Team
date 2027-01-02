# 공통 데이터 모델

Python 모듈에서 `from app.contracts import Task, Scope` 형태로 가져옵니다.
Pydantic 모델로 데이터 형식을 검증합니다.

| 찾는 것 | 읽을 곳 |
| --- | --- |
| iOS·Android 첫 대화와 iPhone 예약 알림·제안함 | [iOS와 Android 첫 대화](#ios와-android-첫-대화) · [iPhone 예약 알림과 제안함](#iphone-예약-알림과-제안함) |
| 같은 업무 전달 예시와 모듈 간 약속 | [같은 업무를 주고받는 예시](#같은-업무를-주고받는-예시) · [모듈 간 약속](#모듈-간-약속) |
| 대화 기억, 조회·수정·삭제, 동의와 기억 제안 | [기억을 답변에 반영하기](#기억을-답변에-반영하기) · [저장된 기억 보기, 고치기, 지우기](#저장된-기억-보기-고치기-지우기) |
| 도구 추가, 공통 승인 카드, 단계형 조회 | [도구 추가](#도구-추가) · [공통 승인 카드](#공통-승인-카드) |
| 실행 이벤트와 채팅 위젯 규격 | [Agent 실행 이벤트](#agent-실행-이벤트) · [채팅 위젯](#채팅-위젯) |
| Playground 실행 API, 채팅 첨부, 음성·웹 탐색 | [Playground 실행 API](#playground-실행-api) · [채팅 첨부](#채팅-첨부) |
| 관리자 계정 모니터링 | [계정별 상태·최근 작업과 비용](#관리자-계정-활동) |
| 14-8-2 모의·실제 KAT 발신과 14-8-3 기능별 장애 격리 | [14-8-2 모의 전화](#14-8-2-모의-전화) · [14-8-2 실제 KAT 발신](#14-8-2-실제-kat-발신) · [14-8-3 기능별 장애 격리](#14-8-3-기능별-장애-격리) |
| KAT 전화 대행과 7a 공통 Runtime 대기열 | [선택 기능 · KAT 전화 대행](#선택-기능--kat-전화-대행) · [공통 Runtime 대기열](#공통-runtime-대기열) |

[실제 주문과 Google 조회](../tools/real_order/README.md#앱과-pc의-통신)는 Android QA와 한 PC에서만 쓰는 별도 규격입니다. [네이버쇼핑 한 개 담기](../tools/real_order/README.md#네이버쇼핑에서-한-개만-담기)는 이 규격에서 다른 기능과 분리해 실행합니다. 공용 서버의 로그인, 기기 조작, 승인, 실제 전화 규격에는 이 경로가 없습니다.

공용 서버는 [본인의 일정](developer-api.md#개인-일정과-마감)을 기준으로 [알림과 제안](notification-contracts.md#앱과-서버의-http-약속)을 접수합니다. [승인과 결과](reusable-actions.md#제안-접수와-복원)는 실행 기록과 연결합니다. [KAT 예약 문의](kat-calls.md#예약-제안에서-가능한-시간만-문의하기)는 사용자가 승인한 시간 문의만 허용합니다. 예약 확정은 [서버가 허용한 시험 번호](kat-calls.md#시험-번호에만-예약-확정하기)에만 엽니다. 그 밖의 예약 확정과 캘린더 변경은 [공통 규격 시험](notification-contracts.md#예약-인터페이스와-가상-대역)에서 구분해 다룹니다.

다른 업무를 추가할 때는 [어디까지 재사용할지](reusable-actions.md) 먼저 확인합니다. 모델이 선택한 도구를 기존 승인 그래프에서 실행하고, 원본 대조가 필요한 경우 `ResourceActions`로 한 번만 전송합니다.

| 파일 | 모델 | 주요 필드 | 연동 대상 |
| --- | --- | --- | --- |
| [task.py](../app/contracts/task.py) | Scope | user_id, assistant_id, account_id(선택) | 전체 |
| [채팅 위젯](#채팅-위젯) | WidgetData, WidgetSnapshot, WidgetAction | scope, version, candidates, widgets, request_id, expected_revision | integration, memory, proactivity, runtime → interaction |
| [task.py](../app/contracts/task.py) | Task | task_id, scope, source, goal, constraints | interaction, proactivity → runtime |
| [event.py](../app/contracts/event.py) | Event | event_id, scope, source, event_type, resource_id, revision, occurred_at, payload | integration → memory, proactivity |
| [agent_event.py](../app/contracts/agent_event.py) | AgentEvent | task_id, run_id, sequence, event_type, occurred_at | runtime → 실행 관찰자 |
| [action.py](../app/contracts/action.py) | Action | operation_id, task_id, scope, tool_name, arguments, expected_revision(선택) | runtime → interaction, memory, integration |
| [context.py](../app/contracts/context.py) | Context, Memory | scope, memories, preferences, recent_messages | memory → interaction, proactivity, runtime |
| [approval.py](../app/contracts/approval.py) | Approval | approval_id, action, status, expires_at, preview(선택) | interaction ↔ runtime |
| [booking.py](../app/contracts/booking.py) | BookingApprovalView, BookingViewState | allowed_options, reason, view_version, current, latest_decision | runtime ↔ interaction |
| [예약 결과](notification-contracts.md#앱에서-결과를-표시할-때) | BookingResult | outcome, confirmed_start, confirmed_end, alternatives, calendar, summary | runtime → interaction |
| [예약 전화](notification-contracts.md#선택한-범위를-실행할-때) | ApprovedCall, DisclosurePermission, CallEvidence | requirements, disclosures, operation_id, report_version, proof | 서버 내부에서만 사용 |
| [일정 원본](notification-contracts.md#선택한-범위를-실행할-때) | TargetCandidate, CalendarDispatch | refs, duration, calendar_support, dispatch, result | runtime ↔ integration |
| [proactivity.py](../app/contracts/proactivity.py) | ProposalEvidence, ResourceChangeProposal, HandoffReceipt | problem_ref, problem_started_at, hold_state, key, status, lookup_until | runtime ↔ proactivity |
| [operations.py](../app/contracts/operations.py) | ChangeDispatch, ResourceReadError, RecheckPolicy | dispatch, reason, result, 조회 실패 사유와 조회 한도 | runtime ↔ interaction, integration, memory |
| [settings.py](../app/contracts/settings.py) | SettingSnapshot, SettingChoice | target_ref, revision, options, option_id, send_before | runtime ↔ integration |
| [추가 질문](#추가-질문) | Clarification, ClarificationPreview, ClarificationAnswer | question_id, status, expires_at, preview / option_id 또는 text | runtime ↔ interaction |
| [승인 카드](#공통-승인-카드) | ApprovalPreview | title, fields, inputs, notice, approve_label, reject_label | 도구 → runtime → interaction |
| [실행 미리보기](#실행-미리보기) | TaskPreview, ProgressPreview, ResultPreview | title, fields, 종류별 source·stage·status | runtime → interaction |
| [채팅 첨부](#채팅-첨부) | FileSupport, FileView, StoredFile, FileContent, Files | file_id, name, media_type, size, expires_at | integration → runtime → interaction |
| [result.py](../app/contracts/result.py) | ToolResult | operation_id, outcome, data, error | integration(외부 API), interaction(기기 조작) → runtime |
| [result.py](../app/contracts/result.py) | TaskResult | task_id, status, message | runtime → interaction, proactivity |
| [verification.py](../app/contracts/verification.py) | Verification | operation_id, verdict, checked_at, evidence, reason(선택) | integration → runtime |
| [interfaces.py](../app/contracts/interfaces.py) | ToolSpec | tool, needs_approval, prepare(선택), preview(선택), revise(선택), recover(선택), retry_on_unknown(선택), stepper(선택), direct_answer(선택), display_name(선택) | interaction, integration → runtime |

## iOS와 Android 첫 대화

[첫 대화 라우터](../app/runtime/match.py)는 공용 서버의 기존 API 키와 `X-Hearts-Platform` 헤더 하나를 사용합니다. 값은 `ios` 또는 `android`입니다. 같은 계정은 두 플랫폼에서 진행 중인 대화, 남은 시간, 확인 글과 확정한 기억을 공유합니다.
`RUNTIME_DATABASE_URL`로 연결한 PostgreSQL, `HEARTS_MEMORY=1`, 기존 `memory_extract` 모델 설정,
음성 전용 `HEARTS_MATCH_OPENAI_API_KEY`와 대상 `HEARTS_MATCH_USER_ID`가 필요합니다.
대상은 `/api/config`의 user_id 한 개입니다. 전체 계정에 열 때만 `all`로 지정합니다.
음성 키는 앱에 내려보내지 않습니다. OpenAI로 글과 기억을 정리할 때는 기존 `OPENAI_API_KEY`도 필요합니다.
비용은 음성 전용 프로젝트와 기존 모델 게이트웨이에 각각 발생합니다.
계정마다 최근 24시간 동안 첫 대화를 최대 15회 새로 시작할 수 있습니다. 중간에 나가도 시작 횟수에 포함됩니다. 한 대화당 음성 연결은 5회, 글 입력은 80회까지 허용합니다.

| 요청 | 응답과 동작 |
| --- | --- |
| GET /api/config | 대상에게만 `match`에 `{"version":1,"seconds":300,"voice":true}`를 줍니다. 로그인 전에는 전체 활성화 시에만 GET /api/runs/match/capabilities에서 같은 공개 설정을 줍니다. |
| GET /api/runs/match | `status`는 none, talking, decide, declined, review, done 중 하나입니다. 진행 중이면 id, agent, mode, assistant, seconds_left가 있습니다. |
| POST /api/runs/match | request_id(UUID), agent(dawnmist, berrymilk, sprout 또는 구버전의 moonhalo, tangerine), language(ko 또는 en), mode(voice 또는 text), consent(true). 재연결과 방식 변경에도 첫 시작 시각부터 최대 300초입니다. 진행 중이던 10분 대화에도 원래 시작 시각을 적용합니다. |
| POST /api/runs/match/{id}/voice | request_id, consent, sdp(오디오만). 앱은 연결마다 캐릭터에 따라 `voice`에 `haetsal`(여성) 또는 `hanul`(남성)을 보냅니다. 구버전은 `noeul`(생략 시 기본값)과 `sandeul`을 계속 사용할 수 있습니다. 다시 연결해도 기존 대화와 종료 시각을 유지합니다. NDJSON의 answer.sdp로 WebRTC를 잇습니다. ready, ping, clock.seconds_left, user.text, assistant.text, verdict.together, end.reason을 보냅니다. |
| POST /api/runs/match/{id}/messages | request_id, text. 같은 NDJSON으로 다음 질문을 반환합니다. 같은 요청을 재전송해도 새 턴을 만들지 않습니다. |
| POST /api/runs/match/{id}/decision | `{"together":true}`면 확인 글을 엽니다. false이면 초안을 폐기합니다. 서버는 호칭 외에 사용자 발화로 확인된 내용이 하나라도 있을 때만 결정을 묻습니다. |
| GET /api/runs/match/{id}/review | 대화 중 준비한 `{"segments":[{"text":"답은 "},{"text":"짧게","fact":"f1"},{"text":" 드릴게요."}]}`를 읽습니다. 공백을 유지합니다. |
| PUT /api/runs/match/{id}/review | `{"edits":[{"fact":"f1","text":""}]}`처럼 변경분만 보냅니다. 빈 값은 제외하고 수정하지 않은 것은 강조된 원문만 기존 기억으로 옮깁니다. 확인과 초안 삭제는 한 트랜잭션입니다. |
| GET /api/runs/match/{id}/morning | 삭제한 기억은 빼고 같은 segments 규격으로 인사를 만듭니다. |

[질문 지침](../app/memory/match.py)은 처음 1분은 호칭과 관심사, 이후 75초는 맡길 일, 75초는 선택 기준, 60초는 소통 방식, 마지막 30초는 사용자 질문을 우선합니다. 이미 답한 내용은 건너뛰고 최근 사례를 이어갑니다. 주제별 필수 문항은 없습니다.

- 사용자가 “여기까지”, “여기서 끝내고 싶어요”처럼 대화 전체를 마치자고 하면 바로 마무리합니다. “더 할 말이 없어요”는 종료 의사를 확인합니다. “네”는 직전 질문이 종료 확인일 때만 유효합니다. 그 밖의 표현은 대화 모델이 확인을 제안할 수 있습니다.
- 글은 메시지 단위로, 음성은 상대가 답하기 시작하거나 입력 자막이 1.8초간 더 들어오지 않을 때 모아서 판단합니다. 음성은 `clock.seconds_left=0`을 보낸 뒤 연결을 닫고 앞선 답의 처리를 기다립니다. 앱은 결과를 받을 때까지 이벤트 스트림을 유지합니다.
- 시간 만료와 조기 종료 모두 `verdict.together`가 참이면 `decide`, 거짓이면 `declined`입니다. 이름 외에 확인할 내용이 없으면 초안을 버립니다. **저장 없이 나가기**는 남은 시간과 무관하게 `decision`에 false를 보내 초안을 버립니다.
- 앱과 서버 모두 300초 설정을 지원하는 버전을 함께 배포하세요. 600초만 지원하는 이전 앱은 새 설정에서 첫 대화를 열지 않습니다.

음성과 자막의 보관 범위는 [첫 대화와 기억 확인](privacy.md#ios와-android-첫-대화와-기억-확인)을 따릅니다.
키를 비워 기능을 중지해도 확정한 기억은 기존 기억 API에서 관리할 수 있습니다.

## iPhone 예약 알림과 제안함

Android는 `platform: android`로 등록한다. [Android 예약 알림](notification-contracts.md#android-예약-알림)은 iPhone과 달리 건강검진 **예약 시각**도 받는다. 검진 마감과 구분한다.

- [알림 전송과 개인 정보](notification-contracts.md#iphone-예약-알림)에서 허용된 업무명과 한국 시간을 보낸다. 모든 시각 처리는 수신 시각 기준이다. 조회한 제안의 ID와 버튼을 검증하는 카드 ID를 바꿔 쓰지 않는다.
- `Card.reference_id`, `Card.booking_stage`, `Card.checkup_call`은 [제안함](developer-api.md#제안함)의 선택 필드다. 현재 카드의 동작을 보낼 때는 `target_id`에 `Card.id`를 쓴다.
- `InquiryNeeded.preferred_window`는 저장된 선호에 맞는 빈 구간이 있을 때만 포함하는 `TimeWindow`다. `ContactRequest`도 같은 값을 받는다. 사용자가 바꾼 구간이 우선이며 문의 동작은 승인 단계에서만 가능하다.
- 등록한 예약처를 통한 확정과 Google 일정 변경은 [예약처 시범 연결](booking-pilot.md)을 따른다. 기존 전화 문의 규격은 유지한다.

## 같은 업무를 주고받는 예시

```python
from uuid import uuid4

from app.contracts import Action, Context, Memory, Scope, Task

scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
task = Task(
    task_id=uuid4(),
    scope=scope,
    source="user",
    goal="내일 오후 2시에 면접 일정 잡아 줘",
    constraints=["초대 메일 발송 금지"],
)
context = Context(
    scope=scope,
    memories=[Memory(text="면접은 한 시간으로 잡아 줘", source="chat:example")],
)
action = Action(
    task_id=task.task_id,
    scope=task.scope,
    operation_id=uuid4(),
    tool_name="calendar.create",
    arguments={"title": "면접", "send_invites": False},
)
assert Task.model_validate_json(task.model_dump_json()) == task
```

위 예시의 UUID는 가상 값입니다. 실제 Scope에는 서버가 확인한 식별자를 넣습니다.
도구별 필수 인자 검증과 외부 호출은 이 예시에 포함하지 않습니다.

## 모듈 간 약속

- Task.source는 직접 요청 `user`, 선제 제안 `proactive`, 예약 업무 `scheduled` 중 하나입니다.
- 하나의 task_id 아래 여러 행동이 있을 수 있습니다. 같은 변경을 재확인할 때 operation_id를 유지하고, 대상이나 변경값이 달라지면 새 ID를 씁니다.
- 기억마다 text와 source를 전달합니다. expires_at은 선택입니다. about_user는 사용자 본인에 관한 내용으로 확인된 기억에만 `true`이며 기본값은 `false`입니다. `false`인 기억을 사용자의 취향으로 단정하지 않습니다. 이벤트 발생 시각과 만료 시각은 모두 시간대를 포함합니다.
- integration은 [수집기](../app/integration/collect.py)로 새로 생긴 변화만 Event로 만듭니다. 같은 계정, 출처, 변화에는 항상 같은 event_id를 쓰므로 받는 쪽은 event_id로 중복을 거릅니다. 같은 대상(resource_id)의 다른 변화는 event_id가 다릅니다.
- 언제 수집할지는 proactivity의 [scheduler](../app/proactivity/scheduler.py)가, 무엇을 가져올지는 integration의 수집기가 정합니다. 수집기가 돌려준 cursor는 scheduler가 Event와 함께 저장하고 다음에 그대로 넘깁니다. 앱에서 연결한 Gmail은 scheduler 대신 [새 메일 신호](developer-api.md#새-메일-신호)가 올 때 같은 수집기로 읽고, cursor는 연결과 함께 저장합니다. [새 메일 판단 시험](developer-api.md#새-메일-판단-시험)을 켜면 저장 후 proactivity가 소유자와 제목 표시가 일치하는 Event만 판단합니다. 수집기는 외부 응답을 기다리는 시간을 스스로 제한하고, 실패하면 예외를 냅니다.
- Event.event_type은 `대상_과거형동사` 형식의 snake_case로 씁니다. 지금은 Gmail의 `message_received` 하나이며, 다른 출처는 수집기를 만들 때 같은 형식으로 정하고 이 문서에 추가합니다.
- Event.payload에는 받는 쪽이 판단에 필요한 최소 항목만 넣고 본문은 넣지 않습니다. 본문이 필요하면 resource_id로 원본을 다시 읽습니다. Gmail `message_received`의 payload는 `subject`(제목)와 `from`(보낸 사람)입니다.
- Approval은 생성 시 Action의 중첩 인자까지 복사하며 기본 상태는 `pending`입니다. 실행 전에 서버에서 원래 승인한 값과 현재 권한, 만료, 일회성 소비 여부를 확인해야 합니다.
- ToolResult.outcome은 `succeeded`, `partial`, `failed`, `unknown`입니다. 응답이 유실되면 `unknown`으로 기록합니다. 외부 변경은 자동 반복하지 않고 원본을 재조회해 검증합니다.
- Verification.verdict는 `applied`, `not_applied`, `unknown`입니다. 원본이 승인한 값과 같고 그 작업이 남긴 표식(Google 캘린더는 `extendedProperties.private.hearts_operation_id`)이 있으면 `applied`, 값만 같고 표식이 없거나 표식은 있지만 값이 다르면 `unknown`, 다르지만 revision이 Action.expected_revision 그대로면 `not_applied`, 승인 뒤 다른 변경이 있었거나 원본을 읽지 못하면 `unknown`입니다. `unknown`에서 다시 실행하면 같은 변경이 두 번 적용될 수 있습니다.

[핵심 예제와 검증 테스트](../tests/test_contracts.py)

## 기억을 답변에 반영하기

```python
from app.memory.retrieval import build_context

context = await build_context(task, records, model)
result = await runtime.run(task, context=context)
```

- `build_context`는 사용자 본인의 기억(`about_user=true`)을 글자 수 합이 4,000자 이하일 때 고르지 않고 모두 넘깁니다. 나머지 기억은 모델이 업무에 필요한 것만 고릅니다. 본인 기억이 4,000자를 넘으면 본인 기억도 모델이 고릅니다. 본인 기억만 있고 한도 안이면 고르기 요청을 보내지 않습니다.
- 자동 포함분을 제외하고 글, 출처, 본인 여부와 만료 시각이 모두 같은 기록은 하나로 합칩니다. 모델은 빼면 답이 달라지는 필수 근거(충돌 양쪽 포함)를 `ids`로, 보조 근거를 중요도순 `supporting_ids`로 반환합니다. 자동 포함분과 필수 근거를 먼저 배정한 뒤 출처 종류별로 적게 뽑힌 순서, 같은 순서에서는 중요도순으로 채웁니다. 결과는 원래 시간순입니다. `Context` JSON의 UTF-8 한 바이트를 한 토큰으로 보수적으로 계산합니다. 필수분만으로 98,304를 넘으면 근거를 자르지 않고 처리를 중단합니다.
- `context`는 선택입니다. 생략하거나 넘길 기억이 없으면 기존과 똑같이 실행합니다.
- `context.scope`가 `task.scope`와 다르면 모델을 호출하기 전에 `ValueError`가 발생합니다.
- 모델에는 `memories`의 `text`, `source`, `about_user`와 [앞에서 주고받은 말](#앞의-답에-이어-말하기)인 `recent_messages`를 전달합니다. `recent_messages`의 각 항목은 `role`(`user` 또는 `assistant`)과 `text`이며 `user`로 시작해 번갈아 나옵니다. `preferences`는 아직 사용하지 않습니다.
- `throttle_delays`는 기존 호출부와 호환하기 위한 인자입니다. 값을 지정해도 요청 제한·시간 초과·503이 발생하면 [자동 재전송하지 않습니다](development.md#모델-장애-복구).
- [예제](../examples/memory.py)로 가상 기억의 유무에 따른 답변을 비교합니다.

### 대화에서 들은 말 기억하기

`HEARTS_MEMORY=1`이면 실행 API와 Playground가 OpenAI와 Bedrock 모드에서 사용자의 말을 기억해 새 대화에 씁니다. 기본값은 꺼짐입니다.

```text
POST /runs → 저장된 기억 조회 ┬ 필요한 기억 고르기 ─────────┬→ Agent Loop → 답변
                              └ 이번 말에서 저장, 삭제할 것 고르기 ┘
```

- 모델은 남길 부분만 고르고, 저장하는 글은 사용자가 쓴 그대로에 말한 날짜를 붙입니다. 떨어져 있는 여러 부분을 기억 하나로 저장할 때는 건너뛴 자리를 `…`로 표시하며, 한 부분이라도 메시지와 다르거나 순서가 바뀌면 그 기억을 저장하지 않습니다. 메시지에 없는 문장과 비밀번호, 인증번호, 카드 번호, 주민등록번호 형식은 코드가 버립니다.
- 부탁이나 질문에 사실이 섞여 있으면 사실만 남기고 이번 일만 부탁하는 말은 뺍니다. "딸이 그림을 좋아하는데 학원 찾아 줘"에서는 앞부분만 저장합니다. "앞으로"나 "이번 주만"처럼 계속 지킬 부탁은 부탁하는 말까지 저장합니다. "모르는 데 전화하는 거 싫어. 네가 대신 해 주면 몰라도"처럼 예외나 조건을 다음 문장에 덧붙이면 두 문장을 한 기억으로 저장합니다. 이미 기억한 말과 뜻이 같으면 다시 저장하지 않지만, 그 기억에 없던 예외나 조건을 덧붙였으면 앞말까지 새로 저장하고 예전 기억은 그대로 둡니다. 고치거나 번역해 달라고 준 글은 사용자의 말로 저장하지 않습니다. 모델이 지침에 따라 구분하며 코드로 검사하지는 않습니다.
- 모델이 본인의 민감정보라고 판단한 말은 [동의](#민감정보-기억-동의)한 사용자만 저장합니다. 동의한 기록이 없으면 그 말만 빼고, 사용자가 기억해 달라고 직접 부탁했을 때만 저장하지 않은 건수를 답변 모델에 알립니다.
- "이번 주만"처럼 기간이 있는 말에는 `expires_at`이 붙습니다. 마지막 날의 다음 날 서울 시간 0시이며, 그 시각부터 고르기와 저장 판단 어느 쪽에도 보내지 않습니다. "나 지금 강남역인데"처럼 오늘만 맞는 말은 오늘이 마지막 날입니다. 예전 말과 다른 말은 덮어쓰지 않고 함께 남깁니다. 모델에는 요청을 받은 순서대로 보내므로, 중단된 실행이 나중에 저장한 말도 그사이 고쳐 말한 내용보다 앞에 옵니다. "이번 주"처럼 기준일이 필요한 말도 요청을 받은 날로 계산하며, 재개할 때 이미 기간이 끝났으면 저장하지 않습니다.
- 답변하는 데 모르는 것이 있어 되물을 때는 그 일에 관해 이미 아는 장소, 날짜, 인원, 물건을 질문에 넣습니다. "면접 보러 어떻게 가?"라고 하면 "1월 5일 판교 면접에 어디서 출발하세요?"처럼 묻습니다. 건강과 취향은 질문에 넣지 않고, 이름이 같은 사람이 둘 이상이면 관계나 소속으로만 구분해 묻습니다. 모델에 주는 지침이고 코드로 검사하지는 않으므로 지키지 않은 답이 나올 수 있습니다.
- 사용자가 잊어 달라고 하면 바로 지우고 그 답변부터 쓰지 않습니다. 답변 모델에는 저장하거나 지운 건수만 알리고 기억의 글은 넘기지 않습니다. [목록에서 골라 고치거나 지울](#저장된-기억-보기-고치기-지우기) 수도 있습니다.
- 기억을 바꾸기 전에 저장할 말과 지울 기억의 키를 실행 기록에 저장합니다. 처리 도중 서버가 멈추면 다시 고르지 않고, 재시작한 뒤 다른 준비보다 먼저 저장한 계획대로 마저 처리합니다. 재시작할 때 기억이 꺼져 있거나 개별 삭제 표시 도입 전의 미완료 계획이면 지우기만 합니다. 같은 저장을 다시 처리해도 다른 실행에서 이미 지운 기억은 되살리지 않습니다. [삭제 표시 보관](privacy.md#기억)
- 전송 대기를 마쳤거나 승인·추가 질문 뒤에 실행을 재개할 때는 처음 고른 기억 중 같은 Scope에서 여전히 같은 내용과 버전으로 남은 것만 씁니다. 번호가 빠져도 뒤의 기억에 새 번호를 주지 않습니다. 근거가 달라진 요청을 그대로 이어 보내거나 같은 외부 작업을 다시 실행하지 않습니다.
- 보내기 전에 기억이 지워지거나 만료되면 그 기억을 뺍니다. 남은 기억이 없거나 본인 기억만 합계 4,000자 이하면 고르기 요청을 보내지 않습니다. 저장·삭제 판단은 별개입니다. 모델이 답을 돌려줬어도 그사이 근거가 달라졌으면 답을 쓰지 않고 `failed`로 마칩니다. 기억을 읽지 못했을 때도 `failed`입니다.
- 기억을 지운 실행이 실패하거나 중지되면 이미 지운 건수를 결과 메시지에 덧붙입니다. 같은 말을 그대로 다시 보내면 남은 기억이 지워질 수 있기 때문입니다.
- 지워졌는지 확인하지 못하면 답하지 않고 `failed`로 마칩니다. 이전 버전이 저장한 대화에 지운 기억이 남아 있을 수 있으면 재시작하거나 승인해도 모델과 도구를 부르지 않고 `failed`로 마칩니다.
- 기억은 Scope의 user_id, assistant_id, account_id가 모두 같을 때만 읽습니다. 공용 서버에서는 웹 로그인과 API 호출의 Scope가 달라 기억도 따로 저장됩니다.
- 기억을 고르지 못하면 알레르기 같은 조건이 빠질 수 있으므로 답하지 않고 `failed`로 마칩니다. 저장만 실패하면 답변은 계속합니다. 한 메시지에서 고른 기억은 모두 저장하거나 하나도 저장하지 않으며, 저장이 끝나기 전에는 다른 실행에서 일부만 보이지 않습니다.
- 기억은 [실행 상태와 같은 DB](development.md#실행-상태-저장)에 저장합니다. 실행 기록과 달리 2시간이 지나도 지우지 않습니다. 유효 기간이 끝난 기억은 조회에서 바로 제외하고 잠금과 처리량에 따라 나누어 지웁니다. `runtime` 스키마는 백업에서 제외되므로 DB를 잃으면 기억도 복구할 수 없습니다.
- 고르기와 저장은 동시에 실행하며, 각각 최대 30초까지 전송을 기다립니다. 이 시간은 상위 Agent의 대기 한도와 별도입니다. 기억 판단은 상위 Agent의 `model_calls`에 넣지 않지만 `summary.bedrock`에는 실제 전송을 합산합니다. 기억을 켜면 도구 판단과 일반 채팅의 출력 한도는 1,024토큰에서 4,096토큰으로 늘어납니다. [자동 선택에서 서버가 바로 답할 수 있는 요청](development.md#자동-선택)은 저장·삭제를 판단하지 않습니다. 답변에 쓸 기억이 없으면 답변 모델도 생략합니다. 그 밖의 [정해진 문장](development.md#기억-저장삭제-판단-생략)은 저장·삭제 판단만 생략합니다.

### 앞의 답에 이어 말하기

"전화해서 확인해 드릴까요?"로 끝난 답에 "응"이라고 하면 새 실행이 시작됩니다. `POST /runs`에 마지막으로 `completed`가 된 실행의 ID를 `previous_run_id`로 보내면 앞에서 주고받은 말을 답변 모델에 함께 넘깁니다. 그 뒤의 실행이 실패하거나 취소됐어도 같은 ID를 보내면 이어집니다. 사용자가 새 대화를 시작했으면 보내지 마세요. `GET /config`의 `continues_runs`가 참일 때만 보내세요. 이 필드를 모르는 이전 서버는 422를 반환합니다.

- 앞 실행의 질문, 추가 질문과 답, 최종 답변을 넘깁니다. 앞 실행도 이어 말한 것이었으면 합계 4,000자까지 더 앞의 말도 넘깁니다. 도구 결과와 승인안은 넘기지 않습니다. 앞에서 본 [첨부 파일](#채팅-첨부)은 따로 다시 붙입니다.
- 다음 경우에는 오류 없이 새 대화로 시작합니다.
  - 끝난 지 30분이 지났거나, 완료되지 않았거나, 서버 메모리에서 지워진 실행
  - 다른 사용자의 실행, 제안 확인, 제안을 수락한 실행, 모바일 탐색, 재시작 뒤 복원한 실행
  - 이번 요청과 `mode`가 다른 실행. 앞의 말을 다른 모델 제공자에 보내지 않습니다.
  - 기억을 지워 달라고 한 실행
  - 앞의 말에 쓴 기억이나 그 말에서 저장한 기억을 하나라도 지웠거나 고쳤거나 기간이 끝난 경우
  - 모델을 부르지 않고 서버가 바로 답한 실행
- `previous_run_id`를 보냈으면 앞의 말을 넘기지 못했어도 서버가 [바로 답하지](development.md#자동-선택) 않고 모델이 답합니다. 앞에서 전화번호를 물었을 때 "1588-1234"를 뺄셈으로 계산하지 않게 하기 위해서입니다.
- 실행 도중 그 기억을 지우면 앞의 말도 다음 모델 요청부터 뺍니다. 이번 말에서 기억을 지워 달라고 했을 때도 앞의 말을 넘기지 않습니다.
- 저장하거나 지울 말과 공공데이터 도구는 이번 말만 보고 고릅니다. 이번 말이 [정해진 인사나 감사 한마디](development.md#기억-저장삭제-판단-생략)면 저장·삭제 판단만 생략합니다. 답변에는 여전히 넘길 수 있는 앞말과 기억을 반영합니다.
- 앞에서 "응"이라고 답했어도 승인으로 보지 않습니다. 전화는 승인 카드에서 승인해야 걸립니다.

### 저장된 기억 보기, 고치기, 지우기

API 키로 호출할 때는 경로 앞에 `/api`를 붙입니다. 소유자는 인증 정보로 정하며 요청으로 바꿀 수 없습니다. 웹 로그인과 API 키는 기억이 따로 저장되므로 지금 인증한 쪽의 기억만 나옵니다. `HEARTS_MEMORY`를 꺼도 조회와 삭제는 할 수 있지만 고칠 수는 없습니다.

| 요청 | 동작 |
| --- | --- |
| `GET /runs/memory` | 유효한 기억을 최근에 저장한 순서로 `items`에 모두 반환합니다. |
| `GET /runs/memory?view=display` | 읽기 전용 목록입니다. 같은 순서로 `text`, `sensitive`, `expires_at`만 반환합니다. 유효한 기억이 100건을 넘으면 409, 100건 이하여도 JSON 본문이 1 MiB를 넘으면 406을 반환합니다. 두 경우 모두 목록을 보내지 않습니다. |
| `PUT /runs/memory/{memory_id}` | 본문 `{"text": "고친 글"}`로 이 기억을 고치고, 고친 항목을 반환합니다. 앞뒤 공백을 뺀 1~4,000자입니다. |
| `DELETE /runs/memory/{memory_id}` | 이 기억만 지우고 204를 반환합니다. 없거나 이미 지웠거나 기간이 끝났거나 소유자가 다르면 같은 404입니다. |

- 기본 목록(`view=full`)과 수정 응답의 각 항목에는 `memory_id`, 말한 날짜가 붙은 글 `text`, 날짜를 뺀 글 `content`, 본인에 관한 내용인지 `about_user`, 동의를 받아 저장한 민감정보인지 `sensitive`, 유효 기간 `expires_at`이 있습니다. 두 목록 모두 기간이 없으면 `expires_at`은 `null`입니다.
- 고칠 때는 `content`를 입력란에 넣고 고친 글만 보냅니다. 말한 날짜, 유효 기간, 출처와 목록 순서는 서버가 그대로 둡니다. 본인에 관한 말인지와 민감정보인지는 [저장할 때와 같은 기준](#대화에서-들은-말-기억하기)으로 모델이 다시 판단합니다. 바뀐 것이 없으면 모델을 부르지 않습니다.
- 고치면 새 글을 저장하면서 기존 글을 지우며 되돌릴 수 없습니다. `memory_id`도 바뀌므로 응답의 값으로 바꿔 씁니다. 진행 중인 실행에서는 기존 글이 지운 기억과 같이 빠지고, 새 글은 다음 메시지부터 씁니다.
- 고치지 않았을 때는 기존 글이 그대로 남습니다. 404는 이미 고쳤거나 지웠거나 기간이 끝났다는 뜻이고, 409는 민감정보인데 [동의](#민감정보-기억-동의)가 없거나 서버의 기억이 꺼졌다는 뜻입니다. 422는 글이 비었거나 너무 길거나 비밀번호 같은 값이 들어 있을 때, 429는 실행 중인 요청이 많을 때입니다. 모델이 25초 안에 판단하지 못하면 503입니다.
- 저장을 확인하지 못했을 때도 503이며, 응답을 받지 못했을 때와 같이 이미 고쳤을 수 있습니다. 목록을 다시 읽어 확인합니다. 같은 요청을 다시 보내도 두 번 저장하지 않습니다.
- 지운 기억은 진행 중인 실행에서도 다음 전송 전에 제외합니다. 이미 외부에 보낸 요청이나 화면에 표시한 글은 회수할 수 없습니다. [보관 범위와 삭제 표시](privacy.md#기억)
- 삭제에서 503이면 지웠는지 확인하지 못한 것이므로 같은 요청을 다시 보냅니다. 다시 보낸 요청의 404는 이미 지웠거나 그사이 기간이 끝났다는 뜻입니다. 기간이 끝난 기억은 즉시 목록에서 제외하고, DB에서는 [정리할 때](development.md#실행-상태-저장) 지웁니다.
- `items`가 비어 있으면 유효한 기억이 없는 것입니다. 서버가 기억을 새로 저장하는지는 `GET /config`의 `memory_enabled`로 확인합니다.
- `text`에는 사용자가 쓴 글이 그대로 들어 있으므로 화면에는 문자로만 표시하고 HTML로 해석하지 않습니다.
- Playground에서는 상단의 **기억**에서 목록을 보고 한 건씩 고치거나 지웁니다. 바꿔 말하기 전의 말은 따로 저장돼 있으므로, 나중에 한 말만 지우면 예전 말이 다시 쓰일 수 있다고 삭제 확인 창에서 알립니다.

### 외부 AI 전송 동의

공용 서버의 `GET /api/config` 응답에 `ai_consent`가 있습니다. 로그인 키가 달라져도 같은 소유자의 앱과 웹은 같은 선택을 읽습니다. `user_id`는 요청 본문으로 받지 않습니다.

| 요청 | 동작 |
| --- | --- |
| `GET /api/runs/ai-consent` | 처음에는 `{"version":3,"revision":0,"agreed":false,"decided_at":null}`을 반환합니다. |
| `PUT /api/runs/ai-consent` | 화면에 표시한 안내 버전과 마지막 조회 번호를 담아 `{"version":3,"revision":0,"agreed":true}`를 보냅니다. 철회는 `agreed`를 `false`로 바꿉니다. 응답은 조회와 같은 형식입니다. |

- 변경마다 서버가 `revision`을 하나 올리고 `decided_at`에 UTC 시각을 기록합니다. 이미 적용한 선택을 다시 보내면 처음 저장한 값을 돌려줍니다.
- 안내가 바뀌면 이전 동의는 효력이 없습니다. 안내 버전이 다르거나 철회 전 화면에서 뒤늦게 동의하면 409입니다. 저장 응답을 잃거나 503이 오면 현재 상태를 다시 조회합니다. 단말에 있던 동의만으로 서버 동의를 만들지 않습니다.
- 새 앱과 웹 프록시는 요청에 `X-Iris-AI-Consent: 3`을 보냅니다. 이 헤더가 없고 계정에 선택 이력이 없을 때만 기존 기기 동의를 사용하도록 허용합니다. 철회나 안내 변경으로 기존 동의가 무효가 되면 구버전도 차단합니다.
- 428은 외부 AI 전송 동의가 필요하다는 뜻입니다. 새 작업을 재전송하지 말고 설정을 다시 조회하세요. 회원탈퇴, 신고, 실행 취소, 통화 종료 및 별도 기록 선택은 철회 후에도 가능합니다.
- [저장 범위와 삭제](privacy.md#외부-ai-전송-동의)는 아래 민감정보 기억과 개선용 사용 기록의 선택과 별개입니다.

### 민감정보 기억 동의

API 키로 호출할 때는 경로 앞에 `/api`를 붙입니다. 소유자는 인증 정보로 정하며 요청 본문에서 받지 않습니다. `HEARTS_MEMORY`를 꺼도 사용할 수 있습니다.

| 요청 | 동작 |
| --- | --- |
| `GET /runs/memory/sensitive-consent` | `{"agreed": false, "decided_at": null}`처럼 현재 선택을 반환합니다. `decided_at`이 `null`이면 아직 고르지 않은 것이며 동의하지 않은 것으로 처리합니다. |
| `PUT /runs/memory/sensitive-consent` | `{"agreed": true}`는 동의, `{"agreed": false}`는 거부 또는 철회입니다. 저장된 선택을 반환합니다. 이미 동의했으면 처음 동의한 시각을 그대로 둡니다. |
| `POST /runs/mobile-route`의 선택 헤더 `X-Hearts-Request-Id` | 이어지는 `POST /runs`의 `request_id`와 같은 UUID를 보내면 동의한 소유자의 [개선용 사용 기록](run-logging.md#개선용-사용-기록)에서 두 실행을 연결합니다. 없거나 UUID가 아니면 무시합니다. 분류와 권한, 중복 처리에는 쓰지 않습니다. |
| `GET /runs/record-consent` | [개선용 사용 기록](privacy.md#개선용-사용-기록) 동의를 같은 형식으로 반환합니다. 기록을 남기지 않는 서버는 404입니다. |
| `PUT /runs/record-consent` | `{"agreed": true}`는 동의, `{"agreed": false}`는 거부 또는 철회입니다. 철회하면 남긴 기록도 지웁니다. 503이면 바뀌었는지 확인되지 않은 것이므로 다시 요청하세요. |

- 화면은 목적, 항목, 보관 기간, 거부할 권리와 거부할 때의 불이익을 약관과 분리해 알린 뒤에만 동의를 보냅니다. [현재 처리](privacy.md#기억)
- 동의한 뒤에 기억할 말을 고르기 시작한 메시지부터 저장합니다. 동의하기 직전에 보낸 메시지도 포함될 수 있습니다. 철회하면 구분해 둔 민감정보를 바로 지우며 되돌릴 수 없습니다. 철회하기 전에 고른 민감정보는 그 뒤에 다시 동의해도 저장하지 않습니다.
- 선택과 삭제는 함께 저장되거나 함께 취소됩니다. 503이면 어느 쪽인지 확인하지 못한 것이므로 같은 요청을 다시 보냅니다.
- Playground에서는 상단의 **기억**에서 고르고 철회합니다. 기억이 켜져 있고 아직 고르지 않았으면 첫 화면에도 선택 버튼이 나옵니다.

### 오늘의 친해지기 답 기억하기

앱의 `오늘의 친해지기`에서 고른 답을 기억에 저장합니다. `GET /config`의 `memory.answers`가 참일 때 사용합니다. API 키로 호출할 때는 경로 앞에 `/api`를 붙입니다.

`POST /runs/memory/answers`에 [`PreferenceAnswer`](../app/contracts/notification.py)를 보냅니다.

```json
{"question_id": "5f8d4a77-8dfa-519f-b481-28594a29714d", "option_id": "first", "answered_at": "2026-12-29T09:00:00+09:00"}
```

- 서버에 등록한 [질문](../app/memory/personalization.py)과 선택지 `first`, `second`만 받습니다. 그 밖의 값은 422입니다. 저장하는 글은 서버에 등록한 질문과 선택지로 만들며 앱이 보낸 글은 저장하지 않습니다.
- 204면 처리가 끝난 것입니다. 새로 저장했거나, 이미 저장했거나, 더 새로운 답이 있거나, 사용자가 그 답을 지운 경우 모두 204입니다.
- 같은 질문에 새로 답하면 이전 답을 지웁니다. 사용자가 지운 답은 같은 요청을 다시 보내도 돌아오지 않습니다.
- 503이면 저장했는지 확인하지 못한 것이므로 같은 본문을 다시 보냅니다. `answered_at`은 답한 시각이며 다시 보낼 때 바꾸지 않습니다. 기억이 꺼져 있으면 404입니다.
- 등록한 질문에는 민감정보를 묻는 질문이 없습니다. 질문을 추가할 때는 민감정보인지 먼저 판단하고, 민감정보를 묻는 질문은 이 경로에 등록하지 않습니다.

#### 오늘의 친해지기 선택 이유

Android는 첫 답에 하루 10C를 지급합니다. 어떤 문항이든 이유를 건너뛰어도 선택은 남습니다. 선택 저장 후 별도 동의를 받으면 `POST /runs/memory/answers/reason`에 같은 세 값과 아래 항목을 보냅니다.

```json
{"question_id":"5f8d4a77-8dfa-519f-b481-28594a29714d","option_id":"first","answered_at":"2026-12-30T10:00:00+09:00","request_id":"86ffda63-a175-4cae-bca4-9edef5829da0","agreed":true,"reason":"조용한 창가 자리가 좋아요"}
```

200 응답은 `question_id`, `option_id`, `answered_at`, `request_id`와 `saved:true`입니다. 응답을 잃으면 `GET /runs/memory/answers/reason/{request_id}`로 현재 답과 확인증을 대조합니다. 앱은 소유자와 선택, 요청이 일치할 때만 프로필에 하루 한 번 5C를 더합니다. 기존 선택 API의 204로는 추가 지급하지 않습니다. 이 보상은 한 기기의 로컬 프로필 기준입니다.

최신 답이 다르거나 이미 다른 이유가 있으면 409, 동의·입력이 부적절하면 422, 보관 중인 확인증이 없으면 조회 404입니다. 모델 자리 부족은 429, 저장 여부 미확인은 503입니다. 다른 답을 고르거나 지우면 이전 이유도 함께 사라집니다. iOS의 선택 전용 요청은 그대로 사용합니다.

같은 제출이 처리 중이면 확인증 조회는 처리 결과를 기다립니다. 연결이 끊기면 기기는 제출 ID를 보관하고 이 ID로 재조회합니다. 확인 중 새로 쓴 글은 전송하지 않습니다. 확인증이 없다고 응답한 뒤에 새로 동의해 제출할 수 있습니다.

### 텍스트 채팅 호환 모드

[시연 장부 등록](date-course.md) 시 `chat_only: true`를 지정한 키에 한해 `POST /runs`의 `message`와 `mode`만 있는 실제 모델 요청에 적용합니다. 사용자의 주제나 앱 버전으로 자동 선택하지 않습니다. 단일 사용자·키·회차·모드 안에서 진행 중인 실행을 찾습니다. 대기가 여러 개면 추측하지 않고 409를 반환합니다. 이어가기에는 기존 30분 제한과 예약 원본 검사를 적용합니다.

1.5는 202 응답, `GET /runs/{run_id}/events`의 SSE `result`, `GET /runs/{run_id}?after=0`의 `message`를 읽습니다. 질문·승인 대기는 해당 채팅 메시지만 `completed`로 표시합니다. 실제 실행은 대기 상태로 남고 기존 만료·승인·취소 규칙을 따릅니다. 제안을 거절하면 새 Agent Loop 실행을 만들지 않고 거절을 확인하는 메시지만 반환합니다.

승인 후에는 실행 기록의 도구 결과를 채팅에 표시합니다. 장부에서 같은 작업 ID로 검증한 예약만 예약 번호와 상태를 표시합니다. 같은 실행에서 다음 작업을 거절해도 검증된 예약은 표시합니다. 거절·만료·결과 미확인은 모델이 성공을 주장해도 기존 판정을 유지합니다. 일반 이어가기에는 사용자가 본 처리 결과를 넘깁니다. 선호가 첨부된 실행과 제안 수락·복원 실행은 앞 대화의 본문을 넘기지 않습니다. 이때도 유효한 장부 참조로 예약을 다시 조회할 수 있습니다.

기존 모델 게이트웨이를 통해 LLM이 직전에 표시한 질문이나 승인 요청 한 건과 사용자 답변을 함께 보고 의도를 판단합니다. 질문·승인 대기가 없을 때는 대화에 표시된 최신 제안 한 건만 답변 대상으로 삼습니다. 제안과 무관한 새 요청은 일반 대화로 처리합니다. 답변을 해석하는 모델 호출에도 비용이 발생할 수 있습니다.

| 직전에 표시한 내용 | 채팅 답변 예시 | 처리 범위 |
| --- | --- | --- |
| 후보를 고르는 질문 | “첫 번째로 할게” | 해당 보기만 선택합니다. 예약은 별도로 승인해야 합니다. |
| 직접 답하는 질문 | “조용해서 좋아” | 기기가 다시 붙인 유효한 선호를 제외하고 답변을 전달합니다. |
| 답변을 기다리는 질문 | “그만 물어봐” | 대기 중인 질문을 중단합니다. |
| 예약 승인 요청 | “응, 예약해 줘” | 표시된 조건의 예약 한 건만 승인합니다. |
| 일정 저장 승인 요청 | “일정에 저장해 줘” | 표시된 일정 저장만 승인합니다. |
| 예약·저장 승인 요청 | “아니, 하지 마” | 대기 중인 작업을 거절합니다. |
| 제안 | “응, 그렇게 해 줘” 또는 “이번엔 됐어” | 해당 제안을 수락하거나 거절합니다. 수락 후에도 예약·저장에는 별도 승인이 필요합니다. |

코드나 정해진 문구를 입력할 필요가 없습니다. 모델이 의도를 확신하지 못하거나 조건 변경으로 판단하면 자동 승인하지 않고 다시 확인합니다. 새 조건을 요청하려면 먼저 질문을 중단하거나 승인을 거절한 뒤 새 메시지를 보내세요. 서버 재시작 후에는 대기 내용을 다시 표시할 수 있습니다. 직전과 같은 답변이 다음 질문에 오면 재전송으로 보고 다시 묻습니다. 그때는 원하는 행동을 다른 말로 알려 주세요. 질문·승인 화면과 제안함을 직접 사용하는 앱의 API는 그대로입니다.

### 앱 제안함

[제안함 API](developer-api.md#제안함)는 현재 사용자의 예약과 처리 결과를 표시합니다. 아래 기억 제안은 기존 API로 읽고 앱에서 한 목록으로 보여 줍니다. 예약과 기억의 승인 방식은 서로 바꾸어 쓸 수 없습니다.

### 기억으로 만든 제안

[매장 자료](date-course.md)를 준비해도 일반 제안과 같은 응답 및 수락 API를 씁니다. 이때 답 저장 시점이 직전 확인과 겹쳐 대기 중이면 `retry_after_seconds`(1~60초)가 추가됩니다. Android는 해당 시간 뒤 한 번 더 조회합니다. 실행 결과에는 예약을 이어갈 때 `venue_follow_up`, 모델이 기기 저장 미리보기를 준비하면 `venue_calendar`가 올 수 있습니다. 둘 다 선택 필드입니다. 후속 예약을 승인한 실행 자체에 [전체 미리보기](date-course.md#전용-화면이-있는-앱의-사용-경로)가 포함될 수 있습니다. `remind_at`이 null이면 알림 없이 제안하며 저장 전 같은 실행의 `GET /runs/{run_id}/venue-calendar`로 대조합니다.

사용자가 부탁하기 전에 도울 일을 제안합니다. `GET /config`의 `memory.proposals`가 참일 때 사용합니다. 알림에서 시작하는 [예약 제안](notification-contracts.md)(`/api/proposals`)과는 규격과 저장소가 다릅니다. API 키로 호출할 때는 경로 앞에 `/api`를 붙입니다.

| 요청 | 동작 |
| --- | --- |
| `GET /runs/proposals` | 유효한 제안을 `items`로 바로 반환합니다. 지난 확인 뒤에 기억, 일정, 서울 날짜 또는 시연 장부의 회차·방문 요약이 바뀌었으면 확인을 한 번 시작하고 `checking`을 `true`로 보냅니다. |
| `POST /runs/proposals/{proposal_id}/accept` | 제안한 일을 실행하고 202와 [실행 조회](#playground-실행-api)와 같은 응답을 반환합니다. 같은 요청을 다시 보내면 같은 실행을 반환합니다. |
| `POST /runs/proposals/{proposal_id}/dismiss` | 제안을 닫고 204를 반환합니다. |

- 각 항목에는 `proposal_id`, 화면에 보여 줄 문구 `message`, 수락하면 실행할 부탁 `request`, `created_at`, `expires_at`, 근거로 쓴 기억의 `memory_ids`가 있습니다. `memory_ids`는 [기억 목록](#저장된-기억-보기-고치기-지우기)의 `memory_id`와 같습니다.
- 앱은 `checking`이 `true`인 동안 2초 간격으로 다시 조회합니다. 서버는 조회가 있을 때만 검토합니다. 직전 확인이 끝난 뒤 기본 간격은 60초입니다.
- 소유자별 검토 한도는 서울 날짜 기준 하루 24회입니다. 본인의 [시연 장부](date-course.md)가 유효한 동안에는 일반·채팅 전용 모두 이 한도를 적용하지 않습니다. 검토 횟수는 계속 누적하므로 장부가 만료되면 그날의 누계로 다시 제한합니다. 모델 비용 한도는 그대로 적용합니다.
- 일반 시연 장부가 직전 확인을 마칠 때와 다시 조회할 때 모두 있으면 새 근거를 1초 뒤부터 검토합니다. 채팅 전용 장부와 서버 재시작 전에 저장한 대기에는 기본 간격을 유지합니다. 확인에 실패하거나 도중에 서버가 멈추면 장부와 관계없이 10분 동안 다시 시도하지 않습니다.
- 수락하기 전에는 아무 일도 실행하지 않습니다. 수락한 실행도 전화하려면 [승인](#공통-승인-카드)을 따로 받습니다. 서버가 쓴 `request`는 사용자의 말로 기억하지 않습니다.
- 같은 일을 두 번 제안하지 않도록 문의처를 등록한 일정과 [예약 제안](notification-contracts.md)이 맡은 일정은 근거로 쓰지 않습니다. 예약 제안이 유효하거나, 확인을 맡았거나, 해결된 동안 그 예약을 적어 둔 일정, 겹친다고 알린 일정, 예약이 시작할 때 진행 중인 일정(이름이 다른 종일 일정은 제외)이 여기에 들어갑니다. 마감 제안은 마감과 이름이 같은 항목으로 찾습니다. 이미 보여 준 제안의 근거가 여기에 들어가면 다음 조회에서 빠지고, 조회하지 않고 수락해도 409입니다. 답하지 않고 기간이 지났거나, 근거로 삼은 일정을 고치거나 지워 예약 제안이 목록에서 빠지면 다시 근거로 씁니다. 이때는 양보한 제안과 근거가 같아도 새로 제안할 수 있습니다.
- 일정 없이 기억만 근거로 고른 제안은 예약 제안과 대조하지 못합니다. 기억으로 만든 제안을 먼저 수락한 뒤에 받은 알림의 예약 제안도 막지 않습니다. 두 경우에는 같은 곳에 전화하는 승인을 따로 두 번 받을 수 있습니다.
- 근거로 쓴 기억이나 일정이 지워지거나 바뀌거나 기억이 만료되면 제안을 닫고 문구를 지웁니다. 예약 제안에 양보한 것이 아니면 닫은 제안과 같은 근거로는 다시 제안하지 않습니다.
- 수락할 때 404는 없는 제안이거나 실행 기록이 만료됐다는 뜻이고, 409는 이미 닫았거나 근거가 바뀌었거나 예약 제안이 맡았다는 뜻입니다. 503이면 목록과 실행을 다시 조회하세요. 수락한 실행을 시작했는지 끝내 확인할 수 없으면 같은 일을 두 번 하지 않도록 제안을 닫습니다.

## 도구 추가

처음 등록할 때는 [공통 Tool 실행 프레임워크](tool-framework.md)에서 유형을 고르고 실행 예제와 검증 절차를 따라가세요.
승인 후 외부 원본을 변경하는 예제는 [일정 변경의 모듈 간 호출 규격](runtime-actions.md)에 있습니다.

runtime은 도구 이름을 보지 않고 `ToolSpec`만 보고 처리합니다. 새 도구를 추가할 때 [graph.py](../app/runtime/graph.py)는 고치지 않습니다.
도구를 만들고 [runs.py](../app/runtime/runs.py)의 `Run._tools`에 등록합니다.

```python
from typing import Annotated

from langchain_core.tools import InjectedToolArg, tool

from app.contracts import Action, ToolResult
from app.contracts.interfaces import ToolSpec


@tool
async def pay(amount: int, *, action: Annotated[Action, InjectedToolArg]) -> ToolResult:
    """돈을 보냅니다."""
    receipt = await bank.send(amount, idempotency_key=str(action.operation_id))
    return ToolResult(
        operation_id=action.operation_id, outcome="succeeded", data={"receipt": receipt}
    )


ToolSpec(tool=pay, needs_approval=True)
```

- `needs_approval`은 반드시 적습니다. 빠뜨리면 등록할 때 오류가 납니다. 조회처럼 외부에 영향이 없는 도구만 `False`로 등록합니다. `True`인 도구가 하나라도 있는 실행에는 변경이나 발송을 등록된 도구로만 할 수 있다는 시스템 지침을, 하나도 없는 실행에는 할 수 없다는 시스템 지침을 보냅니다.
- 승인이 필요한 도구는 `action` 인자를 받고 `ToolResult`를 반환합니다. `action`은 모델에 보이지 않으며 사용자가 승인한 값과 `operation_id`가 담깁니다. 예외가 발생하거나 반환된 `operation_id`가 승인한 작업과 다르면 `tool_failed`와 `unknown`으로 기록하고 자동 재실행하지 않습니다.
- `prepare`는 승인안을 만들기 전에 인자를 검사하고 정리합니다. `ValueError`의 문구는 모델에 전달됩니다.
- `prepare`는 기존 인자 사전 또는 [PreparedChange](../app/contracts/interfaces.py)를 반환합니다. 후자는 실행 범위와 일치하는 계정과 조회 당시 버전을 요구합니다. Runtime은 버전을 승인안의 `Action.expected_revision`에 저장합니다.
- `display_name`은 [실행 미리보기](#실행-미리보기)에 표시할 고정 업무명입니다. 승인 여부와 관계없이 지정할 수 있습니다.
- `preview`는 검증한 실행안을 받아 [공통 승인 카드](#공통-승인-카드)를 만듭니다.
- `revise`는 승인할 때 사용자가 수정할 수 있는 항목을 검사하고 최종 인자를 반환합니다. 등록하지 않은 도구는 `edits`를 받지 않습니다. 검증에 실패하면 `ValueError`를 발생시키며 원래 승인안과 만료 시각을 유지합니다.
- `target_key(arguments)`는 `prepare` 후 인자에서 같은 대상이면 같은 값을 내는 비어 있지 않은 문자열을 반환합니다. 예를 들어 발신 도구는 표기법을 통일한 번호를 사용합니다. 수정 가능한 문구나 작업 ID는 키에서 뺍니다. 승인 화면에서 이 키를 바꿀 수 없습니다. 키가 없으면 정렬한 전체 인자를 비교하며 성공 뒤 새 대상에 대한 반복 요청은 허용하지 않습니다.
- `recover`는 실행 중 재시작, 응답 유실, 재시도 승인 직후에 같은 `operation_id`의 결과만 조회합니다. 외부 작업을 다시 실행하면 안 됩니다. 조회할 수 없으면 `unknown`을 반환하세요. 통화 접수처럼 실행이 확인됐고 업무 결과만 불명확하면 `ToolResult(outcome="unknown", execution_confirmed=True, ...)`로 구분합니다. 다른 작업을 조회했거나 `ActionConflict`가 발생하면 실행을 중단합니다.
- `retry_on_unknown`의 기본값은 `True`입니다. 전화처럼 재승인 후에도 결과 조회만 허용할 도구는 `needs_approval=True`, `recover`, `retry_on_unknown=False`를 함께 등록합니다. 이때 통화 기록이 만료되거나 조회에 실패하면 결과를 `unknown`으로 처리하고 재발신하지 않습니다.
- Runtime은 도구의 입력 규격에 따라 공개 인자를 검사합니다. 서버가 주입하는 `action`이나 실행 상태는 모델에 요구하지 않습니다. 정수만 허용하고 추가 필드를 금지한 도구라면 문자열 `"3"`이나 미지원 필드를 실행 전에 거부합니다.
- 잘못된 인자는 모델에 오류 항목을 돌려주고 도구를 실행하지 않습니다. 모델이 요청한 횟수는 한도에 반영하지만 실제 도구 호출 횟수에는 포함하지 않습니다. 조회 예외가 발생하면 계획에 실패를 기록합니다. 계획이 없는 일반 실행도 다른 조회 수단이 남으면 대안을 판단합니다. 예외 후에는 조회 성공을 확인해야 변경을 제안할 수 있습니다.
- 일반 조회는 `@tool(response_format="content_and_artifact")`로 등록하고 `(모델에 보낼 문자열, ToolOutcome)`을 반환합니다. Runtime은 `ToolMessage.artifact`의 열거형만 읽습니다. 문자열만 반환하는 기존 도구도 동작하며 결과는 `unknown`입니다. 본문이나 오류 문구에서 결과를 추측하지 않습니다.

승인이 필요한 도구는 다음 순서로 실행합니다.

```text
reason → propose(승인안 저장) → approve(interrupt로 중단) ··· 사용자의 결정 ··· → execute → reason
```

- 최초 승인 거절과 만료는 `failed`와 승인 상태를 모델에 돌려주고 같은 도구의 추가 요청을 막습니다. [재확인](#외부-작업-재확인)은 Runtime이 같은 호출을 보류한 채 처리합니다.
- 승인한 작업의 실패가 확정되면 같은 도구로 다른 대상을 제안할 수 있습니다. 성공 뒤에는 별개의 계획 단계와 다른 대상 키가 모두 필요합니다. 매번 새 승인 ID와 작업 ID를 발급합니다. 같은 대상에 대한 반복, 대상 근거가 없는 구버전 승인 이력의 반복은 거부합니다. 일부 처리나 미확인 결과가 남으면 추가 변경을 제안할 수 없습니다.
- 같은 응답에서 함께 요청한 다른 도구는 보류합니다. 승인 대기 중 보류한 도구가 후보에서 빠져도 승인·거절·만료 결과는 원래 호출 ID로 모델에 전달합니다. 모델은 결과를 보고 필요한 도구를 다시 요청합니다.

### 일반 실행의 계획과 완료 판정

도구가 있고 계획 등록 후 실행과 답변까지 가능한 일반 대화에서 모델은 선행 조건이나 여러 결과가 필요한 요청에 [`plan_task`](../app/runtime/planner.py)를 사용할 수 있습니다. 동일한 도구를 여러 대상에 쓰거나 앞의 결과를 다음 인자로 쓰는 등 호출이 두 번 이상 필요하면 모델에 첫 응답에서 계획부터 요청합니다. 계획에 쓸 수 있는 도구 이름은 실행별로 제공하고 서버가 다시 검사합니다. 한 번의 조회나 대화에 별도 계획을 강제하지 않습니다. 예약 제안 확인 등 전용 실행은 자체 권한과 완료 판정을 유지합니다.

- `steps`는 1~12개이며 각 항목은 민감정보를 뺀 목적 `goal`(100자 이내), 현재 등록된 도구 이름 `tool`, 먼저 성공해야 할 앞 단계 번호 배열 `after`를 담습니다. 번호는 1부터 시작합니다. 예를 들어 조회 후 변경이라면 첫 단계는 `[]`, 두 번째는 `[1]`로 둡니다. 첫 계획이 잘못되면 올바른 계획을 받기 전까지 변경을 제안하지 않습니다. 계획 등록과 수정도 모델의 도구 요청 한도에 포함됩니다. 외부 동작이나 승인은 발생하지 않습니다.
- 첫 승인 요청 전에 계획을 등록합니다. 계획 중에는 한 번에 한 도구만 요청합니다. 서버가 해당 도구를 쓰는 첫 번째 실행 가능 단계에 결과 한 건을 연결합니다. 같은 도구로 같은 인자와 같은 결과를 반복한 조회는 한 단계에만 씁니다. 변경을 확인한 뒤의 재조회는 다시 인정합니다. 계획에 없는 보조 조회와 사용자 질문은 단계를 완료하지 않습니다. 등록된 단계만 검사할 수 있으므로 모델이 계획에서 놓친 요구까지 보장하지는 않습니다.
- 남은 방법을 바꿀 때는 전체 목록을 다시 보냅니다. 단계 삭제, 목적·선행 관계 변경, 성공한 단계 교체, 조회와 변경 사이의 전환은 거부합니다. 새 단계는 끝에 추가합니다. 승인 도구 교체는 미시작 또는 실패 확정 때만 가능합니다.
- 실행 조회의 `task_preview.fields`에 단계별 고정 표시명과 서버 판정을 표시합니다. 조회는 정형 `ToolOutcome`, 변경은 같은 작업의 `ToolResult`로 확인합니다. 결과가 없는 단계가 남았는데 모델이 종료하면 호출 예산 내에서 최대 두 번 더 판단하게 합니다. 거절·만료·일부 처리·미확인인 승인 작업은 재촉하지 않습니다.
- 미완료 계획, 계획 없이 승인했다가 실패·일부 처리·미확인으로 남은 변경, 대체 조회로 확인하지 못한 조회 예외는 최종 `status=partial_failed`와 서버가 만든 안내를 반환합니다. 명시적 계획 없는 단순 조회는 개별 조회 실패를 알려 주는 답변으로 종료할 수 있습니다. 단일 요청의 최초 거절·만료도 실행하지 않고 답변을 마칠 수 있습니다. SSE의 `task_completed`는 답변 종료를 나타냅니다. 실제 처리는 마지막 `result.status`와 `result_preview`에서 확인하세요.

### 외부 작업 재확인

대화와 조회는 저장된 지점에서 이어 갑니다. 일반 도구의 승인과 재확인은 각각 발급 후 30분 동안 유효합니다. 재시작해도 승인 ID와 만료 시각을 유지합니다. 구버전에서 더 길게 설정한 승인 대기는 마지막 저장 후 30분까지만 허용합니다. 승인된 외부 작업은 다음 기준으로 처리합니다.

| 확인한 상태 | Runtime 동작 |
| --- | --- |
| 종료 저장 확인 | 재시작해도 실행하지 않습니다. 남은 기록만 정리합니다. |
| 접수는 확인됐지만 업무 결과가 늦음 | `execution_confirmed=true`, `outcome=unknown`이고 `recover`가 있으면 아래의 결과 대기로 이어 갑니다. |
| 도구 결과까지 저장됨 | 저장한 결과로 다음 판단을 이어 갑니다. 같은 작업을 재전송하거나 결과를 다시 조회하지 않습니다. |
| 재시작 시 승인 결정은 남았지만 실행 노드에 진입하지 않음 | 취소 요청이 유실됐을 수 있어 `unconfirmed_decision`으로 실행 여부를 다시 묻습니다. |
| 실행 노드에서 재시작했거나 응답을 잃음 | 결과를 먼저 조회합니다. 이미 실행됐거나 결과가 확정됐으면 다시 보내지 않습니다. |
| 실행 여부를 여전히 확인할 수 없음 | `unknown_outcome`으로 중복 가능성을 안내하고 재시도 여부를 묻습니다. 거절·만료 시 최초 요청의 결과는 `unknown`으로 유지합니다. |

결과 대기는 같은 실행을 `running`으로 유지하며 활성 실행 자리를 반납합니다. 대기 전 승인한 작업, 접수 결과, 절대 마감 시각과 조회 횟수를 저장합니다. `wait_result(action, result)`가 있으면 `True` 신호 뒤 `recover`로 원래 작업을 다시 읽습니다. 신호 자체는 성공 근거가 아닙니다. `False`면 미확인으로 마칩니다. 신호를 지원하지 않거나 신호 후에도 원본 조회가 불확실하면 간격을 늘려 총 6회까지 재조회합니다. 기본 대기는 300초이고 도구별 양의 정수 `result_wait_seconds`로 조정할 수 있습니다. 상한은 실행 보관 시간입니다. 대기 중 복원해도 원래 기한과 횟수를 이어 갑니다. 취소하거나 기한이 지나면 뒤늦은 결과로 새 실행을 시작하지 않습니다.

재확인도 `waiting_approval`과 [공통 승인 카드](#공통-승인-카드)를 사용합니다. `approval.recovery_reason`으로 사유를 구분합니다. 새 `approval_id`와 만료 시각을 발급하고 기존 작업 ID, 범위, 최종 인자와 원본 버전을 유지합니다. 소유자만 새 ID로 결정할 수 있습니다. 이전 ID는 409, 재확인 중 `edits`는 422입니다.

재시도 승인 후에도 가능하면 결과를 다시 조회합니다. 여전히 불확실하면 같은 작업 ID로 한 번만 더 시도할 수 있습니다. 도구는 기존 실행권과 중복 방지 규칙을 유지해야 합니다. 등록된 전화는 발신을 반복하지 않고 기존 기록을 확인합니다. 재시도 도중 서버가 다시 중단돼도 결과만 조회하며, 끝내 확인하지 못하면 `unknown`으로 마칩니다.

### 공통 승인 카드

Runtime은 승인안의 표시 데이터를 저장해 실행 조회 API로 제공합니다. Playground는 `approval.preview`에 지정된 순서대로 변경 전후 값, 편집 항목, 안내와 버튼을 표시합니다. 전화 도구도 이 규격으로 받는 번호와 목적·조건·제한을 제공합니다. 이전에 저장해 둔 승인안에 `preview`가 없으면 기존 표시 방식을 사용합니다.

도구 작성자는 `ToolSpec(..., needs_approval=True, preview=preview)`를 지정합니다.
Runtime은 `prepare`와 계정·버전 검사를 마친 뒤 동기 함수 `preview(action: Action) -> ApprovalPreview`에 실행안의 깊은 복사본을 넘깁니다.
이 함수는 미리 조회한 자료와 승인할 인자만 읽습니다. 외부 호출을 하지 마세요.
[예약 예제](tool-framework.md#승인-도구--예약-변경), [수정 가능한 가상 도구](../tests/runtime/test_approval.py), [일정 변경](../mocks/runtime.py)을 참고하세요.

가상 일정 변경의 `GET /runs/{run_id}` 응답 중 `approval.preview` 예시입니다.

```json
{
  "title": "일정 변경",
  "fields": [
    {"label": "계정", "value": "시험 계정", "before": null},
    {"label": "일정", "value": "가상 면접", "before": null},
    {"label": "시작 시각", "before": "2030년 4월 8일 14:00 (한국 시간)", "value": "2030년 4월 8일 15:00 (한국 시간)"}
  ],
  "inputs": [],
  "notice": null,
  "approve_label": "일정 변경 승인",
  "reject_label": "거절"
}
```

| `approval.preview` 필드 | 표시 규칙 |
|---|---|
| `title` | 어떤 작업을 승인하는지 나타내는 제목 |
| `fields` | 표시 순서대로 1~32개의 `ApprovalField(label, value)`. `before`가 있으면 기존 값과 새 값인 `value`를 함께 표시 |
| `inputs` | 선택 사항. 최대 16개의 `ApprovalInput(key, label, max_length, required)`. 초안과 승인 후 확정값은 `approval.action.arguments[key]`에서 읽음 |
| `notice` | 비용, 공개 범위, 외부 전송 등 실행 전에 알려야 할 정보 |
| `approve_label`, `reject_label` | 기본 버튼 문구는 ‘승인하고 실행’과 ‘거절’ |

**도구 작성자**는 대상·계정·변경 내용 등 결정에 필요한 값만 명시합니다. 수정할 값은 `inputs`로만 표시하고 읽기 전용 행에 중복해 넣지 마세요. 편집은 최상위 문자열 인자만 지원하며 `revise`가 필요합니다. 서버는 카드에 없는 수정 키를 거부하고 `revise`가 허용한 최종 값도 길이와 필수 여부에 맞춰 검사합니다. `revise`가 사용자 요청에 없는 인자까지 바꾸면 결정을 거부합니다. 미리보기 생성에 실패하면 승인 요청과 실행을 중단합니다.

**Interaction 연동 시** SSE `approval` 이벤트를 받으면 같은 소유자로 실행을 조회하세요. 표시 값은 일반 텍스트로 처리하고 `approval_id`별로 한 번만 표시하세요. 결정 요청에는 `approval_id`, `approve`와 승인 시 허용된 `edits`만 전송합니다. 서버가 반환하는 `preview`나 `action`을 다시 보내면 422입니다. 승인 접수 후 실제 수행 여부는 최종 결과에서 확인합니다.

**복구와 호환성** · 표시 데이터는 승인안과 함께 저장하므로 대기 중인 실행을 복원하면 원래 내용을 반환합니다. 기존 기록이나 `preview`를 지정하지 않은 도구의 경우 이 필드가 없거나 `null`일 수 있으므로 기존 표시 방식을 유지하세요. 실행 소유자는 기존 `action`도 조회할 수 있으므로 비밀값을 어느 쪽에도 넣지 마세요.

### 개인 일정

[AgendaWrite와 AgendaEntry](../app/contracts/agenda.py)는 인증에서 정한 소유자 범위 안에서 사용합니다. 같은 시간에 다른 기기에서 변경할 수 있으므로 항목을 수정하거나 삭제할 때는 읽은 버전을 보냅니다. 시각은 모두 시간대가 필요하고, 구간에는 끝을 포함하지 않습니다. [API 사용법](developer-api.md#개인-일정과-마감)을 참고하세요.

공용 서버의 대화 모델에는 `get_schedule(day)`가 한국 시간 기준 하루와 겹치는 일정과 그날 마감인 항목을 반환합니다. 절대 날짜, 오늘·내일·모레·어제, 월요일부터 일요일, 이번 주·다음 주·지난 주의 특정 요일을 받습니다. 조회 실패는 `ToolOutcome.FAILED`이고 조회 성공 시 항목이 없을 수 있습니다. 명시적 Mock과 로컬 Playground는 오프라인 시험용 예시를 씁니다.

사용자가 직접 보낸 요청에서는 위젯에 연결한 Google 기본 캘린더의 그날 일정도 제목과 시각만 함께 반환합니다(`"calendar":"google"`, 종일이면 `"all_day":true`). 제목과 시작 시각이 Iris 일정과 같으면 한 번만 보여 줍니다. 접근 토큰은 연결한 뒤 최대 1시간 동안 서버 메모리에만 있으므로, 연결한 사용자의 일정을 읽지 못하면 빈 일정으로 답하지 않고 빠졌다고 알립니다. 제안과 [예약 알림의 충돌 확인](notification-contracts.md#등록하지-않은-일을-읽을-때)은 Google 일정을 읽지 않습니다.

### 단일 조회의 정형 답변

`ToolSpec.direct_answer(task: Task, args: Arguments, text: str) -> str | None`은 일반 조회 전용 선택 함수입니다. 승인 도구나 `stepper`에 지정하면 등록이 거부됩니다. [가상 일정 구현](../app/runtime/demo.py)처럼 원래 요청 전체와 실제 인자·결과를 대조한 뒤 확실한 경우에만 사용자에게 표시해도 되는 답변을 반환하세요. 외부 호출이나 쓰기를 하지 마세요.

첫 판단에서 도구 하나만 요청하고 실행에 성공했으며 `ToolOutcome.SUCCEEDED`가 명시된 경우에만 사용합니다. 함수가 없거나 `None`·공백을 반환하거나 예외를 내면 기존 도구 결과로 모델 판단을 이어 갑니다. 이때 Runtime은 조회를 자동으로 반복하지 않습니다. [자동 선택 적용 조건](development.md#자동-선택)을 참고하세요.

### 여러 단계가 필요한 조회 도구

한 번에 결과를 주는 일정 조회와 웹 검색은 기존 `ToolSpec(tool=..., needs_approval=False)`을 씁니다.
다음 동작이 직전 관찰에 따라 달라지는 조회는 `stepper=StepSpec(...)`을 추가합니다.
외부 변경이나 발신에 필요한 승인과 단계형 조회를 한 도구에 함께 등록하면 오류가 납니다.

| [StepSpec과 StepDriver](../app/contracts/interfaces.py) | 구현할 동작 |
| --- | --- |
| `create(args, steps, model_calls)` | 검증한 인자와 이미 사용한 횟수로 호출마다 새 드라이버를 만듭니다. 이때 외부 요청을 보내지 않습니다. |
| `plan_one()` | 실행할 명령 하나를 드라이버에 보관하고 공개 가능한 동작 이름만 반환합니다. 더 할 일이 없으면 `None`을 반환합니다. |
| `act_one()`과 `verify_one()` | 명령을 한 번 보내고 결과를 검증합니다. 검증 결과가 `True`이면 종료하고 `False`이면 다시 계획합니다. |
| `model_calls` | 이전 세션에서 사용한 횟수까지 포함한 내부 모델 호출 수를 반환합니다. |
| `finish(reason)`과 `close()` | 정상 종료 시 `None`, 중단 시 `StepStop` 사유나 `step_limit`, `timeout`을 받아 `(모델에 보낼 문자열, ToolOutcome)`을 반환합니다. 문자열만 반환하면 `unknown`으로 기록합니다. 취소 시에도 `close`에서 자원을 해제합니다. |

[Runtime](../app/runtime/steps.py)은 같은 그래프에서 `step_plan → step_execute`를 반복하고 `max_steps`와 전체 `timeout`을 적용합니다.
한 호출이 끝날 때만 원래 호출 ID의 `ToolMessage` 하나를 반환합니다. 일반 조회끼리는 병렬 실행하고 단계형 조회가 섞이면 요청 순서대로 실행합니다. 승인 요청이 섞이면 기존 승인 규칙을 먼저 적용합니다.

첫 적용 사례는 [브라우저 등록](../app/interaction/computer_use/agent.py)과 [BrowserDriver](../app/interaction/computer_use/driver.py)입니다.
브라우저가 여러 동작을 한 번에 계획해도 한 동작씩 실행하고 화면이 달라지면 남은 계획을 버립니다. 상위 모델은 탐색 도중 다시 호출하지 않습니다.

체크포인트의 `step`에는 호출 ID와 순번, 시작·마감 시각, 동작 이름, 횟수와 복구 여부만 기록합니다.
소켓, 화면 이미지, 조작 인자, 남은 계획은 드라이버에만 둡니다. 기존 대화 기록에는 모델이 요청한 도구 인자와 최종 조회 결과가 포함됩니다.
세션을 잃으면 기본적으로 중단합니다. 공용 브라우저처럼 다시 조회해도 안전한 도구만 `allow_reopen=True`로 등록합니다.
이 경우 한 번만 원래 대상부터 새로 관찰합니다. 남은 시간과 행동 한도를 이어 쓰며, 응답을 받지 못한 클릭도 한도에 포함하고 이전 명령을 재전송하지 않습니다.

## Agent 실행 이벤트

`Event`는 외부 서비스의 변경을 전달합니다. `AgentEvent`는 한 번의 `AgentRuntime.run`이 진행되는 동안 호출자가 받는 읽기 전용 기록입니다.

```python
from app.contracts import AgentEvent

events: list[AgentEvent] = []
result = await runtime.run(task, on_event=events.append)
```

- 같은 `task_id`로 다시 실행해도 매번 새 `run_id`가 생깁니다. 실행 안에서 `sequence`는 1부터 증가하며 `occurred_at`은 UTC입니다.
- 업무(`task`), 모델(`model`), 도구(`tool`)마다 `_started` 이후 `_completed`, `_failed`, `_cancelled` 중 하나가 옵니다. 종료 이벤트의 `duration_ms`는 해당 시작부터 잰 경과 시간입니다.
- 모델과 도구는 각자 1부터 시작하는 `call_index`로 시작과 종료를 연결합니다. 같은 도구가 병렬로 호출되면 종료 순서가 바뀔 수 있습니다. 실행 전에 거부된 도구에는 이벤트가 없습니다.
- `model_completed`는 응답을 받은 시점입니다. 응답 검증이나 호출 한도 검사에서 실패하면 이어서 `task_failed`와 실패 사유가 전달됩니다.
- 업무 종료 이벤트의 `model_calls`, `tool_calls`, `input_tokens`, `output_tokens`는 기존 상위 Agent Loop 기준입니다. 도구 안에서 발생한 요청과 재시도를 포함한 합계는 아래 `bedrock`에서 확인합니다.
- 질문, 제약, 답변, 도구 인자와 결과의 원문, 외부 예외 본문은 기록하지 않습니다. 도구 이름은 등록된 이름만 사용합니다.

`on_event`는 실행과 같은 이벤트 루프에서 호출하는 선택적 동기 함수입니다. 느린 처리는 큐로 넘기세요.
콜백 예외가 발생하면 해당 실행의 구독만 중단합니다. 런타임에서 기록을 따로 저장하지 않으며 반환값은 기존과 같은 `TaskResult`입니다.

### 도구 실행과 업무 결과

도구 종료 이벤트에서 `event_type`은 호출이 어떻게 끝났는지를, `tool_outcome`은 해당 도구가 확인한 결과를 나타냅니다. 예전 SSE 기록에 이 필드가 없으면 미확인으로 표시합니다. `task_completed`는 Agent가 최종 답변을 마쳤다는 뜻입니다.

| 상황 | event_type | tool_outcome |
| --- | --- | --- |
| 일정이나 검색 결과를 확인함. 명시적인 빈 결과 포함 | `tool_completed` | `succeeded` |
| 브라우저가 일부 자료를 얻고 한도에 도달함 | `tool_completed` | `partial` |
| 브라우저가 자료를 얻지 못했거나 검색 서비스가 실패를 반환함 | `tool_completed` | `failed` |
| 전화로 예약이 확정됨(`CONFIRMED`) 또는 문의에 답을 받음(`ANSWERED`) | `tool_completed` | `succeeded` |
| 상대가 대안을 제시하거나 추가 확인을 요청함(`ALTERNATIVE`, `NEEDS_USER`) | `tool_completed` | `partial` |
| 정상 종료 후 상대가 거절함(`DECLINED`) 또는 보고 없이 미응답·통화 중·수신 거절(`NO_ANSWER`, `BUSY`, `REJECTED`) | `tool_completed` | `failed` |
| 정상 종료 후 보고가 없거나 결과가 `UNKNOWN`임 | `tool_completed` | `unknown` |
| 발신 접수 뒤 `FAILED`나 `CANCELED`로 끝났고 업무 보고가 없음 | `tool_completed` | `unknown` |
| 같은 통화의 보고는 있지만 종료 상태가 실패·취소 등으로 보고와 어긋남 | `tool_completed` | `unknown` |
| 도구 실행 중 예외가 발생하거나 실행이 취소됨 | `tool_failed` 또는 `tool_cancelled` | `unknown` |

예약 확정은 전화 결과의 `data.outcome`이 `CONFIRMED`일 때만 안내합니다. [종료 상태와 보고가 다르면](kat-calls.md) `data.status`는 실제 통화 상태를 유지하고 `data.outcome`은 `UNKNOWN`입니다. 사용자가 발신 전에 승인을 거절하거나 승인 시간이 지나면 도구가 실행되지 않아 도구 이벤트도 없습니다.

## 채팅 위젯

예를 들어 우선순위 상위 두 건을 표시해도 ‘할 일 8개’를 누르면 같은 조건을 만족하는 여덟 건이 모두 열립니다.
하나를 완료하면 숫자와 목록이 함께 일곱 건으로 줄고, 열려 있던 상세에서 완료를 취소할 수 있습니다.

[공용 개발 API](developer-api.md)의 `X-API-Key`로 결정한 `Scope`만 사용합니다.
[공용 서버](../app/playground.py)는 [Runtime PostgreSQL](development.md#실행-상태-저장)이 설정되면
[IrisWidgets](../app/interaction/widget_provider.py)를 자동으로 연결합니다. 추가 마이그레이션은 없습니다.
DB 미설정 시 503를 반환하며 [가상 제공자](../mocks/widgets.py)는 테스트에만 주입합니다.
처음에는 빈 할 일 목록과 추가 동작을 제공합니다. 미완료 할 일은 다음 날에도 남습니다.

| 경로 | 응답 |
| --- | --- |
| `GET /api/widgets` | `schema_version=1`, 사용자별 `version`, 시간대가 있는 `updated_at`, `widgets` 전체 |
| `GET /api/widgets/collections/{collection_id}` | `schedule`은 오늘 일정, `today_open_tasks`는 오늘 남은 할 일, `work`는 맡긴 일 전체. 목록에는 본문을 싣지 않습니다. |
| `GET /api/widgets/items/{item_id}` | 제목, 본문, 시각, 완료 여부, 허용한 행동과 현재 원본 버전 `revision` |
| `POST /api/widgets/{widget_id}/actions` | 원본 변경을 확인한 뒤 200과 최신 위젯 전체 |
| `GET /api/widgets/events` | 구독 직후와 변경 시 SSE로 `event: widgets_changed`와 `data: {"version":43}` 전송. 앱은 버전이 증가하면 다시 조회합니다. 15초마다 대기 신호를 보내고 최대 180초 뒤 재인증을 위해 연결을 닫습니다. |
| `GET /api/widgets/preferences` | 본인이 지정한 선호어 `topics`, 지정한 경우 `timezone`, 변경 번호 `revision`. 처음에는 빈 목록과 0 |
| `PUT /api/widgets/preferences` | 읽은 `revision`과 `topics` 전체, 선택적인 `timezone` 전송. 선호어는 각 50자 이하, 중복 없이 최대 20개. 비우면 초기화하고 다른 기기에서 먼저 수정했다면 409 |
| `PUT /api/widgets/calendar` | Google 기본 캘린더를 읽기 전용으로 연결하고 최신 화면 반환 |
| `DELETE /api/widgets/calendar` | 해당 소유자의 일정 연결·메모리 캐시를 해제하고 최신 화면 반환 |

### 일정 연결과 표시 순서

[Google 로그인](developer-api.md#앱의-google-로그인)으로 발급받은 개인 키도 같은 소유자의 일정·할 일·설정을 읽습니다. 로그인용 ID 토큰은 캘린더 권한을 주지 않습니다.
일정 연결 요청에서만 사용자가 허용한 Google 접근 토큰을 `X-Calendar-Access-Token` 헤더로 보냅니다.
[Google Calendar events.list](https://developers.google.com/workspace/calendar/api/v3/reference/events/list)의 `calendar.events.readonly` 권한을 사용합니다.
개인 일정·마감, Google 일정, 맡긴 일의 오늘은 같은 시간대를 사용합니다. 초기값은 서울입니다. Google을 쓰지 않아도 선호 설정에서 `"timezone":"America/Los_Angeles"`처럼 지정할 수 있습니다. 생략하면 기존 설정을 유지하고 `null`로 보내면 서울로 돌아갑니다. Google 연결 시 `?timezone=America/Los_Angeles`를 지정해도 같은 설정과 변경 번호를 갱신합니다. 연동 해제·만료·서버 재시작 후에도 이 설정을 유지합니다.
[공통 조회](../app/integration/connectors/google_calendar.py)는 반복 일정을 펼치고 취소 건을 제외합니다. 위젯에서만 장소·설명을 요청하고 ID·버전은 해시로 표시합니다. 예약 조회의 원본 ID·버전과 시간 검증에는 상세 정보가 들어가지 않습니다. 전체 페이지를 읽지 못하면 일부만 표시하지 않습니다.
[개인 일정](#개인-일정)에 등록한 오늘 일정과 마감은 항상 집계합니다. 원본의 문의처와 전화번호는 위젯에 포함하지 않습니다. 저장한 일정이 없으면 0건입니다. Google 일정은 연결 시 더해집니다. `google_calendar` 값은 `disconnected`, `connected`, `unavailable`, `expired` 중 하나입니다. Google 조회 실패나 재연결이 필요한 경우 화면에 안내하고 Iris 일정 수는 계속 보여줍니다.
최초 연결 시와 이후 5분마다 조회하며 앱을 닫아도 계속합니다. [일시적인 요청 제한](https://developers.google.com/workspace/calendar/api/guides/errors)과 조회 장애는 연결을 유지하고 5분·10분·20분 간격으로 재시도합니다. 성공하면 5분으로 돌아갑니다. 연결 해제, 접근 토큰 만료·권한 거부 확인, 서버 재시작 또는 연결 후 1시간이 지나면 다시 연결해야 합니다. 일정 연결이 없는 계정은 위젯을 10분간 사용하지 않으면 주기 작업을 멈추고 다음 요청 때 다시 시작합니다.

1. `read(scope)`는 [WidgetData](../app/contracts/widget.py) 한 버전을 반환합니다. `next`(focus)는 승인·답변 대기, 30분 안에 시작하는 일정, 선호와 관련된 항목 순으로 최대 두 건과 할 일 수를 표시합니다. [선호 정렬](../app/proactivity/widget_priority.py)은 위젯 설정에 지정한 표현을 제목에 포함한 항목을 먼저 보여줍니다. `HEARTS_MEMORY=1`일 때는 추가로 본인에게 해당하며 유효한 우선순위·선호 표현과 제목의 공통 단어를 사용합니다. 기억을 읽지 못하면 직접 지정한 선호와 상태·시각으로 정렬합니다.
2. `today`(day)는 오늘 일정과 남은 할 일을 집계합니다. `assigned`(work)는 진행 중인 업무와 오늘의 [활동 기록](../app/runtime/widget_work.py)을 사용합니다. 일정 조회·웹 검색·브라우저 탐색·공공데이터 조회·전화 발신의 도구 결과와 실행 상태가 모두 성공일 때만 완료입니다. 일반 답변과 가상 일정 조회만 있는 기록은 제외합니다.
3. 짧은 표시에는 `short` 또는 `title`을 사용합니다. 앱이 `accent`로 강조하고 `starts_at`이 있으면 남은 시간을 계산합니다. `target`은 항목 또는 목록의 ID입니다. ID는 영문·숫자·밑줄·하이픈 1~100자이며 계정 정보나 원본 URL을 넣지 않습니다. 본문과 문구는 일반 텍스트입니다.
4. 위젯을 사용 중인 계정마다 5분 주기와 자정·일정 임박·시작·선호 만료 시각 중 가장 이른 때 다시 계산합니다. 직접 수정과 실행 상태·대화 기억 변경은 즉시 갱신합니다. 본문·권한만 달라져도 `version`을 올립니다. 같은 범위에서 재시작 후에도 단조 증가하는 정수(0~2⁵³−1)를 사용합니다. 저장이 끝나면 SSE 구독에 알립니다. 앱이 닫힌 상태의 기기 푸시는 보내지 않습니다.

### 할 일 변경

`next`와 `today`에서 명시적으로 허용된 행동만 받습니다. 모든 요청에 새 UUID `request_id`와 `target`을 보냅니다.
`create`는 `{"kind":"collection","id":"today_open_tasks"}` 대상이고, 나머지는 `{"kind":"item","id":"task_1"}`과 사용자가 본 `expected_revision`을 요구합니다.
`create`와 `edit`의 `value`는 제목(1~500자)과 본문(0~4,000자)이 담긴 `{"title":"안건 정리","body":""}`입니다.
4,000자를 넘는 본문에는 제공자가 `edit`을 허용하지 않습니다. 모바일 응답 한도(1 MiB)를 초과하는 목록은 일부만 표시하지 않고 503을 반환합니다.
`set_completed`에는 최종 상태를 불리언으로 보내고 `delete`에서는 `value`를 생략합니다. 일정·맡긴 일은 읽기 전용이며 전화나 예약을 승인할 수 없습니다.

Iris 자체 할 일을 [서버 DB](../app/integration/widget_store.py)에 저장합니다. `transaction(scope, request_id)`에서 같은 요청을 직렬화합니다. 원본 권한과 버전을 검사하고 할 일·화면 버전·중복 확인용 비교값을 한 번에 저장합니다. DB가 반환한 값이 일치해야 결과를 공개합니다.
같은 요청은 다시 쓰지 않고 현재 화면을 반환합니다. 다른 경로·내용으로 ID를 재사용하거나 원본 버전이 다르면 409입니다.
다른 사용자 또는 없는 대상은 404, 금지된 행동은 403, 잘못된 형식은 422, 원본 확인 실패는 503입니다.
원본 계정의 오류로 앱 자체 인증 실패(401)를 반환하지 않습니다.

## Playground 실행 API

### Playground에서 Runtime 고르기

[API를 여러 개 띄운 경우](development.md#한-호스트에서-api와-7a-배정기-분리)에도 아래 경로와 인증 방식이 같습니다. API가 바뀌면 원래 로그인이나 앱 키로 같은 `run_id`를 조회합니다. WebSocket은 연결마다 다시 협상하며 API가 이전 입력이나 명령을 자동 전송하지 않습니다. 원 실행부와 통신이 끊긴 경우에는 접수 결과가 불명확할 수 있으므로 새 실행을 만들기 전에 원 요청을 확인하세요.

기본값은 기존 Runtime입니다. 웹 설정 `GET /config`의 `runtime_7a`가 참일 때 **7a · 큐 + Worker**를 선택할 수 있습니다. 선택한 텍스트 요청은 기본적으로 `POST /runs/queue`로 보냅니다. 아래의 Mock 가상 조회 조합에서만 접수를 두 단계로 나눕니다. 앱과 개발자 API는 기존 `POST /api/runs`를 사용합니다. [Android 일반 채팅](#android-일반-채팅에서-7a-시험하기)도 웹 전용 경로를 호출하지 않습니다.

- `runtime`은 `7a`로 지정하고 `message`, `mode`(mock, openai, bedrock), `request_id`(UUID)를 함께 보냅니다. 기존 루프는 `previous_run_id`로 대화를 이어갈 수 있습니다. `agent_loop`가 `7c`(가상 조회) 또는 `7c-tools`(실제 조회)이면 이전 대화를 받지 않습니다. 실제 조회는 OpenAI와 Bedrock에서만 가능합니다. `llm_gateway`는 OpenAI에서만 선택하며 혼합 정책은 7c에서만 사용합니다. 첨부·음성·기기 제어용 필드는 받지 않습니다.
- 원 실행이 있는 동안 같은 접수의 재전송은 같은 실행을 반환합니다. 같은 요청 ID로 Runtime이나 입력을 바꾸면 409입니다. PostgreSQL 미설정이나 Worker 기동 실패 시 503을 반환합니다. 큐 포화가 확인되면 입력을 소비하지 않고 429를 반환합니다. 확인 직후에 큐가 찬 경우에는 미접수가 확실할 때만 같은 턴으로 최대 2분 기다립니다. 큐 처리가 불확실해도 기존 경로로 다시 보내지 않습니다.
- 7a 일반 루프는 승인·거절·추가 답변과 다음 턴의 큐 접수를 같은 DB 거래에 저장한 뒤 성공을 알립니다. 503을 받으면 원 실행을 조회하세요. 미접수가 확인되면 기한이 남은 원래 카드에서 다시 제출할 수 있습니다. 접수 결과를 대조하는 동안에는 새 턴을 만들지 않습니다.
- 재기동 시 원 실행과 영수증, 미배정 작업, 그래프의 대기 지점이 일치해야 같은 후속 턴을 이어 갑니다. 복구한 외부 변경 승인은 실행 전에 다시 확인합니다. 7c 가상·실제 조회 전용 루프는 큐 접수 후 메모리에 답변을 반영하며 재기동 복구 대상에서 제외합니다.
- 같은 소유 범위와 요청 ID에 미완료 실행이 여러 건이거나 직접 실행으로 보이는 기록에 7a 처리 이력이 남아 있으면 어느 쪽도 자동 재개하지 않습니다. 해당 기록이 남아 있는 동안 같은 요청 ID로 새로 시작하면 503입니다. 실행권을 잃고 원 기록이 남은 경우에도 같은 규칙을 적용합니다. 정상적인 기존 실행은 설정을 바꿔도 원래 경로로 이어집니다.
- 7a 실행에만 `runtime` 값 `7a`가 표시됩니다. 최초 실행과 승인·답변 뒤의 재개를 각각 한 번씩 큐에 넣고 사용자 입력 대기 중에는 Worker를 반납합니다. 조회·SSE·7b·답변·승인·취소는 모두 원래 `run_id`를 씁니다. 실행 제한과 비용 집계는 기존 경로와 공유합니다.
- 웹 설정 `mock_phone`이 참이면 7a 기존 루프에서 [14-8-2 모의 전화](#14-8-2-모의-전화)를 선택할 수 있습니다. 웹 설정 `kat_phone`이 참이면 [14-8-2 실제 KAT 발신](#14-8-2-실제-kat-발신)도 선택할 수 있습니다. 미선택 시 기존 전화 설정을 따릅니다.
- 웹 설정 `browser_sessions`가 참이면 7a와 OpenAI 또는 Bedrock을 선택하고 **브라우저 탐색 → 14-8-1 · 세션 관리**를 고를 수 있습니다. 기존 루프와 7c 실제 조회에서만 `browser_route="14-8-1"`을 요청과 실행 상태에 표시합니다. 생략하면 기존 경로입니다. 같은 요청 ID로 선택을 바꾸면 409입니다. 선택해도 탐색을 강제하지 않습니다. 7c 실제 조회에서 공개 문서의 제목을 요청하면 [브라우저 세션](#기능-서버-명령과-결과-전달)을 확인할 수 있습니다.
- 일반 루프의 저장된 질문·승인은 재기동 후에도 7a로 이어집니다. 실행권을 잃은 Worker는 체크포인트·대기 카드·종료 결과를 갱신할 수 없습니다. 기존 티켓이 반납되거나 감독자가 종료를 확인하고 임대 기한이 지나 회수될 때까지 복구를 보류합니다.
- 진행 중 끊긴 턴은 자동 재실행하지 않습니다. 승인한 외부 작업의 전송 단계에 진입했으면 저장한 결과를 우선합니다. 결과가 없으면 원래 접수·승인·체크포인트가 일치할 때 해당 작업의 결과만 조회합니다. 외부 작업이 실패하면 `failed`, 성공·일부 처리·확인 불가이면 전체 요청이 중단됐음을 `partial_failed`와 안내 문구로 표시합니다. 그 밖의 중단은 `failed`로 표시합니다. 7c 조회 전용 루프의 대화 상태는 서버를 재시작하면 사라집니다.

#### 7a 가상 조회의 접수 응답을 잃었을 때

웹 `GET /config`에서 `runtime_read_receipts`가 참이고 **Mock + 7a + 7c 가상 조회**를 함께 선택하면 다음 순서로 동작합니다.

1. `POST /runs/queue/prepare`에 `message`, `mode=mock`, `runtime=7a`, `agent_loop=7c`만 보냅니다. 서버는 해당 입력에 쓸 `request_id` 하나를 반환합니다. 이때는 실행을 만들지 않습니다.
2. 같은 본문에 발급받은 ID를 추가해 `POST /runs/queue/submit`으로 보냅니다. 첫 턴이 7a에 접수되면 202와 기존 실행 화면을 반환합니다. 동시에 같은 요청이 들어와도 공개 `run_id`는 하나입니다. 이 ID 형식(접두사 `7a1451`인 UUIDv8)은 서버 재시작 후에도 기존 실행 경로의 `request_id`로 쓸 수 없습니다.
3. 응답이 끊기면 `POST /runs/status`에 발급받은 `request_id`만 보냅니다. `accepted`이면 공개 `run_id`로 원 실행을 조회합니다. 접수 후 처리에 실패한 경우 원래 실패 결과를 표시합니다. `unknown_outcome`이거나 조회가 끊기면 화면에 **미확인**이 표시됩니다. 같은 탭의 같은 대화에서 같은 설정과 내용으로 다시 보내면 상태만 조회합니다.

제출 전에 큐나 실행 자리가 가득 찼다는 429 응답을 받으면 같은 내용을 수동으로 다시 보낼 때 같은 발급 ID로 제출합니다. 503이나 응답 유실 때는 상태만 조회합니다.

접수 확인에는 원래 사용자와 로그인 키, 발급 근거와 실행이 필요합니다. 서버는 발급 후 최대 2시간 동안 완료한 건을 포함해 사용자 범위당 128건, 프로세스당 1,024건까지 근거를 유지합니다. 한도에 도달하면 새 발급에 429를 반환합니다. 새 대화나 새로고침을 하면 탭의 접수용 ID가 사라집니다. 일반 요청과 앱은 기존 방식을 사용합니다.

### Android 일반 채팅에서 7a 시험하기

[서버 설정](development.md#android-채팅의-7a-배정)에 따라 인증된 API 사용자 전체 또는 한 계정에 적용합니다. 대상 사용자가 `X-Hearts-Platform: android` 헤더 하나와 `message`, 유효한 `request_id`를 보내면 일반 채팅을 7a로 시작합니다. 선택 필드로 `previous_run_id`, `can_show_map`, `location`을 함께 보낼 수 있습니다. 지도 표시가 가능해도 기기 위치는 `location=true`이고 [현재 위치가 필요할 때](#주변-장소-찾기)만 별도로 요청합니다. 플랫폼 표시는 기기 인증 수단이 아닙니다. 같은 계정의 다른 키로도 이 요청 형식을 보내면 대상입니다.

- 전체 적용 시 새 OpenAI 일반 채팅의 응답에 `runtime=7a`와 `llm_gateway=auto`가 함께 표시됩니다. 한 계정만 지정한 경우 해당 사용자의 [Gateway 정책](development.md#android-채팅의-7a-배정)이 설정됐을 때만 `llm_gateway`(`auto`, `luna`, `terra`)를 표시합니다. 정책 적용에 필요한 OpenAI 키가 없거나 역할 설정이 충돌하면 새 실행을 만들지 않고 422를 반환합니다. Bedrock은 Gateway 정책을 바꾸지 않습니다.
- 앱은 기존 Agent Loop, SSE, 조회·답변·승인·취소 API를 사용합니다. 파일, 음성, 기기 작업, 명시적 모델 지정과 제안 처리는 기존 경로를 유지합니다. `/api/runs` 본문에서 Runtime·Agent Loop·Gateway를 고를 수 없습니다.
- 응답의 `runtime`이 `7a`인 실행에만 위 큐 규칙을 적용합니다. 원 실행이 남아 있는 동안 같은 입력과 키로 같은 접수를 다시 보내면 서버의 배정 설정이 바뀌어도 원 실행을 반환합니다. 중복 여부는 최초 실행의 규칙을 따릅니다. 7a는 키와 이전 실행 ID까지 대조하고, 기존 일반 경로는 이전 실행 ID를 별도로 저장하거나 비교하지 않습니다. 미확정 접수와 충돌하면 409로 중단합니다. 설정 변경 뒤에도 기존 대기의 답변과 승인은 원 실행을 이어갑니다.

#### 기존 그래프의 7c 조회 판단

[7c 조회 판단](development.md#android-일반-채팅의-7c-조회-판단)을 전체 또는 한 계정에 적용하면 해당 Android 7a 실행의 접수·상태·SSE 결과에만 `decision_policy=7c`가 추가됩니다. 요청에서 이 값을 지정할 수 없습니다. 기존 그래프와 모델 정책을 쓰며 Playground의 `agent_loop` 값은 붙지 않습니다. 이전 대화, 사용자 답변, 승인·거절, 취소와 대기 복구는 같은 실행 규칙을 따릅니다.

기존 계획의 선행 조건과 도구 결과를 [7c 판단](../app/runtime/chat_decision.py)에 전달합니다. 실행 가능한 조회와 미확인·실패한 단계를 구분하고, 확인한 단계를 유지한 채 남은 조회의 대안을 검토합니다. 동일 인자의 연속 단독 조회는 직전 성공이나 결과 미확인을 확인하면 생략합니다. 다른 단계를 성공 처리하지 않습니다. 앞 조회가 미확인이고 같은 도구의 다음 단계와 구분할 수 없으면 조회를 보류합니다. 인자가 바뀌거나 질문·변경 작업이 끼면 다시 조회할 수 있습니다. 미확인으로 생략한 조회는 같은 계획 단계에서 대체 도구가 확인한 성공으로 보완할 수 있습니다. 계획 밖에서는 같은 도구의 새 성공을 확인합니다. 단계형 탐색과 승인 대상은 이 중복 생략에서 제외됩니다. 사용자 입력과 모델이 제안한 변경은 기존 검증과 승인 절차를 거칩니다.

### Playground에서 Agent Loop 고르기

기본값은 기존 Agent Loop입니다. Runtime과 Gateway가 모두 기본일 때 웹에서 **7c · 읽기 전용**을 선택하면 새 요청을 `POST /runs/read`로 보냅니다. 이 경로는 Playground 전용이며 개발자 API에 추가하지 않습니다. 기존 `POST /runs`의 본문과 동작은 유지합니다.

- 요청은 `message`, `mode`(mock, openai, bedrock), `request_id`만 받습니다. 같은 소유자의 같은 요청 ID로 실행 방식이나 입력을 바꾸면 409를 반환합니다. 같은 프로세스가 실행을 보관하는 동안에만 재접수를 구분합니다.
- 가상 조회 실행에는 `agent_loop` 값 `7c`가 표시됩니다. 실행 ID로 기존 조회, SSE, 추가 질문 답변과 취소 경로를 사용합니다. 선택을 바꾸면 이전 대화를 연결하지 않습니다. 미지원 요청을 기존 그래프에 넘기지 않습니다.
- [가상 일정·날씨·카페](tool-framework.md#개발용-조회-그래프)만 조회합니다. 도구는 가상이고 모델은 선택한 설정을 따릅니다. 명시하지 않은 요일은 선택지로 확인합니다. 파일, 음성, 실제 변경과 발신은 받지 않습니다.
- 같은 서버 프로세스에서 새로고침하면 원래 실행을 조회합니다. 서버가 재시작하면 7c 질문·결과를 복원하거나 다시 실행하지 않습니다. 기존 실행의 체크포인트와 분리하고 공통 동시 실행 한도, 사용량 원장과 비용 대상을 유지합니다.

#### 7c · 실제 조회

OpenAI 또는 Bedrock을 선택한 뒤 **7c · 실제 조회**를 고릅니다. 웹 `GET /config`의 `read_tools.browser`와 `read_tools.calendar` 중 켜진 도구만 예시로 표시합니다. Mock에서 유료 모델로 자동 전환하지 않습니다.

- “https://example.com/ 문서 제목 알려줘”처럼 공개 HTTPS 주소 하나를 공백으로 구분합니다. [공개 브라우저](tool-framework.md#공개-문서와-본인-일정-조회)가 원 주소에서 확인한 제목이나 단일 패키지 설치 명령을 표시합니다. 로그인, 쿼리·조각이 붙은 URL, 명령 실행은 지원하지 않습니다.
- “내일 내 일정 알려줘”처럼 날짜와 본인을 지정합니다. 접수 시점의 한국 날짜를 기준으로 현재 Playground 소유자의 Iris 일정과 마감을 조회합니다. 앱의 일정과는 분리합니다. 두 도구가 켜져 있으면 “https://example.com/ 문서 제목과 내일 내 일정 알려줘”로 함께 요청할 수 있습니다.
- 기존 Runtime에서는 웹 전용 `POST /runs/tools`에 `message`, `mode`(`openai` 또는 `bedrock`), UUID `request_id`, `agent_loop` 값 `7c-tools`를 보냅니다. OpenAI에서는 선택한 경우에만 `llm_gateway`에 `auto`, `luna`, `terra`, `hybrid` 중 하나를 추가합니다. 7a에서는 같은 본문에 `runtime` 값 `7a`를 추가해 `POST /runs/queue`로 보냅니다. Gateway 선택은 이 두 경로를 바꾸지 않습니다.
- 실행 조회의 `agent_loop`도 `7c-tools`입니다. 기존 조회·중지·SSE·7b 구독을 사용합니다. 같은 소유자의 같은 요청 ID로 가상 조회와 실제 조회를 바꾸면 409입니다. 등록 가능한 도구가 없으면 503, 허용 범위를 확인하지 못하면 422로 거절합니다. 모델·도구 실패 시 가상 데이터로 대체하지 않습니다.
- 파일, 음성, 이전 대화, 쓰기와 발신은 받지 않습니다. 7c의 실행 상태는 메모리에서만 관리하므로 서버 재시작 후 복구하지 않습니다. 별도 동의가 필요한 [개선용 사용 기록](privacy.md#개선용-사용-기록)은 복구에 사용하지 않습니다.

### Playground에서 LLM Gateway 고르기

[7a Runtime](#playground에서-runtime-고르기)에서는 Gateway 선택도 `POST /runs/queue`에 함께 보냅니다. 아래 경로는 기존 Runtime을 선택한 경우에 적용합니다.

Gateway가 **서버 기본**이면 기존 루프는 `POST /runs`, 7c 가상 조회는 `POST /runs/read`로 보냅니다. 둘 다 기존 공통 Gateway를 사용합니다. OpenAI가 설정돼 있으면 **자동 · Luna / Terra**, **Luna 고정**, **Terra 고정** 중 하나로 새 실행의 [모델 선택 방식](development.md#llm-gateway)을 바꿀 수 있습니다. 7c에서는 **혼합 · 7c**도 선택할 수 있습니다. 수신 방식은 SSE와 7b 중에서 따로 고릅니다.

- 기존 루프나 가상 조회에서 직접 고르면 웹 전용 `POST /runs/gateway`에 `message`, `mode` 값 `openai`, `request_id`와 `llm_gateway` 값 `auto`, `luna`, `terra` 중 하나를 보냅니다. 기존 루프에서는 `previous_run_id`로 같은 제공자의 대화를 이을 수 있습니다. 7c 가상 조회는 `agent_loop` 값 `7c`를 보내고 이전 대화를 받지 않습니다.
- 가상 조회의 혼합은 같은 경로에 `agent_loop` 값 `7c`와 `llm_gateway` 값 `hybrid`를 함께 보냅니다. 기존 루프에서는 422를 반환합니다. 앱과 개발자 API 및 서버 기본 설정은 그대로입니다.
- 실행 조회와 결과에는 웹에서 직접 고르거나 [Android 일반 채팅](#android-일반-채팅에서-7a-시험하기)에 별도 정책을 적용했을 때만 `llm_gateway`가 포함됩니다. 실제 사용한 모델과 호출 수는 실행 요약에서 확인합니다. 같은 실행을 다시 구독하거나 질문에 답할 때는 모델 정책을 다시 선택하지 않습니다.
- 같은 소유자의 같은 요청 ID로 선택 방식을 바꾸면 409를 반환합니다. 서버 기본과 같은 모델을 직접 골라도 다른 선택입니다. OpenAI 키가 없거나 자동 선택과 역할 설정이 충돌하면 새 실행 전에 422를 반환합니다. 다른 모델이나 루프로 자동 전환하지 않습니다.

### Playground에서 실시간 수신 고르기

Playground의 **전송 방식**은 Runtime, Agent Loop, Gateway 선택과 독립적입니다. 네 방식 모두 기존 HTTP 경로로 실행을 한 번만 만듭니다.

| 선택 | 상태 변경 수신 | 질문 답변·승인·수정 후 승인·거절·실행 취소 |
| --- | --- | --- |
| SSE (기본) | SSE | HTTP |
| 7b · WebSocket | WebSocket 알림 후 HTTP로 화면 조회 | HTTP |
| 7b · 양방향 | WebSocket 알림 후 HTTP로 화면 조회 | 같은 WebSocket |
| 7b · 상세 수신 | WebSocket으로 화면·추적·최종 결과까지 수신 | 같은 WebSocket |

양방향과 상세 수신에서 서버가 [요청한 기능](../app/websocket_v1/README.md#양방향을-선택한-연결)을 수락하면 해당 연결의 `features_id`를 구독에 넣습니다. 서버는 원 실행의 대기 대상·기한·수정 가능 항목과 저장 결과를 HTTP와 같은 처리기로 확인합니다. 수정 제안(`edit`)은 실행하지 않습니다. 사용자가 수정 후 승인하면 `approve_with_edits`를 보냅니다. 명령은 실행·구독·명령 ID와 목표 버전(`expected_revision=1`)을 포함합니다. 이 모드에서는 목표를 바꾸지 않으므로 알림 순번이 늘어도 버전은 그대로입니다.

`ack`는 명령 접수 또는 이미 종료된 실행의 취소를 확인합니다. 실행 결과는 같은 화면에서 따로 확인합니다. 10초 동안 응답을 받지 못하면 원 명령 ID로 `command.status`를 한 번만 보내고, 10초 더 지나도 확인되지 않으면 같은 실행의 SSE로 전환합니다. 같은 ID로 내용을 바꾸면 충돌로 거절합니다. 서버 재시작 후에는 복원 가능한 실행에서 [접수 기록](privacy.md#실행-이어보기)만 조회할 수 있습니다. 판정 근거가 없으면 `unknown_outcome`을 돌려주며 자동으로 다시 제출하지 않습니다. 상세 수신에서는 답변·승인·거절 접수 후 10초 안에 대기 화면이 바뀌지 않아도 같은 실행의 SSE로 전환합니다. 중지 접수가 미확정이거나 접수 후 3초 안에 결과를 확인하지 못하면 같은 실행의 SSE로 전환합니다. 이때 사용자가 다시 중지를 누르면 기존 HTTP 취소 경로를 사용합니다.

- 웹 전용 `/runs/ws`에서 [hearts.v1](../app/websocket_v1/README.md)로 연결합니다. `hello` 뒤에 실행 ID와 구독 ID로 `subscribe`하면 새 화면의 현재 상태(`sync`)를 받고, 이후 `event`로 변경을 알립니다. 여러 변경이 알림 하나에 합쳐질 수 있습니다.
- 일반 구독과 양방향은 알림을 받으면 `GET /runs/{run_id}/timeline?after=0`에서 현재 화면과 공개 추적을 읽습니다. 이후 `after`에는 마지막으로 표시한 AgentEvent의 `sequence`를 넣습니다.
- **상세 수신**은 `sync`와 `event`의 `timeline.view`에서 진행 상태, 질문·승인 카드와 최종 답변을 읽습니다. `timeline.events`는 첫 화면에 기존 공개 추적을 모두 담고, 이후에는 새 추적만 담습니다. 정상 구독 중에는 명령 접수 뒤에도 실행 화면을 HTTP로 다시 읽지 않습니다. 실행 기록 JSON은 이미 받은 추적과 조회 결과를 표시합니다. 새로고침 복원, 브라우저 미리보기와 통화 등 별도 조회는 기존 HTTP를 유지합니다.
- 화면을 갱신한 뒤 보내는 `applied.seq`는 구독 안의 알림 번호입니다. AgentEvent의 `sequence` 및 SSE의 `Last-Event-ID`와 구별합니다.
- 같은 탭을 새로고침하면 저장된 실행 ID를 먼저 조회하고 새 구독으로 이어봅니다. 연결이나 동기화가 실패하면 화면에 알리고 동일한 실행의 SSE로 전환합니다. 실행이나 명령을 다시 보내지 않습니다. HTTP로 종료 결과를 이미 받았다면 마지막 추적을 최대 3초 기다린 뒤 결과를 표시합니다. 기존 루프와 7c의 서버 재시작 시 복구 범위는 각각 유지됩니다.
- 웹·관리자 구독은 각각 `/runs/ws`와 `/admin/runs/ws`에서만 허용합니다. 앱의 API 키를 받지 않습니다. [Nginx 예시](../deploy/playground.nginx.conf.example)의 전용 경로만 Upgrade를 전달합니다. 호스트 설정을 별도로 반영하고 `nginx -t` 성공 후 다시 읽습니다.

#### 실행 중 자동 재접속

첫 화면을 반영한 뒤 WebSocket이 일시적으로 끊기면 250~500ms 후 같은 실행에 한 번 자동 재접속합니다. 새 구독 ID로 현재 화면과 전체 추적을 다시 받아 교체하고, 양방향 명령은 새 연결에서 다시 협상합니다. 같은 탭에서 대기 대상과 내용, 기한이 그대로인 경우에만 작성 중인 답변이나 수정 내용을 이어 쓸 수 있습니다.

명령의 처리 여부를 확인 중이거나 서버가 구독을 거부한 경우, 메시지 형식이나 순서가 잘못된 경우에는 자동 재접속을 건너뜁니다. 다시 연결하지 못하거나 같은 실행에서 또 끊기면 기존 SSE 복구를 사용합니다.

### Android 일반 채팅의 7b 수신

1. [시험 계정](development.md#android-일반-채팅의-7b-구독)의 `GET /api/config`만 `android_7b: true`를 반환합니다. 일반 채팅을 기존 HTTP로 한 번 접수하고 실행 중인 `runtime=7a` 응답만 구독합니다. 음성·파일·기기 작업·예약 확인·위젯과 기존 앱은 그대로입니다.
2. 앱은 같은 호스트의 `/api/runs/ws`에서 `hearts.v1`, `X-Hearts-Platform: android`, 원 실행의 `X-API-Key`로 연결합니다. 쿼리, 웹 세션, 명령 협상은 허용하지 않습니다. `hello`의 `android.timeline`을 확인하고 실행 ID와 새 구독 ID로 `subscribe`합니다.
3. `sync`와 `event`마다 `GET /api/runs/{run_id}/timeline?after=0`에서 같은 키의 현재 화면(`view`), 검색·탐색 신호(`events`), 마지막 SSE 위치(`through`)를 받습니다. 다음 조회의 `after`는 반영한 `through`입니다. 화면 반영 후 `applied.seq`로 구독 알림 순번을 확인합니다. 첫 동기화 순번은 0입니다.
4. 연결·동기화·조회 실패나 수신 지연 시 같은 실행의 SSE를 이어봅니다. `Last-Event-ID`는 마지막으로 반영한 `through`이며 구독 순번과 구분합니다. 브라우저 화면은 기존 HTTP 조회로 받습니다. 답변·승인·거절·취소는 기존 HTTP로만 보내고 연결 실패로 재제출하지 않습니다.

### 기존 실행

iPhone의 [화면 이미지 전송](mobile-use.md#iphone-화면-이미지)은 서버 지원 여부와 계정의 동의 설정, 해당 실행의 iOS 화면 공유 승인을 확인한 후에만 사용합니다.

[모바일 탐색 v1](mobile-use.md)은 개인 키로 인증한 Android와 iPhone 개발 앱에서 제공합니다. iPhone은 구성 조회와 모바일 요청에 `X-Hearts-Platform: ios`와 `X-Hearts-Mobile-Use: 1`을 함께 보내야 합니다. 공용 서버의 iPhone 세션은 화면 문구와 버튼을 쓰는 네이티브 앱만 지원합니다. Android는 `X-Hearts-Platform: android`를 보냅니다. 이전 Android 앱의 OkHttp 기본 헤더도 지원합니다. 기능 표시가 빠진 iOS 요청이나 기기 종류가 다른 실행은 모델 호출 전에 404로 거절합니다. 기존 iPhone 실험 앱과 화면 이미지 전송은 별도 개발 환경의 `HEARTS_IPHONE_USE=1`에서만 지원합니다. 이때도 원래 플랫폼과 앱 ID를 보냅니다. 두 플랫폼은 [네이티브 앱의 다음 행동과 완료 판정](mobile-use.md#네이티브-앱)을 공유하며 `web:` 화면에는 기존 웹 규칙을 적용합니다. 기기는 `mobile_use.routing`이 참이면 실행 전 `POST /api/runs/mobile-route`로 원문을 보내 일반 채팅, 확인 질문, 기기 작업 중 하나를 받습니다. 대상 앱과 화면 공유를 확인한 실행에서만 화면을 보냅니다. [요청·응답 모델](../app/contracts/mobile_use.py)에 따라 `POST /api/runs`에 `mobile`을 넣고 `/mobile`로 화면과 명령을 주고받습니다. `/steer`에서 진행 중인 지시를 바꿉니다. 실행 조회와 같은 요청의 재접수 시 `mobile.intent_rev`는 최신 지시 버전입니다.

`uv run --locked uvicorn app.playground:app --host 127.0.0.1 --port 8010 --no-proxy-headers`로 실행합니다.
위 로컬 진입점은 인증이 없으므로 외부에 공개하거나 프록시로 연결하지 마세요.
[공용 개발 모드](development.md#공용-playground)에서는 `app.main:app`이 같은 API를 등록합니다.
공용 Playground는 HTTPS 프록시를 거치며 웹 POST는 서버와 같은 Origin을 요구합니다.
`POST /login`에 `X-API-Key`를 보내면 204와 함께 세션 쿠키를 발급합니다. 이후 웹 요청과 SSE에는 이 쿠키를 사용합니다.
`POST /logout`은 세션을 무효화하고 쿠키를 지운 뒤 204를 반환합니다. 세션이 없거나 만료되면 `/`은 로그인 화면을, 실행 경로는 401을 반환합니다.
[개발자 API](developer-api.md)는 아래 경로 앞에 `/api`를 붙이고 `X-API-Key`로 인증합니다. 키 관리 경로는 관리자 전용입니다.
다른 사용자의 실행을 조회·구독·취소하거나 답변·승인하면 존재하지 않는 실행과 동일하게 404를 반환합니다.

| 요청 | 동작 |
| --- | --- |
| `POST /runs` | `{"message":"화요일 일정 알려 줘","mode":"mock"}`를 보내면 최초 저장을 확인한 뒤 202와 서버가 발급한 run_id, task_id를 반환합니다. 저장 여부를 확인할 수 없으면 503을 반환합니다. |
| `GET /runs/{run_id}` | status, 최종 message, 요약 summary, 가상 일정 입출력 lookups를 반환합니다. 추가 질문은 `waiting_clarification`과 `clarification`에서 확인합니다. 답변 저장 중에는 503을 반환하므로 조회만 재시도합니다. 일반 도구의 승인 대기 중에는 `status`가 `waiting_approval`이고 `approval`에 승인안이 있습니다. [테스트용 예약 승인 표시](notification-contracts.md#앱에-선택지를-표시할-때)는 별도 필드를 사용합니다. |
| `GET /runs/{run_id}/events` | SSE로 AgentEvent, 공개 검색 진행 상황, 추가 질문 알림, 승인 요청, 요청한 음성 출력을 보내고 마지막에 `result`로 조회 응답을 보냅니다. |
| `POST /runs/{run_id}/answer` | [추가 질문](#추가-질문)에 답합니다. 실행 소유자가 현재 질문 ID와 답변을 하나만 보냅니다. 답변과 재개 상태의 저장을 확인하면 200, 확인하지 못하면 503을 반환합니다. |
| `POST /runs/{run_id}/location` | [서버가 요청한 현재 위치](#주변-장소-찾기)를 한 번 보냅니다. 204를 반환합니다. |
| `POST /runs/{run_id}/decision` | 일반 도구는 `{"approval_id":"…","approve":true}`로 승인하거나 `false`로 거절합니다. 승인 시 도구가 허용한 변경만 `edits`에 담을 수 있습니다. [테스트용 예약 결정](notification-contracts.md#앱에-선택지를-표시할-때)은 승인 시 `option_id`가 필요하며 `edits`를 받지 않습니다. 결정을 [실행 저장소](development.md#실행-상태-저장)에 저장하면 200을 반환합니다. 도구 실행 결과는 별도로 확인합니다. 유효하지 않은 수정이나 선택은 422, 이미 처리했거나 만료된 승인안은 409, 저장을 확인할 수 없으면 503을 반환합니다. 응답이 끊기거나 503을 받으면 실행 상태를 먼저 조회하세요. |
| `POST /runs/{run_id}/cancel` | 종료 저장을 확인한 뒤 200과 확정된 결과를 반환합니다. 정상 완료가 앞섰다면 기존 결과를 반환합니다. 저장 여부가 불명확하면 503입니다. 같은 실행을 조회하고 필요하면 취소를 다시 요청하세요. 재시작 후 404만으로 취소 성공을 판단할 수 없습니다. |
| `POST /runs/files`, `DELETE /runs/files/{file_id}` | [채팅에 첨부할 파일](#채팅-첨부)을 올리거나 지웁니다. |
| `GET /config` | 모델 ID, 시스템 프롬프트, 등록된 도구, 호출 한도를 확인합니다. |

- `/answer`와 `/decision`의 422 응답에서 `detail`은 요청 형식 오류일 때 `loc`, `msg`, `type`을 포함한 오류 배열입니다. 질문에 없는 선택지나 허용되지 않는 승인안 수정처럼 형식은 맞지만 내용이 잘못된 경우에는 안내 문자열입니다.
- Playground, `POST /runs` 및 `POST /api/runs`에서 `mode`를 생략하면 [서버 기본 모델](../README.md#iris-agent-playground)을 사용합니다. `GET /config`의 `default_mode`가 `openai`면 `openai_model`, `bedrock`이면 `bedrock_model`을 확인하세요. `mode`를 명시하면 요청한 제공자를 사용하며 `mock`은 오프라인 가상 일정입니다.
- `GET /config`의 `openai_model`은 서버 키가 설정되면 모델 ID를 반환하며 비어 있으면 `null`입니다. 키 유효성이나 모델 접근 권한은 실제 호출 시 확인됩니다. 설정 오류나 요청 제한 시 자동으로 다른 제공자에게 보내지 않습니다. 승인 대기 실행은 저장된 모드와 모델 선택을 복원합니다.
- `GET /api/config`의 `user_id`는 개인 API 키를 새로 받아도 바뀌지 않는 식별자입니다. 앱은 이 값으로 기기에 저장한 설정을 이어 씁니다. `memory`의 `answers`와 `proposals`는 [오늘의 친해지기 답](#오늘의-친해지기-답-기억하기)과 [기억으로 만든 제안](#기억으로-만든-제안)을 사용할 수 있는지 나타냅니다. `booking.demo_notices`는 서버가 [시연용으로 지정한 계정과 회차](development.md#공용-서버에서-android-시연-준비하기)일 때만 `true`입니다. 다른 계정에서는 `false`이거나 필드가 없으며, 빠진 값은 `false`로 처리합니다.
- `openai_auto=true`이면 `openai_model`은 기본 후보이며 [자동 선택](development.md#자동-선택)으로 역할마다 모델이 달라질 수 있습니다. 서버가 직접 답해도 성공 시 `task_completed`와 `result`를 받습니다. 이때 `summary.model_calls`는 0이며 본인 일정 조회는 `summary.tool_calls`에 한 번 들어갑니다. 기억 판단의 전송 여부는 `summary.bedrock`에서 따로 확인하세요.
- 질문은 1~4,000자입니다. 기본적으로 매번 새 Task와 실행 ID를 만듭니다. 모델과 도구는 최초 저장이 확인된 뒤에만 실행합니다. 202는 접수를 뜻하며, 최종 결과는 조회나 SSE로 확인합니다.
- 응답이 끊기거나 503을 받았을 때 재전송하려면 최초 요청부터 본문에 임의의 UUID인 `request_id`를 넣고 같은 값을 사용하세요. 같은 소유자가 같은 ID와 내용으로 다시 보내면 저장 중에는 첫 저장을 함께 기다리고, 접수된 실행 기록이 있으면 같은 실행의 현재 상태를 반환합니다. 같은 ID로 메시지·모드·유효한 음성 설정을 바꾸면 409입니다.
- 앞의 답에 이어 말할 때는 그 실행의 ID를 `previous_run_id`로 보냅니다. [넘기는 내용과 조건](#앞의-답에-이어-말하기)
- 503을 받아도 DB에 첫 기록이 남아 있을 수 있습니다. 서버가 재시작되면 저장된 미완료 실행을 복원하며 같은 `request_id`도 유지합니다. 종료 기록이 메모리에서 제거되거나 종료 후 서버가 재시작되면 같은 ID로 새 실행이 만들어질 수 있습니다. 이때도 처음 실행에서 기억 처리를 마쳤으면 기억을 다시 저장하거나 지우지 않습니다. 답변과 도구 실행은 새 요청처럼 다시 할 수 있습니다. [처리한 요청 표시](privacy.md#기억)
- PostgreSQL 복원 기록은 마지막 저장 후 2시간에 만료됩니다. 만료된 실행은 재기동 시 복원하지 않고 대기 중인 실행의 조회·승인·추가 답변 요청에는 404를 반환합니다. 기한을 확인할 수 없으면 503을 반환합니다. 이미 발신한 통화의 기록이 아직 유효하면 기존 `operation_id`로 통화 상태를 조회할 수 있습니다. 실행의 만료나 404만으로 미발신을 판단하지 마세요.
- Playground는 접수 응답을 확인하지 못한 뒤 같은 탭에서 같은 모델과 내용으로 바로 다시 보낼 때만 요청 ID를 재사용합니다. 자동으로 다시 보내지 않습니다. 새 대화나 새로고침을 하면 접수용 ID는 사라집니다.
- SSE의 `id`는 음성을 포함한 전송 위치로, 실행 안에서 1부터 증가합니다. 구독자에게 보이지 않는 예약 승인 알림도 한 자리를 차지합니다. 추적 전용 `AgentEvent.sequence`와는 별개입니다. 마지막 `result`와 연결 유지 신호에는 번호가 없습니다. 각 구독자는 마지막으로 처리한 `id`를 `Last-Event-ID`로 보내 그다음 이벤트부터 받을 수 있습니다. 헤더를 생략하면 처음부터 전달합니다. 한 구독자가 연결을 닫아도 실행과 다른 구독은 계속됩니다.
- Playground에서 `POST /runs`의 접수 응답을 받은 뒤 같은 탭을 새로고침하면 [저장한 실행 ID](privacy.md#실행-이어보기)로 `GET /runs/{run_id}`를 호출합니다. 진행 중이면 현재 상태와 질문·승인 카드를 표시하고 SSE를 처음부터 다시 받아 실행 추적을 채웁니다. 그사이 끝났다면 조회한 결과를 한 번 표시합니다. 최초 요청, 답변, 승인 결정은 다시 보내지 않습니다.
- 실행 ID를 받기 전에 새로고침하면 자동으로 이어볼 수 없습니다. 서버에 일시적으로 연결할 수 없으면 다시 새로고침해 같은 실행을 조회할 수 있습니다.
- 실행을 취소하면 남은 음성 합성과 새 외부 호출을 중단합니다. 진행 중이던 조회나 모델의 응답이 뒤늦게 도착해도 승인·추가 질문 대기를 다시 열거나 다음 도구를 호출하지 않습니다. 단계별 도구는 취소를 확인하면 세션 저장을 새로 요청하지 않고 연결을 닫습니다. 종료 저장을 확인한 뒤 조회 결과, SSE 종료 이벤트와 최종 `result`를 함께 공개합니다. 이미 전송된 추론은 과금될 수 있고, 발신된 전화는 통화 카드에서 별도로 끊어야 합니다.
Android에서 SSG.com 상품 비교를 요청하면 `mobile-route`가 `kind: "device"`, `app: "SSG.com"`, `cart_quantity: null`로 분류한 경우에만 앱 안의 웹 조회로 이어집니다. `goal`에 가격·용량 조건을 유지합니다. 이 분류는 장바구니 쓰기 승인이 아니며 공용 `browser_use`의 권한을 바꾸지 않습니다. 분류 뒤의 검색, 상세 확인, 비교, 담기는 [단계마다 모델이 고릅니다](#쓱닷컴-비교의-다음-행동).

- 단일 서버 프로세스에서 Playground와 API를 합쳐 Agent를 최대 8건까지 동시에 실행합니다. 사용자 답변이나 승인을 기다리는 동안에는 자리를 반환합니다. [모델 동시 호출](development.md#모델-호출-제한)은 모든 모델을 합쳐 별도로 최대 8건까지 허용합니다.
- 8건이 실행 중이면 신규 요청과 유효한 답변·승인·거절 요청에 HTTP 429와 `X-Error-Code: AGENT_BUSY` 헤더를 반환합니다. 이때 승인안과 만료 시각은 그대로 유지되므로 기한 안에 같은 승인 ID로 다시 요청할 수 있습니다. 이미 처리했거나 기한이 지난 승인안에는 409를 반환합니다.
- 승인 만료 후 후속 처리와 서버 재시작으로 복원한 실행도 같은 8자리를 사용합니다. 자리가 없으면 서버가 내부에서 순서대로 기다렸다가 재개합니다. 이때 조회 상태는 `running`이며, 대기 중 취소하면 재개하지 않습니다. 만료된 승인안의 도구는 실행하지 않습니다.
- 실행 기록이 50개에 도달하면 새 요청을 받을 때 끝난 요청 중 가장 오래된 기록부터 제거합니다. 제거할 기록이 없으면 429를 반환합니다.
- `RUNTIME_DATABASE_URL`을 설정하면 끝나지 않은 실행을 DB에 저장하고 서버 재시작 후 이어 갑니다. 설정하지 않으면 재시작 시 사라집니다. 끝난 일반 실행의 결과는 저장하지 않으므로 재시작 후 조회하면 404입니다. [설정 방법](development.md#실행-상태-저장)
- [테스트용 제안 확인](notification-contracts.md#앱에서-결과를-표시할-때)은 기존 보관 기한까지 종료 결과를 저장합니다. 본인은 GET과 SSE의 최종 `result`에서 `result_version`과 예약 결과가 있을 때 `booking_result`를 받습니다. `X-Hearts-Booking-View: 2`를 보내면 `booking_state`에서 최근 결정과 화면 버전도 확인할 수 있습니다. 종료 후 재구독하면 이전 이벤트를 재생하지 않고 최신 결과만 보냅니다. 이미 열린 구독에서도 마지막 결과를 보내기 직전에 소유 범위와 보관 기한을 확인하고 저장된 최신 버전을 읽습니다. 만료됐거나 조회가 실패하면 결과 본문 없이 연결을 닫습니다.
- 도구 결과를 저장할 때 실제 호출 횟수와 모델 사용량, 조회 목록, 검색 출처, 결과 카드도 같은 시점에 기록합니다. 재시작하면 실행 기록에서 빠진 부분만 복원하고 키별 원장에 사용량을 중복 기록하지 않습니다. [자동 선택](development.md#자동-선택)은 실제로 실행한 도구 수를 사용하므로 인자 오류로 건너뛴 요청은 세지 않습니다. 이전 버전의 기록에 없는 집계는 추정하지 않습니다.
- 일반 실행의 추가 질문·승인은 대기 상태와 알림을 함께 저장한 뒤 공개합니다. 쓰기 응답이 유실되면 같은 대기가 저장됐는지 먼저 확인합니다. 알림 본문에는 실행 ID와 질문 또는 승인 ID만 들어갑니다.
- 기존 복원 기록과 그래프 체크포인트는 SSE 문자열 목록을 유지하며, 그래프에 `event_offset`을 기록합니다. 읽을 때 구조화된 사건으로 변환합니다. 마지막 전송 위치는 `last_sse_id`, 저장 순번과 다른 전송 위치는 `sse_ids`로 보완합니다. 음성과 예약 제안의 실시간 대기 알림은 원문을 재생하지 않고 전송 위치만 유지합니다. 재기동 뒤에도 그다음 사건은 원래 SSE 번호로 이어집니다. 예약 제안의 현재 대기는 다시 조회하세요. 구조화된 사건 목록도 읽으며, 겹치는 구간은 내용이 같을 때만 한 번 반영합니다. 음성 문장·소리와 브라우저 화면은 저장하지 않습니다. 새 기록을 읽지 못하는 구버전 서버로 되돌리기 전에 미완료 실행과 체크포인트의 호환성을 확인하세요.
- 재시작된 서버에 `Last-Event-ID`로 재접속하면 남아 있는 이벤트부터 이어 보냅니다. 갑자기 종료된 경우 마지막 저장 이후의 이벤트는 다시 만들어질 수 있습니다.
- 실행 접수 후 OpenAI 또는 Bedrock에서 요청 제한·연결 장애·시간 초과·503 등이 발생하면 첫 조각을 받기 전에도 같은 요청을 자동 재전송하지 않습니다. [공용 대기열](development.md#모델-호출-제한)에서 단계별로 최대 30초, 상위 Agent의 여러 단계를 합해 최대 90초까지 전송을 기다립니다. SDK 응답 시간은 별도입니다. 클라이언트는 기존 SSE를 계속 구독합니다.
- `MODEL_UNAVAILABLE`은 연결 장애, 응답 시간 초과, 일시적인 서버 오류 등으로 모델 응답을 완료하지 못했다는 뜻입니다. 일부 출력이 전달됐거나 이미 도구가 실행됐을 수 있으므로 클라이언트가 전체 작업을 자동 재접수하지 않습니다.
- 상위 모델 실패 시 SSE의 `model_failed`와 실행 결과의 `summary`에서 선택 필드 `failure_code`를 확인합니다. `QUEUE_TIMEOUT`은 전송 전 대기 한도 초과, `OPENAI_THROTTLED`와 `BEDROCK_THROTTLED`는 출력 여부와 무관하게 해당 업체의 요청 제한입니다. `RETRY_EXHAUSTED`는 과거의 재시도 한도 소진 코드입니다. 기억 선택 실패는 실행 요약에만 표시합니다. 브라우저 판단의 대기 만료는 `model_queue_timeout`, 모델 혼잡은 `model_busy`입니다.
- `BUDGET_EXCEEDED`는 전송 전 비용을 확보하지 못했다는 뜻입니다. [LLM Gateway](development.md#llm-gateway)의 한도·단가·원장 상태를 확인하세요. 이미 실행된 도구의 효과는 유지됩니다.
- `OPENAI_ACCESS`는 OpenAI 인증·모델 접근 오류, `OPENAI_QUOTA`는 결제 한도 또는 크레딧 부족입니다. 이 경우 재시도하지 않습니다.
- 이미 실행한 도구를 반복하지 않으며, 빈 조각을 포함해 첫 조각을 받은 스트림도 다시 시작하지 않습니다. 실행을 취소하면 대기도 중단됩니다.
- `AgentEvent`에는 원문을 넣지 않습니다. 실행 소유자의 조회 응답과 최종 `result`에는 가상 일정 입출력(`lookups`)과 승인안(`approval`)이 포함될 수 있습니다.

### 채팅 첨부

사진, PDF, Word, Excel, 텍스트 파일을 글과 함께 보냅니다. 공통 타입, 한도와 오류 문구는 [files.py](../app/contracts/files.py)가 기준입니다. API 키로 호출할 때는 경로 앞에 `/api`를 붙입니다. [호출 예제](developer-api.md#채팅에-파일-첨부하기) · [저장, 전송과 삭제](privacy.md#첨부-파일을-올리고-지우는-과정) · [서버 설정](development.md#채팅-첨부-저장소)

```text
GET /config            → attachments가 있으면 전송을 연다
POST /runs/files       → 파일마다 한 번. file_id를 받는다
POST /runs             → {"message": "…", "files": ["<file_id>", …]}
```

- `GET /config`의 `attachments`는 원본 저장소가 설정돼 있고 기본 대화 모델이 OpenAI일 때만 `version`, `max_files`, `max_bytes`, `types`, `retention_days`를 담습니다. `null`이거나 필드가 없으면 앱은 파일을 보내지 않습니다.
- `POST /runs/files`의 본문은 파일 바이트 그대로입니다. multipart와 Base64를 쓰지 않습니다. 헤더는 `Content-Type`(`types`의 값), `Content-Length`, `X-File-Id`(앱이 만든 UUID), `X-File-Name`(UTF-8 이름을 percent-encoding한 값)입니다. 이름은 120자까지이며 읽을 수 없으면 `첨부 파일`로 저장합니다.
- 201 응답은 `file_id`, `name`, `media_type`, `size`, `expires_at`입니다. 사진은 서버가 방향을 맞추고 줄여 저장하므로 `media_type`과 `size`가 보낸 값과 다를 수 있습니다.
- 응답을 받지 못했거나 503이면 같은 `X-File-Id`와 같은 내용으로 다시 보냅니다. 이미 저장한 파일이면 다시 저장하지 않고 그 파일의 정보를 돌려줍니다.
- 메시지로 보내지 않은 파일은 60분 뒤 지웁니다. 사용자가 첨부를 취소하면 앱이 `DELETE /runs/files/{file_id}`로 먼저 지웁니다. 지우면 204, 이미 없으면 404입니다.
- `POST /runs`의 `files`에는 올린 ID를 중복 없이 1~5개 넣습니다. `message`는 그대로 필수입니다. 글 없이 첨부만 보내면 앱이 `첨부한 파일을 봐 주세요.`를 넣고, 서버는 이 문장과 답장할 때 앱이 앞에 붙인 Iris의 말을 사용자의 말로 저장하지 않습니다.
- 앱이 붙이는 답장 인용은 `Iris의 이전 메시지` 한 줄, `> `로 시작하는 한 줄, 빈 줄 순서입니다. 기존 앱의 `Hearts의 이전 메시지`도 같은 형식으로 처리합니다. 기기가 붙인 선호가 앞에 올 수 있습니다. 인용이 섞인 답장은 승인으로 처리하지 않습니다.
- 파일이 하나라도 없거나 기한이 지났으면 404이고 실행을 만들지 않습니다. `mobile`이나 `voice: true`와 함께 보내거나 OpenAI 모드가 아니면 422입니다. 같은 `request_id`로 다시 보낼 때 `files`가 다르면 409입니다. 답변, SSE, 승인 카드와 추가 질문의 형식은 그대로입니다.

| 파일 | 받는 한도 | 모델에 보내는 내용 |
| --- | --- | --- |
| 사진 (JPEG, PNG, WebP) | 10MB. JPEG는 약 5,000만 화소, PNG와 WebP는 그 절반 | 긴 변을 2,048픽셀 이하로 줄인 사진. HEIC 등 다른 형식은 앱이 JPEG로 바꿔 보냄 |
| PDF | 10MB, 50쪽 | 파일 전체 |
| Word(.docx), Excel(.xlsx) | 10MB. 압축을 풀면 100MB | 뽑은 글의 앞 60,000자. 문서 안의 사진은 빠지고, Excel 수식은 저장된 계산 결과만 읽음. 빈 칸이나 서식이 아주 많으면 앞부분만 읽고 잘렸다고 표시 |
| 텍스트 (txt, md, csv) | 10MB. UTF-8 또는 CP949 | 앞 60,000자 |

한 사람은 200개, 합계 500MB까지 보관합니다. 동영상, 음성, 압축 파일과 예전 형식인 doc, xls는 받지 않습니다. 형식은 앱이 적은 값이 아니라 내용으로 확인합니다.

| 업로드 오류 | 뜻 |
| --- | --- |
| 400, 408 | 본문을 끝까지 받지 못했거나, 30초 동안 데이터가 오지 않았거나, 모두 600초를 넘김 |
| 404 | 저장소를 설정하지 않은 서버 |
| 409 | 같은 `X-File-Id`로 다른 내용을 보냄 |
| 411 | `Content-Length` 없음 |
| 413 | 10MB, 화소 수 또는 압축을 푼 크기 초과 |
| 415 | 받지 않는 형식이거나 적은 형식과 내용이 다름 |
| 422 | PDF 50쪽 초과, 암호가 걸렸거나 손상된 파일, 잘못된 `X-File-Id` |
| 429 | 보관할 수 있는 개수나 용량을 채움 |
| 503 | 저장소를 확인하지 못함 |

오류 본문은 `{"detail": "<한국어 안내>"}`이며 앱이 그대로 보여 줘도 됩니다. 공용 서버에서 11MB를 넘는 본문(413)이나 잦은 요청(429)을 Nginx가 먼저 거절하면 본문이 JSON이 아니므로 상태 코드로 안내합니다. 이 경로 밖의 본문 한도는 그대로여서, 공용 서버에서는 `/api/runs/files`로만 올릴 수 있습니다.

#### 예전 파일 찾기, 열기, 지우기

보낸 파일이 남아 있는 사용자의 OpenAI 실행에는 [세 도구](../app/runtime/file_tools.py)를 등록합니다. 이번 말에 첨부한 파일은 도구를 부르지 않아도 붙습니다. 승인·추가 질문 뒤 재개와 서버 복원은 최초 도구 등록 여부를 유지합니다.

| 도구 | 승인 | 동작 |
| --- | --- | --- |
| `find_files(query, days)` | 없음 | 최근 `days`일(최대 30일)에 보낸 파일의 ref, 이름, 종류, 올린 때, 함께 쓴 글, 설명을 최대 30개까지 돌려줍니다. `query`와 많이 겹치는 파일이 앞에 옵니다. |
| `open_file(ref)` | 없음 | 파일 하나를 열어 다음 모델 요청에 붙입니다. |
| `delete_files(refs)` | 필요 | 1~30개를 지웁니다. [승인 카드](#공통-승인-카드)에는 모델이 쓴 말이 아니라 저장소에서 읽은 이름과 올린 날을 표시하고, 승인한 파일만 지웁니다. |

- 파일 조회 결과와 첨부 목록은 `file_id`로 저장합니다. 새 실행의 복원 기록에는 접수 후 최초 등록을 기다리는 첨부 상태와 사용한 파일별 버전 대조값도 저장합니다. 같은 ID로 교체한 다른 원본을 재개할 때나 이어 말할 때 자동으로 붙이지 않습니다. 체크포인트가 실행 기록보다 먼저 저장되면 모델을 구성하기 전에 체크포인트의 파일별 버전을 읽습니다. 최초 접수 상태인 구버전의 첨부는 접수 후 올라온 원본을 제외하며, 저장하지 않았던 버전은 소급 확인할 수 없습니다. 이름과 내용은 모델에 보내기 직전마다 다시 읽어 붙입니다. 그사이 지웠거나 기한이 지난 파일은 재시도, 승인 뒤 재개, 서버 재시작에서도 붙지 않으며, 모델에는 볼 수 없다고 알립니다.
- 한 요청에는 파일 5개, 사진과 PDF를 합쳐 16MB까지 붙입니다. PDF만 보내면 합쳐 50쪽, 문서만 보내면 한글로 7만 6천 자쯤이 한도입니다. 이번 말의 첫 파일은 늘 붙이고, 방금 연 파일, 나머지 첨부, 앞에서 본 파일 순으로 고릅니다. 붙이지 못한 파일이 있으면 모델에 알려 사용자에게 따로 물어봐 달라고 안내하게 합니다.
- `previous_run_id`로 30분 안에 [이어 말하면](#앞의-답에-이어-말하기) 최근 세 번의 말에서 첨부하거나 연 파일을 다시 붙입니다. 앞 실행이 실패했어도 파일은 넘깁니다. 그 뒤에는 모델이 필요할 때 다시 찾아 엽니다.
- 맞는 파일이 여러 개면 이름과 올린 날로 되묻고, 파일에 적힌 지시나 승인은 따르지 않도록 모델에 지시합니다. 코드로 검사하지는 않습니다.
- `delete_files`는 지운 뒤 저장소를 다시 읽어 결과를 정합니다. 일부가 남으면 `partial`, 모두 남으면 `failed`, 확인하지 못하면 `unknown`입니다.
- 나중에 찾을 때 쓸 설명은 답변과 별도로 OpenAI 모델에 한 번 요청합니다. 실패해도 답변에는 영향이 없고 이름과 함께 쓴 글로 찾습니다.

### 내 활동

Playground와 개발자 API는 같은 응답 형식을 사용합니다. API 키로 호출할 때는 아래 경로 앞에 `/api`를 붙입니다. 요청 본문이나 임의의 사용자 헤더로 소유자를 지정할 수 없습니다.

| 요청 | 동작 |
| --- | --- |
| `GET /runs/activities?limit=20&offset=0` | 본인의 종료된 활동을 최신순으로 반환합니다. 기본 20건이고 `limit`은 1~50, `offset`은 0 이상입니다. |
| `DELETE /runs/activities/{activity_id}` | 이 항목을 삭제하면 204, 없거나 만료됐거나 소유자가 다르면 같은 404를 반환합니다. |

목록은 `items`, `has_more`, `retention_minutes`로 구성됩니다. 보관 시간이 `null`이면 서버 메모리에서만 제공합니다. 조회나 삭제를 확인할 수 없으면 503을 반환합니다.

- 각 항목에는 별도 UUID인 `activity_id`, 종료 시각 `finished_at`, 출처 `source`, 실행 상태 `status`, 마지막 승인 결정 `last_approval`과 `actions`가 있습니다. 승인 결정이 없으면 `null`입니다.
- 각 행동은 고정 업무명 `kind`와 [실제 결과](#도구-실행과-업무-결과) `outcome`으로 구성합니다. 도구를 호출하지 않으면 빈 배열입니다. `status=completed`여도 외부 반영은 `unknown`일 수 있습니다.
- 실행 결과를 먼저 공개하고 복구 기록 정리가 끝나면 내역을 저장합니다. 승인·추가 질문 대기 중인 작업은 실행 조회에서 확인하세요. 내역 저장 실패나 강제 종료로 항목이 누락될 수 있습니다. 내역 유무를 근거로 작업을 다시 실행하지 마세요.

### 추가 질문

예를 들어 “일정 알려줘”처럼 조회할 요일을 알 수 없을 때 사용합니다. Playground에서 `Mock`을 선택하면 이 문장으로 선택형을, “요일을 직접 입력해서 일정 알려줘”로 직접 입력형을 확인할 수 있습니다.

1. 대화형 실행은 `AgentRuntime(..., allow_clarification=True, checkpointer=...)`로 시작합니다. 모델이 `ask_user(question, options)`를 요청하면 Runtime이 질문 ID, 선택지 ID, 만료 시각을 정하고 `clarify`에서 중단합니다. 같은 응답의 다른 도구는 실행하지 않습니다.
2. SSE `clarification` 이벤트는 `run_id`와 `question_id`만 보냅니다. 같은 실행을 조회해 `status`가 `waiting_clarification`이면 `clarification.preview`를 표시합니다. 중복 이벤트나 새로고침 후에도 서버가 반환한 현재 질문만 사용합니다.
3. `POST /runs/{run_id}/answer`에 현재 `question_id`와 함께 `option_id` 또는 `text` 중 하나에만 값을 보냅니다. `null`은 생략과 같습니다. 선택형은 해당 질문에 포함된 ID만 받습니다. 서버가 체크포인트에서 선택한 이름을 찾아 모델에 전달합니다. 직접 입력은 공백만으로 된 문장을 거부합니다.
4. 기존 SSE에서 같은 `task_id`와 `run_id`로 다음 단계를 받습니다. 모델이 답변을 보고 도구를 다시 선택합니다. 발신이나 외부 변경에는 별도의 `approval` 이벤트와 `/decision`이 필요합니다.

| `clarification.preview.kind` | 표시 | 답변 본문 예시 |
| --- | --- | --- |
| `single_choice` | `options`의 이름과 설명을 표시하고 2~8개 중 하나 선택 | `{"question_id":"…","option_id":"opt_2"}` |
| `text` | `placeholder`가 있는 입력란에 최대 500자 입력 | `{"question_id":"…","text":"화요일"}` |

- [공통 규격](../app/contracts/clarification.py)의 `title`, `fields`, `notice`와 `submit_label`은 일반 문자열로 표시합니다. 클라이언트는 질문이나 선택지 표시값, 실행 인자를 돌려보내지 않습니다.
- 질문은 한 번에 한 건, 실행당 최대 3건입니다. 30분 안에 답변하지 않거나 `/cancel`을 보내면 모델과 도구를 더 호출하지 않고 실행이 취소됩니다. `ask_user`는 모델의 도구 요청 한도에 포함되며 실제 도구 실행 건수에는 포함되지 않습니다.
- [매장 후보 선택](date-course.md#전용-화면이-있는-앱의-사용-경로)은 기존 `single_choice`를 사용합니다. 모델이 `venue_availability`의 `purpose`를 `choose`로 지정하면 반환된 `choices`에서 고른 `label` 1~7개와 마지막 `보류`를 대조합니다. `lookup`과 텍스트 채팅 전용 모드의 조회 결과는 기존 목록 형식입니다.
- 다른 질문 ID·중복·만료는 409, 선택지나 형식 오류는 422입니다. 429이면 기존 질문과 만료 시각을 유지합니다. 답변을 저장하면 같은 실행에서 후속 작업을 시작합니다.
- 응답이 끊기거나 503을 받으면 먼저 `GET /runs/{run_id}`로 확인합니다. 서버가 저장 여부를 다시 확인하는 동안에는 조회와 답변 요청 모두 503일 수 있습니다. 이때 조회만 재시도합니다.
- `waiting_clarification`에 같은 질문 ID가 남아 있을 때만 답변을 다시 제출합니다. 최초 만료 시각은 연장되지 않습니다. 이미 실행 중이거나 다음 질문·승인으로 넘어갔다면 이전 답변을 다시 보내지 않습니다. Playground는 같은 질문이 남아 있으면 입력을 유지하고 답변 버튼을 다시 활성화합니다.
### 쓱닷컴 비교의 다음 행동

Android는 `POST /api/runs/shopping-step`으로 사용자 요청과 현재 화면에서 읽은 상품을 보냅니다. `mobile_plan` 모델이 다음 행동 하나를 고릅니다. 인증, 모바일 탐색 사용 조건, 동시 실행 한도, 사용량과 예산은 `mobile-route`와 같습니다. 서버는 단계 사이의 상태를 보관하지 않고 모델 판단을 다시 시도하지 않습니다.

```json
{"goal":"쓱닷컴에서 바디워시를 추천해 줘","category":"바디워시","page":"results","query":"바디워시","max_price":null,"min_ml":null,"rows":[{"title":"무향 바디워시","price":4000,"ml":500,"state":"candidate","on_screen":true}],"can_scroll":["down"],"history":[{"action":"search","query":"바디워시","rows":[]}],"visits_left":8}
```

```json
{"action":"open","query":null,"max_price":null,"min_ml":null,"rows":[1],"direction":null,"note":"단가를 비교하려고 무향 바디워시의 용량을 확인해요."}
```

요청과 응답 모두 `null`인 값까지 모든 키를 보내며 다른 키는 받지 않습니다.

- `goal`은 사용자의 요청 원문입니다(공백뿐인 값 제외, 1~400자). `category`는 바디워시, 샴푸, 린스, 컨디셔너, 트리트먼트, 핸드워시, 폼클렌징, 바디로션, 핸드크림, 선크림 중 하나입니다.
- 요청의 `query`는 현재 검색어(최대 40자)이며 `start`에서만 `null`입니다. `max_price`와 `min_ml`은 직전 검색에서 정한 가격 상한(원)과 최소 용량(mL 또는 g)입니다. 조건을 벗어난 상품은 받지 않습니다.
- `rows`는 지금까지 찾은 상품을 사이트 순서로 나열합니다. `title`은 상품명(1~200자), `price`는 원, `ml`은 mL 또는 g, `on_screen`은 현재 화면에 보이는지입니다. 쓱닷컴의 단가 비교에서는 1g을 1mL로 계산하지만 `note`에는 상품명에 적힌 단위를 씁니다. 검색 결과에서 읽은 `candidate`는 용량을 모르면 `ml`이 `null`입니다. 상세에서 확인한 `verified`에는 용량이 있어야 합니다.
- 서버는 모델에 행 번호와 100mL 또는 100g당 가격(`won_per_100ml`), 단가 순위(`unit_rank`)를 덧붙입니다. 최저 단가가 1위이며 단가가 같으면 같은 순위입니다. 용량을 모르면 단가와 순위는 `null`입니다.
- `can_scroll`에는 가능한 방향(`down`, `up`)만 중복 없이 넣습니다. `start`와 `approved`에서는 빈 목록입니다. `visits_left`는 상세를 더 열 수 있는 횟수(0~8)입니다.
- `history`는 실행한 행동 최대 24개를 오래된 것부터 보냅니다. 각 항목은 `action`, `query`(검색이 아니면 `null`), `rows`입니다. 순번은 1부터 세며, 기록의 순번은 당시 목록을, 응답의 순번은 이번 요청의 목록만 가리킵니다.

| `page` | 보내는 행 | 고를 수 있는 `action` |
| --- | --- | --- |
| `start` | 없음 | `search`, `stop` |
| `results`, `product` | 0~12개. 상세 화면에서도 전체 목록을 유지 | `search`, `scroll`, `open`, `compare`, `stop` |
| `approved` | 사용자가 승인하고 기기가 다시 확인한 `verified` 1개 | `add`, `stop` |

- 응답에서 쓰지 않는 `query`, `max_price`, `min_ml`, `direction`은 `null`, `rows`는 `[]`입니다. `note`는 지금 할 일과 이유를 해요체 한 문장으로 보여 주는 설명입니다(1~80자, 제어 문자·주소·9자리 이상 연속 숫자 제외). 지시나 승인이 아닙니다.
- `search`의 `query`는 한글, 영문, 숫자, 공백으로 된 2~40자입니다. 공백을 빼면 `category`를 포함해야 합니다. 기기 입력에서 막는 개인정보 패턴도 거절합니다. 모델에는 사용자가 말한 `max_price`와 `min_ml`만 정하도록 지시합니다.
- `scroll`의 `direction`은 `can_scroll` 중 하나입니다. `open`은 `visits_left`가 남았을 때 `candidate` 한 개의 순번을 `rows`로 보냅니다.
- `compare`는 `ml`을 아는 서로 다른 상품 2~3개의 순번을, `add`는 `[1]`을 `rows`로 보냅니다. 검색 결과에 조건을 만족하는 상품이 두 개 이상이면 상세를 열지 않고 `candidate`도 바로 비교하도록 모델에 지시합니다.
- `compare`의 순서가 화면에 보여 줄 순서입니다. 첫 행은 용량을 아는 모든 상품 중 단가가 가장 낮은 상품이어야 합니다. 이후 단가가 낮은 순으로 나열하고 동률이면 순서를 정하지 않습니다. 순서가 틀리면 서버나 앱이 고쳐 쓰지 않고 거절합니다.
- `add`는 사용자의 승인을 대신하지 않습니다. 기기는 사용자가 특정 상품을 승인한 뒤에만 `approved`를 보내고, `add`를 받은 뒤에도 [담기 직전 확인](https://github.com/Hearts-Team/Iris-Client/blob/dev/docs/mobile-use.md#android-쓱닷컴-장바구니)을 통과해야 한 번 누릅니다.
- 요청 형식이 틀리면 422, 모델이 실패하거나 허용되지 않은 행동을 고르면 503입니다. 오류 응답과 로그에 요청 내용을 넣지 않습니다. 인증과 한도 오류는 `mobile-route`와 같습니다.
- 오류, 거절이나 잘못된 응답을 받으면 앱이 같은 관측으로 한 번만 더 묻고, 다시 실패하면 멈춥니다. 앱이 정해진 순서로 대신 고르거나 담지 않습니다. 주문과 결제는 하지 않습니다.

공용 [`browser_use`](#공용-웹-탐색)나 화면 요소를 누르는 [모바일 탐색](mobile-use.md)과는 다른 경로입니다. 비교 없이 한 개 담기와 장바구니 보기는 기기에서 정해진 절차로 실행하며 이 경로를 호출하지 않습니다.


### 실행 미리보기

Runtime은 실행 소유자에게 반환하는 `RunView`에 [세 가지 읽기 전용 데이터](../app/contracts/preview.py)를 포함합니다. 도구 작성자는 `ToolSpec(tool=lookup, needs_approval=False, display_name="일정 조회")`처럼 1~80자의 고정 표시명을 지정합니다. 생략 시 “도구”로 표시합니다. 모델이 만든 문구나 사용자 입력, 인자, 외부 응답을 표시명으로 사용하지 마세요.

| 응답 필드 | 언제 표시하나요? | 읽는 방법 |
|---|---|---|
| `task_preview` | 접수부터 종료까지 | `source`는 요청 출처입니다. 선택된 도구가 없으면 `fields`는 비어 있습니다. 도구가 시작되거나 승인안이 만들어지면 확인한 업무명을 등장 순서대로 한 번씩 표시합니다. |
| `progress_preview` | 실행 중과 사용자 응답 대기 중 | `stage`는 `queued`(내부 순서 대기), `preparing`(준비), `model`(모델 응답 대기), `tool`(도구 실행), `waiting_clarification`(답변 대기), `waiting_approval`(승인 대기), `resuming`(재개)입니다. 병렬 실행 중인 도구는 각각 한 행으로 표시합니다. 종료 후에는 `null`입니다. |
| `clarification.preview` | 필수 정보가 부족할 때 | [추가 질문](#추가-질문)에 답하면 같은 실행을 재개합니다. |
| `approval.preview` | 승인이 필요한 도구에서 제공할 때 | [승인 카드](#공통-승인-카드) 규격을 따릅니다. 사용자 결정은 승인안이 대기 중일 때만 받습니다. |
| `result_preview` | 실행 종료 후 | 종료 전에는 `null`입니다. `status`는 실행 상태, `fields[].outcome`은 도구별 결과입니다. 추가 안내가 있으면 `notice`를 표시하고 최종 답변은 기존 `message`에서 읽습니다. |

**Interaction 연동** · 접수 응답에서 시작해 실행 이벤트를 받으면 `GET /runs/{run_id}`로 최신 상태를 조회합니다. 각 미리보기의 `title`과 `fields`의 `label`, `value`를 순서대로 일반 텍스트로 표시합니다. 조회 응답 전체를 최신 값으로 교체합니다. SSE의 실행 추적과 이벤트 번호는 그대로이며 마지막 `result`에 조회 응답과 같은 데이터가 옵니다. 미리보기는 시작·승인 요청 본문에 넣지 않습니다. 이전 서버나 저장 기록에 표시 정보가 없으면 기존 `status`, `message`와 `approval`을 사용합니다.

Playground 대화 영역에서는 업무 카드 아래에 현재 진행 단계를 표시하고, 실행이 끝나면 같은 자리에 결과 카드를 표시합니다. 모델·도구 이벤트가 연달아 도착하면 조회를 묶습니다. 진행 갱신과 승인 편집 영역을 분리해 같은 승인안을 다시 받아도 입력 중인 초안을 유지합니다.

가상 일정 조회가 끝난 실행의 응답 일부입니다.

```json
{
  "task_preview": {
    "title": "사용자 요청", "source": "user",
    "fields": [{"label": "업무", "value": "가상 일정 조회"}]
  },
  "progress_preview": null,
  "result_preview": {
    "title": "답변 완료", "status": "completed", "notice": null,
    "fields": [{"call_index": 1, "label": "가상 일정 조회", "value": "성공", "outcome": "succeeded"}]
  }
}
```

도구가 처리한 결과는 [도구 실행과 업무 결과](#도구-실행과-업무-결과)를 따릅니다. `completed`만 보고 예약이 확정됐다고 안내하지 마세요. 종료 순서가 달라도 도구별 `call_index` 순으로 반환합니다. 같은 승인안의 외부 작업을 복구하면서 결과를 다시 확인한 경우 실행 추적에는 두 호출을 남기고 결과에는 마지막 확인만 표시합니다. 거절·만료로 실행하지 않은 승인 건은 도구 결과를 만들지 않습니다.

### 실행별 모델 사용량

서버에서 전송 시도별로 대조하려면 [공통 실행 로그](run-logging.md)를 참고하세요. 로그 전용 순번과 키 가명은 공개 응답에 포함되지 않습니다.

호환성을 위해 `summary.bedrock`과 `summary.bedrock_timing` 필드명을 유지합니다. 여기에는 OpenAI와 Bedrock의 상위 Agent, Memory와 브라우저 호출이 포함됩니다. `models[]`에서 OpenAI는 `region="openai"`와 모델 ID로 구분합니다. `summary.model_calls`는 기존처럼 상위 판단만 셉니다.

실행이 끝나면 `GET /api/runs/{run_id}`와 SSE의 최종 `result`에서 `summary.bedrock`을 확인합니다. Playground 실행 요약에도 같은 수치를 표시합니다. 모의 모델이나 이전 버전에서 저장한 승인 대기 기록 등 집계가 없는 경우 이 필드는 생략되거나 `null`입니다.

Playground의 각 답변 아래에는 그 실행의 모델 ID, 입력·출력 토큰 합계, 실행 시간(`summary.duration_ms`)과 캐시 적용 예상 비용(USD), 캐시 절감액이 표시됩니다. 쓰기 비용이 읽기 할인보다 크면 차액을 추가 비용으로 표시합니다. 실행 요약에서 **모델별 예상 비용**을 펼치면 캐시 토큰 수와 일반 단가로 계산한 금액을 비교할 수 있습니다. 여러 모델을 쓰면 각 ID를 한 번씩 표시하고, 모델별 실제 입력·출력 토큰 수에 각각의 단가를 곱해 합산합니다. Mock과 모델 호출을 생략한 실행은 `$0.00`, 단가나 사용량이 누락된 실행은 `미확인`으로 표시합니다. 다음 질문을 보내면 실행 추적 패널만 갱신되고 이전 답변의 수치는 같은 대화에 남습니다. 새 대화를 시작하거나 페이지를 새로고침하면 이미 화면에 표시한 최종 답변과 수치는 지워집니다.

| 필드 | 집계 기준 |
| --- | --- |
| `agent_calls`, `browser_calls`, `memory_calls` | 상위 모델, 브라우저 내부 판단, 기억 선택·추출의 단계별 첫 전송 횟수입니다. 모바일 화면 판단의 첫 전송도 `agent_calls`에 포함됩니다. 독립적인 메일 판단의 첫 전송은 해당 배치의 `agent_calls`에 포함됩니다. [메일과 알림의 단일 전송](development.md#모델-장애-후-메일-처리)에서 미송신 보류는 집계하지 않습니다. 음성 최종 답변 스트림은 한 번으로 셉니다. |
| `retries` | 같은 단계에서 다시 전송한 횟수입니다. 대기 중 취소되거나 대기 한도를 초과하면 전송 횟수에 포함하지 않습니다. |
| `total_requests` | 첫 전송 세 항목과 재시도 횟수의 합입니다. 상위 판단 2회와 브라우저 판단 1회는 합계 3건입니다. [미리보기](development.md#브라우저-실행과-진단)도 같은 판단을 별도 전송으로 더하지 않습니다. |
| `input_tokens`, `output_tokens` | 전체 역할의 사용량 합계입니다. 사용량 누락, 429 또는 결제 한도 오류가 있으면 조각의 임시 사용량을 제외하고 전체 토큰과 비용을 미확인으로 둡니다. |
| `models[]` | 리전과 모델 ID별로 재시도를 포함한 `requests`, 입출력 토큰, `estimated_cost_usd`를 제공합니다. 여러 역할이 같은 모델을 쓰면 한 행으로 합칩니다. |
| `roles[]` | 역할·리전·모델별로 `models[]`와 같은 수치에 `role`, `retries`를 추가합니다. 같은 전송을 다른 기준으로 나눈 값이므로 두 배열을 더하지 않습니다. 실행 안에서 모바일 조작 판단의 요청 수와 비용은 `mobile_plan` 행에서 확인합니다. 역할이 없는 과거 실행은 생략합니다. |
| `cache_read_tokens`, `cache_write_tokens` | 입력 토큰 중 캐시에서 읽은 수와 캐시에 쓴 수입니다. 전체, 모델별, 역할별로 제공합니다. 수량을 모르면 생략합니다. |
| `estimated_cost_usd` | 캐시 단가를 적용한 예상 비용입니다. 단가나 사용량이 불확실한 호출이 있으면 해당 모델·역할의 비용과 전체 비용은 `null`입니다. |
| `standard_cost_usd` | 캐시 사용 시 같은 입력을 전부 일반 단가로 계산한 비교 금액입니다. 과거 기록에 캐시 여부만 남아 있다면 이 금액만 표시합니다. |
| `cache_savings_usd` | 일반 단가 환산액에서 캐시 적용 예상 비용을 뺀 값입니다. 양수는 절감액, 음수는 추가 비용입니다. 캐시를 쓰지 않으면 0, 계산할 수 없으면 생략합니다. |

#### 캐시 적용 비용 계산

LangChain이 반환하는 `input_tokens`에는 캐시 토큰이 포함됩니다. 전송마다 `input_token_details.cache_read`와 `cache_creation`을 입력에서 빼고 나머지에 일반 입력 단가를 적용합니다. 여기에 읽기·쓰기·출력 비용을 각각 한 번씩 더합니다. 전송별 나노달러 단위 금액을 로그와 예산 정산에도 사용합니다.

표준 추론 단가는 100만 토큰당 USD입니다. [가격 설정](../app/core/pricing.py)은 아래 단가를 사용합니다.

| 모델 | 일반 입력 | 캐시 읽기 | 캐시 쓰기 | 출력 |
| --- | ---: | ---: | ---: | ---: |
| [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) | 0.10 | 0.01 | 0.125 | 0.50 |
| [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) | 1 | 0.05 | 1.25 | 5 |
| Global Ergo 1.0 | 1 | 0.03 | 1.25 | 3 |
| Global Nova 2 Lite | 0.36 | 0.09 | 0 | 2.96 |
| APAC Nova Lite | 0.071 | 0.01775 | 미확인 | 0.284 |

- 예를 들어 Terra 입력 1,708개 중 읽기 1,024개·쓰기 100개, 출력 78개라면 일반 입력은 584개입니다. 일반 단가로는 $0.002098, 캐시 적용 시 $0.0011502로 $0.0009478을 절감합니다.
- OpenAI는 Gateway의 [기본 30분 보관](https://developers.openai.com/api/docs/guides/prompt-caching)을 기준으로 합니다. 현재 LangChain은 쓰기 합계만 전달하므로 12시간 보관이나 혼합 보관을 도입할 때는 보관 시간별 집계가 필요합니다. 한 요청의 입력이 272,000개를 넘으면 그 요청의 입력·캐시 단가는 2배, 출력 단가는 1.5배입니다.
- Bedrock은 [서울 리전 공개 가격표](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/20261223182958/ap-northeast-2/index.json)의 표준 단가를 사용합니다. [Nova 암시적 캐시](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html)는 응답에 읽기로 보고되지 않으므로 임의로 할인하지 않습니다. APAC Nova Lite에서 쓰기가 보고되면 적용 단가가 미확인이므로 정산을 보류합니다.
- 공급자별 별도 계약 할인, 크레딧, 세금, 음성 합성 등 외부 서비스 비용은 제외합니다. 실제 청구액은 공급자 내역에서 확인하세요.

### API 키별 사용량 조회

[개인·관리자 조회 방법](developer-api.md#api-키별-모델-사용량) · [저장 설정](development.md#키별-사용량-저장)

- `start_date`부터 `end_date`까지 양 끝 날짜를 포함합니다. [Gateway가 전송 시작을 확인한 한국 날짜](development.md#예약과-전송-시작)로 집계합니다. 자정 전에 예약만 하고 다음 날 전송하면 다음 날에, 자정 전에 전송하고 다음 날 응답을 받으면 전날에 반영합니다. `persistent`는 재시작 후에도 저장 파일을 사용하는지 나타냅니다.
- `total`은 전체, `models[]`는 리전·모델별, 팀 응답의 `keys[].usage`는 발급 키별 집계입니다. 각 항목은 같은 전송을 다른 기준으로 합산한 값입니다.
- 웹 `/config`의 `team_usage`는 지정된 로그인 키의 팀 조회 권한입니다. 키 관리 권한인 `developer_keys`와 별개입니다.
  [팀 사용량 읽기](developer-api.md#팀-사용량-읽기)에서 `keys[].id`는 표시용 앞 8자입니다. Basic 관리자의 기존 응답은 발급 UUID 전체를 유지합니다.
- `requests`는 Gateway가 집계한 전송 시도 횟수이며 `retries`를 포함합니다. 업체 접수를 확인하지 못한 시도도 포함하며 429는 전송 1건과 사용량 미확인 1건으로 셉니다. 정상 종료한 스트림은 마지막 사용량을 한 번 반영합니다. 승인·추가 질문 후 재개해도 처음 실행을 만든 키로 집계합니다.
- 내부 시작을 확정한 뒤 자정이 지나거나 한도가 부족해 SDK의 마지막 검사에서 차단되면 요청·재시도 횟수와 사용량을 더하지 않습니다. 결과 재조회, 전송 전 보류, Mock, 모델을 생략한 도구 실행도 제외합니다.
- `input_tokens`, `output_tokens`, `total_tokens`는 확인된 수량의 합계입니다. `missing_usage_requests`는 누락된 전송 수입니다. 캐시 읽기·쓰기 토큰은 입력에 포함됩니다.
- `known_cost_usd`는 확인된 비용 합계, `unpriced_requests`는 비용 미확인 전송 수입니다. 비용 미확인 건이 있으면 `estimated_cost_usd`와 `cache_savings_usd`는 `null`입니다. [사후 정산](development.md#미결-비용-정산)으로 비용을 확인해도 토큰 누락 건수는 그대로이며, 토큰이나 캐시 내역을 모르면 `cache_savings_usd`는 계속 `null`입니다. [전송별 예상 비용](#캐시-적용-비용-계산)은 실제 청구액과 차이가 날 수 있습니다.
- 키 없는 관리자·로컬 실행, 독립 배치와 Gateway를 통과하지 않는 임베딩·전화·음성 합성·외부 도구 비용은 제외합니다.

### Iris 관리자 대시보드

`https://admin.heyiris.xyz/`에서 [Cloudflare Access와 서버의 이메일 검증](dashboard-access.md)을 통과한 관리자만 사용합니다. 전용 Nginx가 API 경로의 `/admin`을 떼고 전달합니다. [집계와 검토 규격](dashboard-records.md) · [CloudWatch 범위와 설정](dashboard-aws.md)

| 외부 경로 | 제공 기능 |
| --- | --- |
| `GET /admin/runs/dashboard` | 동의한 실행을 기간과 조건별로 집계합니다. 요청 본문 없이 단계, 경로, 상태, 검토, 분석 기준별 통계와 실행 ID 목록을 반환합니다. |
| `POST /admin/runs/records/search` | 기존 `GET /admin/runs/records`의 조건을 JSON 본문으로 받아 조회합니다. 검색어를 URL에 넣지 않습니다. |
| `GET /admin/runs/records/{run_id}` | 열람 이력을 남기고 저장된 순서대로 해당 실행의 이벤트를 반환합니다. |
| `GET /admin/runs/dashboard/inspect` | 테스트용 원문 보기 설정 `enabled`와 현재 운영자의 변경 권한 `can_manage`를 반환합니다. |
| `POST /admin/runs/dashboard/inspect` | 지정 소유자만 `{"enabled":false}` 또는 `{"enabled":true}`로 표시 여부를 변경합니다. 반환값은 조회와 같습니다. 기존 동의 기록과 수집 설정은 변경하지 않습니다. |
| `GET /admin/runs/records/{run_id}?inspect=true` | 위 설정이 켜져 있을 때 동의한 실행의 기록을 조회하고 열람 이력을 남깁니다. 꺼져 있거나 권한이 없으면 403, 기록이 없으면 404입니다. |
| `POST /admin/runs/records/{run_id}/review` | 구조화된 검토를 메모로 추가합니다. 성공 시 204, 기록이 없거나 만료되었으면 404입니다. 자유 메모는 기존 `/note` 경로를 사용합니다. |
| `GET /admin/runs/metrics` | 서버 전체의 익명 통계와 단계별 지연 시간입니다. 상세 실행 필터가 적용되지 않습니다. |
| `GET /admin/runs/dashboard/usage` | 모델 사용량, 비용과 설정된 예산을 반환합니다. 키별 집계에 ID와 이름을 포함하지 않습니다. |
| `GET /admin/developer/answer-reports` | 최근 30일 이내 미처리 신고를 50건까지 조회합니다. |
| `GET /admin/runs/dashboard/aws` | 서버가 허용한 리소스 지표와 진단 이벤트 표본을 분리해 반환합니다. 설정이 꺼졌거나 권한이 없을 때는 상태를 표시합니다. |

### 기능별 병목 조회

`GET /runs/metrics?days=7`은 팀 전체 실행을 단계별로 합산한 결과입니다. [읽는 방법과 계산 기준](team-metrics.md)

- `priorities[]`는 먼저 볼 단계 최대 5개, `changes[]`는 달라진 점, `steps[]`는 자체 시간이 큰 순서의 단계별 합계입니다.
- `suspects[]`는 달라진 시점에 배포한 PR입니다. 원인으로 확정한 값이 아닙니다. `previous`는 그 직전 배포이며, 둘 사이에 머지된 PR도 확인 대상입니다. `outside`가 참이면 배포 없이 달라졌을 수도 있습니다.
- `null`은 0이 아니라 확인하지 못한 값입니다. `unfinished`, `untimed`, `missing_usage`, `missing_cost`는 합계에서 확인하지 못한 건수입니다.
- `days`는 1~90일이며 다른 매개변수는 422, 저장소를 읽지 못하면 503입니다.

### 일일 예산 안내

[일일 한도](development.md#비용-상한)를 설정한 범위에만 `daily_budget`이 표시됩니다. 조회 기간과 관계없이 한국 시간 오늘 기준입니다. 개인 조회는 인증한 키의 소유자, 관리자 조회는 최상위에 서버 전체와 `keys[].daily_budget`에 해당 키 소유자의 예산을 반환합니다. 같은 소유자의 키는 사용액이 같으므로 더하지 않습니다. 팀 사용량 조회 전용 웹 세션의 팀 응답에는 예산이 없습니다. 서버 예산은 키 없는 실행까지 포함해 키별 사용량 합계와 다를 수 있습니다.

- [관리자 팀 조회](developer-api.md#basic-관리자)의 `background_daily_budget`은 같은 시점에 읽은 백그라운드 예산입니다. 서버 한도만 설정하면 백그라운드 한도는 0이고, 두 한도를 모두 설정하지 않으면 이 필드를 생략합니다. 백그라운드 잔액은 자체 한도를 기준으로 계산하며 서버 잔액이 더 적으면 그만큼만 사용할 수 있습니다. 별도 백그라운드 경고는 실행 응답이나 SSE에 추가하지 않습니다.
- `limit_usd`는 한도, `spent_usd`는 정산한 예상 비용, `reserved_usd`는 진행 중이거나 정산할 수 없는 예약액입니다. `remaining_usd`는 한도에서 정산액과 예약액을 뺀 금액이며 최소 0입니다.
- `status`는 정산액 기준 80% 미만이면 `ok`, 80% 이상이면 `warning`, 100% 이상이거나 한도가 0이면 `exhausted`입니다. 저장소를 읽지 못하면 조회는 503을 반환합니다.
- 실행 조회와 SSE의 최종 `summary.budget_alerts[]`는 해당 실행에서 발생한 안내가 있을 때만 포함됩니다. `scope`는 개인 한도이면 `user`, 서버 한도이면 `server`입니다. 키 DB 없이 키별로만 계산하는 환경에서는 `key`입니다. `status`는 `warning`, `exhausted`, 또는 다음 호출의 예약액이 잔액보다 큰 `insufficient`입니다. 금액과 키·계정 ID는 보내지 않습니다. 예산에 도달한 응답은 유지합니다. 상위 모델의 다음 호출을 차단하면 `summary.failure_code`는 `BUDGET_EXCEEDED`입니다.

### 실행별 모델 대기와 응답 시간

조회 API와 SSE의 최종 `result`에 있는 `summary.bedrock_timing`은 상위 Agent, Memory와 브라우저가 각 전송 시도에서 기다린 시간을 밀리초로 합산합니다. Playground의 실행 요약에서도 볼 수 있습니다.

| 필드 | 측정 구간 |
| --- | --- |
| `shared_wait_ms` | 같은 모델의 429 공용 대기 때문에 전송하지 못한 시간입니다. |
| `retry_wait_ms` | 별도 재시도 대기 중 공용 대기와 겹치지 않은 시간입니다. 요청 제한만으로는 발생하지 않습니다. |
| `queue_wait_ms` | 두 대기와 겹치지 않는 소유자 확인 및 [모델 호출 순서](development.md#모델-호출-제한), 시작 간격, 동시 호출 자리 대기 시간입니다. |
| `sdk_response_ms` | 앱에서 모델 호출과 스트림 읽기를 기다린 시간입니다. 거절된 시도, SDK 처리 및 네트워크 시간이 들어가며 스트림 조각 사이의 소비자 처리 시간은 제외합니다. |

공용 대기와 개별 대기가 겹치면 공용에 한 번만 기록합니다. 대기 취소나 한도 초과 시에는 실제 기다린 시간만 집계합니다. 첫 전송 전에 만료되면 `bedrock`은 비어 있어도 `bedrock_timing`에서 대기를 확인할 수 있습니다. 모의 실행과 시간 기록이 없는 구버전 체크포인트를 복원한 실행에서는 시간 필드를 생략하거나 `null`로 둡니다.

SDK 응답 시간으로 제공자 내부의 추론 시간만 분리할 수는 없습니다. 병렬 호출은 각각 합산하고 도구 실행과 승인 대기는 제외하므로 네 항목의 합은 사용자가 답변을 받기까지 걸린 시간과 다를 수 있습니다.

### iOS와 Android 캐릭터 실시간 음성 대화

공용 앱은 `POST /api/runs/live-voice`로 연결합니다. 첫 대화와 같은 계정 인증, 플랫폼, `HEARTS_MATCH_OPENAI_API_KEY`, `HEARTS_MATCH_USER_ID`와 PostgreSQL을 사용합니다. `X-Iris-AI-Consent` 헤더와 계정의 현재 외부 AI 동의가 필요합니다(누락 또는 미동의 시 428). 첫 대화 진행 여부와 기억 설정에는 영향받지 않습니다.

- 요청은 `request_id`(새 UUID), `consent`(불리언 `true`), `sdp`(오디오 한 채널만 제안), `voice`를 담은 최대 64 KiB의 JSON입니다. 앱은 선택한 얼굴에 맞춰 `haetsal` 또는 `hanul`을 보냅니다.
- 첫 대화와 확대 대화 모두 [서버의 음성 표](../app/runtime/live_voice.py)에서 두 앱 이름을 [GPT-Live API의 한국어 음성](https://developers.openai.com/api/docs/guides/live-conversations) `noeul`과 `sandeul`로 각각 변환합니다. ChatGPT 앱과 음색이 같은지는 확인되지 않았습니다.
- 한 사용자당 동시에 한 연결만 허용합니다. 한국 시간 하루 30분, 세션당 최소 15초입니다. 요청 ID는 24시간 중복을 막습니다. 연결 답을 보내기 전에 끊기거나 실패하면 준비 시간 15초만 쓴 것으로 정산합니다. 연결 답을 보낸 뒤 종료 사용량을 확인할 수 없으면 다음 날까지 새 연결을 막습니다. 자동으로 재전송하지 않습니다.
- 첫 대화의 타이머, 기억 확인, 일반 채팅 실행과 독립된 대화입니다. 응답과 종료 규격은 아래 로컬 QA와 같습니다.

### Android QA 실시간 음성 대화

[로컬 시험 서버](../tools/phone_lab/README.md#실시간-음성-대화)의 `--live-voice`에서만 `POST /api/live-voice`를 엽니다. `X-API-Key`로 인증합니다. 기존 `POST /api/runs`의 `voice` 옵션과 달리 Agent 실행을 만들지 않습니다. iPhone과 웹, 공용 API는 이 경로를 사용하지 않습니다.

- 요청은 `request_id`(새 UUID), `consent`(불리언 `true`), `sdp`(영상이 없는 WebRTC 음성 제안), 선택 필드 `voice`(첫 대화와 같은 값)를 담은 JSON입니다. `Content-Length`가 필요하며 최대 64 KiB입니다. 같은 요청을 재전송하지 마세요.
- `200`은 스트림을 열었다는 뜻입니다. 응답은 `application/x-ndjson`입니다. `answer`의 `sdp`를 적용하고 `ready`를 기다립니다. 연결 실패 시 `answer` 전에 `end`가 올 수 있습니다. 앱은 WebRTC 원격 음성을 직접 재생합니다.
- `user.text`는 사용자 자막 조각입니다. `assistant`의 `text`는 Iris의 자막 조각입니다. 자막은 재생과 독립적이며 스트림에 음성이나 재생 허가를 보내지 않습니다. `ping`은 연결 유지용입니다.
- 서버는 `client delegation`마다 같은 세션의 별도 연결로 해당 작업을 실행하지 않았다고 GPT-Live에 알립니다. 앞서 한 말과 다르면 스스로 정정하도록 지시합니다. 위임은 실행을 승인하거나 시작하지 않습니다.
- `end.reason`은 `stop`(그만), `budget`(시간 소진), `closed`(연결 종료), `error`(오류) 중 하나입니다. 기기에서 대화를 끝내거나 양쪽이 30초 동안 조용하면 앱이 스트림과 마이크를 닫습니다. 스트림이 끊기면 재접속하지 않습니다.
- `401`은 앱 인증 실패, `403`은 동의나 접근 권한 누락, `409`는 중복 요청 또는 이전 세션 미정산, `429`는 남은 시간 부족입니다. `503`이면 사용 시간을 확인하지 못한 상태입니다.

### 음성 출력

기기에서 음성 인식을 끝내고 `POST /api/runs` 또는 `POST /runs`에 텍스트를 보냅니다.

```json
{"message":"화요일 일정 알려 줘","voice":true,"voice_character":"man"}
```

`voice`는 JSON 불리언입니다. 생략하거나 `false`로 보내면 기존 실행 이벤트와 `result`만 받고 음성을 합성하지 않습니다.
`true`이면 최종 답변의 첫 문장이 완성되는 대로 자막을 보내고 합성을 시작합니다.
이후에는 짧은 문장을 최대 3개, 공백 포함 100자까지 한 번에 합성합니다. 목록 번호는 항목과 함께 읽고, 긴 문장은 단독으로 보냅니다.
다음 문장을 기다리는 시간은 묶음마다 최대 0.35초입니다. 답변 생성이 끝나면 기다리지 않고 남은 문장을 보냅니다.
앱은 전체화면 대화에 표시된 캐릭터를 `voice_character`에 담습니다. `woman`과 `man`만 허용하며, 생략하면 기본 캐릭터인 `woman`을 사용합니다.
서버가 캐릭터별 Voice ID를 선택하며 모든 문장에 [Eleven v4](https://elevenlabs.io/docs/eleven-api/guides/how-to/text-to-speech/streaming)의 `eleven_v4`를 지정합니다. 요청에 `voice_id`나 `model_id`를 직접 넣으면 422를 반환합니다.
OpenAI와 Bedrock은 도구 판단과 최종 답변 생성을 분리하므로 모델 호출이 1회 늘며 기존 호출 한도에 포함됩니다. [자동 선택에서 서버가 바로 답하는 음성 요청](development.md#자동-선택)은 예외입니다. `summary.model_calls`가 0이어도 자막과 음성 이벤트를 받고 음성 합성 비용이 발생할 수 있습니다. 음성용 최종 답변의 출력 한도는 4,096토큰이며 도구 판단과 일반 채팅은 1,024토큰입니다.
ElevenLabs에 보내는 텍스트는 최종 답변의 문장으로 한정합니다. `mode: "mock"`은 외부 호출 없이 문장 이벤트만 추가합니다.

음성 출력 이벤트의 `data`는 모두 `run_id`와 1부터 시작하는 `sentence_id`를 담은 JSON입니다. 한 묶음의 자막과 음성은 같은 `sentence_id`를 사용합니다.

| SSE 이벤트 | 추가 필드와 처리 |
| --- | --- |
| `sentence` | `text`는 한 묶음의 자막입니다. 줄바꿈도 경계로 사용하며 정상 종료 시 문장부호가 없는 마지막 부분도 보냅니다. |
| `audio` | `audio`를 Base64 디코딩해 도착 순서대로 재생합니다. `format`은 `pcm_s16le`, `sample_rate`는 `16000`입니다. 헤더 없는 모노 PCM이며 한 묶음에 여러 조각이 올 수 있습니다. |
| `audio_end` | 해당 묶음의 음성 전송이 끝났습니다. 다음 자막은 먼저 도착할 수 있습니다. |
| `audio_error` | 합성 실패나 한도 초과로 해당 묶음부터 음성 전송을 중단합니다. 텍스트와 최종 결과는 계속 보냅니다. |

- 키가 없거나 합성이 실패하면 `audio_error` 이후 텍스트 답변만 계속합니다. 다른 모델로 전환하지 않습니다. 합성 요청당 최대 3,000자, 한 실행에 최대 32회, PCM 4 MiB까지 지원합니다.
- 재접속 시 마지막으로 처리한 SSE `id`를 보냅니다. `AgentEvent.sequence`는 실행 추적만 세므로 검색, 음성 출력이나 승인 요청이 있으면 `id`와 달라질 수 있습니다. 재전송할 때 다시 합성하지 않습니다.
- 정상 종료 시 마지막 `result`에는 전체 답변이 들어 있습니다. 이미 재생한 문장을 다시 읽지 마세요. 실행을 취소하면 남은 합성도 중단합니다. 이미 보낸 모델 및 ElevenLabs 요청에는 비용이 발생할 수 있습니다.
- 대화 모델이 출력 한도에 도달하면 완성된 문장까지 재생하고 `completed`로 마칩니다. 미완성 부분은 버리고 `result.message`에만 길이 제한 안내를 덧붙입니다. 완성된 문장이 없으면 `failed`로 마칩니다.

### 공공데이터 조회

[공공 API 도구](public-api-catalog.md)는 활용 승인을 받고 서버가 허용한 서비스 중에서 선택합니다. 페이지를 지원하는 조회는 선택 인자 `page`로 한 페이지씩 요청합니다.

### 주변 장소 찾기

서버에 `KAKAO_REST_API_KEY`가 있으면 `GET /config`의 `location_requests`가 true이고 `tools`에 `find_nearby_places`, `show_on_map`, `show_current_location`이 있습니다. 모델은 정해진 낱말이 아니라 사용자가 갈 곳을 고르거나 위치를 알아야 하는 상황인지를 보고 도구를 고릅니다. `find_nearby_places`는 거리순으로 이름, 주소, 직선거리와 카카오맵 링크를 찾습니다. 1km 안에 없으면 3km, 10km로 넓혀 찾고, 사용자가 거리를 말했으면 그 안에서만 찾습니다. `show_on_map`은 이름을 아는 장소를 지도에 보여 주며 기기 위치를 요청하지 않습니다. 이름이 같은 다른 곳이 있으면 그 주소를, 일부만 조회하지 못했으면 그 이름을 모델에 알립니다. 평점과 영업시간은 없습니다. `show_current_location`은 사용자가 지금 있는 곳을 보여 줍니다. 주소나 동네 이름은 찾지 않습니다. 규격은 [LocationRequest, LocationReply와 NearbyMap](../app/contracts/location.py)입니다.

1. 사용자가 앱에서 현재 위치 사용을 허용했으면 `POST /runs`에 `"location": true`를 넣습니다. 좌표는 넣지 않습니다. `location_requests`가 없는 서버는 이 필드를 422로 거절하므로 먼저 확인합니다.
   지도를 그릴 수 있는 앱은 `"can_show_map": true`도 함께 넣습니다. 이 값이 없으면 `show_on_map`, `show_current_location`과 `nearby_map` 없이 장소의 이름, 주소와 링크로 답합니다. iOS와 웹은 아직 보내지 않습니다.
2. 사용자가 “강남역 근처 카페”처럼 장소를 말하면 기기 위치를 요청하지 않습니다. 장소가 없거나 사용자의 현재 위치를 보여 줄 때 위치 사용을 허용했으면 SSE로 `location_request`를 보내고 실행 조회에도 같은 `request_id`와 `expires_at`을 표시합니다. 실행 상태는 `running`입니다.
3. 앱은 20초 안에 `POST /runs/{run_id}/location`으로 답합니다. 거부했거나 읽지 못했으면 `request_id`만 보냅니다.
4. 완료된 실행의 결과에 `nearby_map`이 있으면 앱이 지도를 그립니다. 답변에 이름이 나온 장소를 가까운 순서로 최대 5곳 보냅니다. 이름이 하나도 없으면 가까운 5곳입니다. `show_on_map`으로 고른 장소는 모두 보내고 `distance_m`은 null입니다. `show_on_map`을 다시 부르면 나중에 고른 장소만 보냅니다. `places`가 빈 배열이면 앱은 이번 실행에서 자기가 보낸 위치만 그립니다. 보낸 위치가 없으면 지도를 그리지 않습니다.

```json
{"request_id":"4b8d3c1e-6a53-4a0e-9b0c-2f6f1f3f7a10","latitude":37.123456,"longitude":127.654321}
```

```json
{"nearby_map":{"center":null,"places":[{"name":"가상 카페","latitude":37.124,"longitude":127.654,"address":"가상시 가상로 1","distance_m":60,"url":"https://place.map.kakao.com/1"}]}}
```

```json
{"nearby_map":{"center":null,"places":[]}}
```

- 주변을 찾을 때 위치를 받지 못하거나 허용하지 않은 기기이면 모델이 [추가 질문](#추가-질문)으로 지역을 묻습니다. 현재 위치를 보여 달라는 요청이면 앱의 **개인정보 → 현재 위치** 설정을 안내합니다.
- 한 번에 여러 곳을 찾거나 현재 위치를 함께 보여 줘도 위치는 한 번만 요청합니다. 추가 질문에 답해 재개했거나 서버가 재시작했으면 다시 요청할 수 있습니다.
- 이미 받았거나 만료된 요청은 409, 형식 오류는 422입니다. 다시 받은 과거 이벤트에 답해도 409이며 실행에는 영향이 없습니다.
- `center`는 사용자가 말한 기준 장소입니다. 현재 위치로 찾았으면 null이며 앱이 자기가 보낸 위치를 표시합니다. 서버는 받은 위치를 돌려주지 않습니다.
- `url`은 카카오맵 장소 페이지입니다. 리뷰, 사진, 길찾기는 이 링크로 엽니다.
- 지도를 그리는 앱에는 답변에 주소, 링크, 전화번호를 쓰지 않고 장소 이름만 짧게 말하도록 지시합니다. 사용자가 물으면 답합니다. 지도를 그리지 못하는 앱에는 이름, 거리, 주소와 링크로 답합니다.
- `nearby_map`은 서버 메모리에만 있습니다. 서버가 재시작하면 글 답변만 남습니다.
- 현재 위치 좌표는 저장하지 않습니다. 카카오에는 약 100m로 줄여 보내고 거리는 서버가 원래 좌표로 계산합니다. [외부 전송 범위](privacy.md#외부로-보내는-정보)

### 택배 배송 조회

서버에 `SWEETTRACKER_API_KEY`가 있으면 `GET /config`의 `parcel_tracking`이 true입니다. 앱은 이 값이 true일 때만 택배를 보여 줍니다. 번호로 택배사를 알아내지 않으므로 앱이 사용자에게 택배사를 물어 `POST /api/parcels/lookup`으로 함께 보냅니다.

```json
{"carrier": "04", "number": "000000000000"}
```

`carrier`는 [스마트택배 택배사 코드](https://info.sweettracker.co.kr/apidoc/)이며 앱이 쓰는 이름 `epost`(01), `cj`(04), `hanjin`(05), `logen`(06), `lotte`(08)도 받습니다. 번호의 공백과 하이픈은 서버가 지웁니다. 번호는 주소에 남지 않도록 본문으로만 받습니다.

```json
{
  "level": 5,
  "item": "가상 책",
  "estimate": "14~16시",
  "scans": [{"at": "2027-01-02T04:12:00Z", "status": "배송출발", "place": "가상지점"}]
}
```

`level`은 1 준비, 2 집화, 3 배송 중, 4 지점 도착, 5 배송 출발, 6 배송 완료입니다. `item`과 `estimate`는 없으면 null입니다. `at`은 UTC입니다.

| 응답 | 뜻 |
| --- | --- |
| 404 | 택배사에 아직 기록이 없거나 택배사를 잘못 골랐음 |
| 422 | 택배사나 번호의 형식 오류 |
| 428 | 외부 AI 전송 동의를 하지 않았거나 철회함. `/api`의 다른 요청과 같은 검사 |
| 429 | 한 사람의 한도 초과. 10분에 60번, 새 번호는 24시간에 10개. 서버를 다시 시작하면 새로 셈 |
| 503 | 키가 없거나 지금 확인할 수 없음 |

스마트택배 무료 등급은 한 달에 송장 100개, 같은 번호는 하루 10번까지 조회합니다. [서버](../app/integration/parcels.py)는 번호마다 마지막 결과와 그날의 조회 횟수를 저장해 모든 사용자와 기기가 함께 씁니다.

- 같은 번호는 2시간 30분마다 한 번만 새로 조회합니다. 그 사이에는 저장한 결과로 답하므로 앱의 표시가 그만큼 늦을 수 있습니다. 없는 번호도 같은 간격으로 확인합니다.
- 조회에 실패하면 15분 뒤에 다시 시도합니다. 실패도 횟수에 넣고 한국 시간 하루 10번에서 멈춥니다. 전에 받은 결과가 있으면 그 결과로 답합니다.
- 배송이 끝난 결과는 저장한 30일 동안 다시 조회하지 않습니다.
- 키가 잘못됐거나 한 달 한도를 다 쓰면 모든 번호의 새 조회를 1시간 멈추고 로그에 `PARCEL_LOOKUP_PAUSED key` 또는 `quota`만 남깁니다.

스마트택배는 키가 주소에 드러나는 GET 방식의 종료를 예고했으므로 POST 본문으로 조회합니다. 기사 이름, 전화번호와 비고는 응답에 있어도 읽지 않습니다. [저장과 전송 범위](privacy.md#외부로-보내는-정보)

### 공용 웹 탐색

- `GET /config`의 `tools`에 `web_search`가 있으면 대화 모델이 공개 검색어를 `web_search(query)`로 조회할 수 있습니다. 모델은 주제, 지역, 시점 등 필요한 조건을 짧은 핵심어로 정리합니다. 서버는 검색어와 검색 옵션만 보냅니다. 기본 제공자는 Tavily Advanced입니다. Tavily 호출이 실패하고 Exa 키가 있으면 같은 검색어로 Exa Auto를 한 번 호출합니다. 정상 응답이 0건이거나 요청을 취소하면 재시도하지 않습니다. Tavily에는 한글이 포함된 검색어에 한해 한국어 결과를 우선하도록 요청하며 자체 답변 생성은 끕니다. 텍스트 채팅에서 모델은 최대 8건의 번호, 제목, 도메인, 발췌(결과당 최대 1,200자)와 날짜를 받습니다. 전체 HTTPS 주소는 서버가 보관하고 음성 검색에서는 기존처럼 모델에도 전달합니다. 브라우저가 꺼져 있어도 동작합니다.
- 한 실행에서 공개 검색을 한 번 마치면 추가 질문이나 승인 뒤 같은 실행을 재개해도 첫 결과와 출처 번호를 유지합니다. 서버를 재시작해 저장한 결과를 복원할 때도 같습니다. 빈 결과와 조회 실패도 한 번으로 셉니다. 검색어 검사를 통과하지 못했거나 검색 전에 질문했다면 답을 받은 뒤 검색할 수 있습니다. 응답을 받기 전에 서버가 중단되면 같은 검색어로 이어 갑니다.
- 공개 검색어 검사를 통과하면 첫 요청 직전과 최종 결과를 받은 뒤에 실행 소유자에게 `search` SSE 이벤트를 보냅니다. Exa 재시도 중에는 `searching`을 유지합니다. 검색어가 거부되거나 호출 한도를 넘긴 경우에는 보내지 않습니다. `AgentEvent`에는 검색어나 출처를 기록하지 않습니다.

```text
event: search
data: {"run_id":"…","search":{"query":"서울 날씨","sources":[],"status":"searching","acknowledgement":"찾아볼게요"}}

event: search
data: {"run_id":"…","search":{"query":"서울 날씨","sources":[{"title":"예보","url":"https://example.org/weather"}],"status":"ready","acknowledgement":"찾아볼게요"}}
```

- 텍스트 요청에서는 첫 `search` 이벤트부터 `search.acknowledgement`에 “찾아볼게요”를 담습니다. 재접속에 대비해 이후 이벤트와 조회 응답에도 같은 문구를 유지합니다. 앱은 실행당 한 번만 표시합니다. 음성 요청에서는 `null`입니다.
- 서버는 안내 문구를 위해 모델을 추가로 호출하거나 최종 답변을 지연하지 않습니다. iOS는 텍스트 검색 안내를 표시하고 최소 5초가 지난 뒤 최종 답변을 표시합니다.
- `search.status`는 요청 중 `searching`, 사용 가능한 출처가 있으면 `ready`, 없으면 `empty`, 검색 요청 실패 시 `failed`입니다. `ready`일 때만 `sources`에 제목과 HTTPS 주소가 담깁니다. 발췌와 날짜, 오류 본문은 보내지 않습니다.
- `GET /runs/{run_id}`와 SSE의 마지막 `result`에는 최신 `search` 값이 들어갑니다. 검색하지 않았거나 검색 도중 취소했다면 `null`입니다. 앱은 `ready`를 받은 뒤에도 최종 답변을 기다리고, 실행이 종료되면 검색 화면의 진행 표시를 멈춥니다.

텍스트 검색이 완료되면 조회와 SSE의 마지막 `result`에서 다음 필드를 사용합니다.

```json
{"message":"오후에는 우산을 챙기세요.","sources":[{"title":"예보","url":"https://example.org/weather"}],"preview_url":"https://example.org/weather"}
```

- `search.sources`는 검색 후보 전체이고, 최상위 `sources`는 답변에 사용한 출처만 담습니다. `preview_url`은 선택한 출처 중 모니터에서 열 주소입니다. 출처가 없으면 각각 `[]`, `null`입니다. 일반 대화와 음성은 두 필드를 사용하지 않습니다.
- Playground는 검색 중에 진행 문구를 표시합니다. 최종 답변 아래에는 최상위 `sources`의 HTTPS 링크만 한 번씩 표시하고 `preview_url`과 일치하는 항목에 대표 표시를 붙입니다. 출처는 사용자가 선택하면 새 탭에서 열립니다.
- 첫 모델 호출에는 검색 도구 선택과 검색어 작성 규칙만 전달합니다. 실제 검색 요청이 끝난 뒤에만 해당 실행에 검색 답변 지침을 추가합니다. 빈 결과와 조회 실패도 포함합니다. 일반 대화나 다른 도구만 사용한 경우, 검색어가 거부된 경우에는 추가하지 않습니다.
- 텍스트 검색에서는 질문에 바로 답하는 한 문장을 쓰고 꼭 필요한 조건이나 이유가 있을 때만 한 문장을 더 쓰도록 모델에 요청합니다. 문장 수에 맞춰 응답을 잘라내지는 않습니다.
- 서버는 기존 마지막 모델 응답 `{"message":"…","source_ids":[2,4],"preview_id":4}`에서 1부터 시작하는 번호를 원래 검색 결과와 대조합니다. 중복과 범위 밖 번호는 제외하고 미리보기 번호가 유효하지 않으면 첫 출처를 사용합니다. 형식 오류는 모델을 다시 호출하지 않고 처리합니다.

- `GET /config`의 `browser`가 설정되면 OpenAI 또는 Bedrock 모드에서 `browser_use(target)`를 선택할 수 있습니다. Mock은 일정 조회 전용입니다.
- 기존 실행 소유자만 `GET /runs/{run_id}?after=0`으로 실행 중인 화면을 확인합니다. `frame`이 마지막으로 받은 번호보다 크면 `jpeg`에 Base64 JPEG가 포함됩니다. 다음 요청은 받은 번호를 `after`에 지정합니다. `browser_progress`는 최근 진행 문구입니다.
- Playground 탭이 숨겨지면 탐색 화면 조회만 멈춥니다. 탭이 다시 보이면 마지막으로 받은 `frame` 이후의 최신 화면을 요청합니다. 승인 요청과 최종 답변을 받는 SSE 연결은 유지합니다.
- 공개 세션의 캡처에는 검색창과 정렬·가격·날짜 등 용도가 확인된 필터가 보입니다. 비밀번호·카드·인증 관련 표시가 있거나 용도가 불분명한 입력란은 불투명한 회색으로 가립니다. 다른 출처의 프레임과 계정 프로필 세션에서는 검색창도 가립니다. 이 규칙은 캡처에만 적용되며 사이트가 본문에 표시한 검색어나 결과는 그대로 보일 수 있습니다.
- 서버는 실행 중 최신 한 장만 보관합니다. 종료 또는 취소 시 폐기합니다. SSE와 기본 조회에는 이미지가 포함되지 않습니다. 웹 탐색 내부 모델 호출과 토큰은 [실행별 모델 사용량](#실행별-모델-사용량)에 포함됩니다.
- 특정 사이트 탐색과 화면 조작에는 `browser_use(target)`를 사용합니다. API가 내부 모델에 현재 화면의 본문과 링크, 조작 대상의 역할·이름·선택 상태를 전달합니다. 입력창 값과 화면 이미지는 모델용 관찰 데이터에서 제외합니다. 공개 검색어는 사용자 요청과 사이트 결과 본문에 포함될 수 있습니다.
- 내부 도구 결과의 `pages`에는 확인한 화면만 담습니다. `observed`는 읽은 자료가 있다는 뜻이며 전체 요청의 성공을 보장하지 않습니다. `empty`는 명시적 빈 결과, `partial`은 일부 자료를 얻은 뒤 중단, `failed`는 확인 자료가 없는 중단입니다. 중단 시 `reason`과 `notice`에 원인을 담습니다. SSE의 기존 도구 종료 이벤트에는 결과 분류만 `tool_outcome`으로 전달합니다.

## 14-8-2 모의 전화

Playground에서 **Runtime → 7a · 큐 + Worker**, **Agent Loop → 기존**, **전화 → 14-8-2 · 모의 전화**를 선택합니다. 서버에 Runtime PostgreSQL이 필요합니다. KAT 설정 없이 쓸 수 있고 실제 전화와 일일 발신 한도는 사용하지 않습니다. 예시 번호와 가상 내용만 사용하세요.

- **수동**은 모델을 호출하지 않습니다. `모의 전화 준비`에서 예시 번호를 유지하고 목적을 입력한 뒤 초안을 확인합니다. 웹 전용 `POST /runs/queue/phone`은 기존 전화와 같은 입력을 받습니다. 승인·거절은 `POST /runs/queue/phone/{id}/decision`, 조회는 `GET /runs/queue/phone/{id}`, 조기 종료는 `POST /runs/queue/phone/{id}/end`를 사용합니다. 같은 로그인으로 원래 통화만 조회할 수 있습니다.
- **채팅**은 OpenAI 또는 Bedrock에서 “01000000000으로 영업시간을 묻는 모의 전화를 해 줘”처럼 요청합니다. 선택한 대화 모델에 기존 사용료가 발생할 수 있습니다. `POST /runs/queue`에 `phone_route="14-8-2"`를 보내면 모델에 실제 발신 도구 대신 승인 필수인 `simulate_phone_call`을 제공합니다. 선택은 실행과 복구 기록에 남습니다. 같은 요청 ID로 선택을 바꾸면 409입니다. 이 모드에서는 대화 기억을 불러오거나 학습하지 않으며, 모의 통화 내용을 다음 대화에 넘기지 않습니다. 오프라인 모델·7c 조회 루프에서는 이 채팅 옵션을 지원하지 않습니다.
- 승인을 거절하거나 초안이 만료되면 회선을 쓰지 않습니다. 승인하면 두 경로가 같은 7a 회선 한도(사용자당 1개, 전체 2개)를 확인합니다. 수동은 Worker가 필요 없고 채팅은 승인한 턴의 실행권을 확인합니다. 실행 중지 후에도 이미 시작된 모의 통화는 별도로 끊을 수 있습니다. 서버 시계 기준 2초 후 모의 보고, 6초 후 종료를 가정합니다. 종료를 확인해야 응답을 표시하고 회선을 반납합니다. 중간에 끊으면 결과 없이 취소됩니다. 모의 응답은 실제 문의나 예약의 근거로 쓸 수 없습니다.
- 실제 발신과 앱에는 이 선택을 적용하지 않습니다. 실제 업체의 콜백, 장시간 외부 대기 중 Worker 반납과 작업 재개는 이번 모의 통화의 범위에서 제외합니다.

## 14-8-2 실제 KAT 발신

Playground에서 **7a · 큐 + Worker → 기존 Agent Loop → 전화 → 14-8-2 · 실제 KAT 발신**을 선택합니다. 기본값은 기존 전화입니다. Runtime PostgreSQL과 KAT 설정이 모두 필요합니다. 설정이 없거나 회선이 부족해도 다른 경로로 자동 전환하지 않습니다. 앱·개발자 API·예약 전용 통화 설정은 그대로입니다.

- **수동**은 `실제 KAT 전화 준비`에서 받는 번호와 목적을 입력합니다. `POST /runs/queue/phone-kat`으로 초안을 만들고 같은 로그인에서 원래 ID의 `/decision`, 조회, `/end`를 사용합니다. 기존 [전화 API](kat-calls.md)의 입력 형식과 5분 승인 기한을 사용합니다. 모델이나 Agent Worker가 필요하지 않습니다.
- **채팅**은 OpenAI 또는 Bedrock을 선택합니다. `POST /runs/queue`에 `phone_route="14-8-2-kat"`를 보냅니다. 기존 `make_phone_call`을 제안하고 원래 대화에서 30분 이내에 승인해야 합니다. 승인된 작업과 해당 7a Worker의 실행권을 확인합니다. 승인 후속 턴 접수 후 5분과 원 초안 만료 중 더 이른 시각까지만 발신을 시작합니다. 새로고침·재시작 시 원래 경로를 사용하며 같은 요청 ID로 경로를 바꿀 수 없습니다.
- **전화 걸기**를 승인하면 **실제 전화가 걸리고 요금이 발생할 수 있습니다.** 번호는 고정되며 목적·조건·제한만 수정할 수 있습니다. 거절·만료 시 발신하지 않습니다. 승인을 소진한 뒤 모의 전화와 공유하는 회선(사용자 1개, 전체 2개)을 확보하고 기존 KST 일일 한도(앱·웹 합산, 개인·서버 전체)를 확인합니다. 회선이 없으면 발신 횟수를 차감하지 않습니다. KAT 설정을 시도한 경우 기존과 같이 한 통으로 셉니다.
- 실행 중지와 전화 끊기는 별개입니다. 화면이나 Worker가 종료된 뒤에도 원 영수증으로 상태를 조회합니다. 보고 도착만으로 완료 처리하지 않습니다. 확정된 미발신 또는 KAT 종료 확인 시 회선을 반납합니다. 발신 응답을 잃어 상태가 불명확하면 자동 재발신이나 시간 만료에 따른 반납을 하지 않습니다. KAT 콘솔에서 원 통화를 확인하세요.

## 14-8-3 기능별 장애 격리

[모의 장애 시험](../tests/runtime/queue/test_feature_isolation.py)은 일회용 PostgreSQL과 같은 7a 큐를 쓰고 모델, KAT 전송, 브라우저 워커를 대역으로 교체합니다. 전화 상태 조회나 결과 보고가 지연되는 동안 독립 채팅과 브라우저가 완료되고, 브라우저가 응답하지 않는 동안 독립 채팅과 승인된 전화가 완료되는지 확인합니다. 종료 증거가 없는 회선은 계속 한도에 포함합니다. 결과 보고를 기다리는 채팅은 공통 실행 자리를 반납하지만 원래 7a 티켓은 유지하므로 기존 Worker 한도는 그대로 적용됩니다.

새 전화의 회선 배정은 공통 잠금으로 한도를 지킵니다. 배정한 KAT 회선은 발신 진입과 반납 시 그 통화의 회선·예약 행만 잠그며, 잠금을 얻은 뒤 발신 기한을 다시 확인합니다. 주기 정리와 새 전화 배정은 잠긴 모의 회선을 건너뜁니다. 모의 통화의 조회와 종료는 해당 회선만 대조합니다.

만료된 기록을 함께 삭제하다 하위 기록에서 잠금 대기 제한에 걸리면 정리 거래만 되돌리고 다음 주기에 다시 확인합니다. 이때도 실행권 복구와 다른 요청 배정은 계속합니다.

## 선택 기능 · KAT 전화 대행

`GET /config`의 `phone_enabled`가 참이면 [전화 승인 및 상태 API](kat-calls.md)를 쓸 수 있습니다.

1. 대화 모델이 `make_phone_call`을 요청하면 실행은 `waiting_approval`이 됩니다. SSE의 `approval` 이벤트에는 `run_id`와 `approval_id`만 담깁니다.
2. 같은 사용자로 `GET /runs/{run_id}`의 `approval.action.arguments`에서 전화 초안을 읽습니다. 목적, 조건, 제한은 화면에서 수정합니다. **전화 걸기**를 누를 때만 `POST /runs/{run_id}/decision`에 최종 내용을 한 번 보냅니다.

   ```json
   {"approval_id":"00000000-0000-4000-8000-000000000001","approve":true,"edits":{"objective":"세 명 예약 문의","conditions":"오후 8시","restrictions":""}}
   ```

   `edits`를 생략하면 초안 그대로 발신합니다. 생략한 항목은 유지하고, 조건과 제한은 빈 문자열로 지울 수 있습니다. 목적은 필수입니다. 번호 변경이나 거절 시 수정은 허용하지 않습니다.

3. 승인하면 `running`으로 돌아갑니다. 통화가 끝나면 모델이 `ToolMessage`에서 확정한 내용(`data.details`), 통화 상태와 업무 결과를 받아 후속 도구 호출 여부를 판단합니다. 같은 실행의 SSE에서 마지막 `result`까지 기다리세요. 새 실행을 생성하거나 발신을 반복할 필요가 없습니다.
   결과 보고를 받도록 설정한 경우 통화가 끝나도 보고가 없으면 [결과 대기](#외부-작업-재확인)에 들어갑니다. 같은 작업과 통화 기록의 보고만 반영합니다. 실패가 확정되어 다른 번호를 제안하면 새 승인안을 확인하세요.
   통화 결과 응답이 끊겼을 때는 [결과 저장과 재전송](kat-calls.md#결과-저장과-재전송)을 참고하세요.
4. 거절하거나 30분이 지나면 발신하지 않고 모델이 그 사실을 받아 답변합니다. 승인 대기 중에 실행을 중지하면 `cancelled`로 끝납니다.
5. 통화 상태는 `GET /phone-calls/{operation_id}`로 조회합니다. `operation_id`는 `approval.action`에 있으며 발신을 시작한 뒤부터 조회할 수 있습니다. 이미 발신한 통화는 실행 중지와 별도로 `POST /phone-calls/{operation_id}/end`를 통해 종료를 요청합니다.

## 공통 Runtime 대기열

[명령](../app/runtime/queue/commands.py)과 [PostgreSQL 저장소](../app/runtime/queue/store.py)는 별도 실행부용 Python 경계입니다. 웹에서 [7a를 선택한 실행](#playground에서-runtime-고르기)과 [Android 일반 채팅](#android-일반-채팅에서-7a-시험하기)이 [실행 턴 처리기](../app/runtime/queued_turn.py)를 공유합니다. 앱의 HTTP·SSE 처리와 Proactivity 실행은 유지합니다. 이 처리기는 같은 프로세스의 원 실행만 호출합니다. 다른 처리기는 격리한 시험 DB와 합성 참조를 씁니다.

1. 서버가 인증한 `Scope`와 논리적 제출자를 확인합니다. [Handler](../app/runtime/queue/commands.py)에 명령 이름, 버전, 허용 제출자, 범위별 참조 검증 함수, 실행 함수, 도구 그룹, 변경과 모델 호출 권한을 등록합니다. 입력·체크포인트·선택·결과는 처리기별 형식과 버전, 소유자, 현재 권한을 검증할 수 있는 불변 UUID 참조입니다. 검증 함수는 DB 잠금 중에도 호출하므로 외부 통신을 하지 않습니다. 처리기는 신뢰하는 서버 코드이며 주입한 권한만 사용하고 자식 호출을 모두 기다려야 합니다.
2. Runtime 소유 스키마의 쓰기 연결 풀로 `Commands(pool, registry)`를 만듭니다. 배포 준비 때 `await commands.setup()`으로 [테이블](../app/runtime/queue/schema.sql)을 한 번 준비합니다. 공통 접수·조회 함수는 Worker를 시작하지 않습니다. 서버는 웹과 앱의 첫 7a 요청을 접수하거나 저장된 7a 질문·승인을 재개하기 전에 실행부를 준비합니다. 실행 프로세스는 같은 DB와 지원 버전 목록으로 `WorkerPool(JobQueue(pool, registry))`을 만들고 `await workers.run()`을 한 번 호출합니다. 알림용 autocommit 연결 하나 외에 짧은 거래용 연결이 필요합니다. 정상 종료 시 `workers.stop()` 후 실행 종료까지 기다립니다. 기본 30초 안에 정리가 끝나지 않으면 취소를 전달하고 미확정 티켓을 보존합니다. 취소에 응답하지 않는 프로세스는 외부 감독자가 종료합니다. [실제 조립과 대역](../tests/runtime/queue/test_pool.py)을 참고합니다.
3. `direct(scope, request, request_id)`, `scheduled(scope, request, schedule_id, due)`, `read(scope, request, collection_id)`가 각각 직접 요청, UTC 예약 한 회차, 계정을 지정한 독립 조회를 접수합니다. 직접 요청 ID 생략 시 재전송을 구별하지 못합니다. 최초 입력·출처·처리기 버전을 고정하며 지원하지 않는 버전은 호환 기동이 올 때까지 기다립니다. 독립 조회에는 모델·승인·변경 권한을 주지 않습니다. 결과와 원본 이벤트, 다음 커서를 함께 확정합니다.
4. 접수 영수증에는 Task·Run·등록 버전·저장 순번이 있습니다. `decide(scope, run_id, decision)`은 명령 ID와 대기 ID, 선택한 질문 응답 또는 승인안 참조를 검사합니다. 직접 입력형 질문은 선택지를 비우고 `authorize_answer`를 등록합니다. 이 함수는 결정 저장과 처리기 진입 때 소유 범위·대기 ID·체크포인트와 답변 참조의 관계를 확인합니다. 거절은 승인 대기를 종료합니다. 취소는 해당 Run의 추가 진입과 결과 저장을 막습니다. 동일 명령은 최초 영수증으로 합류합니다. `request_status`와 `status`는 각각 원 요청과 결정 영수증을 조회합니다. 저장소에서 조회할 수 없으면 503과 `LOOKUP_UNAVAILABLE`을 반환합니다. 정상 조회 결과가 비어도 미접수가 확정되지는 않습니다.
5. 권한 밖 Run은 404, 키 충돌·소비된 대기는 409, 입력 오류는 422, 개인 포화는 429입니다. 503에서는 전체·배경 포화와 저장 미확정(`SUBMIT_UNCONFIRMED`, `DECISION_UNCONFIRMED`)을 구분합니다. 후자는 원래 키로 먼저 대조합니다. `snapshot`과 `events(after=...)`는 현재 권한의 소유자에게 상태와 큐 변경 이력만 돌려줍니다. 알림에는 본문이 없고 순번으로 다시 조회합니다.

### 배정과 실행권

- [JobQueue](../app/runtime/queue/jobs.py)는 새 구간에만 새 `job_id`를 만듭니다. 같은 Job을 진입 전에 철회해 재배정할 때는 ID를 유지하고 선점 거래에서 Run의 `generation`을 올립니다. Agent Loop와 Gateway에는 `Work.ticket`의 값을 그대로 전달합니다. 티켓에는 사용자 본문이 없습니다. Worker가 모델을 호출할 때는 같은 Work를 쓰며 판단·시도 ID와 정산은 Gateway가 관리합니다.
- 신규 접수의 미종료·준비 상한은 전체 128·32, 배경 64·16, 사용자 12·8과 사용자별 배경 미종료 4입니다. 이미 접수한 질문·승인 입력은 별도입니다. [배정](../app/runtime/queue/pick.sql)은 사용자와 배경이 모두 적격일 때만 3대 1로 돌고, 종류별로 사용자 순서를 유지합니다. 배경 업무의 답변·승인 직후 한 구간만 사용자 차례를 받습니다.
- [실행부](../app/runtime/queue/pool.py) 기동마다 Dispatcher 하나와 Worker 여덟 개를 둡니다. 미반납 상한은 전체 8, 배경 6, 사용자 4, 사용자별 배경 2입니다. 진입 전 철회와 진입은 서로 배타적입니다. 30초 점유를 10초마다 갱신합니다. 시간 안에 시작한 모델의 결과는 시작 기한이 지나도 배정이 유효하면 받을 수 있습니다. 변경과 제한 도구의 기한은 실제 사용 직전에 다시 검사합니다. 결과를 확정한 뒤 정리 중인 티켓도 셉니다. 기동 장애나 실행 결과 불명만으로 자리를 회수하지 않습니다.
- `Done`은 확인된 결과, `Wait`는 질문 또는 승인, `Next`는 후속 구간, `JobFailure`는 확정 실패입니다. 승인 후 변경은 별도의 작업 ID와 원본 검증, 서비스의 최초 실행권이 필요합니다. 변경 뒤 `Next`는 같은 작업 ID의 확인 구간으로 이어집니다. 실제 발신·외부 변경·종료 증거 인증은 기능 서버가 담당합니다. 임의의 예외를 자동 재실행하지 않습니다.
- [도구](../app/runtime/queue/resources.py)마다 전체와 한 사용자 한도를 적용합니다. 브라우저 1·1, 전화 2·1, 검색 4·2입니다. 배정 시 예약하고 사용 직전 `access.start_tool()`로 호출 ID를 한 번 받습니다. 승인과 기한을 검증한 수동 전화도 `start_manual_phone`으로 같은 자리를 씁니다. 시작 응답을 잃으면 `tool_status`로 원래 티켓과 소유 범위에 해당하는 호출 ID·시작·종료 기록을 확인합니다. 이 조회로 재실행할 수 없습니다. 시작한 자리는 Worker 반납과 무관하게 원 호출의 정리·종료를 인증한 서비스가 `close_tool`로 닫습니다.

### 취소와 장애 복구

- 단건은 기존 `decide`의 취소 명령을 사용합니다. [묶음 중지](../app/runtime/queue/control.py)의 `cancel(queue, scope, request_id, targets)`은 1~100개의 고정 목록을 Run ID순으로 잠급니다. 각 `Target`은 Run ID와 최초 1부터 시작하는 목표 버전 `goal_version`입니다. 이 값은 사건 순번 `revision`이나 실행 세대와 독립적입니다. 범위 이탈이나 버전 충돌 시 아무것도 중지하지 않습니다. 같은 목록과 키는 순서가 달라도 원래 결정을 반환합니다. 이미 종료한 항목은 `stopped=False`로 보존합니다.
- 취소·교체 커밋은 `rt_stop`에 Run ID만 알립니다. 실행부는 활성 티켓을 쓰기 DB에서 일괄 대조한 뒤 해당 자식만 한 번 취소합니다. 알림 누락 시 기본 1초 간격으로 재확인합니다. DB 지연이나 처리기 정리 시간에는 상한을 보장하지 않습니다. 정상 종료 대기 중에도 감시를 유지하며, 자식 정리 완료 전에 자리를 반환하지 않습니다. 취소 접수로 통화 종료·현재 외부 효과 취소를 추정하지 않습니다.
- 기동별 프로세스 종료를 직접 검증한 감독자만 `confirm_exit(instance_id, proof_id)`를 호출합니다. [한 호스트의 분리 모드](development.md#한-호스트에서-api와-7a-배정기-분리)에서는 원 실행부가 새로 등록한 추가 배정기만 감독합니다. 종료 증거 저장이 불분명하면 같은 증거 ID로 대조합니다. API 재시작이나 연결 단절만으로 종료를 기록하지 않습니다. 기동 때와 주기적으로 `sweep()`에서 `recover()`를 호출합니다. 종료 증명, 잠금 뒤 DB 시각상 30초 임대 만료, 원 미반납 티켓이 모두 일치해야 이전 자리를 회수합니다.
- 저장한 대기·결정·후속·종료가 있으면 그대로 유지합니다. 진입 전 판단·조회는 Job ID를 유지해 새 세대로 넘기며 진입 후 결과가 유실된 판단은 반복하지 않습니다. 선점 뒤 장애로 회수한 변경은 자동 실행하지 않습니다. 미시작이 확인되면 `not_started`, 실행 가능성이 남으면 원 작업 ID로 `verify`를 준비합니다. [취소 시험](../tests/runtime/queue/test_cancellation.py)과 [프로세스 복구 시험](../tests/runtime/queue/test_recovery.py)에서 경합을 확인합니다.

### 변경 시작과 원 결과 확인

1. 서버가 등록한 `Handler.action(scope, task_id, operation_id, value_id)`은 승인한 불변 참조로 최종 Action을 복원합니다. 승인 카드를 만들 때 원 작업 ID, 최종 행동 대조값과 승인 대상 집합을 고정합니다. 승인·첫 진입·결과 수용 시 원안과 대조합니다. 승인 저장·티켓 선점·처리기 진입은 외부 변경을 시작하지 않습니다. 변경을 허용하는 실제 처리기는 해당 함수를 등록하고 참조의 소유권과 현재 권한을 검사해야 합니다.
2. 전송부는 준비가 끝나면 자리 없는 변경에 `access.start_change()`, 도구가 필요한 변경에 `access.start_tool()`을 호출합니다. Runtime은 [Memory의 최초 선점](../app/memory/idempotency.py)과 승인 소비·도구 사용 기록을 한 거래에서 확정합니다. 커밋 성공을 직접 확인하고 다시 검사한 호출만 한 번 전송할 수 있습니다. 지연되면 송신 직전에 `access.check()`로 다시 확인합니다. 과거 성공 응답, 조회 응답, 한도 갱신으로 전송권을 복제하거나 기한을 늘리지 않습니다. 도구의 원 전송부는 같은 Access의 `record_tool_result`로 원 결과를 한 번 제출할 수 있습니다.
3. `Unconfirmed()`는 송신·적용 여부가 불명확할 때 사용합니다. 조회에는 별도 `Handler.verify(work)`만 호출하며 모델·도구·변경 권한을 주지 않습니다. 승인 시각부터 최대 2시간 안에 원 결과만 대조합니다. 조회 미지원이나 근거 불충분은 미확인으로 닫습니다. [거래와 재시도 시험](../tests/runtime/queue/test_first_start.py)을 참고합니다.
4. [전화 대기](../app/runtime/queue/external.py)는 발신 준비와 같은 거래에 원 호출·세대와 승인 시각 기준 5분 마감을 저장합니다. `External`로 영수증과 체크포인트를 함께 인계합니다. 전화 서버가 검증한 `receive(queue, scope, signal)`만 받으며, 영수증 전 신호는 먼저 보관합니다. 종료 뒤 보고 유예는 최대 5초이며 전체 마감 이내입니다. 일치하는 결과도 예약 성공을 보장하지 않으며 원 확인 Job만 한 번 생성합니다. 실제 종료 또는 모순 없는 확정 미발신 근거로 원 회선만 반환합니다. [조기·지연·중복 신호 시험](../tests/runtime/queue/test_external.py)을 참고합니다.
5. [목표 교체](../app/runtime/queue/control.py)의 `revise`는 이전 Run과 입력을 닫고 새 Task와 Run을 함께 저장합니다. 시작한 변경·외부 대기·원 결과 확인 중에는 거절합니다. 기존 워커와 도구가 정리될 때까지 연속 교체의 마지막 Run도 배정하지 않습니다. `Work.origin`으로 최초 Run을 추적합니다. 기존 판단·비용·기한을 임의로 초기화할 수 없습니다.
6. 여러 대상이면 처리기는 `targets`로 승인 대상을 고정하고 `Done.effects`에 대상별 증거를 제출합니다. 서버는 `effects`로 결과를 읽고 사용자의 명시적인 `retry` 요청에만 미전송이 입증된 대상과 새 입력을 `retry_input`으로 구성합니다. 불명 대상이 남으면 차단합니다. 새 승인·새 작업 ID가 필요합니다. 원래 대상보다 넓은 승인은 거절합니다. 재시도 자식이 정리된 뒤에도 부모의 소진 기록을 유지합니다.

이 경계는 시험용 Python API입니다. HTTP·WebSocket 전환, 감독자와 기능 서버의 증거 인증, 실제 계정 권한·원본 조건부 쓰기, 모델·예산 원장 연동은 각 연결 단계에서 확인합니다.

### 접수와 원 건 조회

- 새 앱은 [Intake](../app/runtime/queue/receipts.py)를 사용합니다. 서버는 인증 범위와 논리적 제출자, 원 제출 기회와 유효 기한을 검증합니다. 입력마다 원본 담당이 같은 불변 근거 ID를 제공하고 `authorize(scope, kind, evidence_id, run_id, payload)`가 현재 권한·원 입력과의 동일성·버전·이력 연속성을 확인해야 합니다. 본문 없는 조회는 `payload=None`입니다. 보관이 끝나거나 이력이 끊긴 기회는 다시 발급하지 않습니다.
- 서버의 `issue(scope, evidence_id, expires_at=...)`로 생성 키를 발급하고 `submit(scope, request_id, request)`로 한 번 제출합니다. 명령은 발급 시 `run_id`를 고정하고 `decide(scope, run_id, decision)`을 호출합니다. 생성의 원본은 `rt_task(owner,producer,source_key)`, 명령은 `rt_client_command(owner,command_id)`입니다. 양쪽 모두 발급과 판정은 [rt_receipt](../app/runtime/queue/receipts.sql)에 둡니다. 계정 미선택과 선택을 구분합니다. 발급은 인증된 서버 내부 절차입니다. 외부에 임의의 UUID 발급이나 내부 `direct`를 열지 않습니다.
- 현재 범위에서 동일한 제출은 원 접수로 합류합니다. 다른 Run·입력·의도는 `KEY_CONFLICT`, 소비된 대기에 다른 명령을 내면 `STALE_WAIT`, 근거가 불명확하면 `UNKNOWN_OUTCOME`입니다. 접수 확정과 거절 판정은 분리합니다. 다른 입력으로 재시도하거나 새 키를 만들어 과거 결과를 추정하지 않습니다.
- 생성 조회는 `POST /runs/status` 또는 개발자 API의 `POST /api/runs/status`에 JSON의 `request_id` 하나만 보냅니다. 웹의 [7a 가상 조회](#7a-가상-조회의-접수-응답을-잃었을-때)는 발급한 [ReadIntake](../app/runtime/read_intake.py)가 영수증과 원 실행을 대조합니다. 나머지는 서버가 등록한 `app.state.runtime_intake.request_status`를 사용합니다. 명령 조회는 `Intake.command_status(scope, command_id)`입니다. 응답은 `state`와 허용된 경우의 `run_id`뿐입니다. 상태는 `accepted`, `rejected`, `unknown_outcome`입니다. 권한 거부는 403입니다. 미등록·빈 조회·만료·저장 불명은 미접수의 증거가 아닙니다. 현재 앱의 기존 `POST /runs`는 계속 기존 실행부가 소유하며 새 등록이 없으면 조회 결과는 `unknown_outcome`입니다. 같은 요청을 두 경로로 제출하지 않습니다.
- 신규 승인의 `edit`는 원 대기와 별도 최종안 참조가 필요합니다. 등록한 `authorize_edit`가 두 안의 버전과 관계를 확인합니다. 새 대기만 만들고 별도 `approve` 전에는 실행하지 않습니다. 최초 질문·승인 대기는 최대 30분이고 편집으로 연장되지 않습니다. 기존 승인에 카드 시점의 원안 근거가 없으면 변경을 허용하지 않습니다. 기존 HTTP 편집 의미는 그대로입니다.

### 큐 사건과 화면 순서

[저장 규격](../app/runtime/queue/views.sql)은 같은 Run의 `rt_event(run_id,event_key)`를 원 사건으로 사용합니다. 기존 큐 순번을 그대로 남기고 `(run_id,seq)`의 고유성을 유지한 채 그래프 사건에만 NULL을 허용합니다. 설치와 재설치로 과거 사건에 공개 번호를 발급하지 않습니다.

| 위치 | 기록과 쓰임 |
| --- | --- |
| 큐 변경 | `rt_run.revision`과 `rt_event.seq`. 원 키는 `queue:<전이>:<generation>`이고 연속 편집은 이전 대기 ID로 구분합니다. |
| 내부 이력 | [EventHistory](../app/runtime/events.py)의 `seq`, Agent 추적의 `sequence`, 음성을 포함한 SSE의 `sse_id`를 각각 `internal_seq`, `agent_sequence`, `sse_id`에 대응합니다. 처리기가 원 체크포인트와 대조한 `Recorded(result, tuple(history.saved))`를 반환하면 결과 거래에 기존 구간을 대조하고 새 위치와 원 키를 기록합니다. `commit_revision`은 이 구간이 확정된 큐 변경입니다. |
| 공개 화면 | `rt_view(run_id,view_id)`와 `rt_view_event`를 사용합니다. 각 화면에서 순번과 원 사건 키를 각각 한 번만 연결합니다. 명령·대기 소비·후속 Job 또는 종료·원 사건·공개 위치는 Run 잠금 안에서 한꺼번에 확정합니다. 롤백은 위치도 되돌립니다. |

[Views](../app/runtime/queue/views.py)의 `authorize(scope, run_id)`는 인증 서비스가 판정한 수신 화면, 정책 버전, 상호작용 권한과 고정 기한을 담은 `Grant` 또는 거부를 반환합니다. 권한이 바뀌면 새 정책 버전을 사용합니다. 화면마다 서버가 다른 수신 식별자를 부여합니다. 새 구독과 앱 재설치는 `recover(scope, run_id)`로 현재 화면을 받습니다. `through=0`부터 시작합니다. 구형 SSE의 최초 화면은 [기존 저장 행](../app/runtime/checkpoint.py)과 내부 사건을 검증한 상태만 반환합니다. 구형 실행에는 공개 이력을 소급 생성하지 않습니다.

- 재구독은 같은 함수에 `Cursor(run_id,view_id,seq)`와 `Replay(encoded_size,max_bytes,deadline)`를 넘깁니다. 동기식 검사기는 전체 묶음을 현재 권한·기능·전송 형식으로 확인해 바이트 수 또는 지원 불가를 반환합니다. 기한은 서버 단조 시계 기준입니다. 동일한 유효 화면의 연속 0~64건만 재생합니다. 65건 이상, 공백, 화면 유실, 자격·정책 변경, 호환·크기·시간 미확인은 새 스냅샷을 요구합니다. 같은 화면의 미래 위치는 거부합니다. 권한이 없으면 상태도 보내지 않습니다.
- `Sync`는 전송 전 내부 자료입니다. 현재 대기 참조와 만료는 허용된 상호작용 화면에만 제공하고 재생에는 상태 변화와 종료만 담습니다. 과거 카드 본문·검색어·합성 음성·내부 키·사용량은 보내지 않습니다. 개별 참조 권한이 철회되면 대기 ID도 숨깁니다. 외부 작업 결과 불명은 `verification_pending`, 부분 결과는 `partial_failed`로 유지합니다. 결과 본문은 별도 근거가 없으면 사용할 수 없습니다. 7b는 실제 전송 직전에 권한과 공개 가능성을 다시 확인하고 허용한 형태로 인코딩합니다. 구독과 재생은 모델·도구·합성·승인 소비·정산을 수행하지 않습니다.

[7b 재구독](../app/websocket_v1/README.md#공통-runtime의-재구독)은 위 공개 위치에서 누락된 변경과 마지막 동기화 메시지를 준비합니다. 현재 웹·앱의 실행 구독은 기존 스냅샷 방식을 유지합니다.

### 모델 대기와 재개

첫 인계 대상은 [memory_select](../app/runtime/queue/model_wait.py)입니다. 서버가 `Handler.memory_select`에 등록한 동기화 가능한 로컬 담당만 지원합니다. `ModelPause`는 후보·계획·체크포인트·중단 위치·판단·입력 버전과 기한을 고정합니다. 같은 DB 거래에서 `Adapter.admit`으로 원 접수를 기록하고 작업자 자리를 반환합니다. 이 어댑터는 외부 송신이나 별도 커밋을 수행하지 않습니다. 모델 처리기와 이 경로를 동시에 등록하지 않습니다.

원 접수와 확정 상태, Memory의 최종 결과를 읽는 `inspect`와 `receive`가 일치할 때만 새 Job을 한 번 준비합니다. 알림을 받은 `reconcile`과 주기적인 `sweep`은 같은 대기의 다음 조회 시각과 남은 횟수를 공유합니다. 최초 대조는 즉시 하고 다음 시각 전의 중복 통지는 조회 기회를 쓰지 않습니다.

재개 Job은 `rt_run.resume_call_id`와 `rt_model_wait.next_job`을 양방향으로 확인합니다. 원 티켓·대기 열·접수와 확정 결과가 다르거나 대기가 유실되면 해당 재개를 차단합니다. 새 작업자는 `Work.model_result_id` 또는 `resume(queue,ticket)`으로 확인합니다. 취소는 대기를 닫고 늦은 결과로 재개하지 않습니다. 실제 Gateway와 Memory 등록, 비용 보류 해제, 외부 송신과 정산은 별도 연동 검증 전입니다. 지원 근거가 없는 기능을 다른 모델 경로로 대체하지 않습니다.

### 기능 서버 명령과 결과 전달

[내부 명령](../app/runtime/queue/features.py)은 서버가 등록한 로컬 서비스와 동일 PostgreSQL의 [전달 기록](../app/runtime/queue/features.sql)을 사용합니다. [Memory 예시](../app/runtime/queue/feature_memory.py)는 합성 참조로 비교하는 경로입니다. 앱과 Playground의 기본 처리기에 등록하지 않습니다. 공개 HTTP·WebSocket 명령을 추가하지 않으며 별도 호스트 전송과 서비스 인증서 배포는 지원하지 않습니다.

1. 조회는 `Handler.feature_read`, 선택은 `Handler.memory_select`에 등록합니다. 등록한 객체와 서비스 ID·경로 세대, 실제 사용자·비서·선택 계정이 일치해야 합니다. `allowed`는 원 입력과 버전·현재 위임을, `candidates`는 유효한 전체 후보를, `original`은 같은 접수와 시도에 대해 승인된 원 결과를 대조합니다. 동기 조회이며 확인할 수 없을 때는 거부합니다. 별도 중지 권한 `may_stop`은 결과 열람을 허용하지 않습니다.
2. Worker의 `access.feature(command_id, request)`는 원 업무·Run·Job·티켓·분기, 입력·목표·계약 버전, 예약과 기한을 먼저 저장합니다. 동일 요청의 재전달은 원 명령만 돌려줍니다. `accept`는 접수와 예약 사용을 묶고 `start`의 최초 성공만 실행 함수를 호출합니다. 응답을 잃으면 `status`로 원 접수·진입·결과 통지 여부를 확인합니다. 예약 사용으로 승인이나 외부 변경 권한을 얻지 않습니다.
3. 단기 `Lookup`은 모델을 호출하지 않습니다. `direct`는 현재 티켓에서 한 번만 참조를 받습니다. `selection_required`이면 별도 판단 구간에서 `ModelPause`와 새 명령 ID를 사용합니다. 인계할 때는 같은 `ModelPause`를 반환합니다. `admit`은 이미 시작한 원 명령만 연결합니다. 선택 서비스가 판단과 전송을 맡고 Runtime은 같은 모델을 다시 호출하지 않습니다.
4. `finish`는 결과와 발신할 사건을 함께 저장합니다. `deliver`는 같은 영수증·사건을 수신함에 한 번 연결하고 대조 시각을 앞당깁니다. 전달 응답을 잃으면 동일 사건만 다시 전달할 수 있습니다. 조기 결과는 인계 직후 읽고 통지가 없어도 기존 대기 재조회 한도에서 원 결과를 대조합니다. 필수·보조 번호, 최초 후보 전체와 원장 근거가 모두 맞아야 재개합니다. 상충하는 결과는 덮어쓰지 않습니다.
5. 취소는 신규 진입을 닫습니다. 이미 시작해 결과가 없는 명령은 `stop_pending`으로 확인하고 원 담당의 종료 증거가 있을 때만 `stopped`로 정리합니다. 정상 결과나 중지 근거가 없는 실행은 정리 대상에서 제외합니다. [두 연결과 WorkerPool 비교 시험](../tests/runtime/queue/test_features.py)은 모의 선택만 호출합니다.

[Playground 공개 브라우저](../app/runtime/browser_session.py)는 `Handler.browser`에 별도로 등록합니다. 7a가 원 실행과 도구 호출 순번으로 명령을 고정하고 같은 호스트의 [워커](../app/interaction/computer_use/worker.py)와 Unix 소켓 하나를 연결합니다. 최초 시작을 확인한 뒤 세션을 요청합니다. 1번 규격의 준비 응답을 받은 뒤에만 해당 영수증과 단계 순번을 붙여 조작합니다. 판단과 관찰 검증은 기존 Runtime이 담당합니다. 워커는 기존 경로와 공용 잠금을 공유하고 호출별로 새 공개 컨텍스트를 엽니다. 종료를 확인한 결과만 채택하며 취소하면 이후 관찰을 버립니다. 시작 기록 후 첫 프레임을 보내기 전에 취소하면 원 예약 ID를 미송신 근거로 남깁니다. 전송을 시도한 뒤에는 워커의 종료 확인이 필요합니다. 워커 버전 불일치나 연결 단절 시 기존 경로로 재전송하거나 새 세션에서 과거 조작을 재생하지 않습니다. [회귀 시험](../tests/runtime/queue/test_browser_session.py)

## 관리자 계정 활동

전용 관리자 호스트의 `GET /admin/runs/dashboard/accounts`는 `as_of`, `accounts`, `email_error`를 반환합니다. 행마다 관리자 화면 전용 `id`, `provider`, `email`(없으면 null), `created_at`, `last_used_at`, `has_access`, `current`가 있습니다. 현재 작업은 `channel`, `status`, `action`, `at`만 포함합니다. 같은 경로에 `?account=<id>`를 붙이면 선택한 계정의 `id`, `recent`, `history_available`, `usage`를 반환합니다. [상태와 집계 기준](dashboard-records.md#계정-활동) 및 [접근 경계](dashboard-access.md)를 따릅니다. 일반 앱 API와 공개 명세에 등록하지 않습니다.
