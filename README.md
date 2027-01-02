# Iris

**Iris는 나를 다시 설명하지 않아도 되는 AI 개인 비서입니다.**

아래는 우리가 만들고자 하는 제품입니다. 아직 구현하지 않은 내용도 있으므로, 현재 동작은 코드에서 확인합니다.

- **문제.** AI 비서에게 일을 맡길 때마다 내 취향과 상황을 다시 설명해야 합니다. 잘 쓰는 법까지 따로 배워야 합니다.
- **가치.** Iris는 지난 대화, 주문, 일정에서 지금 필요한 근거를 찾아, 말하지 않은 필요까지 제안합니다. 승인받은 일을 실행한 뒤 결과까지 확인합니다.
- **대표 장면.** 사용자가 깨진 머그컵 사진을 보내며 "환불해 줘"라고 말합니다. Iris는 주문을 찾고, 전화를 싫어한다는 지난 대화를 떠올려 판매자에게 대신 전화하겠다고 제안합니다. 승인을 받으면 전화하고, 실제로 환불됐는지 확인합니다.

**지금부터 지키는 선.** 전화, 발송, 결제, 일정 변경처럼 외부 서비스의 상태를 바꾸거나 다른 사람에게 연락하는 일은 사용자의 승인 없이 하지 않습니다. 확인하지 못한 결과를 완료라고 말하지 않습니다.

## 사용자 요청 하나를 맡아 개발하기

Iris에 직접 맡기고 싶은 일 하나를 고릅니다. 모듈을 나눠 맡는 대신, 요청을 맡은 사람이 앱부터 실제 결과까지 확인합니다.
[개발 에이전트](AGENTS.md)에게 목표와 금지할 행동을 말하면 에이전트가 [필요한 절차](.agents/skills/iris-task/SKILL.md)를 찾습니다.

> Iris가 네이버 쇼핑에서 생수 두 상품을 배송비 포함 1L당 가격으로 비교하는지 확인해 줘. 장바구니는 건드리지 마. 결과가 틀리면 원인을 찾아줘.

1. **원인 찾기.** 배송비가 빠졌다면 개발 에이전트가 [같은 실행을 추적합니다](.agents/skills/iris-diagnose/SKILL.md). 화면에 보인 값이 모델에 전달되지 않았다면 안내가 아니라 전달 과정을 고칩니다.
2. **지식 남기기.** [기존 지식](.agents/skills/iris-task/shopping.md)을 확인하고, 효과를 검증한 안내만 추가합니다. 여러 쇼핑몰에 공통인 단가 계산 기준은 **Skill**에, 특정 화면에서 배송비를 찾는 법은 **Playbook**에 둡니다.
3. **완료 확인.** 같은 요청으로 수정 전후를 비교하고 다른 상품도 시험합니다. [PR](.agents/skills/pr/SKILL.md#evidence)에 단가가 맞고 장바구니가 그대로였다는 근거를 남깁니다. 확인하지 못한 부분은 따로 적습니다.

개인 플러그인은 필요 없습니다. [저장소 신뢰와 PR 알림 설정](docs/development.md#브랜치)은 별도입니다.

## 개발 시작

기본 서버(`app.main:app`)에서는 `GET /health`로 상태를 확인합니다. 브라우저에서 Agent를 실행할 때는 아래의 로컬 또는 공용 개발 모드를 사용합니다.
API 키나 데이터베이스 없이 서버를 실행할 수 있습니다.

```bash
git switch dev
docker compose up --build api
```

다른 터미널에서 `curl http://127.0.0.1:8000/health`를 실행하면 `{"status":"ok"}`가 반환됩니다.
서버를 종료한 뒤에는 `docker compose down`으로 정리합니다.

### 설계·규격

- [모듈 경계와 면접 일정 변경 예시](docs/architecture.md)
- [공통 데이터와 인터페이스 설계 범위](docs/interfaces.md) · [채팅에 사진과 파일 첨부하기](docs/interfaces.md#채팅-첨부)
- [새 도구 만들기 · 공통 Tool 실행 프레임워크](docs/tool-framework.md)
- [새 업무에 기존 도구와 승인 규격 재사용하기](docs/reusable-actions.md)
- [공공 API 134개 · 도구 검색과 Titan 임베딩](docs/public-api-catalog.md)
- [기존 Agent Loop로 매장 예약하기 · Android 1.5 채팅과 Iris 일정](docs/date-course.md)
- [개인 일정과 알림으로 예약 시간 문의하기](docs/notification-contracts.md) · [문자 알림과 예약처 시범 연결](docs/booking-pilot.md)

### 에이전트·도구·실기기 검증

- [Agent Loop 개발 제안 · 모델이 업무에 숙련되려면 무엇이 필요한가](docs/agent-loop.md)
- [에이전트의 한 번의 판단 검증](docs/agent-use-validation.md) · [Mobile Use 실기기 확인](docs/mobile-use-v2.md) · [Browser Use 공개 웹 확인](docs/browser-use-v2.md)
- [모바일 탐색 v1 · 서버 설정과 앱 연동 예시](docs/mobile-use.md) · [Android 배민 담기 목표](docs/intent/android-mobile-use.md)와 [명세](docs/spec/SPEC-android-mobile-use.md)
- [Iris와 실시간으로 말하면서 일 맡기기 명세](docs/spec/SPEC-live-voice.md) — [Android 로컬 QA에서 대화만 시험하기](tools/phone_lab/README.md#실시간-음성-대화)
- [Mobile Use 세션 인계 · Note20에서 앱별 업무 지식 검증하기](docs/mobile-use-handoff.md)
- [Browser Use 세션 인계 · Chromium 워커에서 사이트별 업무 지식 검증하기](docs/browser-use-handoff.md)
- [실제 주문과 Google 조회](tools/real_order/README.md) · [확정한 의도](docs/intent/real-e2e.md) · [전체 통과 기준](docs/spec/capability-map.md) — Android QA와 내 PC만 사용합니다. [발표용 시연](tools/phone_lab/README.md#제안함-실험)에 실제 계정을 넣지 마세요.
  - 명세 초안: [주문 조회](docs/spec/SPEC-order-read.md) · [선제 알림](docs/spec/SPEC-delivery-alert.md) · [반품 화면](docs/spec/SPEC-return-preview.md) · [AI 통화](docs/spec/SPEC-ai-call.md)

### 기억·보안·개인정보

- Memory & Consistency: [요구사항](docs/memory-requirements.md) · [실험 설계안](docs/memory-experiments.md) · [마일스톤과 이슈 초안](docs/memory-milestones.md) · [실험과 이슈 작성 사례](docs/goal-issue-research.md) · [용어](docs/memory-glossary.md)
- [개인정보 처리 현황 · 저장, 전송, 삭제와 개인정보위 안내서 기준](docs/privacy.md)
- 보안 설계안 v0.4 · [승인 모드와 운영 기준](docs/security-v0.4.md) · [LLM Gateway와 WebSocket 인계](docs/security-gateway-handoff.md) · [검증과 적용 조건](docs/security-validation.md)

### 개발·운영·지표

- [Python 개발 환경, 테스트, 브랜치 사용법](docs/development.md)
- [Iris 관리자 접속과 배포](docs/dashboard-access.md) · [경로와 단계별 병목](docs/dashboard-records.md) · [AWS 지표와 진단 이벤트](docs/dashboard-aws.md)
- [내 활동 조회·삭제와 개발자 진단 로그](docs/run-logging.md) · [개선용 사용 기록 찾기](docs/run-logging.md#개선용-사용-기록) · [키별 모델 사용량](docs/run-logging.md#키별-모델-사용량)
- [기능별 병목과 배포 전후 변화, 주간 개발 보고](docs/team-metrics.md) · [이슈별로 제품 결과·개발 도구 사용량·사람의 공수 기록하기](docs/work-log.md)
- [Runtime 모델 비교 · Terra, Luna, Nova 2 Lite](docs/runtime-benchmark.md)

## Iris Agent Playground

저장소 루트에서 개발 서버를 한 프로세스로 시작하고 [Playground](http://127.0.0.1:8010/) 또는 [API 문서](http://127.0.0.1:8010/docs)를 엽니다.
서버의 `.env`에서 `HEARTS_MAIN_MODEL` 한 줄로 Playground와 실행 API의 기본 대화 모델을 고릅니다. 설정을 생략하면 `openai`를 사용합니다.

| HEARTS_MAIN_MODEL | 대화 모델 | 서버에 필요한 인증 |
| --- | --- | --- |
| `openai` | OpenAI GPT-6.1 Terra | `OPENAI_API_KEY` |
| `luna` | OpenAI GPT-6 Luna | `OPENAI_API_KEY` |
| `auto` | [작업에 따라 Luna·Terra 자동 선택](docs/development.md#자동-선택) | `OPENAI_API_KEY` |
| `ergo` | Amazon Bedrock Ergo 1.0 | `BEDROCK_PROJECT_ID` 및 AWS 인증 |
| `nova` | Amazon Bedrock Nova 2 Lite | `BEDROCK_PROJECT_ID` 및 AWS 인증 |

예를 들어 `HEARTS_MAIN_MODEL=nova`로 저장한 후 API 서버를 다시 시작합니다. Docker에서는 API 컨테이너를 재생성하세요.
모델을 호출하면 질문과 도구 결과가 선택한 제공자에게 전송되며 추론 요금이 발생합니다. [외부 전송 범위](docs/privacy.md#외부로-보내는-정보)를 확인하세요.
역할별 모델과 요청·일별 예산을 설정하려면 [LLM Gateway](docs/development.md#llm-gateway)를 참고하세요. 브라우저 행동 판단은 기본적으로 별도의 [Bedrock 설정](#bedrock으로-가상-일정-조회)을 사용합니다. Python 3.12 이상과 uv로 실행하세요.

```bash
uv run --locked --env-file .env uvicorn app.playground:app --host 127.0.0.1 --port 8010 --no-proxy-headers
```

1. **월요일과 화요일 일정을 보여줘**를 선택하면 오른쪽에서 모델과 도구 호출을 확인할 수 있습니다. 좁은 화면에서는 새 대화 옆 파형 아이콘으로 추적을 엽니다.
2. **일정 도구 입출력**에서 조회 내용을, **JSON**에서 단계별 원본 이벤트를 확인합니다. **실행 설정**에서 시스템 프롬프트와 도구, 호출 한도를 확인합니다.
3. 모델 키나 과금 없이 테스트하려면 왼쪽 상단에서 **Mock**을 선택합니다. 이 경우 서버 실행 명령에서 `--env-file .env`를 생략할 수 있습니다.

질문마다 새로 실행하지만 [앞의 답에 이어 말할 수 있습니다](docs/interfaces.md#앞의-답에-이어-말하기). `.env`에 `HEARTS_MEMORY=1`을 넣으면 OpenAI와 Bedrock 모드에서 [들은 말을 기억해](docs/interfaces.md#대화에서-들은-말-기억하기) 다음 질문에도 씁니다. **새 대화**를 누르면 앞의 답을 넘기지 않습니다. 저장한 기억은 그대로 씁니다. 실행 중에는 전송 버튼이 중지 버튼으로 바뀝니다.
로컬 Playground는 가상 일정으로 동작합니다. 위 로컬 실행 명령은 인증이 없으므로 외부에 공개하지 마세요.

### 공용 개발 서버

[개인 일정 API](docs/developer-api.md#개인-일정과-마감)에 저장하면 같은 소유자의 API 실행에서 날짜와 요일별로 조회할 수 있습니다. 공용 OpenAI·Bedrock 실행은 PostgreSQL에서 읽은 본인 일정을 사용합니다. Mock은 명시적으로 고르는 오프라인 시험용입니다.

기본 배포는 Playground를 끈 상태입니다. 팀 테스트용 EC2에서만 [공용 모드 설정](docs/development.md#공용-playground)을 적용합니다.
팀원은 브라우저에서 `https://<서버의 공인 IPv4>`에 접속해 기존 개인 API 키로 로그인합니다.
로그인은 최대 8시간 유지되며 서버를 재시작하면 다시 로그인해야 합니다. 사용 후 우측 상단 **로그아웃**을 누르세요.
공용 서버 사용자는 별도의 OpenAI 키나 AWS 인증이 필요하지 않습니다. 각자 시작한 실행만 조회하거나 중지할 수 있습니다.

Python에서 직접 호출하려면 저장소 루트의 `.env`에 `HEARTS_API_KEY`를 넣고
`uv run --locked python -m examples.hearts_api`로 인증을 확인합니다.
[공용 API 클라이언트](docs/developer-api.md#python-클라이언트)가 매 요청에 키를 붙입니다.

[실행 API와 보관 범위](docs/interfaces.md#playground-실행-api) · [개발자별 API 키 발급과 호출](docs/developer-api.md)

## Agent Loop 실행

저장소 루트에서 Python 3.12 이상과 uv로 실행합니다. 기본값은 오프라인 모드입니다.
테스트용 모델과 가상 일정만 사용하므로 API 키, DB, Google 계정 없이 동작합니다.

```bash
uv sync --locked
uv run --locked python -m app.runtime.demo "화요일에 뭐 있어?"
```

```text
사용자 요청  화요일에 뭐 있어?
① 모델 판단  화요일 일정 조회 필요
② 도구 실행  get_schedule(day='화요일')
③ 도구 결과  오전 10시 팀 회의
최종 응답    [completed] 조회한 일정은 다음과 같습니다.
화요일 오전 10시 팀 회의
```

### OpenAI로 가상 일정 조회

개인 개발용 OpenAI 키를 로컬 `.env`에 설정하고 가상 일정으로 Responses API의 도구 호출과 답변을 확인합니다. 실제 추론 요금이 발생합니다.

```bash
uv run --locked --env-file .env python -m app.runtime.demo --openai "화요일 일정 알려 줘"
```

### Bedrock으로 가상 일정 조회

`--bedrock`을 붙이면 실제 모델이 월요일과 화요일 중 어떤 일정을 조회할지 결정합니다.
질문과 도구 결과가 AWS로 전송되고 추론 요금이 발생하므로 가상 데이터만 사용하세요.
`--bedrock`은 `HEARTS_MAIN_MODEL`의 `ergo` 또는 `nova` 선택을 따릅니다. `openai`가 기본일 때 명시적으로 Bedrock을 선택하면 `BEDROCK_MODEL_ID`(기본 [Ergo 1.0](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html))를 사용합니다.
글로벌 추론 프로필은 서울 리전에서 요청해도 다른 국가에서 처리될 수 있습니다.

**처음 설정할 때** 각자 [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html) 2.32.0 이상으로 팀 계정에 로그인합니다.
브라우저에서 본인의 IAM 사용자를 선택하고 터미널에 표시된 계정을 확인합니다.

```bash
aws login --profile hearts --region ap-northeast-2
aws sts get-caller-identity --profile hearts
test -f .env || cp .env.example .env
```

저장소 루트의 `.env`에서 다음 두 항목을 설정합니다. 기존 파일이 있다면 누락된 항목만 추가하세요.

| 항목 | 설정할 값 |
| --- | --- |
| `AWS_PROFILE` | 위에서 로그인한 로컬 프로필 이름. 예시에서는 `hearts` |
| `BEDROCK_PROJECT_ID` | 팀 내부에서 공유한 서울 리전 `hearts-dev`의 ID(`proj_`로 시작) |

실제 프로젝트 ID와 `.env`는 Git에 올리지 않습니다. 인증은 AWS SDK가 처리하므로 키나 세션 토큰을 공유할 필요가 없습니다.
세션이 만료되면 `aws login --profile hearts`를 다시 실행하세요.

**실행할 때** `--env-file .env`로 로컬 설정을 읽습니다. 셸이나 배포 환경에 변수를 직접 지정했다면 이 옵션을 생략할 수 있습니다.

```bash
uv run --locked --env-file .env python -m app.runtime.demo --bedrock \
  "월요일과 화요일 일정을 각각 조회하고, 시작 시각이 더 이른 약속을 알려 줘."
```

- [공통 설정](app/core/config.py)에서 모델 ID와 호출 한도, 타임아웃, 재시도를 관리합니다. AWS 리전은 `AWS_REGION`으로 변경할 수 있습니다.
- [모델 생성](app/core/llm.py) 시 프로젝트 ID가 없거나 `default`이면 AWS 호출 전에 중단합니다. Bedrock 모델 요청에 같은 `projectIdentifier`를 전달합니다.
- AWS SDK의 기본 인증을 사용합니다. [Bedrock 프로젝트](https://docs.aws.amazon.com/bedrock/latest/userguide/projects.html)와 선택한 추론 프로필 및 모델에 대한 `bedrock:InvokeModel` 권한이 필요합니다.
- 모델 호출당 기본 출력 한도는 1,024토큰입니다. 서버의 [음성 모드](docs/interfaces.md#음성-출력)에서 최종 답변을 생성할 때만 4,096토큰입니다. 마지막 줄에 도구 조회 전후의 모델 호출을 합산해 입력·출력·전체 토큰 수를 표시합니다. 사용량을 받지 못하면 `확인 불가`로 표시합니다. 호출이 실패하면 다른 모델로 전환하지 않고 종료 코드 1을 반환합니다.

### 실행 흐름

[데모](app/runtime/demo.py)의 기본 모델은 월요일과 화요일을 구분하는 규칙 기반 모델입니다.
[AgentRuntime.run(task)](app/runtime/graph.py)은 전달받은 모델과 조회 도구로 LangGraph를 실행합니다.

```text
Task → reason ── 최종 답변 또는 실패 → TaskResult
         ├─ 일반 조회 → tools → reason
         ├─ 단계 조회 → tools → (step_plan → step_execute) 반복 → reason
         └─ 승인 필요 → propose → approve(결정 대기) → execute → reason
```

- 한 업무에서 상위 모델은 최대 22회, 도구는 웹 탐색을 포함해 총 20회까지 호출합니다. 도구를 한 번씩 20회 요청해도 일반 채팅은 21번째 호출에 답변할 수 있습니다. 음성 모드는 21번째 호출에서 조회 종료를 판단하고 22번째 호출에서 답변을 작성합니다.
- 한 응답에 요청한 도구를 각각 셉니다. 묶음 전체가 남은 한도를 넘거나 마지막 모델 호출에서 도구를 요청하면 그 묶음은 실행하지 않습니다.
- 도구는 [ToolSpec](docs/interfaces.md#도구-추가)으로 등록합니다. 외부에 영향을 주는 도구는 `needs_approval=True`로 등록해 사용자의 승인을 받습니다. 실제 계정 권한 판정은 아직 구현하지 않았습니다.
- [일정 변경의 모듈 간 호출 규격](docs/runtime-actions.md)에서 승인, 중복 방지, 응답 유실 후 확인 과정을 가상 일정으로 검증할 수 있습니다.
- 데모의 실행 상태는 한 번의 호출 동안만 유지됩니다. 서버에서는 [DB에 저장해 재시작 후 이어 갈 수 있습니다](docs/development.md#실행-상태-저장). `completed`는 모델이 최종 답변을 반환했다는 뜻입니다.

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
도구 종료 이벤트의 `event_type`은 실행 상태를, `tool_outcome`은 도구가 확인한 업무 결과를 나타냅니다.
예를 들어 전화는 정상적으로 끝났지만 상대방이 예약을 거절했다면 `tool_completed`와 `failed`가 함께 표시됩니다.
마지막 이벤트에서 전체 소요 시간, 모델·도구 호출 횟수, 모델이 제공한 토큰 합계를 확인합니다. 오프라인 모델은 토큰 사용량을 제공하지 않습니다.

### 공용 Playground 웹 탐색

API 서버의 `.env`에서 `WEB_SEARCH_PROVIDER`로 대화 모델의 `web_search` 제공자를 선택합니다. 변경한 뒤 API를 다시 시작합니다. 공용 서버는 `/opt/hearts/.env`를 사용하며 로컬 키는 배포하지 않습니다.

| WEB_SEARCH_PROVIDER | 서버에서 사용하는 키 | 검색 방식 |
| --- | --- | --- |
| 미지정 | `TAVILY_API_KEY` 우선, Exa 키만 있으면 `EXA_API_KEY` | Tavily Advanced 실패 시 Exa Auto |
| `tavily` | `TAVILY_API_KEY` 필수, `EXA_API_KEY` 선택 | Tavily Advanced 실패 시 Exa Auto |
| `exa` | `EXA_API_KEY` | Exa Auto |

명시한 제공자의 키가 없거나 설정값이 잘못되면 `web_search`를 등록하지 않습니다. Tavily 요청이 시간 초과, HTTP 오류, 응답 형식 오류로 실패하고 Exa 키가 있으면 같은 공개 검색어로 Exa에 한 번 요청합니다. 정상 응답이 0건이거나 사용자가 취소한 경우에는 재시도하지 않습니다. “용인 미용실 추천해줘”처럼 물으면 최대 8건의 발췌(결과당 최대 1,200자)와 출처를 모델에 전달합니다. 최종 답변은 기존 에이전트가 작성합니다.

주변 장소 찾기는 `KAKAO_REST_API_KEY`를 넣으면 켜집니다. [카카오 디벨로퍼스](https://developers.kakao.com)에서 앱의 **카카오맵 > 사용 설정**을 켜고 REST API 키를 사용합니다. 무료 사용량은 개발자 계정에서 처음 활성화한 앱에만 제공됩니다. [앱과 주고받는 규격](docs/interfaces.md#주변-장소-찾기)

택배 배송 조회는 `SWEETTRACKER_API_KEY`를 넣으면 켜집니다. [스마트택배](https://info.sweettracker.co.kr/apidoc/)에서 발급한 API 키를 서버에만 둡니다. 공용 서버에서는 Nginx에도 `/api/parcels/lookup`을 허용해야 합니다. [조회 규격과 한도](docs/interfaces.md#택배-배송-조회)

모델의 지도 도구 선택 판단을 일상 문장 20건으로 로컬 점검하려면 [지도 판단 도구](tools/map_lab.py)를 실행합니다(`uv run --locked python -m tools.map_lab`). `OPENAI_API_KEY`로 실제 모델만 호출하므로 추론 요금이 발생하며, 장소 검색 결과와 기기 위치는 가상 데이터를 사용합니다.

공용 서버에서는 `/opt/hearts/.env`에 이 키가 있으면 켜지고, 키를 지우고 다시 배포하면 꺼집니다. 켤 때는 아래 순서를 따릅니다.

1. 호스트의 [진단 로그 전송기](docs/development.md#공용-서버의-진단-로그-전송)를 먼저 갱신합니다. 이전 전송기는 새 도구 이름을 모릅니다.
2. `/opt/hearts/.env`에 키를 넣고 최신 `dev`를 다시 배포합니다.
3. `GET /config`의 `location_requests`가 true인지 확인합니다.

OpenAI 또는 Bedrock 모드에서 `browser_use`가 실행 설정에 보이면 “https://playwright.dev/python/ 에서 Get started 링크를 열고 설치 방법을 알려줘”처럼 요청합니다. 일반 질문과 가상 일정 조회에는 브라우저가 필요 없습니다. Mock은 기존 일정 도구만 사용합니다.

선택한 대화 모델이 도구를 고르고 답변합니다. 웹 탐색 중 다음 행동 판단은 `BEDROCK_BROWSER_MODEL_ID`(기본 Nova 2 Lite)를 따릅니다. 사이트를 지정한 검색 요청에서는 지원하는 공개 검색 양식에 한해 검색어 입력, 정렬, 재고 필터와 검색 버튼을 사용할 수 있습니다. [지원 조건과 검증 방법](docs/development.md#공용-브라우저-배포)을 참고하세요.

공개 HTTPS 자료 조회만 지원합니다. 페이지 본문과 URL은 모델에 전달되고 검색어는 외부 검색 서비스에 전송될 수 있습니다. 개인정보나 인증 링크는 입력하지 마세요. [한도와 배포 조건](docs/development.md#공용-브라우저-배포)을 확인하세요.
