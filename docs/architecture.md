# 프로젝트 구조

FastAPI 앱 한 개에서 다섯 모듈을 연결합니다. 진입점은 [app/main.py](../app/main.py)입니다.
기본 배포는 HTTP 상태 확인만 제공합니다. [Playground](../app/playground.py)는 로컬에서 별도로 실행하며,
[공용 개발 모드](development.md#공용-playground)에서는 배포 앱에 같은 화면과 실행 API를 등록합니다.
공용 모드에서는 FastAPI가 [개인 API 키](developer-api.md)를 검증하고 브라우저에 세션 쿠키를 발급합니다.
관리자는 별도 경로 `/admin/`에서 Nginx Basic 인증을 사용합니다. 서버는 웹 세션, Basic 계정,
직접 API 호출의 실행 기록을 분리하고 각 범위 안에서 사용자별로 Scope를 발급합니다.
[웹 UI](../app/web/) → [실행 API](../app/runtime/router.py) → [실행 관리](../app/runtime/runs.py) → [Agent Loop](../app/runtime/graph.py) 순으로 연결합니다.
[모바일 탐색](mobile-use.md)은 공용 실행 API에서 [기기 세션](../app/runtime/mobile.py)과 [화면 판단](../app/interaction/mobile_use.py)을 연결합니다.
[일정 조회 데모](../app/runtime/demo.py)의 모델과 가상 일정 도구를 CLI와 Playground에서 공유합니다.
데모는 기본적으로 오프라인에서 실행하며 `--openai` 또는 `--bedrock`을 지정하면 실제 모델과 가상 일정 도구를 연결합니다.
아래 표는 팀에서 구현할 기능의 위치를 나타냅니다.

| 담당 | 모듈 | 구현 범위 |
| --- | --- | --- |
| 안도현 | [interaction](../app/interaction/) | 대화와 의도 파악, 업무 위임과 승인, [브라우저와 기기 조작 및 실행 환경 격리](../app/interaction/computer_use/) |
| 윤진훈 | [integration](../app/integration/) | 외부 계정 연결, 변경 수집과 동기화, 원본 재조회와 [목표 달성 판정](../app/integration/verification.py) |
| 조진근 | [memory](../app/memory/) | 기억과 선호 검색, 중복 실행과 동시 변경 방지 |
| 유종건 | [proactivity](../app/proactivity/) | 개입 시점 판단, 알림, 여러 업무 사이의 우선순위와 워커 배정 |
| 김현광 | [runtime](../app/runtime/) | 한 업무의 계획, 단계별 도구 호출, 중단과 복구 |

## 공통 경로

- `app/core/`는 설정, DB 연결, 로깅 등 공통 기반 코드의 위치입니다.
- `app/contracts/`에는 모듈이 서로 주고받는 데이터와 호출 규격을 둡니다.
- `mocks/`는 다른 팀원의 구현 없이 개발할 때 쓸 대역의 위치입니다.
- `tests/<모듈명>/`에는 담당 기능의 테스트를, `tests/e2e/`에는 전체 사용자 흐름의 테스트를 둡니다.
- `migrations/`에는 팀이 공유할 스키마 변경 이력을 둡니다.

## 첫 통합 예시

면접 시간이 바뀌었다는 메일을 integration이 발견합니다. proactivity는 memory에서 선호를 읽고 회의 종료 후 제안을 띄웁니다.
interaction에서 사용자가 변경안을 승인하면 runtime은 integration을 통해 일정을 변경합니다.
응답을 잃으면 runtime이 실행 기록을 확인하고 integration에 결과 검증을 요청합니다.
integration은 캘린더를 다시 조회해 실제 면접 시간이 사용자가 승인한 시간과 일치하는지 확인합니다.

[Runtime](../app/runtime/steps.py)은 [ToolSpec](interfaces.md#도구-추가)에 따라 일반 조회와 단계형 조회를 실행합니다. 승인 도구는 별도 승인 경로를 거칩니다.
공용 OpenAI 또는 Bedrock 실행에서 웹 탐색이 활성화되면 [browser_use](../app/interaction/computer_use/agent.py)를 단계형 조회로 등록합니다. Runtime이 다음 단계와 종료·복구를 결정하고, [BrowserDriver](../app/interaction/computer_use/driver.py)가 호출별 세션, 행동 계획, 워커 명령과 화면 검증을 담당합니다.

공용 워커는 네트워크가 없는 별도 컨테이너에서 새 Chromium 세션을 열고 Unix 소켓을 통해 API의 공개 HTTPS 프록시에 연결합니다. 개인 테스트 서버의 인증 키, 계정 프로필, 별도 API Gateway는 사용하지 않습니다.
