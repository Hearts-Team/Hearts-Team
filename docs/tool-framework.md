# Hearts 공통 Tool 실행 프레임워크

[PR #53](https://github.com/Hearts-Team/Hearts-Team/pull/53) 기준 · [등록 규격](../app/contracts/interfaces.py) · [실행 경로](../app/runtime/steps.py) · [실제 등록 위치](../app/runtime/runs.py)

**도구 담당자는 한 번에 수행할 작업과 결과 판정을 구현하고, Runtime은 다음 동작을 언제 실행하고 멈출지 결정합니다.** 새 도구는 `ToolSpec`으로 등록합니다. [그래프](../app/runtime/graph.py)에 도구 이름별 분기를 추가할 필요가 없습니다.

등록한 도구는 [공통 실행 로그](run-logging.md)에 시작·종료와 업무 결과가 자동으로 남습니다. 도구 안에서 여러 단계를 구분할 때만 `log_phase`를 사용하세요.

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
- [사용량 집계](../app/core/usage.py)는 실행의 `active_usage`와 판단 단위의 `model_step()`이 필요합니다. 한 판단의 재시도는 같은 단계로 묶습니다. 브라우저 판단은 `model_step(browser=True)`를 씁니다. 새 도구의 모델 호출을 브라우저로 분류하지 마세요.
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
