# 일정 변경의 모듈 간 호출 규격

**적용 범위** · 가상 일정으로 승인과 중복 방지, 실행 중단 후 복원을 검증했습니다. 실제 Google Calendar 변경 도구는 서버에 등록하지 않았습니다.

여기서 설명하는 `execute_change`는 제공자의 성공 응답으로 완료를 판단할 수 있는 기존 경로입니다. 전송 직전 검사와 성공 후 원본 대조가 모두 필요한 변경은 [ResourceActions의 실행·복구 규칙](reusable-actions.md#제안부터-결과까지)을 따릅니다. 두 경로 모두 같은 `OperationStore`를 사용합니다.

**“오후 2시 면접을 3시로 옮겨 줘.”** 이 요청에서 사용자의 승인은 Runtime이 검사합니다. Memory가 같은 작업에 실행권을 한 번만 내주면 Runtime이 Integration을 호출합니다. Integration은 그 시점에도 계정 권한과 일정 버전이 유효한지 확인합니다.

| 담당 | 구현할 내용 | 맞춰 볼 곳 |
|---|---|---|
| [Interaction](#interaction) | 기존 승인 화면에 일정 변경 표시 추가, 결정 전송과 결과 구분 | [playground.js](../app/web/playground.js) |
| [Memory](#memory) | `OperationStore` 비동기 메서드 4개를 영속 저장소로 구현 | [FakeOperationStore](../mocks/memory.py) |
| [Integration](#integration) | `CalendarIntegration` 비동기 메서드 2개 구현, 변경 전 조회 결과 제공 | [FakeCalendarIntegration](../mocks/integration.py) |
| [Runtime](#runtime) | 대상 계정과 조회 결과 연결, 실제 구현 주입 및 승인 도구 등록 | [도구 예제](../mocks/runtime.py) |
| [Proactivity](#proactivity) | 이번 변경에 필요한 신규 함수 없음 | [업무 모델](../app/contracts/task.py) |

```text
일정 조회 → Runtime이 승인안 생성 → Interaction이 사용자에게 표시
                                      ├─ 거절·만료 → 변경 없이 종료
                                      └─ 승인 → Runtime이 Memory.try_claim 호출
                                                   ├─ 최초 실행권 → Integration.update → Memory.record_result
                                                   ├─ 진행 중 → 재전송 금지
                                                   └─ 기존 기록 → 결과 확인

실행 중단 후 복원 → Memory.lookup → 미확정 기록만 Integration.verify → Memory.record_verification
```

## 공통 입력과 식별자

[Action](../app/contracts/action.py)은 Runtime이 구성합니다. 아래는 가상 데이터로 만든 `Action` 예시입니다. **클라이언트가 승인 시 전송하는 본문은 Interaction 절의 두 필드뿐입니다.**

```json
{
  "operation_id": "00000000-0000-4000-8000-000000000001",
  "task_id": "00000000-0000-4000-8000-000000000002",
  "scope": {
    "user_id": "00000000-0000-4000-8000-000000000003",
    "assistant_id": "00000000-0000-4000-8000-000000000004",
    "account_id": "00000000-0000-4000-8000-000000000005"
  },
  "tool_name": "update_calendar_event",
  "arguments": {
    "event_id": "e1",
    "changes": {"start": "2030-04-08T15:00:00+09:00"}
  },
  "expected_revision": "r1"
}
```

- `run_id`는 실행 조회·재개, `approval_id`는 사용자가 본 승인안, `task_id`는 업무, `operation_id`는 외부 변경 한 건을 식별하는 UUID입니다. 같은 변경을 복구할 때는 원래 `operation_id`를 유지합니다. 사용자가 새로 요청하면 ID가 달라질 수 있습니다.
- `scope`는 서버가 확인한 사용자·비서·연결 계정입니다. 공통 모델에서 선택 값인 `account_id`와 `expected_revision`도 일정 변경에는 필수입니다. `r1`은 조회 당시 버전의 예시입니다.
- 모델에는 `event_id: str`과 `changes.start`만 공개합니다. `start`는 시간대가 포함된 일시입니다. 첫 예제의 변경 범위는 시작 시각 한 필드입니다. 종료 시각 자동 이동이나 반복 일정 수정은 정하지 않았습니다.
- 데이터 모델은 `app.contracts`, [호출 규격과 실행권 타입](../app/contracts/interfaces.py)은 `app.contracts.interfaces`에서 가져옵니다. 모듈끼리는 Python 객체를 전달합니다.

## Interaction

**Interaction 담당 작업** · [기존 승인 UI](../app/web/playground.js)의 `showApproval(run, approval)`에서 [공통 승인 데이터](interfaces.md#공통-승인-카드)를 읽어 표시하는 작업이 남았습니다. Runtime은 실행 조회 응답의 `approval.preview`에 데이터를 제공합니다. 승인과 거절은 기존 API를 그대로 사용합니다.

| 기존 함수 | 입력 | 반환과 동작 |
|---|---|---|
| `showApproval(run, approval)` | 화면에서 관리하는 실행 객체와 서버의 `Approval` | 반환값을 사용하지 않습니다. 승인 ID별로 카드를 한 번만 그리고 만료 시각과 승인·거절 버튼을 표시합니다. |
| `decide(approved)` | `boolean`으로 승인 또는 거절 | 카드 내부의 비동기 함수입니다. `Promise<void>`로 끝나며 서버의 `RunView`로 화면을 갱신합니다. |

[실행 API](../app/runtime/router.py)는 Playground에서 `/runs`, 개인 키 API에서 `/api/runs`로 시작합니다. 조회와 결정에는 실행을 만든 것과 같은 인증 경로를 사용합니다.

1. `GET /runs/{run_id}/events`의 SSE `approval` 이벤트에는 `run_id`와 `approval_id`가 옵니다.
2. `GET /runs/{run_id}` → `RunView`를 조회합니다. `status == "waiting_approval"`, `approval.status == "pending"`이고 승인 ID가 맞는지 확인합니다. `approval`에는 `approval_id`, `expires_at`, `status`, `action`이 있습니다.
3. 사용자가 결정하면 `POST /runs/{run_id}/decision`에 아래 본문을 보냅니다. 거절은 `false`입니다. 이 일정 도구는 `edits`를 받지 않습니다.

```json
{"approval_id":"00000000-0000-4000-8000-000000000006","approve":true}
```

4. HTTP 200은 결정이 접수됐다는 뜻입니다. 응답은 `RunView`이고 실행은 보통 `running`으로 돌아갑니다. 같은 실행의 SSE `result` 또는 상태 조회까지 따라갑니다. 승인 직후에는 “승인함”으로 표시하고 실제 반영 여부는 최종 결과로 안내합니다. 실행 자체가 끝나도 일정 변경은 미확정일 수 있습니다.

| 상황 | 화면 처리 |
|---|---|
| 404 | 실행이 없거나 접근 범위가 다릅니다. 승인 카드를 닫습니다. |
| 409 또는 응답 유실 | 먼저 같은 실행의 상태를 다시 조회합니다. 이전 결정을 자동 전송하지 않습니다. |
| 422 | 본문의 ID·불리언 타입과 허용하지 않은 수정 필드를 확인합니다. |
| 429 `AGENT_BUSY` | 기존 승인 ID와 만료 시각을 유지하고 만료 전에 다시 시도할 수 있게 합니다. |

**표시 데이터** · [가상 일정 도구](../mocks/runtime.py)는 같은 계정에서 조회한 `CalendarSnapshot`의 계정 표시명, 일정 제목과 기존 시작 시각을 사용합니다. `approval.preview.fields`에 계정·일정·시작 시각을 순서대로 넣습니다. 시작 시각의 `before`는 원본에서, `value`는 `Action.arguments.changes.start`에서 가져와 한국 시간으로 표시합니다. 버전만 제공하는 기존 시험에서는 일정 ID와 새 시각만 표시합니다. 실제 연동에는 같은 버전에서 읽은 표시 정보가 필요합니다.

**완료 기준** · 사용자가 대상과 변경 전후를 확인할 수 있고, 중복 이벤트·연속 클릭·재접속에도 같은 승인안이 두 번 전송되지 않습니다. 거절과 만료, 변경 여부 미확인을 각각 구별합니다.

## Memory

[PersistentOperationStore](../app/memory/idempotency.py)는 PostgreSQL에 실행권과 결과를 보존합니다. 예약 서버를 시작할 때 Runtime 연결 풀로 `await store.setup()`을 호출합니다. 준비하지 못하면 일정 반영을 약속하지 않고 나머지 기능은 그대로 시작합니다. [예약 확정 뒤 본인 일정을 옮길 때](kat-calls.md#시험-번호에만-예약-확정하기)와 휴대폰 시험의 반품·전화·예약 확정·일정 반영에 사용합니다. 미확인 작업은 재실행하지 않고 원본을 대조합니다. DB 오류는 `ConnectionError`로 바꿔 실행부가 다른 전송 오류처럼 미확인으로 처리하게 하고, 로그에는 오류 종류만 남깁니다. 보관 기한과 예외는 [개인정보 문서](privacy.md)를 따릅니다. [FakeOperationStore](../mocks/memory.py)는 한 이벤트 루프에서만 쓰는 대역입니다.

```python
from app.contracts import Action, ToolResult, Verification
from app.contracts.interfaces import ExecutionClaim, OperationStore, StoredOperation


class PersistentOperationStore(OperationStore):
    async def try_claim(self, action: Action) -> ExecutionClaim | StoredOperation: ...
    async def lookup(self, action: Action) -> StoredOperation | None: ...
    async def record_result(self, claim: ExecutionClaim, result: ToolResult) -> None: ...
    async def record_verification(self, action: Action, verification: Verification) -> None: ...
```

`ExecutionClaim`은 `operation_id: UUID`와 `claim_id: UUID`를 가지며 최초 선점자에게만 반환합니다. `StoredOperation`은 `Literal["in_progress"] | ToolResult | Verification`입니다.

| 호출 | 입력 검사와 반환 규칙 |
|---|---|
| `try_claim(action)` | 처음이면 중복 검사와 기록 생성을 원자적으로 처리하고 `ExecutionClaim`을 반환합니다. 같은 작업이 진행 중이면 `"in_progress"`, 이미 처리했다면 저장된 `ToolResult` 또는 `Verification`을 반환합니다. |
| `lookup(action)` | 실행권을 만들지 않고 기존 상태를 반환합니다. **미등록일 때만** `None`입니다. 저장소 장애는 예외로 전달합니다. |
| `record_result(claim, result)` | 작업 ID와 실행권 소유자를 확인하고 최초 결과 한 번만 기록합니다. 성공하면 `None`입니다. `unknown`도 제출 한 번을 소비합니다. |
| `record_verification(action, verification)` | 같은 작업의 미확정 기록에만 재조회 결과를 저장하고 `None`을 반환합니다. 확정 결과는 늦게 온 응답으로 덮어쓰지 않습니다. |

**저장 순서** · `not_applied` 또는 `unknown` 검증이 먼저 도착해도 최초 실행자는 아직 제출하지 않은 결과를 한 번 기록할 수 있습니다. 제출 여부는 이후의 검증으로 초기화하지 않습니다. 검증에서 `applied`가 확인됐거나 `unknown` 이외의 실행 결과가 이미 저장됐다면 늦은 쓰기를 거부합니다. 경합한 쪽은 최초 Action으로 `lookup`합니다. [두 저장 순서의 가상 시험](../tests/test_booking_protocols.py)은 실행권을 다시 발급하지 않는지도 확인합니다.

**충돌 처리** · 같은 `operation_id`에 다른 `scope`, `task_id`, 도구, 인자 또는 버전이 들어오면 기존 기록을 노출하지 않고 `ActionConflict`를 발생시킵니다. 잘못된 실행권과 확정 결과 덮어쓰기도 차단합니다. 실행권과 원본 증거는 모델·화면·로그에 전달하지 않습니다.

예약 경로에서 `CalendarDispatch.for_record(action)`은 원래 작업 ID를 대조해 ID와 판정만 담은 새 `ToolResult`를 만듭니다. 전송 전 차단 근거는 Runtime이 별도 보존합니다. 선점 응답을 잃거나 미등록만 확인한 경우 실패로 단정하거나 재선점하지 않습니다. 조회 시도 순서는 Runtime이 확인합니다. [Memory 대역](../mocks/memory.py)은 관찰 시각이 역행하거나 같은 시각에 근거가 상충하면 거부하고, 뒤늦은 `unknown` 제출이 먼저 저장한 관찰을 지우지 않게 합니다.

대역의 `retention`은 최초 선점부터 세는 조회 보장 기간입니다. 보장 만료 시 `BookingReadError("incomplete")`로 중단합니다. [실행권·취향 시험](../tests/test_booking_memory.py)은 선점 응답 유실과 선점 후 차단, 본인 답의 출처와 적용 업무를 확인합니다. 취향은 후보 정렬이나 추가 확인에만 쓰며 일정 실행권이나 정보 제공 권한을 만들지 않습니다.

[저장소 시험](../tests/memory/lab/test_idempotency.py)은 같은 작업의 동시 선점과 검증, 재접속 후 결과 재사용을 확인합니다. 실행 기록은 그래프 체크포인트 삭제와 분리합니다. 운영 연결 전에 [보관 범위와 기간](privacy.md#저장하는-정보)을 정해야 합니다.

```bash
uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_idempotency.py
```

## Integration

**할 일** · [캘린더 커넥터](../app/integration/connectors/calendar.py)에 `CalendarIntegration`을 구현합니다. Runtime은 승인과 실행권을 모두 확인한 후에만 `update`를 호출합니다. 복구 중에는 `verify`만 호출될 수 있습니다.

```python
from app.contracts import Action, ToolResult, Verification
from app.contracts.interfaces import CalendarIntegration


class GoogleCalendarIntegration(CalendarIntegration):
    async def update(self, action: Action) -> ToolResult: ...
    async def verify(self, action: Action) -> Verification: ...
```

`GoogleCalendarIntegration`은 구현체 이름 예시입니다. 두 메서드 모두 반환 객체에 입력의 `action.operation_id`를 그대로 넣습니다.

### 변경 요청

`update(action)`은 `action.scope`로 계정과 현재 쓰기 권한을 확인하고, `arguments["event_id"]`의 일정에 `arguments["changes"]`를 적용합니다. **쓰기 요청 자체에** `expected_revision` 조건을 붙입니다. 승인 대기 중 일정이 4시로 바뀌었다면 3시로 덮어쓰지 않습니다. 커넥터 내부에서도 쓰기를 자동 재시도하지 않습니다.

[ToolResult](../app/contracts/result.py)의 필드는 `operation_id: UUID`, `outcome: ToolOutcome`, 선택 값 `data`와 `error`입니다. 이 예제는 하나의 필드를 변경합니다.

| 확인한 상황 | `outcome` | Runtime 처리 |
|---|---|---|
| 변경 성공을 확인함 | `succeeded` | 결과 저장 후 종료 |
| 권한 거부·버전 충돌 등 미반영이 확실함 | `failed` | 변경 중단. 새 변경에는 새 조회와 승인 필요 |
| 전송 후 응답을 잃어 반영 여부가 불분명함 | `unknown` | 저장 후 원본 재조회. `TimeoutError`와 `ConnectionError`도 이 경로로 처리 |

### 원본 재조회

`verify(action)`은 같은 계정의 같은 일정을 **읽기만** 합니다. [Verification](../app/contracts/verification.py)의 필드는 `operation_id: UUID`, `verdict: Verdict`, 시간대가 있는 `checked_at`, 선택 값 `evidence`와 `reason`입니다. 필요한 값만 비교하고 외부 응답 전체를 복사하지 않습니다.

| 관찰 결과 | `verdict` | Runtime 처리 |
|---|---|---|
| 현재 시작·종료 시각이 모두 승인한 시각과 일치하고 이 작업의 표식(`operation_id`)이 있음 | `applied` | `succeeded`와 `target_matches=true` |
| 시각만 같고 표식이 없음, 또는 표식은 있지만 그 뒤 시각이 바뀜 | `unknown` | `unknown` 유지. 다른 사람이 같은 시각으로 옮겼거나 적용 뒤 다시 바뀌었을 수 있음. 재전송 금지 |
| 시각이 다르고 원본 버전이 승인 당시 그대로임 | `not_applied` | 지연 반영 가능성이 있어 `unknown` 유지 |
| 다른 버전이거나 원본을 읽을 수 없어 판단 불가 | `unknown` | `unknown` 유지. 재전송 금지 |

기존 [verify(read_event, action)](../app/integration/verification.py)는 **동기 판정 함수**입니다. 새 비동기 메서드 안에서 원본을 읽은 뒤 판정에 재사용할 수 있습니다. 기존 `ReadEvent`는 `event_id: str`을 받아 일정 필드와 `revision`이 든 사전을 반환합니다. 비교 전에 시각 표현을 통일합니다. 현재 판정 함수는 필드 값을 직접 비교합니다.

**완료 기준** · 권한 철회·버전 충돌 시 변경 0회, 성공 후 응답 유실 시 쓰기 총 1회와 원본 재조회로 끝납니다. 승인 전 조회가 제공할 계정·일정 표시 정보와 버전 형식을 Runtime과 맞춥니다. [가상 구현](../mocks/integration.py)으로 먼저 호출 순서를 확인할 수 있습니다.

## Runtime

**할 일** · [승인 그래프](../app/runtime/graph.py)와 실행·복구 함수를 가상 일정 도구에 연결했습니다. 실제 계정 조회와 구현체를 연결하고 [Run._tools()](../app/runtime/runs.py)에 도구를 등록하는 일이 남았습니다.

```python
def prepare(arguments: Arguments) -> PreparedChange: ...


async def execute_change(
    action: Action, store: OperationStore, calendar: CalendarIntegration
) -> ToolResult: ...


async def recover_change(
    action: Action, store: OperationStore, calendar: CalendarIntegration
) -> ToolResult: ...
```

- **승인안 작성** · [가상 도구 예제](../mocks/runtime.py)의 `prepare`는 동기 콜백입니다. 실행 범위에서 미리 조회한 결과로 `PreparedChange(arguments=..., scope=..., expected_revision=...)`를 만듭니다. 조회가 없거나 계정이 다르거나 버전이 비어 있으면 승인안을 만들지 않습니다. `ToolSpec`에는 `needs_approval=True`, `prepare`, `preview`, `recover`를 지정합니다. 이 일정 예제에는 `revise`가 없습니다.
- **승인 후 실행** · `_execute`가 승인 상태를 확인하고 저장한 `action`을 도구에 주입합니다. 도구에서 [execute_change](../app/runtime/executor.py)를 부릅니다. 새 실행권이 있을 때만 `update`를 호출합니다. `"in_progress"`는 `unknown`으로 끝내고 기존 확정 결과는 재사용합니다. 거절·만료 시에는 실행권을 요청하지 않고 일정도 변경하지 않습니다.
- **재개와 복원** · [recover_change](../app/runtime/recovery.py)는 `lookup`부터 시작합니다. 기록이 없으면 `unknown`, 미확정이면 `verify`로 확인합니다. 복구 중에는 실행권을 새로 발급받거나 쓰기를 반복하지 않습니다. 실행권과 원본 증거, 외부 오류 본문은 모델로 보내지 않습니다.
- **연동 전 결정** · 현재 [scope_for](../app/playground.py)는 사용자와 비서만 지정합니다. 서버에서 확인한 계정을 실행 범위에 연결하고 조회·결정·복원 시 같은 소유자 범위를 유지해야 합니다. 실제 계정 조회 결과를 [표시 데이터](#interaction)에 연결해야 합니다.

**완료 기준** · [가상 일정 테스트](../tests/runtime/test_calendar_actions.py)의 동시 요청·응답 유실·실행 복원 시나리오를 영속 저장소와 실제 커넥터의 테스트 환경에서도 통과해야 합니다. 미확정 결과를 사용자에게 완료로 안내하지 않습니다.

## Proactivity

이번 사용자 요청으로 시작하는 일정 변경에는 새로 구현할 함수가 없습니다. 이후 선제 제안을 연결할 때는 [Task](../app/contracts/task.py)의 `source="proactive"`로 제안과 실행을 구분하고 같은 Runtime 승인 경로를 거치도록 협의합니다. 제안 생성만으로 일정을 변경하지 않습니다.

## 로컬에서 확인하기

인터페이스와 테스트가 포함된 작업 트리에서 실행합니다.

```bash
uv run --locked pytest -q tests/runtime/test_calendar_actions.py
```

테스트는 가상 캘린더와 메모리 저장소를 사용합니다. 복원 시 저장소는 유지하고 실행 객체를 다시 만듭니다. 실제 PostgreSQL 프로세스 재시작 및 Google Calendar 연동 검증은 남아 있습니다.
