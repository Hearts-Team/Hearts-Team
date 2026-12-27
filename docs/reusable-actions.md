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
