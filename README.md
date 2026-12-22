# Hearts

오늘을 함께 살아가고, 내일을 먼저 준비하는 당신만의 비서.

## Roles & Responsibilities

| 담당자 | 담당 영역 | 주요 책임 |
| --- | --- | --- |
| 안도현 | Interaction & Computer Use | 대화, 멀티모달 입력, 사용자 의도 파악, 업무 위임과 승인, UX, 브라우저와 기기 조작, 실행 환경 격리 |
| 윤진훈 | Integration & Verification | 인증, 외부 서비스 연동, 이벤트 관찰, 데이터 동기화, 원본 재조회와 결과 검증 |
| 조진근 | Memory & Consistency | 기억 추출과 저장, 검색, Context Engineering, 개인화, 기억 생명주기, 데이터 정합성 |
| 유종건 | Proactivity & Orchestration | 상황 인식, 선제적 판단, 개입 시점, 알림, 반복 업무, 작업 배분, 확장성 |
| 김현광 | Agent Runtime & Recovery | 업무 계획, Agent Loop, 도구 선택, 실행 상태 관리, 장기 실행, 장애 복구, 실행 추적 |

## 개발 시작

현재 HTTP API는 `GET /health`입니다. Agent Loop는 아래의 Python 예제로 별도 실행합니다.
API 키나 데이터베이스 없이 서버를 실행할 수 있습니다.

```bash
git switch dev
docker compose up --build api
```

다른 터미널에서 `curl http://127.0.0.1:8000/health`를 실행하면 `{"status":"ok"}`가 반환됩니다.
서버를 종료한 뒤에는 `docker compose down`으로 정리합니다.

- [담당 영역과 디렉터리](docs/architecture.md)
- [공통 데이터와 인터페이스 설계 범위](docs/interfaces.md)
- [Python 개발 환경, 테스트, 브랜치 사용법](docs/development.md)

## Agent Loop 실행

저장소 루트에서 Python 3.12 이상과 uv로 실행합니다. 테스트용 모델과 가상 일정만 사용하므로 API 키, DB, Google 계정 없이 동작합니다.

```bash
uv sync --locked
uv run --locked python -m app.runtime.demo "화요일에 뭐 있어?"
```

```text
사용자 요청  화요일에 뭐 있어?
① 모델 판단  화요일 일정 조회 필요
② 도구 실행  get_schedule(day='화요일')
③ 도구 결과  오전 10시 팀 회의
최종 응답    [completed] 조회한 일정은 다음과 같습니다. 오전 10시 팀 회의
```

[데모](app/runtime/demo.py)는 월요일과 화요일을 구분하는 규칙 기반 모델을 씁니다.
[AgentRuntime.run(task)](app/runtime/graph.py)은 전달받은 모델과 조회 도구로 LangGraph를 실행합니다.

```text
Task → reason ── 최종 답변 또는 실패 ──→ TaskResult
         │  ↑
         ↓  │ 도구 결과
        tools
```

- 한 업무에서 모델 호출은 기본 3회, 도구 호출은 총 2회까지입니다. 마지막 모델 호출에서 추가 도구를 요청하면 실행 전에 중단합니다.
- 호출자가 업무 범위에 맞는 읽기 전용 도구만 등록해야 합니다. 도구 이름을 확인하지만 실제 계정 권한 판정과 쓰기 승인은 아직 구현하지 않았습니다.
- 실행 상태는 한 번의 호출 동안만 유지됩니다. `completed`는 모델이 최종 답변을 반환했다는 뜻입니다.

### Agent 실행 추적

오프라인에서 가상 일정을 조회하며 실행 이벤트를 확인합니다. 데모 내용은 표준 출력에, 이벤트는 표준 오류에 JSON 한 줄씩 표시됩니다.

```bash
uv run --locked python -m examples.trace "화요일에 뭐 있어?"
```

```text
task_started → model_started → model_completed
             → tool_started  → tool_completed  (get_schedule)
             → model_started → model_completed → task_completed
```

코드에서는 `result = await runtime.run(task, on_event=events.append)`로 빈 리스트에 [실행 이벤트](docs/interfaces.md#agent-실행-이벤트)를 모을 수 있습니다.
마지막 이벤트에서 전체 소요 시간, 모델·도구 호출 횟수, 모델이 제공한 토큰 합계를 확인합니다. 오프라인 모델은 토큰 사용량을 제공하지 않습니다.
