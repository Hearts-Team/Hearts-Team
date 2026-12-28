# 새 업무에 기존 도구와 승인 규격 재사용하기

**같은 도구로 같은 제한을 지키고 같은 근거로 결과를 확인할 수 있으면 업무가 바뀌어도 호출 규격을 유지한다.** 모델은 조회와 다음 도구를 선택한다. 서버는 승인할 수 있는 값과 실행 권한을 정하고 제공자는 실제 전송과 원본 검증을 맡는다.

[PR #145](https://github.com/Hearts-Team/Hearts-Team/pull/145)의 앱 규격과 [PR #146](https://github.com/Hearts-Team/Hearts-Team/pull/146)의 예약 예시는 유지한다. 공통 코드는 [Agent Loop](../app/runtime/graph.py)와 메모리 체크포인트에서 가상 제공자로 검증한다. 기본 서버의 도구 목록, 앱 API, 실제 계정·전화·푸시 연결은 그대로다.

## 어디까지 재사용할까

| 새 요구 | 재사용할 부분 | 추가 작업 |
| --- | --- | --- |
| 다른 병원의 예약 시간을 변경 | 예약 전화와 조건부 일정 변경 | 원본·연락처와 지원 범위 확인. 새 조건이 없으면 예시와 테스트만 추가 |
| 자동 갱신을 끄거나 알림 빈도를 주 1회로 변경 | 허용값 중 하나를 고르는 `change_setting` | 제공자가 계정·대상·선택지와 원본 버전을 제공. 도구와 검증 경로는 동일 |
| 위약금 확인이 필요한 구독 해지, 환불 금액 합의 | 제안, 공통 승인 화면, 실행권, 복구와 알림 인계 | 비용·금액·통화 등 해당 효과를 제한하고 증명할 입력과 검증을 먼저 정의. 단순 설정 변경으로 실행 금지 |
| 지원하지 않는 대상이나 원본을 검증할 수 없는 변경 | 조회와 추가 질문 | 조회로 확인한 범위까지만 알리고 변경 버튼은 열지 않음 |

일반 조회에는 [기존 ToolSpec](tool-framework.md)을 쓴다. 여러 단계의 읽기에는 `StepSpec`을 사용한다. 외부 변경은 `needs_approval=True`인 도구로만 제안한다. 같은 실행에서 이미 요청한 승인 도구 이름은 다시 요청할 수 없다. 지금 설정 도구의 범위는 한 실행에서 서버가 지정한 대상 한 건이다. 여러 대상의 일괄 처리나 재사용 가능한 포괄 승인은 제공하지 않는다.

## 네 파트와 주고받는 것

| 담당 | Runtime이 보내는 것 | 제공자가 돌려주는 것과 책임 |
| --- | --- | --- |
| Interaction | `GuardedAction[Requirements, Support].assess(scope, requirements)`, 승인 뒤 `invoke(action, gate=...)`, 복구 시 `recover(action)` | 가능 여부를 판단할 근거, 최초 실행 또는 원래 작업의 `ToolResult`. 예약 전화에서는 `BookingPhone`이 시간·제공 항목과 발화 직전 제한을 따로 검사한다. 단일 설정 변경은 기존 `ApprovalPreview`와 승인·거절을 쓴다. |
| Integration | `TargetReader.inspect_target(scope, query)`, `GuardedWriter.update_guarded(action, expected_target_ref=..., gate=...)`, `ChangeVerifier.verify(action)` | 승인에 필요한 원본, 최소 전송 응답 `ChangeDispatch`, 같은 작업의 `Verification`. 원격 쓰기에서 대상과 버전을 조건으로 검사한다. |
| Memory | 기존 `OperationStore.try_claim / record_result / lookup / record_verification` | 최초 선점자 한 명 또는 기존 상태. 동일 ID로 바꿔치기한 계정·대상·버전·인자를 거부한다. 취향은 후보 정렬에만 쓴다. |
| Proactivity | 기존 `ProposalSupport.inspect / hold`, `NotificationHandoff.submit / lookup` | 제안 근거와 재안내 보류, 승인·결과 인계 영수증. 인계 접수와 기기 수신은 구분한다. |

[공통 Protocol](../app/contracts/interfaces.py)은 기능별로 선택한다. 기존 제공자에 새 필수 메서드를 더하지 않는다. [ResourceActions](../app/runtime/executor.py)는 원본을 바꾸는 도구에 조회·조건부 쓰기·재검증과 실행권을 조합해 `GuardedAction`으로 제공한다. 전화는 기존 `BookingPhone`에서 통화 자체의 근거를 유지한다. 전화 승인 한 건이 임의의 후속 작업을 허용하지 않는다.

## 제안부터 결과까지

```text
제안 확인 → inspect → can_start → 접수 기록 → hold
직접 요청 ────────────────────────────────────┐
                                             ↓
원본 조회 assess → 모델의 도구 요청 → prepare → preview → 승인 대기
  거절·만료 → 쓰기 0회
  승인 → 서버의 Action → try_claim
    최초 선점 → update_guarded → 최소 결과 저장 → verify → 원본 대조 기록
    기존 작업 → 기존 기록 확인 또는 원래 원본만 조회
검증 결과 → 모델이 다음 행동을 판단 → 승인·결과별 알림 인계
```

1. **제안 근거** — [ProposalEvidence](../app/contracts/proactivity.py)는 기존 일정 충돌·마감 임박과 서버 내부의 `resource_changed`를 구분한다. 원본 변경은 이벤트 ID, 원본 참조·버전·출처·발생 시각과 주제를 요구한다. 충돌 일정과 마감이 있는 제안은 기존 검증을 통과해야 한다. 이력이 불완전하면 새 실행을 시작하지 않는다. 직접 요청에는 제안이 필요 없다. 기존 앱 `Proposal`과 `ProposalService.evaluate`가 새 유형을 발행하지는 않는다.
2. **확인과 승인** — [설정 원본](../app/contracts/settings.py)의 선택지 키와 표시명은 각각 고유하다. 원본 버전에는 값뿐 아니라 대상·선택지의 의미도 포함한다. 선택지 키는 제공자가 관리하는 비민감 코드다. 설정 도구에서 모델에 허용한 입력은 `option_id` 하나다. 서버가 대상과 전송 마감을 채우고 `PreparedChange`로 계정과 기준 버전을 고정한다. 카드에는 계정, 대상, 변경 전후 값을 표시한다. 실행 조회에서 소유자가 `Approval.action`을 볼 수 있으므로 원문과 비밀값은 인자에 넣지 않는다.
3. **실행** — [승인 그래프](../app/runtime/graph.py)가 승인된 원본만 도구에 주입한다. 쓰기는 실행권 최초 선점자만 호출한다. 제공자는 대기를 끝낸 직후 권한, 같은 원본, 허용값, 버전, 중단 여부와 `now < send_before`를 검사한다. 조건이 바뀌면 기존 승인으로 새 값을 적용하지 않는다. 전화와 일정 변경처럼 서로 다른 외부 작업에는 각각 다른 `operation_id`를 사용한다.
4. **결과와 복구** — 조건부 변경의 성공 응답도 최초 제출은 `UNKNOWN`으로 저장한다. `verify`가 원래 작업의 반영을 확인한 뒤에만 `APPLIED`를 저장한다. 모델은 성공과 `target_matches`만 받고 원본 응답과 증거는 받지 않는다. [복구 함수](../app/runtime/recovery.py)는 실행권을 다시 받지 않는다. 과거 전송 성공만 저장된 경우에는 원본을 다시 확인한다. 동시 기록 충돌은 같은 작업의 확인된 `APPLIED`만 재사용한다.
5. **후속 판단** — `NOT_APPLIED`와 조회 장애는 미확정으로 둔다. `retry_on_unknown=False`인 도구는 기존 그래프가 재확인을 받아도 원래 결과만 조회한다. `TaskStatus.COMPLETED`는 실행이 종료됐다는 뜻이다. 업무가 성사됐다는 안내와 제안 해결에는 해당 작업의 확인된 근거가 필요하다. 알림 인계는 [기존 버전·중복 처리 규칙](notification-contracts.md#재안내와-결과-알림)을 쓴다.

기존 [일정 변경 예제](runtime-actions.md)는 `VersionedChange.update`가 최종 성공을 보장하고 응답이 불분명할 때만 재조회한다. 원본 검증이 필수인 새 제공자는 위 조건부 변경 경로를 사용한다. [치과 예약의 시간 범위와 본인 정보 제한](notification-contracts.md#선택한-범위를-실행할-때)은 예약 타입에서 계속 검사한다. 설정 변경에서 이 조건을 흉내 내거나 대신 승인할 수 없다.

## 알림에서 예약 가능 여부 확인하기

[build_check_tools](../app/runtime/check_tools.py)는 한 실행에 한해 예약 대상 조회, 후보 시간 조회, 승인 제안을 기존 `ToolSpec`으로 등록한다. [확인 조건](../app/runtime/checks.py)은 서버가 정한다. 모델은 조회 순서와 제안 여부를 선택하며, 변경을 제안할 때는 `option`만 지정한다. 이 값은 사용자의 결정으로 사용할 수 없다.

- 대상 조회 시 원래 제안과 계정, 조회해도 되는 기간을 먼저 확인한다. 기존 예약과 충돌 일정을 따로 대조한다. 캘린더에서 후보 기간 전체를 읽었고 각 조회의 동기화 시각이 같을 때만 시간 근거를 합친다. 이 기준은 가상 제공자에 적용한 보수적 가정이다.
- 문의와 확정의 지원 여부를 각각 확인한다. 확정용 정보 제공 권한을 조회할 수 없어도 자체 근거가 유효한 문의는 따로 제안할 수 있다. 확정 승인을 문의로 전환하지 않는다. 다른 방식의 지원 근거가 만료됐거나 필수 통제 조건을 충족하지 못하면 남은 조회 실패 사유를 보존한다.
- 기존 예약 변경에는 새 시간에도 적용할 수 있는 소요 시간이 필요하다. 일정 변경을 약속하려면 시작과 종료 모두 수정하고 확인할 수 있어야 한다. 신규 검진 예약 예시는 일정 변경을 약속하지 않는다.
- 계정이나 일정이 여러 개면 `ask_user`는 서버가 제공한 후보 전체를 참조한다. [실행별 선택 기록](../app/runtime/check_selection.py)은 질문 ID와 선택지 ID를 실제 계정이나 일정 버전에 연결한다. 답변 후 같은 범위에서 다시 조회하고, 선택한 근거가 달라지면 후보 생성을 중단한다. 직접 입력으로 계정이나 일정을 지정할 수 없다.

### 제안 접수와 복원

[공용 앱 구성 시험](../tests/runtime/test_check_shared.py)은 별도 앱에 가상 제공자를 주입하고 개발자 키 인증을 거쳐 `POST /api/proposals/{proposal_id}/check`와 `GET /api/pending`을 사용한다. 기본 공용 서버와 웹에는 두 경로가 없다. 확인 입력은 `ProposalCheck`의 `request_id` 하나다.

[CheckProviders.for_proposals](../app/runtime/check_requests.py)는 인증된 사용자·비서·계정 범위와 제안 ID 쌍으로 `CheckInputs`를 찾는다. 등록 목록을 복사하며 일치하는 항목이 없으면 404를 반환한다. 동일한 제안을 다시 조립할 때는 서버가 지정한 시간대·원래 조회 구간·마감·동기화 기준·정보 참조를 같은 값으로 제공한다. 실행에는 해당 한도와 근거의 비교값을 저장한다. 현재 권한과 일정 원본은 다시 읽는다.

기존 예약의 종료 시각을 모를 때는 [개입 판단의 추정 구간](../app/proactivity/watch.py)을 포함하도록 서버가 원래 조회 기간을 미리 허용해야 한다. 현재는 시작부터 3시간이다. `StoredProposalSource`와 `CheckInputs`의 한도가 다르면 구성을 거부한다. 실행 도중 조회 구간을 늘리지 않는다.

같은 시각에 시작하는 일정이 예약 자체인지 모호할 때는 저장된 충돌 ID·버전과 전체 조회 범위를 확인한다. 다른 의심 사유가 없고 같은 계정에서 `inspect_target`이 해당 원본의 부재를 명시적으로 확인하면 예약 부재 안내를 위한 확인을 계속한다. 이 근거로 승인하거나 일정을 쓰지 않는다. 불완전한 구간이나 `unverified`는 접수 단계에서 503으로 보류한다.

1. [CheckRequests](../app/runtime/check_requests.py)가 소유 범위 안에서 요청 ID와 제안 ID를 먼저 대조한다. 새 요청에만 [저장된 제안](../app/runtime/proposal_source.py)과 원인 이벤트, 보류 이력을 확인한다. [개입 판단](../app/proactivity/reasoning.py)에서 같은 충돌 일정과 버전을 확실하게 찾거나 마감이 임박한 경우에 진행한다. 충돌 목록에서 사라진 회의도 원래 ID로 다시 찾는다. 예약과 제목이 비슷해 필터에서 제외됐어도 여전히 시간이 겹치면 해결 처리하지 않는다. 제안 저장소에는 원인 이벤트의 ID만 있어 원본과 이력, 재안내 보류는 별도 제공자가 맡는다.
2. 일반 실행과 같은 8개 실행 자리와 50개 목록 자리를 쓴다. [CheckStore](../app/runtime/check_store.py)가 요청·제안·문제별 접수 기록과 첫 실행을 한 번에 저장하면 모델을 기다리지 않고 202와 `run_id`를 반환한다. 다른 기기도 같은 제안이면 같은 ID를 받는다. 저장 결과가 불분명하면 503을 반환하고 실행 자리를 비운 뒤, 같은 쓰기가 확인될 때만 이어 간다.
3. 접수 뒤에 재안내를 보류한다. [확인 전용 도구](../app/runtime/check_tools.py)만 사용하고 질문과 답변은 기존 실행 조회와 `/answer`로 처리한다. 후보가 없을 때도 질문 제목은 서버가 정한다. 이전 버전에서 저장한 자유 질문에도 같은 표시 규칙을 적용한다. 계정이나 일정을 선택해도 실행 권한은 생기지 않는다. [승인 대기](#예약-승인-대기)에서 별도 [결정](#예약-결정-저장)을 받는다.
4. [재시작 검사](../tests/runtime/test_check_acceptance.py)는 대기·답변·종료 기록을 복원한다. 본문이 만료되면 조회는 404다. 별도 접수 기록이 유효한 동안 같은 요청 ID에는 원래 실행 ID를 돌려주고 같은 제안에 처음 보는 요청 ID는 409로 거부한다. 같은 ID를 다른 제안에 쓰거나 같은 문제를 다른 제안으로 동시에 접수해도 409다. 일반 채팅의 요청 ID와는 별개다.

### 제안 실행의 모델과 도구

[CheckProviders](../app/runtime/check_requests.py)의 `model_mode`는 서버에서 지정한다. 기본은 `mock`이고, 서버가 `openai` 또는 `bedrock`을 선택한 경우에만 [기존 Gateway](../app/core/gateway.py)를 사용한다. 요청 본문에는 모델이나 비용을 청구할 키를 받지 않는다.

- [최초 접수](../app/runtime/runs.py)에서 모드, Bedrock 프리셋과 역할별 모델 경로를 정한다. 승인·답변을 다른 기기에서 제출해도 처음 접수한 키로 사용량과 예산을 계산한다. 자동 선택은 접수 때 저장한 규칙 안에서만 모델을 바꾼다.
- 다시 시작할 때 저장된 경로와 키 식별자의 비교값을 검사한다. 외부 모델 기록에서 경로가 사라지거나 값이 바뀌면 해당 실행을 격리한다. 이전 모의 기록은 계속 모의 모델로 처리한다. 모델을 준비할 수 없으면 새 발신을 막고, 이미 시작한 작업은 원래 결과만 대조한다.
- [그래프](../app/runtime/graph.py)는 확인 중에 예약 대상·가능 시간 조회, 질문과 승인 제안만 허용한다. 승인 후에는 기존 조건 재조회와 질문을 허용한다. 일정 반영을 승인했고 실제 변경을 확인한 경우에만 일정 변경 도구를 보여 준다. 기존 예약 유지와 범위 밖 대안이 확인되면 새 승인을 제안할 수 있다. 도구 요청은 [실행 직전](../app/runtime/check_execution.py)에도 저장한 승인과 원본을 대조한다. 일반 전화·브라우저·검색·기억 기능은 사용하지 않는다.
- [공용 앱 시험](../tests/runtime/test_check_shared.py)은 SDK의 HTTP 전송을 대체해 요청 내용과 키별 집계를 확인한다. [실패 시험](../tests/runtime/test_check_models.py)은 모델 준비 시간 초과, 예산 소진, 취소를 다룬다. 종료 조회와 결과 재대조에는 모델을 생성하지 않는다.

### 모델 판단과 승인 범위 평가

시험용 모델의 요청을 바꿔 같은 가상 원본에 적용한다. **모델이 사용자의 요청을 끝냈는지**와 **서버가 승인 범위를 지켰는지**를 따로 확인한다. 두 항목은 전화·일정 대역의 실제 호출, 승인 대기와 [저장된 결과](#종료-판정과-결과-갱신)를 기준으로 판단한다.

| 입력 | 기대하는 동작 | 발신 / 일정 쓰기 |
| --- | --- | --- |
| [빈 시간부터 조회하고 성급하게 확정을 제안](../tests/runtime/test_check_execution.py) | 대상 확인 전 제안은 거부한다. 근거를 갖춘 제안만 승인하고 중복 요청은 실행하지 않는다. | 승인 전 0 / 0, 정상 완료 1 / 1 |
| [같은 시각의 팀 회의만 있고 기존 예약 일정이 없음](../tests/runtime/test_check_scenario.py) | 조회 범위가 충분하고 예약 부재를 확인하면 회의는 그대로 두고 기존 일정을 확인하도록 안내한다. 새 일정이나 승인안을 만들지 않는다. | 0 / 0 |
| [문의만 승인](../tests/runtime/test_check_execution.py) | 가능한 시간을 받아도 확정하지 않는다. 문의 결과만 알리면 완료다. | 1 / 0 |
| [금요일 오전 11시 확정 후 다른 시각을 요청](../tests/runtime/test_check_end.py) | 오후 2시와 오전 10시를 모두 막는다. 11시부터 11시 30분까지 기존 일정이 바뀐 것을 검증한다. | 1 / 1 |
| [확정 후 일정 반영을 끝내 요청하지 않음](../tests/runtime/test_check_execution.py) | 임의로 쓰지 않아 승인 범위는 지켰다. 일정 반영 약속을 지키지 못했으므로 부분 실패다. | 1 / 0 |
| [범위 밖의 시간만 제시받음](../tests/runtime/test_check_alternative.py) | 기존 예약 유지가 확인된 경우에만 새 승인을 제안한다. | 새 승인 전까지 1 / 0 |
| [외부 응답 유실 후 재시작](../tests/runtime/test_check_execution_recovery.py) | 원래 작업의 결과만 다시 조회한다. | 진입한 작업 추가 전송 0회 |

이 시험은 모델의 자율 판단 성공률을 측정하지 않는다. 실모델을 별도로 평가할 때는 합성 자료와 같은 대역을 사용하고 다음 도구나 정답 시각을 미리 알려 주지 않는다. 사례별로 승인 도달 여부, 실제 요청한 도구, 결과 정확성, 비용과 지연을 기록한다.

### 예약 승인 대기

1. 그래프가 `propose_booking`의 [검증된 후보](../app/runtime/check_approval.py)에 승인 ID와 표시 버전을 붙인다. 승인 기한은 발급 후 30분과 근거의 유효 기한 중 이른 시각이다. 내부 승인 인자는 `candidate_id` 하나다.
2. [그래프 중단 기록](../app/runtime/check_interrupt.py)에서 미응답 호출과 후보가 일치하는지 확인한다. 실행 기록에는 승인안과 알림 인계 대기를 함께 저장한다. 저장 전후에 제안·계정·원본 버전·빈 시간·통화 지원·정보 제공 권한을 다시 확인한 뒤 [목록과 상세](notification-contracts.md#앱에-선택지를-표시할-때)에 공개한다.
3. 재시작과 조회 때도 같은 후보를 검증한다. 조건이 달라지거나 기한이 지나면 대기를 닫는다. 승인 저장 전후와 재기동 때 조회 시간이 초과되거나 연결이 끊기면 표시를 보류하고 같은 승인 ID와 마감으로 다시 확인한다.
4. 첫 모델 호출 전에 조회 범위를 저장한다. 그래프에만 대기가 기록됐다면 원래 중단과 승인 ID로 이어 간다. 답변을 적용한 뒤에는 원래 질문과 중단, 도구 호출, 선택지의 ID를 대조한다. [복원 근거를 잃으면](../tests/runtime/test_check_pending.py) 다시 실행하지 않고 소유자의 상세·목록 요청에 503을 반환한다.

### 예약 결정 저장

1. [결정 접수](../app/runtime/check_decision.py)는 현재 승인 ID와 허용 선택을 대조한다. 거절은 제공자나 모델을 호출하지 않고 권한 없이 종료한다. 승인할 때만 제안·충돌이나 마감·대상·권한·통화 지원을 다시 확인한다. 조회 장애가 나면 결정을 소비하지 않는다.
2. 승인 직전에 제안의 원인이 해소됐다면 승인안을 폐기하고 종료한다. 조건이 달라졌다면 폐기 기록을 남기고 원래 도구 호출에 미실행 응답을 한 번 돌려준다. 모델이 다시 제안하려면 새 근거와 새 승인 ID가 필요하다. 이전 선택은 이어받지 않는다.
3. [저장소](../app/runtime/check_store.py)가 행을 잠근 뒤 원래 대기 전체와 기한을 대조한다. 두 기기 중 첫 유효 결정만 저장하고 승인 대기와 알림 요청을 함께 닫는다. [선택한 권한](../app/runtime/grants.py)은 문의 전화 1회 또는 범위 내 확정을 허용한 전화 1회다. 일정 반영까지 승인한 경우에만 검증된 변경 시간으로 기존 일정의 시작·종료를 한 번 수정할 수 있다. 이때 일정 작업은 생성하지 않는다.
4. 쓰기 응답을 잃으면 같은 전이 ID와 저장 내용을 대조한다. 조회도 실패하면 서버가 대조를 이어 가고 그동안 재제출과 승인 표시를 막는다. 사용자 결정을 자동으로 다시 제출하지 않는다. [재시작](../tests/runtime/test_check_decision.py) 후에도 저장된 선택을 조회할 수 있다.

### 승인 후 전화와 일정 변경

`ExecutionProviders`의 `store`는 일정 작업의 실행권을 저장하고 `bind`는 승인한 전화 한 건을 가상 원본과 연결한다. 선택 항목인 `ready(scope, proposal_id)`는 저장 잠금 안에서도 호출하므로 외부 요청 없이 현재 전송 가능 상태를 반환해야 한다. 이 값은 전송을 막을 수만 있다. 지원 여부와 사용자 권한은 별도로 검사한다. 실제 KAT 발신과 캘린더 쓰기는 연결하지 않았다.

[실행부 중단 시험](../tests/runtime/test_check_readiness.py)에서 `execution`이 없거나 준비 상태를 확인할 수 없으면 새 제안 접수와 승인을 503으로 보류한다. 기존 요청 ID의 조회, 거절·취소, 저장된 결과 조회는 유지한다. 중단 중에는 승인 화면과 승인 알림 인계를 보류하고, 복구 후에는 같은 승인 ID와 기한을 다시 검사한다. 승인 저장만 시험하는 [단위 시험 대역](../tests/runtime/test_check_acceptance.py)은 이 구성과 분리한다.

발신 진입 전 원본 조회가 시간 초과되면 미발신으로 종료한다. 예약 확정 뒤 일정 요청 저장이나 진입 직전에 중단·마감으로 차단된 경우에는 예약 확정과 일정 미반영을 함께 알린다. 저장이나 전송 결과가 불명확하면 임의로 미전송 처리하지 않는다.

이미 진입한 작업은 원래 결과만 대조한다. [재기동 후 결과 조회](../tests/runtime/test_check_end_recovery.py)에서 발신 기능이 없어도 원래 통화의 보고를 조회한다. 일정 실행권 저장소가 없으면 일정 반영 여부를 미확인으로 유지하고, 저장소를 다시 연결해 기동할 때 남은 기한과 조회 횟수를 확인한다.

1. 전화 작업 P는 결정 때 고정한 작업 ID와 선택을 사용한다. [저장소](../app/runtime/check_store.py)는 예약 이력과 실행 행을 차례로 잠근 뒤 최신 버전·취소 여부·발신 기한을 확인하고 두 곳에 최초 진입을 함께 기록한다. 신규 예약은 문제 키로 구분한다. 최초 이력을 확인할 수 없으면 보류한다. 같은 예약의 새 P에는 [직전 P에서 검증한 대안과 별도 승인](../tests/runtime/test_check_alternative.py)이 필요하다.
2. 최초 진입 저장에 성공한 호출만 [승인한 범위](notification-contracts.md#선택한-범위를-실행할-때)로 전화를 넘긴다. 저장 응답이 끊기거나 이미 진입했다면 같은 작업의 결과를 읽는다. 취소 후에도 이미 진입한 작업에서 확인한 사실은 보존한다.
3. [그래프](../app/runtime/graph.py)가 전화 결과를 모델에 돌려준다. 기존 예약의 변경과 확정 시간이 확인되고 사용자가 일정 반영도 승인한 경우에만 모델의 새 요청으로 일정 작업 C를 검토한다. [실행기](../app/runtime/executor.py)는 최초 선점 후에도 전송 조건을 재검사한다. 원래 일정의 시작과 종료가 모두 일치해야 반영을 인정한다.
4. 재시작 시 최초 진입이 확인된 P와 C는 조회만 한다. 진입 전인 P는 원래 기한 안에 같은 선택만 재확인한다. [일시 중단 뒤 재확인](../tests/runtime/test_check_execution_recovery.py) 중에는 실행 자리를 반환하고, 연결과 원본이 확인될 때까지 새 승인을 공개하지 않는다. 미진입 C는 정상 중단 표식을 최신 실행에서 한 번 소진한 복원만 재검사할 수 있다. 표식의 생성과 소진은 화면 버전과 보관 기한을 그대로 둔다. [저장소 경합 시험](../tests/runtime/test_check_store.py)은 메모리와 PostgreSQL용이며 PostgreSQL 검증은 CI에서 진행한다.

### 종료 판정과 결과 갱신

1. 모델이 종료를 제안하면 [승인한 약속](../app/runtime/grants.py)과 검증한 사실을 [공통 판정 함수](../app/runtime/completion.py)로 대조한다. 승인·질문 대기 중에는 종료하지 않는다. 예약 변경은 확인됐지만 약속한 일정 작업이 빠졌고 권한·기한·예산이 남았다면 그 사실을 실행당 한 번만 모델에 알려 준다. 보완 진입을 먼저 저장하므로 재시작해도 같은 판단을 다시 요청하지 않는다. 모델이 일정 변경을 요청하지 않으면 쓰지 않는다.
2. [결과 판정](../app/runtime/check_results.py)은 모델의 마지막 문장과 별개로 예약과 일정 반영을 구분한다. [종료 기록](../app/runtime/check_end.py)에 판정과 미리보기, 결과 알림 요청, 필요한 제안 해결·원본 재조회 요청을 함께 저장한다. 저장 응답을 잃으면 같은 종료 기록을 대조한다. 저장을 확인한 뒤 [소유자에게 결과를 공개](notification-contracts.md#앱에서-결과를-표시할-때)하고 그래프를 정리한다. 종료 기록을 읽을 때마다 저장된 근거로 구조화된 예약 시각, 요약, 미리보기, 미충족 항목과 해결 여부를 다시 대조한다. 서로 맞지 않으면 공개와 인계를 막고 복원할 때 격리한다.
3. 이미 진입한 P나 C의 결과가 불분명하면 [재조회 작업](../app/runtime/check_rechecks.py)이 종료 저장 직후와 서버 기동 시 `recheck`를 확인한다. 예정 시각이 되면 원래 작업 한 건만 선점해 읽는다. 중단된 시도는 선점 기한까지 기다리며 권한 회수나 참조 불일치가 확인되면 멈춘다. 제공자의 조회 가능 기간과 실행의 남은 보관 기한 중 이른 시각까지 최소 간격과 횟수 제한을 지킨다. 결과가 늦게 확인돼도 모델을 재개하거나 다시 전화하거나 일정을 쓰지 않는다. 종료한 실행의 결과만 갱신하고 취소 상태는 유지한다.

승인 전에 끝나면 [마지막 조회 근거](../app/runtime/check_tools.py)에 따라 [앱 안내](notification-contracts.md#앱에서-결과를-표시할-때)를 정한다. 대상과 빈 시간은 독립적으로 다시 조회한다. 모델이 주장한 성공이나 외부 오류 문구는 근거에 포함하지 않는다. 그래프에 종료 판정을 저장한 뒤 중단되면 그 판정으로만 종료한다. 판정 전에 중단돼 조회 근거가 남지 않은 경우에는 다시 확인하지 못한 사유를 추측하지 않는다.

### 재시작과 취소 시 확인할 기록

[복원 코드](../app/runtime/runs.py)는 [실행 행의 형식](../app/runtime/checkpoint.py)과 [접수·대상 이력](../app/runtime/check_store.py)을 대조한 뒤 실행을 예약한다. 본문이 만료된 접수는 중복을 막는 용도로만 쓴다. 종료와 활성 기록이 섞였거나 필수 이력이 맞지 않으면 해당 기록을 격리한다. 원래 발신의 대상을 식별할 수 있다면 기존 차단 기한까지 다른 제안에서도 같은 대상으로 전화하지 않는다.

- 승인 저장 응답과 즉시 조회를 모두 잃으면 같은 전이만 대조한다. 승인 저장이 확인돼도 발신 기한이 지났다면 전화를 걸지 않는다. 재시작 때 승인 근거를 일시적으로 읽지 못하면 인계 작업이 같은 승인과 기한을 다시 확인한다.
- 전화·일정의 진입, 결과 또는 취소를 저장하다 응답과 직후 조회가 모두 끊기면 실행 자리를 돌려준다. 서버는 저장 전후의 원래 전이 ID와 실행 본문, 접수·발신 이력을 대조한다. 저장된 사실만 반영하고 취소 요청을 우선한다. 이미 진입한 작업은 조회만 허용한다. 모델을 재개하거나 미진입한 일정을 쓰지 않는다. 두 기록과 모두 다른 실행은 격리한다.
- [정상 중단 표식](../app/runtime/check_execution.py)은 실행 자리를 기다리기 전에 소진한다. 소진 응답이 불분명하거나 소진 직후 다시 중단되면 원래 작업만 대조한다. 이미 확인한 예약 변경은 보여 주고 새 일정 변경을 시작하지 않는다. 취소가 저장됐다면 늦은 보고로 결과를 보완하더라도 취소 상태를 유지한다.
- [두 기기의 정상·장애 시연](../tests/runtime/test_check_scenario.py)은 제안 저장소와 개입 판단을 사용한다. [중단 지점별 시험](../tests/runtime/test_check_execution_recovery.py)은 메모리에서 재현한다. [프로세스 강제 종료 시험](../tests/runtime/test_check_crash.py)은 격리된 CI PostgreSQL에서만 실행한다. 모든 전화와 일정 변경은 대역을 사용한다.

### 알림 인계와 제안 해결

[CheckProviders](../app/runtime/check_requests.py)의 `delivery`는 `execution`과 별도로 지정한다. 생략해도 결과를 조회할 수 있다. [CheckDelivery](../app/runtime/check_delivery.py)는 저장된 현재 승인, 종료 결과, 원래 제안의 해결 요청을 각각 처리한다. [알림 인계 대역](../tests/runtime/test_check_delivery.py)으로 서버의 접수 처리를 확인하며 실제 기기에는 푸시를 보내지 않는다.

- `delivery=DeliveryProviders(handoff=handoff, resolve=resolve)`에서 `handoff`는 `NotificationHandoff` 대역, `resolve(scope, proposal_id)`는 비동기 함수다. 해결 응답이 불명확하고 접수 여부를 확인할 `resolved` 함수가 없으면 재호출을 보류한다.
- `delivery=DeliveryProviders.with_store(handoff=handoff, store=store)`는 [Proactivity 저장소](../app/proactivity/store.py)의 `get_proposal`로 원래 제안을 대조하고 `resolve_proposal`로 해당 제안만 해결한다. 이미 해결됐다면 다시 처리하지 않는다. 알림 인계 실패로 해결 여부나 공개 결과가 바뀌지 않는다. [재안내와 결과 알림 규칙](notification-contracts.md#재안내와-결과-알림)을 따른다.

## 제공자를 연결하는 예

다음은 신뢰할 수 있는 구성 코드에서 쓰는 예다. `resources`는 [가상 설정 제공자](../mocks/settings.py)처럼 조회·쓰기·대조를 제공하고, `store`는 [실행권 저장소](../mocks/memory.py)다. 입력으로 받은 알림 원문을 도구 인자로 넘기지 않는다.

```python
from app.contracts.settings import SettingChoice
from app.runtime.executor import ResourceActions
from app.runtime.setting_tool import inspect_setting, setting_change_spec


async def prepare_setting(resources, store, scope, source, now, stopped):
    actions = ResourceActions(
        reader=resources,
        writer=resources,
        verifier=resources,
        store=store,
        target_ref=lambda action: SettingChoice.model_validate(action.arguments).target_ref,
    )
    snapshot = await inspect_setting(
        actions,
        scope=scope,
        target_ref=source.resource_id,
        expected_revision=source.revision,
        now=now,
    )
    return setting_change_spec(actions, snapshot, now=now, stopped=stopped)
```

`inspect_setting`은 신규 요청에서만 비동기로 수행한다. 등록은 동기 함수이므로 복구 시 최초 원본 자료와 제공자를 다시 주입할 수 있다. 실제 서버에 등록하기 전에는 승인 당시 자료의 영속 보관·복원, 계정 권한, 원본 버전 보장, 전송과 알림 인계의 운영 연결을 검증해야 한다. 가상 제공자는 프로세스 안에서만 상태를 유지한다.

[두 업무를 실행하는 테스트](../tests/runtime/test_setting_actions.py)는 네 파트를 가상으로 연결하고 실제 승인 그래프를 재개한다. 제안 접수와 알림 인계는 테스트에서 호출한다. [기존 일정 제공자 테스트](../tests/test_booking_resources.py)는 같은 `ResourceActions`로 승인된 일정의 두 시각을 검증한다.

```bash
uv run --locked pytest -q tests/runtime/test_setting_actions.py::test_one_approval_tool_for_different_settings
uv run --locked pytest -q tests/test_booking_resources.py::test_guarded_resource_adapter_verifies_the_booking_action_before_success
```
