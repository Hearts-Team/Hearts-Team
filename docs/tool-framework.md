# Hearts 공통 Tool 실행 프레임워크

[PR #53](https://github.com/Hearts-Team/Iris-Server/pull/53) 기준 · [등록 규격](../app/contracts/interfaces.py) · [실행 경로](../app/runtime/steps.py) · [실제 등록 위치](../app/runtime/runs.py)

**도구 담당자는 한 번에 수행할 작업과 결과 판정을 구현하고, Runtime은 다음 동작을 언제 실행하고 멈출지 결정합니다.** 새 도구는 `ToolSpec`으로 등록합니다. [그래프](../app/runtime/graph.py)에 도구 이름별 분기를 추가할 필요가 없습니다.

등록한 도구는 [공통 실행 로그](run-logging.md)에 시작·종료와 업무 결과가 자동으로 남습니다. 도구 안에서 여러 단계를 구분할 때만 `log_phase`를 사용하세요.

| 찾는 것 | 읽을 곳 |
| --- | --- |
| 일반 조회·단계형 조회·승인 도구 선택 기준과 모듈별 확인 사항 | [1. 내 도구는 어느 경로를 사용할까?](#1-내-도구는-어느-경로를-사용할까) |
| LangGraph 실행 순서와 상태 전이 | [2. 하나의 LangGraph에서 실행되는 순서](#2-하나의-langgraph에서-실행되는-순서) |
| `ToolSpec`·`StepSpec` 처음 등록하기 | [3. 처음 등록하기](#3-처음-등록하기) |
| 단계형 조회의 종료 조건과 중단 후 복구 | [4. 단계형 조회의 종료와 복구](#4-단계형-조회의-종료와-복구) |
| 클라이언트에서 실행 결과·미리보기 읽기 | [5. 클라이언트에서 결과 읽기](#5-클라이언트에서-결과-읽기) |
| PR 올리기 전 최종 점검표 | [6. PR을 올리기 전 확인할 것](#6-pr을-올리기-전-확인할-것) |

## 1. 내 도구는 어느 경로를 사용할까?

| 먼저 확인할 질문 | 선택 | 등록 값 | 참고 구현 |
| --- | --- | --- | --- |
| 발신, 일정 변경, 메시지 전송처럼 외부 상태를 바꾸나요? | 승인 도구 | `needs_approval=True` | [전화](../app/interaction/phone.py) |
| 조회 중 방금 받은 결과에 따라 다음 행동이 달라지나요? | 단계형 조회 | `needs_approval=False, stepper=StepSpec(...)` | [브라우저](../app/interaction/computer_use/agent.py) |
| 한 번 조회해서 결과를 돌려주면 되나요? | 일반 조회 | `needs_approval=False` | [일정](../app/integration/connectors/calendar.py) · [검색](../app/interaction/web_search.py) |

예를 들어 “두 지점의 운영 시간을 찾아서 한 곳에 예약해 줘”라면 정보 수집과 예약을 별도 도구로 나눕니다. 정보를 찾은 뒤 모델이 구체적인 예약안을 제시하고 사용자의 승인을 받습니다. `stepper`와 `needs_approval=True`를 함께 지정하면 등록에 실패합니다.

### 어떤 모듈을 확인하나요?

| 모듈 | 새 기능을 붙일 때 확인할 것 |
| --- | --- |
| Interaction | 사용자에게 보여줄 초안과 수정 가능한 항목을 정합니다. 브라우저는 한 동작 뒤 관찰한 화면으로 다음 행동을 결정합니다. |
| Integration | 외부 API 호출, 권한 확인과 원본 재조회 방법을 정합니다. 예를 들어 일정 변경 후 실제 일정이 바뀐 시각을 확인합니다. |
| Memory | 쓰기 전 중복 방지에 사용할 식별자와 저장된 결과를 확인하는 방법을 합의합니다. `operation_id`를 어디에 보존할지 명시합니다. |
| Proactivity | 소식 판단처럼 Agent가 직접 선택하지 않는 처리는 일반 함수로 유지해도 됩니다. Agent에 노출할 조회나 변경 동작만 골라 등록합니다. |
| Runtime | 등록 조건, 실행 순서, 승인 대기와 재개, 체크포인트 복구, 종료 이벤트를 확인합니다. |

도구 등록만으로 외부 서비스의 권한 검증이나 Memory의 중복 검사가 자동으로 추가되지는 않습니다.

## 2. 하나의 LangGraph에서 실행되는 순서

```text
reason ─┬─ 일반 조회 ── tools → ToolNode ────────────────────┐
        ├─ 단계형 조회 ─ tools → step_plan → step_execute ──┤
        │                         ↑             │           │
        │                         └─ 더 필요함 ─┘           │
        └─ 승인 도구 ── propose → approve → execute ────────┤
                                  ↕                        │
                         interrupt / resume                │
reason ←─────────────── 도구별 ToolMessage ────────────────┘
  └─ 추가 호출이 없으면 최종 답변 → END
```

- **일반 조회만 요청**하면 여러 건을 병렬로 실행할 수 있습니다. 단계형 조회가 섞이면 요청 순서대로 미완료 호출을 처리합니다.
- **브라우저 한 번**이 페이지를 여러 번 읽어도 상위 모델은 탐색 도중 다시 호출되지 않습니다. 내부 모델이 다음 동작을 고를 수 있고, 검증이 끝나면 원래 호출 ID에 결과 하나가 돌아갑니다. `verify_one()`은 `step_execute` 안에서 실행됩니다.
- **승인 도구가 섞이면** 승인을 먼저 처리합니다. 같은 응답에 있던 다른 도구는 실행하지 않습니다. 통화 결과를 받은 모델이 남은 조회를 다시 요청해야 합니다.

### 개발용 조회 그래프

[Playground의 7c 선택](interfaces.md#playground에서-agent-loop-고르기)은 등록한 가상 일정 조회를 `run_read_request`로 실행합니다. “화요일 일정과 그 장소의 날씨를 확인하고 흐리면 근처 카페도 찾아줘”로 선행 결과와 조건 분기를, “일정 알려줘”로 추가 질문을 확인할 수 있습니다. **7c · 실제 조회**를 선택하면 [웹 등록부](../app/runtime/playground_read.py)가 아래 공개 문서와 본인 일정 중 요청에 명시한 항목을 등록합니다. 기존 `Run`의 실행 추적과 비용 대상을 유지하며 같은 `run_read_request`에 전달합니다. [웹 경로 테스트](../tests/runtime/test_playground_tools.py)에서 실행 범위와 도구 호출을 확인합니다.

오프라인 예시는 `uv run --locked python -m app.runtime.demo --read-loop "월요일 일정과 그 장소의 날씨 알려줘"`로 실행합니다. 월요일과 화요일의 가상 일정과 가상 날씨를 사용합니다. [등록된 조건](#조건부-조회) 밖의 요청이나 장소가 모호한 요청은 보류합니다. 옵션을 생략하면 기존 그래프입니다. 이 옵션은 실제 업체 선택 옵션과 함께 사용할 수 없습니다.

자유 문장에는 [run_read_request](../app/runtime/read_loop.py)를 사용합니다. 기능별 담당 모듈이 허용한 **후보 목록**과 원 업무를 전달합니다. 아래 절차로 해당 요청의 필수 항목을 정합니다.

1. [ReadPlan](../app/runtime/read_plan.py)은 요청별로 공개 후보 이름을 열거합니다. 모델이 구간과 이름을 제안하면 서버가 원문, 전체 범위와 구간을 다시 대조합니다. 번호를 위치로 해석하거나 비슷한 다른 이름으로 고치지 않습니다.
2. 서버가 등록한 `ReadOption.match`는 원 업무와 각 구간을 대조합니다. 명시적인 필수 항목은 `required`, 문맥상 선택 가능한 항목은 `allowed`, 사용자가 직접 선택해야 하는 항목은 `ask`, 범위 밖은 `denied`로 반환합니다. 모델이 누락한 필수 항목은 미실행으로 남습니다.
3. 기능 모듈이 제공한 `coverage(task, labels)`는 선택하거나 누락한 후보의 설명으로 요청 전체를 설명할 수 있는지 확인합니다. 모두 설명할 수 있으면 `complete`, 독립적인 미지원 요청이 남으면 `unsupported`, 부정·조건·제약이나 의도가 불분명하면 `unclear`를 반환합니다. 마지막 경우에는 실행을 보류합니다. 판단 가능한 범위에서만 등록하고 실행 직전에 두 검사를 반복합니다.
4. Runtime은 같은 도구와 인자를 한 번만 실행합니다. 같은 문서의 제목과 설치 명령은 `field`로 구분합니다. 일반 조회는 결과 검증 함수를 등록하고, 단계형 조회는 `observe`에서 원 관찰에 연결한 검증 함수를 돌려줍니다. 최종 결과에 같은 근거가 남아 있어야 합니다. 부분 결과에서는 별도 `partial_answer`가 있는 항목만 확인할 수 있습니다. 브라우저는 줄 구분을 지우므로 관찰한 본문 전체가 단일 패키지의 짧은 pip·npm 설치 명령일 때만 표시합니다. 명령은 실행하지 않습니다.
5. `ReadReport.items`에 항목별 참조, 표시명, 상태와 허용된 답변 또는 중단 이유를 반환합니다. 상태는 달성 `met`, 조건에 따른 정상 생략 `excluded`, 미실행 `missing`, 조회 실패 `failed`, 근거 미확인 `unknown`입니다. 달성한 항목이 있고 나머지가 모두 정상 생략이면 전체를 `completed`로 처리합니다. 미해결 항목이 남으면 `partial_failed`, 달성한 항목이 없으면 `failed`입니다. 목표를 확정하지 못하면 요청 단위로 사유를 표시합니다.

서버가 독립 조회의 필수 항목과 인자까지 확정한 요청은 [run_read_loop](../app/runtime/read_loop.py)를 유지합니다. [판단 함수](../app/runtime/read_decision.py)에는 실행 위치, 조회 항목 참조와 처리 여부, 한도만 넘깁니다. 한 프로세스의 새 실행에 한해 아래 세 가지 행동을 지원합니다.

1. `model`은 기존 Agent의 역할 선택과 Gateway를 거칩니다. 자유 요청의 최초 계획은 실행 전에 한 번 교정할 수 있습니다. 조회 후에는 [재계획 한도](#반복과-재계획-한도)를 적용합니다. 실제 도구 ID와 인자는 Runtime이 붙입니다. 고정 목표 경로는 도구 선택을 요청하며 이전 조회 결과 본문을 다음 선택에서 제외합니다. 재시도·비용 집계는 Gateway를 그대로 따릅니다.
2. `read`는 요청 묶음의 ID, 등록 도구와 허용 인자를 전부 검사하고 미처리 범위만 실행합니다. 같은 범위에 새 ID가 붙어도 다시 읽지 않습니다. 단계형 조회는 관찰 검증 직후 등록한 완료 조건을 확인합니다. [공개 문서 제목](../app/interaction/computer_use/title.py)은 서버가 목적지와 제목 조회를 확정한 경우에만 사용합니다. 자유 문장에서 예상 목적지를 추측하지 않습니다.
3. `finish`는 원 호출에 대응하는 결과와 검증한 항목으로 답변을 구성합니다. 일부만 확인했다면 확인한 사실과 나머지 사유를 함께 반환합니다. 도구가 끝났거나 모델이 답했다는 사실만으로 목표를 달성한 것으로 보지 않습니다.

실행별 관찰과 제안은 메모리에만 둡니다. 외부 변경·승인·자유 입력 재개, 사용자 계정 브라우저, 대기 복구, 다른 서버로의 인계는 이 경로에서 지원하지 않습니다. 조회 목표와 검증 함수는 서버 내부에서만 구성합니다.

#### 공개 문서와 본인 일정 조회

[ReadTools](../app/runtime/read_tools.py)는 단일 서버에서 7c 조회 세션에 전달하는 등록부입니다. 예를 들어 사용자가 “https://example.com/docs 문서 제목과 설치 명령어 그리고 내일 내 일정 알려줘”라고 요청하면 기존 `browser_use` 한 번과 `get_schedule` 한 번으로 세 항목을 확인할 수 있습니다. 실제로 실행할 항목은 모델 제안과 원 요청을 대조해 결정합니다. 아래 호출은 인증한 직접 요청을 받은 서버에서 사용합니다.

```python
from app.runtime.read_session import ReadSession
from app.runtime.read_tools import CalendarDays, PublicDocument, ReadTools

tools = ReadTools(
    owner=task.scope,
    document=PublicDocument(start_url, destination_url, document_revision),
    calendar=CalendarDays(store, received_date_kst, ("오늘", "내일"), calendar_revision),
)
session = ReadSession(
    task,
    model,
    catalog=tools,
    authorize=current_grant,
    limits=limits,
    quotas=quotas,
    quota_subject=subject,
    usage_ledger=key_ledger,
)
report = await session.wait()
```

- 서버가 허용한 출발·도착 주소, 조회할 수 있는 날짜 표현과 원본·제한 순번을 준비합니다. 순번 함수는 변경 시마다 증가하는 현재 값을 읽습니다. 등록하지 않은 표현이나 제약이 섞이면 실행하지 않습니다. 문서와 달력 중 한 기능만 등록할 수도 있습니다.
- `HEARTS_BROWSER=1`인 공개 브라우저에서 요청에 명시된 출발 주소를 엽니다. 주소는 앞뒤 단어와 공백으로 구분하고 쿼리와 조각을 포함하지 않습니다. 도착 주소는 서버가 검증할 때 사용합니다. [문서 검증기](../app/interaction/computer_use/title.py)는 실제 문서의 제목과 설치 명령을 따로 확인합니다. 설치 명령은 본문 전체가 허용된 단일 명령일 때만 표시하고 실행하지 않습니다. 계정 브라우저와 승인·쓰기 도구는 지원하지 않습니다.
- 하위 모델이 별도 대기 한도를 열어도 [송신 직전 검사](../app/core/bedrock_limiter.py)에서 원 실행의 권한·기한·자료 순번과 현재 화면을 다시 확인합니다. SDK가 별도 스레드를 쓰는 경우에도 상위 계획과 브라우저 판단의 등록부 검사는 원 이벤트 루프에서 실행합니다. 원 실행 조건과 Gateway의 모델별 조건을 모두 통과해야 합니다. 중단 시 해당 판단에서 물려받은 검사도 닫힙니다.
- [기존 일정 도구](../app/integration/connectors/schedule.py)는 요청자의 본인 표시용 결과만 사용합니다. 접수 당시 한국 날짜를 기준으로 조회일을 고정합니다. 실패를 빈 일정으로 표시하지 않습니다. 브라우저가 꺼진 경우에도 독립적인 일정은 조회할 수 있습니다.
- [공통 진행 판정](../app/runtime/read_progress.py)은 원 호출 안에서 관찰 순번과 이미 처리한 구간을 구분합니다. 같은 화면의 반복과 이전 화면으로 돌아온 경우를 확인하고 아직 읽지 않은 본문이나 다른 링크가 남으면 탐색을 허용합니다. 순번이 없는 기존 워커에서는 관찰 내용과 실행 순서만 대조합니다. 항목을 모두 확인했다면 다음 모델 판단과 조작은 시작하지 않습니다.
- 중단한 경우 `report.items`에 확인한 사실과 미확인 항목별 사유가 남습니다. 마지막 화면이 비어도 앞서 확인한 항목은 공개 직전까지 원 근거가 유효하면 유지합니다. 도구의 `partial`, 실행 종료 이벤트와 최종 업무 상태는 각각 확인합니다. [모의 관찰 사례](../tests/interaction/computer_use/test_read_tools.py)는 기존 Planner와 Gateway의 역할·호출 귀속 및 도구별 결과를 대조합니다.

기능별 서버 분리 시에는 각 기능이 원 호출과 관찰 버전에 연결한 사실·남은 항목·중단 사유를 돌려주고 원 Runtime이 다음 행동과 최종 결과를 확정합니다. 현재의 함수와 관찰 객체는 프로세스 내부 전용입니다. 분리 전 공통 Runtime에서 발급한 실행권·세대와 영속 기록을 대조해야 합니다. 기본 Playground, Gateway의 모델 선택·재시도·정산, WebSocket은 그대로 유지합니다.

#### 사용자 요청 교체

진행 중인 조회를 바꿀 수 있어야 한다면 원 Runtime에서 [ReadSession](../app/runtime/read_session.py)을 만듭니다. 생성할 때 첫 조회가 시작됩니다. [여행 모듈](../examples/read_trip.py)의 예에서는 날씨를 조회하는 도중 사용자가 일정을 다시 요청합니다.

```python
session = ReadSession(
    task,
    model,
    catalog=lambda current: trip_catalog(current, fetch),
    authorize=current_grant,
    limits=limits,
    quotas=quotas,
    quota_subject=subject,
    usage_ledger=key_ledger,
)
shown = session.target
# 사용자가 보고 있던 대상을 정정 명령과 함께 받는다.
receipt = session.replace(shown, command_id=command_id, goal="일정만 알려줘")
report = await session.wait()
```

- 호출자가 인증한 명시적 정정과 완성된 새 목표를 전달합니다. `current_grant(task)`는 해당 업무와 현재 호출자의 소유 범위, 원 자격 참조, 제한 순번을 서버에서 확인해 `ReadGrant` 또는 `None`을 반환합니다. 등록과 권한 검사 함수는 해당 루프에서 동기적으로 처리할 수 있어야 합니다. 사용자가 이전 화면에서 보낸 대상에 최신 `session.target`을 덮어쓰면 안 됩니다.
- 목표 교체는 새 Task와 Run을 만들고 목표 버전을 올립니다. `replaces`는 바로 이전 Run입니다. 기존 질문과 미시작 조회를 닫고 이전 호출이 끝난 뒤에만 새 그래프를 시작합니다. 원 실행의 종료 이벤트는 `task_cancelled`입니다. 이미 확인한 일정도 새 목표에서 다시 읽습니다. 같은 목표에서 등록한 대체 방법을 적용할 때는 같은 Run에서 `plan_version`과 `run_version`을 올립니다. 새 판단을 시작할 때만 `step_no`를 올립니다.
- 같은 명령 ID와 대상·내용의 재전송은 원 접수 결과만 반환합니다. 실제 실행 성공 여부는 `await session.wait()`로 확인합니다. 질문이 있으면 원 Runtime이 `session.question`과 그때의 대상을 함께 제시합니다. `await session.answer(shown, answer)` 또는 `session.cancel(shown)`을 사용합니다. 이전 입력 버전은 다시 사용할 수 없습니다.
- 실행 중인 일반 조회는 내부 스레드가 남을 수 있어 원 기한까지 반환을 기다립니다. 단계형 도구는 취소 후 세션 종료를 확인합니다. 정리 실패, 결과 불명, 비용 미확인 시 새 조회를 시작하지 않습니다. 이미 선택한 근거와 제한을 확인하며, 선택하지 않은 자료의 버전 변경만으로 정정을 막지 않습니다.
- 최초 기한, 누적 모델·도구 호출 수, 재계획 횟수와 누적 대기 한도를 유지합니다. Gateway 예약과 시작 시 한도 계산에만 최초 Run을 사용합니다. 시도, 사용량과 정산은 원래 호출에 남습니다. 키별 한도 대상에는 해당 사용량 원장도 함께 넘깁니다. 그 외에는 `usage_ledger`를 생략합니다.
- 단일 이벤트 루프와 세션 메모리에서만 유효합니다. 기능 서버 분리 전에는 공통 Runtime이 교체, 원 실행 종료 사유, 정리 요청, 중복 명령 영수증을 함께 저장하고 기존 호출의 정리를 확인해야 합니다. 각 기능은 원 Runtime의 Job과 배정 세대를 대조한 조회만 수행해야 합니다. 이 예시는 재시작 복구와 전송 계층을 포함하지 않습니다.

#### 표현 대조와 추가 질문

기능별 등록부는 공개 이름과 동의 표현을 [ReadTerms](../app/runtime/read_terms.py)에 등록하거나 자체 검증기를 사용합니다. [여행 예시](../examples/read_trip.py)에서 ‘어디로 가는지’와 ‘목적지’는 같은 조회입니다. 등록되지 않은 표현이나 제약이 있으면 단어 일부만으로 실행을 허용하지 않습니다. 단순 어휘 검사는 외부 서비스의 접근 권한 확인을 대체하지 않습니다.

- 정상 응답의 구간, 선택 이름이나 계획 형식이 틀리면 도구를 시작하기 전에 한 번 더 판단할 수 있습니다. 같은 실행의 남은 한도와 최신 범위를 대조하고 고정된 교정 지침만 추가합니다. 미접수·중단·비용·업체 오류나 변경된 근거로는 재판단하지 않습니다.
- 모호한 범위나 반복된 오류에는 서버가 원 요청에서 확인한 [조회 선택지](../app/runtime/read_choice.py)만 제시합니다. 안전한 선택지를 만들 수 없으면 종료합니다. 누락된 필수 항목은 임의로 추가 실행하지 않습니다.
- 호출자는 `ReadReport.pending`을 원 Runtime에 보관하고 `pending.question`만 사용자에게 표시합니다. 인증한 원 업무와 실행 ID를 사용해 `await pending.answer(task, run_id, answer)`로 한 번 재개합니다. 기한·권한·출처 버전과 선행 관계를 다시 확인하고 답변을 모델에 재전송하지 않습니다. 기존 `RunTrace`를 주입하면 호출자가 대기 만료와 취소 시 `pending.cancel()` 호출, 참조 해제, 최종 이벤트를 담당합니다. 자체 실행은 활성 이벤트 루프에서 기한이 지나면 대기를 닫습니다.
- 기본 Playground는 기존 그래프입니다. 7c의 질문은 단일 프로세스에서만 유지합니다. 기능별 서버에는 공개 선택지와 원 질문에 대한 응답만 전달합니다. 서버 재시작 후 재개나 여러 프로세스의 동시 수락에는 별도의 원자적 저장과 복구가 필요합니다.

#### 선행 결과와 실행 순서

`run_read_request`에서 기능 모듈이 원문과 제약을 확인해 [조회 후보](../app/runtime/read_plan.py)를 등록합니다. 모델이 제안한 순서는 결과를 표시할 때 사용합니다. [실행 순서](../app/runtime/read_order.py)는 다음 조건에 따라 Runtime이 정합니다.

| 오프라인 예시 | 등록한 조건 | 실행 |
| --- | --- | --- |
| 화요일과 월요일 일정 알려줘 | 서로 다른 자원이고 선행 조건이 없음 | 함께 시작할 수 있습니다. 하나가 실패해도 다른 결과는 남깁니다. |
| 화요일 일정을 먼저 보여주고 그다음 월요일 일정도 알려줘 | 두 번째 조회의 `after`에 첫 번째 조회의 `key`를 지정 | 화요일 일정이 확인된 뒤에만 월요일을 조회합니다. |
| 월요일 일정과 그 장소의 날씨 알려줘 | 날씨의 `inputs`에 일정의 키, 장소 인자 이름, 허용할 코드 등록 | 일정 검증자가 반환한 `ReadValue.value`를 대조해 장소를 정합니다. 화면용 `message`는 인자로 사용하지 않습니다. |

- `after`와 `inputs`가 가리키는 항목을 모두 확인해야 합니다. 누락·실패·미확인인 항목에 의존하는 후속은 미실행 사유를 남깁니다. 같은 원 조회에 서로 다른 선행 조건을 붙이거나 순환하는 계획은 시작하지 않습니다. 전체 고유 호출 수를 한도와 먼저 비교합니다.
- 기능 모듈이 병행 가능한 읽기에만 `resource`를 지정합니다. 같은 자원, 미지정 자원, 단계형 조회는 다른 작업과 겹치지 않게 처리합니다. 조회 하나가 끝나면 관련 후속을 바로 검토합니다. [여러 선행 결과를 기다리는 사례](../tests/runtime/test_read_dependencies.py)에서 목적지가 확인되면 일정 응답을 기다리는 중에도 날씨를 읽을 수 있습니다.
- 변경 가능한 자료에는 원본이나 사용 제한이 바뀔 때 증가하는 `revision` 조회 함수를 등록합니다. 모델을 기다리기 전부터 [결과 공개 전](../tests/runtime/test_read_order.py)까지 버전을 대조하고 바뀐 근거와 그에 의존한 값은 제외합니다. 한 실행 안에서 불변인 자료만 `revision`을 생략할 수 있습니다.
- 이 순서는 한 Run의 메모리에서 관리합니다. 기능별 서버 분리 시 원 Runtime이 실행·호출 ID와 선행 근거 버전을 보유하고, 각 실행부는 자신의 최신 권한과 입력을 확인해야 합니다. 실제 원격 배정·중복 수신·서버 간 자원 조정은 지원하지 않습니다.

#### 조건부 조회

기능 모듈은 `ReadOption.when`에 [ReadCondition](../app/runtime/read_plan.py) 한 개를 등록합니다. 선행 항목의 키와 서로 겹치지 않는 참·거짓 코드 목록을 지정합니다. `match`와 `coverage`로 원문에 명시된 조건과 요청한 분기 전체를 대조합니다. 모델은 후보를 제안하고 Runtime이 선행 항목의 검증된 `ReadValue.value`로 판정합니다. 조건 확인을 위한 별도 모델 호출은 없습니다.

```python
when = ReadCondition(source="weather", true_codes=("rain",), false_codes=("clear", "cloudy"))
```

| 가상 요청 또는 결과 | 처리 |
| --- | --- |
| 월요일 일정과 그 장소의 날씨를 확인하고 비가 오면 근처 카페도 찾아줘 | 서울은 맑음으로 확인됩니다. 일정과 날씨만 조회하고 카페는 정상 생략합니다. |
| 화요일 일정과 그 장소의 날씨를 확인하고 흐리면 근처 카페도 찾아줘 | 부산은 흐림으로 확인됩니다. 일정에서 확인한 장소로 카페를 한 번 조회합니다. |
| 날씨 조회 실패, 미확인, 미등록 코드 | 두 분기 모두 실행하지 않습니다. 확인한 일정은 남기고 사유를 표시합니다. |

반대 분기 역시 요청했다면 참·거짓 목록을 맞바꾼 별도 후보를 등록합니다. 선행 조회가 없거나 실행에 실패하면 `missing`, 선행 항목은 확인했지만 판정 코드가 없거나 범위를 벗어나면 `unknown`입니다. 자신의 조건이 거짓인 항목만 `excluded`로 닫습니다. 이 항목의 결과를 요구하는 별도 필수 조회는 `missing`으로 남습니다. [분기 테스트](../tests/runtime/test_read_order.py)에서 두 분기의 실행 수와 근거 변경을 대조합니다.

기존 호출 한도는 분기를 포함한 전체 고유 계획으로 먼저 검사합니다. 실제 호출 수에는 실행한 조회만 포함합니다. 조건의 근거가 바뀌면 해당 분기의 결과와 생략 판단을 모두 무효화합니다. 기능별 서버 분리 시에도 원 Runtime이 실행별 참조·조건·버전을 대조하고, 기능 서버는 자신에게 허용된 조회의 결과만 돌려줍니다. 이번 구현은 한 프로세스에서만 작동합니다.

#### 실패 원인과 재계획 판단

[조회 보고서](../app/runtime/read_loop.py)의 `items[].status`는 목표별 달성 상태이고 `items[].cause`는 그 근거입니다. [판단 함수](../app/runtime/read_review.py)는 도구 결과와 검증자가 확인한 원인만 사용합니다. 예를 들어 비가 오지 않아 카페 조회를 생략하면 `excluded`입니다. 실제로 조회해 조건에 맞는 카페가 없음을 확인했다면 `no_match`입니다.

| `ReadReport.review.action` | 판정 기준 |
| --- | --- |
| `complete` | 모든 항목이 달성 또는 정상 생략됐습니다. |
| `wait` | 원 실행에서 사용자의 선택을 기다립니다. 유효한 답변 후 새 결과로 판단합니다. |
| `verify` | 응답 유실 등으로 결과가 불명확합니다. 다른 항목에 대안이 있어도 불명확한 원 조회를 먼저 확인해야 합니다. 그 근거까지 무효화되면 `stop`으로 마칩니다. 자동 재전송은 하지 않습니다. |
| `replan` | 요청과 근거가 유효하고, 해당 원인에 대안 검토가 등록돼 있으며 모델·도구·대기·비용 한도가 허용합니다. |
| `stop` | 거절, 범위 변경, 모델 중단, 한도 소진 또는 검토 가능한 대상이 없는 경우입니다. |

기능 모듈은 같은 허용 범위에 다른 조회 방법이 있을 때만 `ReadOption.replan_on`에 다음 원인을 등록합니다. 기본값은 빈 튜플입니다.

- `ReadCause.NO_MATCH`는 정상 완료된 조회의 검증자가 `NoMatch()`를 반환했을 때만 인정합니다. 빈 문자열이나 부분 결과만으로 확정하지 않습니다.
- `ReadCause.READ_FAILED`는 원 호출에 대응하는 도구가 실패를 확정한 경우입니다.
- `ReadCause.INSUFFICIENT_EVIDENCE`는 응답은 받았지만 항목을 뒷받침할 근거가 부족한 경우입니다. 검증 함수 오류는 별도로 분류해 제외합니다.

`review.targets`에는 확인 또는 재계획이 필요한 항목 참조만 계획 순서로 담습니다. 선행 근거가 바뀌면 실패한 후속 항목의 검토 자격도 철회하고 독립적인 성공은 보존합니다. `blocker`는 한도 등 전체 판단을 막은 원인입니다. `basis`는 판단 시점의 실행·단계·버전·작업·세대를 나타내며 확정 전이면 없을 수 있습니다.

이 판단에는 입출력이 없습니다. [판단 테스트](../tests/runtime/test_read_review.py)에서 역순 완료, 부분 성공과 근거 변경을 대조합니다. 실행 전 계획 교정과 Gateway의 송신·재시도·정산 규칙은 유지합니다.

#### LLM 대안 계획 생성

단일 서버의 자유 요청 경로에서 기능 모듈이 아래 두 필드를 함께 지정하면 종료 전에 대안을 요청할 수 있습니다. 원 요청과 제약, 권한 안에서 다른 근거를 얻을 수 있는 읽기 방법만 등록합니다. 각 이름은 등록한 모든 실패 원인에 허용돼야 합니다. 허용 범위나 방식이 바뀌면 `revision`을 증가시키세요.

```python
replan_on = (ReadCause.NO_MATCH,)
alternative_methods = ("같은 지역의 다른 카페 목록 조회",)
```

1. `review.action`이 `replan`인 경우에만 `targets` 중 공개 방법이 등록된 목표를 모읍니다. 방법이 없으면 기존 판단까지만 합니다. 결과 불명이나 사용자 답변 대기 중에는 대안을 요청하지 않습니다.
2. [대안 요청](../app/runtime/read_alternative.py)은 원 실행의 LangGraph 안에서 판단 위치마다 기존 Gateway에 한 번 전달합니다. 공개 목표명, 원인 코드와 허용 방법만 보냅니다. 원문에 포함된 다른 목표와 이전 응답은 다시 전송하지 않습니다. 실행 전 계획 교정까지 포함한 호출 수, 모델 경로와 사용량 집계를 유지합니다.
3. 모델은 `AlternativePlan` 하나에 각 목표를 정확히 한 번 포함하고, 해당 목표의 방법 하나 또는 보류를 뜻하는 `null`을 고릅니다. 누락·중복·다른 목표의 방법·임의 인자는 제안 전체를 폐기합니다. 모든 항목을 보류하면 `no_alternative`로 마칩니다. 오류를 새 요청으로 다시 보내지 않습니다.
4. 송신 직전과 응답 후, 보고서 반환 직전에 원 업무와 선택 범위, 버전을 대조합니다. 방법 이름만 등록하면 유효한 제안을 `ReadReport.alternative`에 원 판단의 `basis`와 계획 순서의 `steps`로 남깁니다. 이 경우 원래 결과를 유지하고 대안 조회는 실행하지 않습니다. 서버가 실행 경로까지 등록했다면 [새 계획 검증](#새-계획-검증과-결과-재사용)을 거칩니다.

예를 들어 날씨와 일정이 확인되고 카페 검색 결과가 없을 때, 다른 카페 목록을 조회하자는 제안만 받을 수 있습니다. 카페를 찾았다고 답하지 않습니다. [가상 사례](../app/runtime/demo.py)는 모의 모델로 형식을 확인합니다. [회귀 사례](../tests/runtime/test_read_alternative.py)는 실제 조회 횟수와 제안 범위를 비교합니다.

현재 판단과 제안은 한 프로세스의 메모리에 둡니다. 기능 서버 분리 후에도 원 Runtime이 목표와 권한, 근거 버전과 한도를 대조하고 실행을 확정합니다. 정식 연동 시 공통 Runtime이 발급한 `job_id`와 `generation`을 그대로 전달합니다. 개발용 실행 위치나 모델의 호출 ID로 실행을 승인할 수 없습니다.

#### 새 계획 검증과 결과 재사용

[여행 예시](../examples/read_trip.py)의 `weather_backup`을 지정하면 예보 조회가 실패했을 때 같은 지역의 다른 예보를 확인할 수 있습니다. 기능 모듈은 `ReadOption.alternative_methods`에 다음과 같이 [ReadRoute](../app/runtime/read_plan.py)를 등록합니다.

```python
alternative_methods = (
    ReadRoute("다른 예보 조회", "lookup", {"key": "weather_backup"}, weather_backup),
)
```

`weather_backup(task)`는 원 업무에서 이 방법을 허용할 때만 `True`를 반환합니다. 서버가 고정한 도구와 인자만 교체하며 원래의 결과 필드, 검증 함수, 선행 입력, 조건과 순서를 유지합니다. 예시에서 `place`는 기존 목적지의 검증된 코드로 채웁니다. 출처·제약·허가가 바뀌면 기능 모듈이 `ReadOption.revision`의 값을 증가시켜야 합니다. 변경 가능한 예보는 `weather_revision`에 두 예보의 변경을 모두 반영합니다.

| 상황 | 같은 실행 안에서의 처리 |
| --- | --- |
| 일정·목적지 확인 후 날씨 조회 실패 | 확인한 두 값을 유지합니다. 다른 예보가 확인되면 아직 시작하지 않은 교통편 조회를 이어갑니다. |
| 같은 상품 조회에서 무게만 확인 | 가격만 새로 검증합니다. 대체 자료의 무게가 기존 무게를 덮어쓰지 않습니다. |
| 기존 근거 또는 권한 변경 | 해당 결과와 그 근거에 의존하는 후속 결과를 철회합니다. 선택하지 않은 후보의 자료 변경은 독립 목표에 영향을 주지 않습니다. |
| 원 조회와 같은 도구·인자, 같은 조회의 중복 필드, 허용되지 않은 입력, 실행 위치 불일치 | 새 계획을 시작하지 않습니다. 이름만 등록한 제안과 실행할 제안을 섞어 일부만 수행하지 않습니다. |
| 대안 결과 불명 | 남은 대안 실행을 중단합니다. 원 근거가 유효하면 확인 대상으로 남깁니다. |

[계획 검증](../app/runtime/read_revision.py)은 원 판단의 실행 위치, 허용된 미달 원인, 목표별 방법과 의존 관계를 대조합니다. 기존 호출과 대안·후속 조회에 필요한 자리가 도구 한도 안에 있어야 합니다. 제안별로 한 번만 적용하고 대안 묶음은 순차 실행합니다. 승인 도구와 단계형 도구를 대안 경로로 등록할 수 없습니다. 모델에 새로 심층 계획을 요청하지 않습니다.

적용한 계획은 `ReadReport.revision`으로 확인합니다. `replaced`는 경로를 교체한 목표, `resumed`는 새로 시작한 후속 조회, `reused`는 반환 직전까지 유효한 기존 성공의 참조입니다. 실제 성공 여부는 `items`에서 확인합니다. 제안과 적용 기록 모두 원 실행 안에서만 유효합니다. [회귀 사례](../tests/runtime/test_read_revision.py)에서 조회 횟수·조건·권한 변경과 늦은 응답을 확인합니다.

#### 반복과 재계획 한도

원 Runtime에서 `run_read_request(..., limits=ReadLimits(max_replans=2, deadline=expires_at))`처럼 [실행 조건](../app/runtime/read_limits.py)을 지정합니다. 개발 기본값은 한 번이며 0이면 대안을 요청하지 않습니다. 여러 목표를 한 번에 묻는 경우에도 한 번입니다. `ReadReport.replans`는 실패와 송신 직전 차단을 포함해 시작한 대안 판단 횟수입니다.

| 확인할 조건 | 처리 |
| --- | --- |
| 이미 시도한 자료 | 도구와 선행 입력을 확정한 인자를 기본값까지 대조합니다. 같은 조회만 남으면 모델도 부르지 않습니다. 보류한 목표와 잘못된 제안을 다시 요청하지 않습니다. |
| 목표별 정체 | 선택한 대안 조회가 결과 없음 또는 근거 부족으로 끝나면 해당 목표에만 한 차례를 더합니다. 개발 기본값은 연속 두 차례입니다. 다른 항목의 성공이나 이름 변경으로 초기화하지 않습니다. 필수 조회와 확정 실패는 이 횟수에서 빼고 전체 호출 한도에는 포함합니다. |
| 원 실행의 한도 | 최초 계획·교정·대안은 같은 모델 호출 수에, 원 조회·대체 조회·후속은 실제 도구 호출 수에 포함합니다. 마지막 허용 결과를 먼저 반영합니다. 재사용과 정상 생략은 새 호출을 쓰지 않습니다. |
| 기한 | 시간대가 있는 절대 시각을 받습니다. 생략하면 원 실행 시작부터 기존 질문 유효 기간인 30분입니다. 질문 대기도 포함하며 더 이른 만료 시각을 따릅니다. 기한이 지나면 새 실행을 막고 대기 중인 호출에 취소를 요청합니다. 이미 발행한 조회 결과가 불명확하면 `verify`로 남깁니다. |
| 비용·대기 | 원 `RunTrace`의 누적 대기와 Gateway 사용량을 확인합니다. 경고만으로 막지 않습니다. 부족·소진이나 기존 업체 호출의 비용 미확인 시 추가 호출을 보류합니다. 시도별 최대액 예약·정산과 실제 금액 한도 적용은 기존 Gateway의 설정을 따릅니다. |

예를 들어 상품 무게만 확인됐다면 매장과 제조사의 가격표를 차례로 확인할 수 있습니다. 두 가격표에도 가격이 없으면 무게만 답하고 탐색을 끝냅니다. [호출 수와 종료 사례](../tests/runtime/test_read_limits.py)를 참고하세요.

이 기록은 현재 단일 프로세스의 원 실행에서만 유효합니다. 기능 서버로 나눌 때도 원 Runtime에서 판단 위치별 소비, 이미 발행한 조회, 목표별 정체, 원 기한과 누적 사용량을 복구하고 Gateway의 동일 실행 원장과 대조해야 합니다. 기능 서버가 별도로 한도를 부여하거나 정산하지 않습니다.

## 3. 처음 등록하기

도구 구현은 담당 모듈에 두고 [`Run._tools()`](../app/runtime/runs.py)에서 실행 조건과 함께 등록하세요. 이름은 전체 목록에서 고유해야 합니다. 설명에는 사용할 때와 입력 조건을 적고, 계정과 권한은 서버가 확인한 `Task.scope`에서 가져오세요.

### 일반 조회 · 회의실 운영 시간

아래 예제는 가상 데이터만 사용합니다. 실제 도구에서는 조회 권한과 데이터 출처를 확인한 후 결과를 반환하세요.

```python
from langchain_core.tools import tool
from app.contracts import ToolOutcome
from app.contracts.interfaces import ToolSpec


@tool(response_format="content_and_artifact")
async def room_hours(room: str) -> tuple[str, ToolOutcome]:
    """회의실 이름으로 오늘의 운영 시간을 조회합니다."""
    if room == "A":
        return "A 회의실은 09시부터 18시까지 운영합니다.", ToolOutcome.SUCCEEDED
    return "해당 회의실의 운영 시간을 확인할 수 없습니다.", ToolOutcome.UNKNOWN


hours_spec = ToolSpec(tool=room_hours, needs_approval=False)
```

`Run._tools()`에서 담당 모듈의 `hours_spec`을 가져와 `tools.append(hours_spec)`으로 추가하세요. 특정 모드나 권한에서만 허용되는 도구라면 그 조건 안에서 등록하세요. Playground의 설정 목록에도 보여야 한다면 [`config()`의 tools 목록](../app/playground.py)을 함께 확인하세요.

도구를 고르고 인자를 작성할 때 필요한 규칙은 `rules`에 넣습니다. 결과를 받은 뒤에만 필요한 답변 형식은 따로 적용하세요. 예를 들어 [웹 검색](interfaces.md#공용-웹-탐색)은 `Run._search_answer_rules()`를 통해 실제 검색 요청이 끝난 뒤에만 출처 표기 지침을 전달합니다.

한 번의 조회로 요청 전체를 처리할 수 있다면 [정형 답변 계약](interfaces.md#단일-조회의-정형-답변)을 확인하세요. `Run._can_answer_directly()`가 참인 경우에만 `direct_answer`를 등록합니다. 예를 들어 “A 회의실 운영 시간과 예약 가능 여부”에는 운영 시간만 반환하고 종료하면 안 됩니다.

### 단계형 조회 · 두 페이지에서 빈 회의실 찾기

아래 코드를 저장소 루트의 `room_demo.py`에 저장하고 `uv run --locked python room_demo.py`로 실행하세요. 의존성을 설치한 뒤에는 모델, 네트워크, DB가 필요 없습니다. 첫 페이지가 비어 있으면 다음 페이지를 보고, 방을 발견하면 멈춥니다.

```python
import asyncio
from uuid import uuid4

from langchain_core.tools import tool
from app.contracts import Scope, Task, ToolOutcome
from app.contracts.interfaces import StepSpec, ToolSpec
from app.runtime.steps import run_step_tool

PAGES = ((), ("A", "B"))


class RoomDriver:
    def __init__(self, room, steps, model_calls):
        self.room = room
        self.page = steps
        self.model_calls = model_calls
        self.found = False

    async def plan_one(self):
        return "read_page" if self.page < len(PAGES) else None

    async def act_one(self):
        self.observed = PAGES[self.page]
        self.page += 1

    def verify_one(self):
        self.found = self.room in self.observed
        return self.found or self.page == len(PAGES)

    async def finish(self, reason):
        if reason:
            return "조회가 중단됐습니다.", ToolOutcome.UNKNOWN
        if self.found:
            return f"{self.room} 회의실이 비어 있습니다.", ToolOutcome.SUCCEEDED
        return "빈 회의실 목록에 없습니다.", ToolOutcome.SUCCEEDED

    async def close(self):
        pass  # 이 예제에는 외부 세션이 없습니다.


def room_spec(task):
    @tool
    async def find_room(room: str) -> str:
        """빈 회의실 목록에서 지정한 회의실의 사용 가능 여부를 확인합니다."""
        return await run_step_tool(spec, task, {"room": room})

    spec = ToolSpec(
        tool=find_room,
        needs_approval=False,
        stepper=StepSpec(
            create=lambda args, steps, calls: RoomDriver(args["room"], steps, calls),
            max_steps=2,
            timeout=5,
        ),
    )
    return spec


if __name__ == "__main__":
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal="A 회의실이 비어 있나요?",
    )
    print(asyncio.run(room_spec(task).tool.ainvoke({"room": "A"})))
```

실행하면 “A 회의실이 비어 있습니다.”가 출력됩니다. `max_steps=1`로 줄이면 첫 페이지만 확인한 후 “조회가 중단됐습니다.”가 나옵니다. 빈 회의실을 찾지 못해도 전체 목록 확인을 마쳤다면 **조회 자체는 성공**입니다.

서버에서는 `tools.append(room_spec(self.task))`으로 등록합니다. 위 `run_step_tool()`은 도구만 직접 실행할 때 같은 단계 로직을 사용하는 진입점입니다. Agent가 실행할 때는 Runtime이 `StepSpec`을 읽어 기존 그래프에서 진행합니다.

### 승인 도구 · 예약 변경

외부에 영향을 주는 작업은 검토할 인자와 실제 실행할 인자가 같아야 합니다. [전화 구현](../app/interaction/phone.py)의 `phone_tool()`을 참고하세요. 아래 예제는 주입받은 모의 서비스의 메서드만 호출합니다. 서비스가 `ToolResult`를 반환해야 합니다.

```python
from typing import Annotated
from langchain_core.tools import InjectedToolArg, tool
from app.contracts import Action, ApprovalField, ApprovalPreview, ToolResult
from app.contracts.interfaces import ToolSpec


def reservation_spec(service):
    @tool
    async def reserve_room(room: str, *, action: Annotated[Action, InjectedToolArg]) -> ToolResult:
        """승인한 회의실을 예약합니다."""
        return await service.reserve(action)

    def preview(action: Action) -> ApprovalPreview:
        return ApprovalPreview(
            title="회의실 예약",
            fields=(ApprovalField(label="회의실", value=action.arguments["room"]),),
            approve_label="예약 승인",
        )

    return ToolSpec(
        tool=reserve_room,
        needs_approval=True,
        preview=preview,
        recover=service.lookup_result,
    )
```

1. **초안** · `prepare`에서 입력을 검증하고 정규화할 수 있습니다. `preview`를 지정하면 Runtime이 [공통 승인 데이터](interfaces.md#공통-승인-카드)를 실행 조회 응답에 포함합니다. 실제 화면 표시는 Interaction에서 담당합니다. 승인 전에 외부 변경을 실행하지 마세요. 승인 도구에는 상태를 저장할 `checkpointer`가 필요합니다.
2. **사용자 결정** · `interrupt()`로 멈추면 API 상태는 `waiting_approval`입니다. 클라이언트는 해당 실행의 `approval_id`와 결정을 [승인 API](developer-api.md)에 보냅니다. 수정 허용 시 `revise`에서 허용 필드와 최종 값을 검증합니다. 사용자가 거절하거나 기한이 지나면 발신·예약을 실행하지 않습니다.
3. **실행** · Runtime이 모델에게 보이지 않는 `action`을 주입합니다. 서비스는 `action.scope`와 `action.arguments`를 확인하고 `action.operation_id`로 중복 실행을 막습니다. 실제 서비스의 멱등 키 또는 영속적인 중복 확인이 필요합니다. Runtime이 ID를 전달하는 것만으로 외부 서비스의 중복 방지까지 보장되지는 않습니다.
4. **확인과 복구** · 원본 조회나 확정 응답으로 결과를 확인하고 같은 `operation_id`의 `ToolResult`를 반환합니다. `recover`에서는 결과만 조회하세요. 실행 여부가 불확실하면 [외부 작업 재확인](interfaces.md#외부-작업-재확인) 규칙을 따릅니다.

[여러 도구를 잇는 계획](interfaces.md#일반-실행의-계획과-완료-판정)에서 한 단계의 성공은 도구가 반환한 정형 결과로 확인합니다. 승인 도구에는 정규화한 대상만 반환하는 순수 함수 `target_key`를 등록하세요. 예를 들어 초안 문구가 바뀌어도 같은 문서라면 문서 ID를 반환합니다. 접수 후 비동기로 끝나는 서비스는 `execution_confirmed=True`와 `outcome="unknown"`을 반환하고 읽기 전용 `recover`를 구현합니다. 알림이 있다면 `wait_result`로 조회 시점을 알려 주세요. [결과 대기와 재확인](interfaces.md#외부-작업-재확인)

## 4. 단계형 조회의 종료와 복구

| 담당 코드 | 지켜야 하는 조건 |
| --- | --- |
| `create(args, steps, model_calls)` | 호출마다 새 드라이버를 만듭니다. 생성 시 외부 요청을 보내지 않고 이미 사용한 횟수를 이어받습니다. |
| `plan_one()` | 명령 하나를 드라이버에 보관하고 공개 가능한 동작 이름만 반환합니다. 종료할 때는 `None`을 반환합니다. |
| `act_one()` → `verify_one()` | 명령을 한 번 보내고 응답을 관찰합니다. 검증이 `True`면 종료, `False`면 새 관찰을 바탕으로 다시 계획합니다. 화면이 바뀌면 남은 계획이 유효한지 다시 확인합니다. |
| `finish(reason)` | 정상 종료 시 `None`, 한도 초과 시 `step_limit` 또는 `timeout`, 명시적 중단 시 `StepStop` 사유를 받습니다. 확인한 범위만 반환합니다. |
| `close()` | 취소와 예외가 발생해도 세션과 소켓을 정리합니다. `finish()`에서만 정리하면 취소 때 누락될 수 있습니다. |

시간과 행동 수는 호출 전체에 적용합니다. Runtime은 전송 전에 행동 횟수를 차감합니다. 내부 모델 호출 상한이 필요하면 드라이버에서 직접 검사하세요. [BrowserDriver](../app/interaction/computer_use/driver.py)와 [판정 코드](../app/interaction/computer_use/verification.py)를 함께 보면 됩니다.

세션 유실 시 기본값인 `allow_reopen=False`는 실행을 중단합니다. 처음부터 다시 관찰해도 안전한 공개 조회만 `True`를 사용하세요. 남은 시간과 횟수 안에서 한 번만 다시 열며, 응답을 못 받은 클릭은 재전송하지 않습니다. `step`에는 진행 정보와 동작 이름만 둡니다. 화면, 세션, 선택자와 대기 명령은 드라이버 내부에 둡니다. 대화 체크포인트에는 도구 인자와 최종 결과가 남을 수 있으므로 비밀값과 불필요한 원문은 전달하지 마세요.

## 5. 클라이언트에서 결과 읽기

[SSE](interfaces.md#agent-실행-이벤트)의 `tool_name`과 `call_index`로 시작과 종료를 짝지으세요. `event_type`은 실행 상태, `tool_outcome`은 실제 업무 결과입니다. `task_completed`는 Agent가 최종 답변을 마쳤다는 뜻입니다.

| 사례 | 실행 상태 | 업무 결과 | 사용자에게 보여줄 내용 |
| --- | --- | --- | --- |
| 전체 조회를 마쳤으며 일치하는 항목이 없음 | `tool_completed` | `succeeded` | 조회 결과 없음 |
| 조회 중 한도에 도달해 일부만 확인 | `tool_completed` | `partial` | 확인한 자료와 남은 범위 |
| 상대방이 예약을 거절함 | `tool_completed` | `failed` | 예약 거절 |
| 통화가 끝났지만 결과 보고가 없음 | `tool_completed` | `unknown` | 예약 여부 미확인 |
| 실행 예외 또는 도중 취소 | `tool_failed` / `tool_cancelled` | `unknown` | 실행 실패 또는 취소, 외부 반영 여부 별도 확인 |

전화 예약은 `data.outcome == "CONFIRMED"`인 경우에만 확정으로 안내합니다. 문자열만 반환한 도구나 예전 기록처럼 `tool_outcome`이 없으면 미확인으로 표시합니다. 발신 전 승인 대기에서 취소한 경우 전화 도구의 시작·종료 이벤트가 없어야 합니다.

### 내부에서 Bedrock을 호출한다면

- [공통 모델](../app/core/llm.py)의 `create_bedrock_model()`을 사용하고 `await model.ainvoke(...)` 등 비동기 경로를 따릅니다. 같은 이벤트 루프에서 [호출 제한](../app/core/bedrock_limiter.py)을 공유합니다. 공통 모델을 감싸는 별도 세마포어나 차단형 `time.sleep()`을 추가하지 마세요.
- [사용량 집계](../app/core/usage.py)는 실행의 `active_usage`와 판단 단위의 `model_step()`이 필요합니다. 한 판단의 재시도는 같은 단계로 묶습니다. [브라우저 행동 계획](../app/core/browser_gateway.py)은 Gateway가 `browser_plan` 역할로 집계합니다. 새 도구의 모델 호출을 브라우저로 분류하지 마세요.
- `summary.model_calls`는 상위 모델 기준입니다. 통합 전송 수는 `summary.bedrock.total_requests = agent_calls + browser_calls + retries`입니다. 모델별 `requests` 합과 대조하세요. 토큰 또는 예상 비용이 `null`이면 미확인으로 표시하세요. 특히 캐시가 포함되면 비용 추정값이 없을 수 있습니다.

## 6. PR을 올리기 전 확인할 것

새 도구를 제안할 때는 아래 항목을 채워 담당자끼리 공유하세요.

```text
도구 이름과 사용 예문
사용 가능한 모드와 계정 범위
입력 인자와 서버가 주입하는 값
실행 유형과 선택 이유
성공·부분 성공·실패·미확인으로 판단할 근거
승인 및 중복 방지 방식 또는 조회 한도
취소·시간 초과·재시작 시 동작
외부 호출 없는 테스트 방법
```

- [ ] 도구 이름과 입력 설명이 명확하고 `needs_approval`을 명시했다. 잘못된 인자로 실제 요청을 보내지 않는다.
- [ ] 사용자별 권한과 격리를 점검했다. 테스트는 가상 데이터와 외부 서비스 대역을 사용한다.
- [ ] 단계형은 한도·취소·복구·자원 정리, 승인형은 거절·만료·중복 결정·재시작 후 재전송 방지를 확인했다.
- [ ] 실행 상태와 업무 결과를 각각 확인했다. 모델을 추가했다면 최초 요청·재시도·토큰을 대조했다.
- [ ] 도구를 등록하는 코드, 테스트 대역, [인터페이스 문서](interfaces.md)를 함께 확인했다.
- [ ] [기능별 병목](team-metrics.md#새-단계나-도구를-추가할-때)의 `STEPS`에 화면 이름과 담당 영역을 넣었다. 빠뜨리면 **그 밖의 도구**로 합쳐져 문제를 찾기 어렵다.

아래 테스트에서 필요한 범위만 골라 실행하세요. 전화 테스트는 `FakeKat`을 사용합니다. PostgreSQL 복구 검증에는 [격리 테스트 DB](development.md)만 사용하세요.

```bash
uv run --locked pytest -q tests/runtime/test_graph.py tests/interaction/computer_use/test_shared.py
uv run --locked pytest -q tests/runtime/test_approval.py tests/interaction/test_phone.py
uv run --locked pytest -q tests/runtime/test_bedrock.py
```
