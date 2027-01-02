# 개발 시작하기

| 찾는 것 | 읽을 곳 |
| --- | --- |
| 작업 브랜치, PR 알림 hook, 개인 PR 자동 머지 | [브랜치](#브랜치) · [개인 PR 자동 머지](#개인-pr-자동-머지) |
| 로컬 Python 실행과 테스트, Backend CI 구성 | [Python으로 실행](#python으로-실행) · [테스트](#테스트) |
| 로컬 PostgreSQL, 실행 상태 저장, 7a 분리·첨부 | [선택 사항인 PostgreSQL](#선택-사항인-postgresql) · [실행 상태 저장](#실행-상태-저장) |
| Runtime DB 시험, 기억 Playground, 휴대폰·효율 비교 | [Runtime 승인·복구 시험](#runtime-승인복구-시험) · [기억 시험용 Playground](#기억-시험용-playground) · [개발 작업 점검 순서](#개발-작업-점검-순서) |
| 로컬 Gmail 수집 및 스케줄러 확인 | [실제 Gmail 수집 확인 (로컬)](#실제-gmail-수집-확인-로컬) |
| 개발 서버 배포, 배포 시간·잠금, 배포 전 저장소 검사 | [개발 서버 배포](#개발-서버-배포) · [배포 전 저장소 검사](#배포-전-저장소-검사) |
| 공용 Playground, LLM Gateway, 공용 브라우저 배포 | [공용 Playground](#공용-playground) · [LLM Gateway](#llm-gateway) · [공용 브라우저 배포](#공용-브라우저-배포) |

## 브랜치

최신 `dev`에서 사용자 요청별로 분기합니다. 예시는 면접 일정 변경입니다.

```bash
git clone https://github.com/Hearts-Team/Iris-Server.git
cd Iris-Server
git switch dev
git pull --ff-only
git switch -c feature/reschedule-interview
```

처음 한 번 `gh auth login`으로 GitHub에 로그인하고, 쓰는 에이전트에서 이 저장소의 hook을 허용합니다. 세션을 시작하거나 대화가 압축될 때 나에게 온 PR 요청을 에이전트에게 보여주는 hook입니다.

- **Claude Code:** 저장소 폴더를 신뢰합니다.
- **Codex:** 저장소 폴더를 신뢰하고 `/hooks`에서 hook을 승인합니다. 승인하기 전에는 실행되지 않습니다.
- **omp:** 저장소 루트에서 실행합니다.

신뢰하기 전에 저장소의 설정과 실행할 명령을 검토합니다. 루트에서 시작하면 Claude Code는 `CLAUDE.md`를 통해, Codex와 omp는 `AGENTS.md`에서 [작업 규칙](../AGENTS.md)을 읽습니다. Skill 목록에 없어도 규칙의 링크로 절차를 엽니다. PR 알림은 별개입니다. `uv`와 인증한 `gh`가 필요합니다. hook을 쓸 수 없으면 루트에서 `uv run --no-project python -m tools.pr_inbox`를 실행합니다. 조회 실패는 요청이 없다는 뜻이 아닙니다.

앱에서 시작하면 [클라이언트 작업 규칙](https://github.com/Hearts-Team/Iris-Client/blob/dev/AGENTS.md)도 확인합니다. 각 저장소에서 `gh pr list --base dev`로 겹치는 작업을 찾습니다. 작업 브랜치에서 `dev`로 PR을 열고 통합한 뒤 `dev`에서 `main`으로 반영합니다. 머지 절차는 각 저장소의 규칙을 따릅니다.

### 개인 PR 자동 머지

[Auto-merge personal dev PR](../.github/workflows/auto-merge-dev.yml)은 같은 저장소에서
`kimhyungwang` 계정이 작성한 `dev` 대상 PR만 자동 머지합니다. [판정 코드](../tools/auto_merge_dev.py)는
PR 작성자의 GitHub 계정 ID를 확인합니다. 다른 팀원의 머지 절차는 그대로입니다.
자동 머지를 보류하려면 PR을 초안으로 열어 두세요. 준비가 끝나면 **Ready for review**로 전환합니다.

- `Backend CI` 또는 `PR body`가 성공하면 두 워크플로의 최신 실행을 대조합니다.
  같은 PR과 커밋의 `CI plan`, [핵심 상시 검사](#테스트), `Door`가 모두 성공해야 하며,
  선택·머지 후 실행 잡 7개(경로별 선택 잡 4개와 PR 상시 건너뜀 3개: `Booking Phone DB`,
  `Playground UI`, `Browser Orders UI`)도 같은 실행 회차에서 모두 성공 또는 건너뜀(`skipped`)
  상태여야 합니다.
  CI에서 검사한 임시 머지 커밋의 두 부모가 현재 `dev`와 PR 브랜치 끝에 일치해야 합니다.
- PR 본문과 `One-way` 상태가 둘 다 `two-way`이고, 전체 검사와 저장소 머지 조건을 충족해야 합니다.
  리뷰 요청, 변경 요청, 미해결 리뷰 대화가 있으면 보류합니다. 분류와 상태 갱신은 약 11분까지 기다립니다.
  보류 후 리뷰나 판정이 정리되면 해당 PR의 `PR body` 작업을 다시 실행해 판정을 요청할 수 있습니다.
  최신 회차에서 필수 검사 결과가 빠졌다면 `Backend CI`를 다시 실행합니다. `dev`가 앞서면 브랜치를 먼저 동기화합니다.
- 자동 머지 작업은 기본 브랜치의 코드만 실행합니다. 검사와 PR을 조회하고 머지 커밋을 만들고
  배포를 요청하는 권한은 이 작업의 `GITHUB_TOKEN`에만 부여합니다. 개인 토큰은 필요 없습니다.

이 토큰으로 머지하면 `push` 워크플로가 시작되지 않으므로 `Backend CI`를 `dev`에서 직접 호출합니다.
`auto_merge_sha`와 실행 커밋이 다르면 중단합니다. 일치하면 [CI plan](../tools/ci_reuse.py)으로
같은 트리를 검사한 PR의 핵심 상시 검사 결과와 검증된 Docker 이미지, 그리고 PR에서 이미 통과한 선택 잡
결과를 재사용해 [개발 서버에 배포](#개발-서버-배포)합니다. PR에서 건너뛰었거나 같은 실행 회차의 성공
기록이 없는 머지 후 실행 잡 3개(`Booking Phone DB`, `Playground UI`, `Browser Orders UI`)와
4개 선택 잡(`Memory DB`, `Runtime DB`, `Runtime Queue DB`, `Browser Agent UI`)은 머지 후 실행해
모두 통과한 뒤 배포합니다. PR에서 검사한 두 부모 커밋(`[base, head]`)과 실제 머지 커밋의 부모가 정확히 같지 않으면
`Gitleaks`를 다시 실행하고, `auto_merge_sha`가 비어 있는 수동 실행은 7개 선택·머지 후 실행 잡을
포함한 전체 검사를 모두 다시 실행합니다. 별도의 의존성 캐시 갱신은 다음 일반 푸시 때 실행됩니다.

자동 머지 작업의 성공만으로 배포가 끝났다고 판단하지 않습니다. 머지 커밋의 `Backend CI`에서
마지막 배포 작업까지 확인하세요. 머지 직후 중단되거나 응답이 끊기면 같은 쓰기 요청을 자동 반복하지 않습니다.
이미 머지됐다면 기존 배포 실행과 서버 반영 여부부터 확인합니다. 최신 `dev`에 미배포 상태이고
진행 중인 배포가 없을 때만 `Backend CI`를 `dev`에서 수동 실행합니다.

## Python으로 실행

Python 3.12 이상과 uv를 사용합니다. CI에서는 Python 3.13으로 검사합니다.

```bash
uv sync --locked
uv run uvicorn app.main:app --reload
```

[API 문서](http://127.0.0.1:8000/docs)에서 상태 확인 요청을 실행할 수 있습니다.
Docker 방식은 [README](../README.md)를 참고하세요. 두 방식 모두 기본 포트는 8000입니다.

## 테스트

로컬에서는 변경한 동작을 확인할 수 있는 가장 작은 테스트를 실행합니다. 예를 들어 모델 선택 조건을 바꿨다면 해당 조건을 다루는 테스트만 고릅니다.

```bash
uv run --locked pytest -q tests/runtime/test_routing.py::test_auto_role_overrides_and_existing_specialists
```

Runtime 테스트에 필요한 [공통 픽스처](../tests/runtime/conftest.py)는 테스트 함수의 인자로 받습니다. 여러 파일에서 쓰는 준비 코드는 [가상 도구와 모델](../tests/runtime/run_helpers.py), [HTTP 요청과 응답](../tests/runtime/api_helpers.py), [OpenAI 응답 대역](../tests/runtime/openai_helpers.py), [강제 종료 시험 서버](../tests/runtime/crash_server.py)에서 가져옵니다.

PostgreSQL이 필요한 시험은 `db test`로 실행합니다. `--workers N`을 붙이면 일회용 PostgreSQL 컨테이너 하나를 켜고 그 안에 작업자별 독립 DB와 역할을 N개 만들어 시험을 나눠 동시에 실행합니다.

```bash
uv run --locked python -m tools.memory_lab db test --workers 4 -- -m runtime_db tests/runtime
uv run --locked python -m tools.memory_lab db test --workers 4 -- -m "memory_db or proactivity_db" tests/memory tests/proactivity tests/integration/test_connections.py
```

- `--workers`는 `--` 앞에 적습니다. 작업자마다 연결과 메모리를 쓰므로 기본값은 1입니다. 여유가 있을 때만 늘립니다.
- 결과를 남기려면 `--` 뒤에 `--junitxml=경로`를 붙입니다. 보고서 저장 여부와 관계없이 시험을 하나도 실행하지 않거나 수집·실행 중 건너뛴 시험이 있으면 명령이 실패합니다.
- 작업자마다 자기 전용 DB와 역할만 쓰므로 서로의 기록을 읽거나 지우지 않습니다. 작업자가 도중에 죽으면 새로 띄우지 않고 실패로 끝냅니다.
- Proactivity는 같은 PostgreSQL 컨테이너 안에 작업자별 전용 DB를 따로 만듭니다. 이 DB에서만 시험마다 스키마를 만들고 지웁니다. 기억 재시작 시험은 이전 실행을 복구하지 않도록 확인된 일회용 기억 DB를 먼저 비웁니다.
- 끝나거나 중단되면 켠 컨테이너와 볼륨을 지웁니다. 지우지 못한 DB는 `db down --state` 명령으로 안내합니다.
- 시험이 끝나면 지우는 DB라서 디스크 기록을 기다리지 않게 설정합니다. `db up`과 Playground의 DB에는 적용하지 않습니다.

전체 회귀 검사, Ruff 전체 검사, PostgreSQL 통합·백업 복원, 브라우저 검사와 Docker 빌드는 [Backend CI](../.github/workflows/ci.yml)에 맡깁니다. 실패를 재현할 때는 실패한 사례부터 실행합니다.

| CI 작업 | PR 실행 | 검사 범위 |
| --- | --- | --- |
| `Check core`, `Check runtime`, `check` | 항상 실행 | `Check core`(Ruff, `tests/runtime` 제외 일반 pytest, 백업과 격리 복원)와 `Check runtime`(`tests/runtime` 비-DB pytest)을 병렬 실행합니다. PR의 필수 검사 `check`는 두 잡과 `Gitleaks`, `Docker`, 경로에 따라 선택한 DB·UI 검사까지 모두 통과해야 성공합니다. |
| `Gitleaks`, `Docker` | 항상 실행 | 커밋 내 비밀값, 이미지 빌드, 서비스 기동과 OpenAPI |
| `Memory DB` | 경로별 선택 | PostgreSQL에서 기억 재생·대화 복구(`memory_db`)와 Proactivity 큐·저장소(`proactivity_db`) 검사 |
| `Runtime DB` | 경로별 선택 | PostgreSQL에서 실행 승인·알림 제안·복구(`runtime_db and not booking_phone_db`, `queue` 제외) 검사 |
| `Runtime Queue DB` | 경로별 선택 | PostgreSQL에서 7a 큐·워커(`tests/runtime/queue`, `test_playground_queue.py`) 검사 |
| `Browser Agent UI` | 경로별 선택 | 실제 Chromium에서 `tests/interaction/computer_use`(`chromium`) 검사 |
| `Booking Phone DB` | 머지·배포 전 실행 | PostgreSQL에서 예약·전화 7개 통합 시험(`runtime_db and booking_phone_db`) 검사 |
| `Playground UI` | 머지·배포 전 실행 | 실제 Chromium에서 [Playground 화면](../tests/interaction/test_playground_ui.py)과 소켓(`chromium`, `computer_use`·`tests/integration` 제외) 검사 |
| `Browser Orders UI` | 머지·배포 전 실행 | 실제 Chromium에서 가상 쇼핑몰 주문 `tests/integration`(`chromium`) 검사 |

일반 CI에서는 위 PostgreSQL(`memory_db`, `proactivity_db`, `runtime_db`), Chromium(`chromium`), 유료 Bedrock 실호출(`bedrock`) 표시가 있는 사례를 제외합니다. DB와 Chromium 검사는 필수 묶음의 실행 건수가 0이거나 건너뛴 사례가 있으면 실패합니다.

Ubuntu 러너에서 AppArmor가 사용자 네임스페이스 생성을 제한하면 Chromium 작업(`Playground UI`, `Browser Agent UI`, `Browser Orders UI`)은 [Chromium 안내](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md)에 따라 설치한 Headless Shell 실행 파일 하나에만 생성 권한을 부여합니다. 워커는 Linux 샌드박스를 켠 채로 실행합니다.

PR에서는 `Check core`, `Check runtime`, `Gitleaks`, `Docker`를 항상 실행하고,
[경로 판별기](../tools/ci_scope.py)가 변경된 영역과 연결된 PostgreSQL·Chromium 선택 잡 4개(`Memory DB`,
`Runtime DB`, `Runtime Queue DB`, `Browser Agent UI`)만 함께 실행합니다.
`check`는 경로 판별기가 명시적으로 제외한 잡만 건너뛸 수 있습니다. DB 시험 중 실패한 사례는 전체 결과를 기다리지 않고 로그에서 `FAILED tests/파일명.py:줄번호`로 찾을 수 있습니다. 나머지 시험은 계속 실행합니다.
공통 인프라·계약·코어·워크플로가 바뀌었거나 변경 범위를 확인할 수 없으면 4개 선택 잡을 모두 안전하게
실행합니다. `Booking Phone DB`, `Playground UI`, `Browser Orders UI` 3개 잡은 모든 PR에서 건너뛰고
`dev`·`main` 푸시 및 수동/자동 머지 실행에서 실행하며, `dev`에서는 통과한 뒤 배포합니다(전환기 PR에서
동일 트리로 이미 통과한 기록이 있으면 재사용 가능).
같은 PR에 커밋을 연달아 푸시하면 PR 번호 단위로 이전 실행을 자동 취소하며,
`push`(`dev`·`main`)와 `workflow_dispatch`는 실행별 고유 그룹(`run_id`)으로 분리해 서로 취소하지 않습니다.
`auto_merge_sha`를 비운 수동 실행(`workflow_dispatch`)과 `dev`·`main` 푸시에서는 머지 후 실행 잡 3개와
4개 선택 잡을 포함한 전체 검사를 모두 대상으로 둡니다.
`dev`·`main`에 머지하거나 `dev`에서 [개인 PR 자동 머지](#개인-pr-자동-머지)로 호출되면 [CI plan](../tools/ci_reuse.py)이
같은 저장소의 해당 PR에서 마지막으로 실행한 Backend CI를 확인합니다. 핵심 상시 검사가 모두 성공했고
PR에서 검사한 임시 머지 커밋과 실제 머지 커밋의 Git 트리가 같으면 해당 결과와 PR에서 동일 회차로 통과한
선택 잡 결과를 재사용합니다. 커밋 SHA가 달라도 전체 파일 내용과 경로, 파일 모드가 같으면 됩니다.
재사용한 실행은 작업 요약에서 확인할 수 있습니다.

- 트리가 다르거나 핵심 상시 검사 성공 기록을 확인할 수 없으면 전체 검사를 모두 다시 실행합니다. 직접 푸시와 포크 PR도 이 경로를 따릅니다.
- PR에서 건너뛰었거나 같은 실행 회차의 성공 기록이 없는 선택 잡은, 머지 후 실행(`push` 및 `auto_merge_sha`가 있는 `workflow_dispatch`)에서 나머지 재사용 결과와 별개로 반드시 실행해 통과한 뒤 배포합니다.
- 트리가 같아도 스쿼시 머지나 부모 커밋 불일치 등으로 커밋 범위가 달라지면 `Gitleaks`는 다시 실행합니다.
- `dev` 배포용 이미지를 가져오거나 검증할 수 없으면 [Docker 검사](#개발-서버-배포)만 다시 실행합니다.

화면 오류를 로컬에서 재현할 때만 Chromium을 설치하고 해당 테스트를 지정합니다.

```bash
uv run --locked --extra browser playwright install --only-shell chromium
HEARTS_CHROMIUM_TESTS=1 uv run --locked --extra browser pytest -q tests/interaction/test_playground_ui.py -k key_usage_dialog
```

의존성을 추가할 때는 `uv add`를 사용하고 `pyproject.toml`과 `uv.lock`을 함께 반영합니다.

`dev`와 `main`에는 직접 푸시할 수 없습니다. PR에서 `check`, `Gitleaks`, `Docker`가 모두 통과해야
머지할 수 있고, `dev`로 가는 PR은 최신 `dev`도 합쳐져 있어야 합니다.
작성자가 one-way로 적은 PR에서 팀원을 지목하면 Slack에 PR 번호와 멘션만 보냅니다. PR 하나에서 한 사람은 한 번만 부르며, 부른 기록은 `refs/slack/<PR 번호>/<로그인>`에 남습니다. one-way의 기준은 [PR 스킬](../.agents/skills/pr/SKILL.md)의 Merge Danger에 있습니다.
Bedrock의 Ergo 1.0도 커밋마다 바뀐 내용을 판정해 PR 검사 목록의 `One-way`에 남깁니다. Slack에 보내지 않으며 수동 머지에서는 참고용입니다. [개인 PR 자동 머지](#개인-pr-자동-머지)는 이 판정도 확인합니다.
`dev`로 가는 PR이 마이그레이션을 더하면 [서버 DB에 먼저 적용](../migrations/README.md)하고 본문에 `**서버 DB:** <리비전> 적용함`을 적습니다. 없으면 필수 검사 `Door`가 실패합니다. 적용하지 않고 머지하면 그 뒤의 `dev` 배포가 모두 멈춥니다.
`Docker`는 빌드한 이미지와 일회용 PostgreSQL에서 [배포 전 저장소 검사](#배포-전-저장소-검사)를 실행합니다.
테스트용 전용 계정으로 빈 키 테이블을 사용하고, 기동 후에는 사용 시각 갱신 권한을 회수해 검사 실패도 확인합니다.
`Gitleaks`는 PR의 각 커밋을 검사하므로 마지막 커밋에서만 키를 삭제해도 검사는 실패합니다.
실제 키를 올렸다면 즉시 폐기하고 재발급한 뒤 PR의 커밋 이력에서도 제거합니다.

## 선택 사항인 PostgreSQL

현재 상태 확인 API에는 DB가 필요하지 않습니다. 로컬 DB가 필요한 경우에만 다음 절차로 시작합니다.

1. .env 파일이 없으면 .env.example을 .env로 복사하고 POSTGRES_PASSWORD에 로컬 전용 비밀번호를 입력합니다.
2. `docker compose --profile db up -d db`로 PostgreSQL을 실행합니다.
3. `docker compose --profile db ps`로 상태를 확인합니다. 기본 주소는 127.0.0.1:5433, 사용자와 DB 이름은 모두 agent입니다.
4. `docker compose --profile db down`으로 종료합니다. 데이터는 볼륨에 남습니다.

.env 파일과 실계정 인증 정보는 Git에 추가하지 않습니다.

### 실행 상태 저장

승인을 기다리는 실행과 통화 기록을 PostgreSQL에 저장해 서버 재시작 후 이어 갑니다.
공용 배포는 기존 개발자 키 DB와 같은 PostgreSQL에 `RUNTIME_DATABASE_URL`을 설정합니다. 로컬 실행에서 비워 두면 실행 상태는 메모리에만 저장하고 개인 일정과 예약 문의는 사용할 수 없습니다. API에는 `runtime` 스키마를 소유한 전용 계정을 전달합니다.

1. DB 관리자 계정으로 접속해 역할과 스키마를 만듭니다. 비밀번호는 URL에 안전한 난수로 설정합니다.

```sql
CREATE ROLE hearts_runtime LOGIN;
\password hearts_runtime
CREATE SCHEMA runtime AUTHORIZATION hearts_runtime;
```

2. `.env`에 `RUNTIME_DATABASE_URL=postgresql://hearts_runtime:<비밀번호>@<주소>/agent`를 추가합니다. 공용 서버의 주소는 `db`, 로컬은 `127.0.0.1:5433`입니다.
3. 공용 서버는 [DB 변경 순서](../migrations/README.md)에 따라 `0005_device_claims`까지 적용하고 `public.proactivity_*` 6개 표에 실행 계정의 읽기와 쓰기를 허용합니다.
4. 서버를 시작하면 LangGraph가 `runtime` 스키마에 테이블을 만들고 갱신합니다. 일정 변경의 중복을 막는 [`runtime.operation_store`](runtime-actions.md#memory)도 같은 계정이 이때 만듭니다. Alembic으로 관리하지 않으며 직접 만들거나 권한을 줄 필요가 없습니다.

- Playground 또는 [Android 일반 채팅](#android-채팅의-7a-배정)에서 [7a · 큐 + Worker](interfaces.md#playground에서-runtime-고르기)로 처음 보내면 같은 DB 계정으로 `runtime.rt_*` 표를 준비합니다. API 프로세스 안에서 전용 연결을 최대 3개(LISTEN 포함) 열고 Worker 8개를 시작합니다. 별도 Worker 서버는 필요하지 않습니다. PostgreSQL이 없으면 웹에서 선택할 수 없고 대상 앱의 새 7a 요청은 503으로 중단됩니다. 서버 교체 전에 7a 실행도 마쳐 주세요. 처리 도중 중단된 요청을 자동으로 재실행하지 않습니다. 강제 종료 후 미반납 티켓은 작업 프로세스 종료를 직접 확인한 감독자가 [confirm_exit](../app/runtime/queue/jobs.py)에 종료 근거를 남기고 임대까지 만료돼야 회수됩니다. 기본 단일 모드에서는 종료 증거를 자동으로 만들지 않습니다. 근거 없이 남은 티켓은 사용자당 4개, 전체 8개 한도에 계속 포함됩니다.
- 저장하는 값에는 대화, 도구 결과, 전화번호와 통화 요약이 포함됩니다. 실행 상태는 실행이 끝나면 지우고, 통화 기록은 마지막 변경 후 2시간이 지나면 조회할 수 없고 다음 정리 때 삭제합니다. `HEARTS_MEMORY=1`이면 사용자가 말한 기억도 저장하며, 사용자가 잊어 달라고 하거나 [목록에서 지우거나](interfaces.md#저장된-기억-보기-고치기-지우기) 유효 기간이 끝날 때까지 남습니다. 개별 삭제 시에는 [삭제 표시](privacy.md#기억)가 남습니다. 기간이 끝난 기억은 즉시 조회에서 제외하고 아래 주기에 따라 삭제합니다.
- [RuntimeStore](../app/runtime/checkpoint.py)는 마지막 쓰기부터 2시간이 지난 실행·통화를 조회와 복원에서 제외합니다. 읽어도 기한은 연장되지 않습니다. 복원 대기 중 만료될 수 있으므로 실행 자리를 받은 뒤 다시 확인합니다. 통화는 별도 기록의 만료 시각을 따릅니다. 서버를 시작할 때 기존 실행과 통화 기록도 마지막 저장 후 2시간 이내로 기한을 줄입니다. 이미 만료된 기록은 되살리지 않습니다.
- PostgreSQL 16 이상에서 기본 5분 간격으로 만료 항목을 정리합니다. 일반 항목, 기억, 실행을 각각 100건씩 최대 10묶음 처리합니다. 잠긴 행은 건너뛰고 한 종류의 실패가 다른 종류의 정리를 막지 않게 합니다. 남은 행은 다음 주기에 다시 확인합니다. 형식이나 시간대가 잘못된 기억의 만료 시각은 추측해 지우지 않습니다. 실행은 묶음마다 같은 DB 연결에서 `adelete_thread`로 대화·블롭·쓰기 기록을 지운 뒤 해당 실행 행을 삭제합니다. 실패하면 그 묶음은 롤백합니다. 실행 ID를 대조할 수 없는 구버전의 잔여 그래프는 일괄 삭제하지 않습니다. 통화와 활동은 각각의 만료 시각에 따라 별도로 정리합니다.
- 옛 상태를 복원하면 이미 처리한 승인을 다시 실행할 수 있으므로 [백업](postgres-backup.md)에서 `runtime` 스키마와 `public.proactivity_*` 데이터를 제외합니다.
- 기본 배포에서는 한 DB에 API 서버 한 프로세스만 연결합니다. [분리 시험](#한-호스트에서-api와-7a-배정기-분리)에서도 원 실행부는 하나입니다. 복원 전에 별도 연결 하나로 PostgreSQL 세션 잠금을 얻고 종료 저장까지 유지합니다. Linux에서는 같은 네트워크 공간과 같은 DB 주소에서 중복 기동도 막습니다. 서로 다른 호스트나 두 버전의 동시 운영은 지원하지 않습니다.
- 교체 전에는 새 요청을 중지하고 진행 중인 실행과 승인 대기를 마친 뒤 기존 서버를 종료하세요. 구버전이 남긴 미완료 계획에서는 이미 삭제된 말과 아직 저장하지 못한 말을 구별할 수 없어 삭제만 마칩니다. 구버전은 삭제 표시를 확인하지 않으므로 되돌릴 때도 이 동작과 전송 전 확인을 유지하세요.
- 재시작 시 [실행 기록을 한 건씩 검사](../app/runtime/runs.py)합니다. 현재 버전에서 읽을 수 없거나 실행 ID, 대기 상태, 추적 정보가 잘못된 기록은 [진단 로그](run-logging.md#실행-흐름-읽기)를 남기고 건너뜁니다. 해당 실행의 작업과 만료 타이머는 시작하지 않습니다. 정상 실행은 계속 복원하고, 유효한 종료 표시만 정리합니다. 저장소 조회 자체가 실패하면 기동 오류로 처리합니다.
- 같은 실행의 진행 저장과 종료 저장은 서버 안에서 순서대로 처리합니다. 종료할 때 `runs`의 복원 정보를 `{"terminal":"cancelled"}`처럼 상태만 있는 값으로 교체합니다. 쓰기 오류 시 재조회하고 확인할 수 없으면 서버가 실행 중인 동안 15초마다 종료 저장만 재시도합니다. 그래프를 먼저 삭제하고 마지막에 종료 표시를 지웁니다. 다음 기동 시 남은 종료 표시는 정리만 재시도합니다.
- 구 버전은 종료 표시와 [재확인 승인안](interfaces.md#외부-작업-재확인)을 읽지 못합니다. 되돌릴 때는 새 복원 처리를 유지하거나 새 버전에서 미종료 실행과 정리 대상을 모두 처리한 뒤 교체하세요. 이전 승인 기록을 그대로 구 버전에서 복원하면 외부 작업이 실행될 수 있습니다.
- 승인 복구만 실제 DB에서 확인하려면 로컬 테스트 전용 DB 주소를 `HEARTS_TEST_DATABASE_URL`에 넣고 `uv run --locked pytest -q -m runtime_db tests/runtime/test_approval.py`를 실행합니다.
- [Runtime 승인·복구 시험](#runtime-승인복구-시험)은 Docker가 있으면 별도 DB 설정 없이 실행할 수 있습니다.

공용 서버에 처음 적용할 때는 다음 순서를 지킵니다.

1. `bash deploy/plan-postgres-backup.sh UPDATE`로 백업 스택을 먼저 갱신합니다. 갱신하지 않고 `runtime` 스키마를 만들면 매일 하는 복원 검증이 실패합니다.
2. [실행 경로 설정](#실행-경로-설정)을 적용합니다. 승인과 추가 질문의 답변도 같은 경로 그룹을 사용합니다.
3. 위 절차로 역할과 스키마를 만들고 `.env`를 설정한 뒤 배포합니다.

### 한 호스트에서 API와 7a 배정기 분리

기본 `docker-compose.yml`의 API 컨테이너에는 `HEARTS_RUNTIME_ROLE`과 `HEARTS_RUNTIME_DIR`을 전달하지 않습니다. 아래 두 설정은 분리 시험용 프로세스에 직접 지정합니다.

`HEARTS_RUNTIME_ROLE`을 생략하면 기존 `single` 모드로 동작합니다. 분리 시험은 기존 배포와 겹치지 않는 시험 DB에서 같은 버전과 전용 OS 계정으로 진행하세요. 모든 프로세스에 `PLAYGROUND_MODE=shared`와 같은 `HEARTS_RUNTIME_DIR`을 지정합니다. 이 디렉터리는 신뢰하는 상위 경로 아래 실행 계정만 읽고 쓸 수 있는 짧은 절대 경로(0700)로 미리 만듭니다.

1. [원 실행부](../app/runtime/cluster.py) 하나에 공용 서버 설정, 개발자 키 DB와 Runtime 쓰기 DB를 지정합니다. 로그인 DB 조회, 기존 소유 잠금, 스키마 준비, 복원과 첫 배정기가 모두 필요합니다. 이 프로세스만 통화·제안·정리·Gateway 원장과 원 실행을 관리합니다.

   ```sh
   HEARTS_RUNTIME_ROLE=owner uv run --locked uvicorn app.main:app \
     --uds "$HEARTS_RUNTIME_DIR/owner.sock" --lifespan on --ws websockets-sansio \
     --no-proxy-headers --no-access-log
   ```

2. [API](../app/runtime/frontend.py)에 기존 `PLAYGROUND_HOST`를 지정합니다. DB와 모델 키 설정은 필요 없습니다. 각 API를 다른 포트로 실행하고 기존 인증 프록시 뒤에만 연결하세요. `/health`가 소유 잠금과 원 실행부를 확인하지 못하면 서비스를 시작하지 않습니다. API 하나를 내리면 해당 연결만 끊깁니다. 다른 API에서 같은 로그인으로 원 실행을 조회하고 다시 구독합니다.

   ```sh
   HEARTS_RUNTIME_ROLE=api uv run --locked uvicorn app.main:app \
     --host 127.0.0.1 --port 8101 --lifespan on --ws websockets-sansio \
     --no-proxy-headers --no-access-log
   ```

3. [추가 배정기](../app/runtime/peer.py)는 같은 `RUNTIME_DATABASE_URL`을 지정하고 `uv run --locked python -m app.runtime.peer`로 시작합니다. 배정기마다 최대 3개의 DB 연결을 추가합니다. 원 실행부가 `tickets.sock`에서 처리기 버전을 확인하고 새 기동 ID를 발급합니다. 배정기는 공유 DB에서 직접 선점하고 원 실행부는 그 티켓으로 모델·도구를 실행하고 정산합니다. 전체 미반납 한도는 8건입니다.
4. 배정기 하나를 교체할 때는 그 프로세스에만 SIGTERM을 보냅니다. 배정기는 종료 요청을 받으면 DB 잠금을 기다리던 선점을 중지하고 커밋 요청 전인 배정은 되돌립니다. 커밋 응답을 잃으면 같은 선점 ID로 결과를 확인합니다. 확정된 티켓은 처리와 반납을 마친 뒤 정상 종료합니다. DB나 소켓이 끊겨 응답을 확인하지 못한 티켓은 계속 한도에 포함됩니다. 추가 배정기와 소유자 쪽 해당 실행이 모두 끝났다는 감독 근거, 임대 만료, 원 티켓 일치가 필요합니다. 연결 종료만으로 회수하지 마세요.

추가 배정기가 비정상 종료되면 원 실행부가 [기동 때 연결한 프로세스](../app/runtime/peer_watch.py)의 종료를 Linux에서는 `pidfd`, macOS에서는 `kqueue`로 확인합니다. 해당 기동의 검증·실행·취소 정리까지 끝나면 종료 증거를 기록합니다. 이후 [기존 회수 조건](interfaces.md#공통-runtime-대기열)에 따라 미반납 자리를 정리합니다. [강제 종료 시험](../tests/runtime/queue/test_peer_exit.py)에서 진입 전 작업과 승인 후 작업을 구분합니다.

프로세스 감시를 사용할 수 없거나 증거를 남기기 전에 원 실행부도 종료되면 미확인 자리는 계속 보류합니다. 과거 기동에 종료 증거를 소급해서 만들지 않습니다. 감시를 시작하려면 원 실행부를 먼저 준비하고 같은 버전의 추가 배정기를 새로 기동하세요.

CI의 `Runtime Queue DB`는 [API 교체 시험](../tests/runtime/queue/test_api_failover.py)에서 구독 중인 API를 강제 종료한 뒤 다른 API에서 같은 로그인과 승인 대기를 이어가는지 확인합니다. [배정 장애 시험](../tests/runtime/queue/test_dispatch_failover.py)에서는 추가 배정기가 DB 잠금을 기다리다 종료되면 원 배정기가 모델을 한 번만 호출하는지 확인합니다. 한쪽 DB 연결만 끊었을 때는 기존 티켓이 유지되고 새 작업이 한 번만 배정되는지 검사합니다.

전체 종료와 기본 모드 복귀 시 새 유입을 막고 기존 업무를 마친 뒤 API, 추가 배정기, 원 실행부 순으로 종료합니다. 원 실행부를 중지하면 모든 API가 영향을 받으며 재시작 후 다시 로그인해야 합니다. 다중 호스트 장애 복구와 모델 처리량 확대는 지원하지 않습니다. [분리 시험](../tests/runtime/queue/test_cluster.py)은 가상 도구와 일회용 PostgreSQL을 사용합니다.

### 내 활동 보관

공용 개발 서버는 기존 `RUNTIME_DATABASE_URL`과 함께 `HEARTS_ACTIVITY_RETENTION_MINUTES=43200`을 지정합니다. 새 활동마다 PostgreSQL의 `runtime.store`에 저장 시점부터 30일 뒤 만료 시각을 기록합니다. 만료 직후부터 조회에서 제외하고 주기적으로 정리합니다. 실행 복구용 2시간과 별도로 적용합니다.

로컬에서 시간을 비우면 PostgreSQL을 사용해도 활동 내역을 DB에 쓰지 않습니다. 서버 메모리에 사용자·비서·계정 범위별 최근 50건만 유지하며 재시작하면 사라집니다.

보관 기간을 정한 환경에서만 `RUNTIME_DATABASE_URL`과 `HEARTS_ACTIVITY_RETENTION_MINUTES`를 함께 지정하세요. 시간은 양의 정수(분)로 지정합니다. 시간을 설정하고 DB를 지정하지 않거나 잘못된 시간을 입력하면 시작하지 않습니다. 기존 `runtime` 저장소의 별도 영역을 이용하며 DB 변경 작업은 필요하지 않습니다.

시간 설정은 새 항목에 적용됩니다. 설정을 비우면 기존 DB 항목은 활동 화면에서 보이지 않으며 최초 설정한 만료 시각까지 남을 수 있습니다. DB 보관을 중단하기 전 사용자 삭제 요청과 남은 항목을 확인하세요. [활동 API](interfaces.md#내-활동)와 [정보별 보관 범위](privacy.md#내-활동)를 참고하세요.

공용 서버의 환경 파일을 바꾼 뒤에는 배포 잠금을 잡고 기존 이미지와 재시작 정책, 브라우저 설정을 유지해 API만 다시 생성합니다. 이때 로그인 세션과 이전 메모리 활동은 사라집니다. 인증한 활동 목록의 `retention_minutes`가 43200인지 확인하세요. DB 컨테이너와 볼륨은 교체하지 않습니다.

### 채팅 첨부 저장소

[채팅 첨부](interfaces.md#채팅-첨부)의 원본을 둘 곳을 정하면 첨부가 켜집니다. 둘 다 비우면 꺼지며 기본값은 꺼짐입니다. 기본 대화 모델이 OpenAI가 아니면 `GET /config`의 `attachments`가 `null`이어서 앱이 파일을 보내지 않습니다.

| 환경 변수 | 쓰는 곳 | 값 |
| --- | --- | --- |
| `HEARTS_FILES_DIR` | 로컬 | 전용 폴더의 절대 경로. 없으면 만듭니다. |
| `HEARTS_FILES_BUCKET` | 공용 서버 | [첨부 파일 스택](../deploy/files.yml)이 만든 S3 버킷의 이름. 인스턴스 역할로 접근하며 키를 적지 않습니다. `RUNTIME_DATABASE_URL`이 필요합니다. |

둘을 함께 적거나, 폴더가 절대 경로가 아니거나, 버킷 이름의 형식이 틀리거나, 버킷을 적고 DB를 비우면 서버를 시작하지 않습니다. 버킷의 존재와 권한은 시작할 때 확인하지 않으므로 켠 뒤에 직접 올려 봅니다.

로컬에서는 가상 파일로 시험합니다. 마지막 명령은 메모 내용을 OpenAI로 보내고 요금이 듭니다.

```bash
HEARTS_FILES_DIR="$PWD/data/files" uv run --locked --env-file .env \
  uvicorn app.playground:app --host 127.0.0.1 --port 8010 --no-proxy-headers
```

```bash
base=http://127.0.0.1:8010
id=$(uv run --no-project python -c 'import uuid; print(uuid.uuid4())')
printf '가상 동아리 회비는 12,000원이고 3월 5일까지 낸다.' > note.txt
curl -sS "$base/config" | grep -o '"attachments":[^}]*}'
curl -sS --fail-with-body -H 'Content-Type: text/plain' -H "X-File-Id: $id" -H 'X-File-Name: note.txt' \
  --data-binary @note.txt "$base/runs/files"
curl -sS --fail-with-body -H 'Content-Type: application/json' \
  -d "{\"message\":\"회비가 얼마야?\",\"mode\":\"openai\",\"files\":[\"$id\"]}" "$base/runs"
```

접수 응답의 `run_id`로 `GET /runs/{run_id}`를 조회해 답을 확인합니다. `RUNTIME_DATABASE_URL`이 없으면 파일의 정보가 메모리에만 있으므로 서버를 끌 때 폴더의 원본도 모두 지웁니다. 강제로 종료했으면 폴더를 직접 비웁니다.

#### 공용 서버에서 첨부 켜기

버킷은 [백업 스택](postgres-backup.md#수동-작업과-로컬-검사)처럼 별도 스택 `hearts-dev-files`로 관리합니다. 권한을 버킷 정책에만 두므로 실행 중인 `hearts-dev` 스택과 호스트 역할은 바꾸지 않습니다. `hearts-dev`를 갱신하면 AMI가 바뀌어 [호스트가 교체될 수 있습니다](#기존-서버-전환). GitHub Actions에는 이 스택을 바꿀 권한이 없으므로 관리자가 직접 실행합니다.

파일을 받기 전에 필요한 것부터 준비합니다. `.env`에 버킷을 적고 배포하는 3번까지는 앱에서 첨부가 열리지 않습니다.

1. 관리 권한이 있는 로컬 셸에서 변경 세트를 만듭니다. 이 명령은 버킷을 만들지 않습니다. 나중에 호스트 역할이 바뀌면 `CREATE` 대신 `UPDATE`로 다시 만듭니다.

   ```bash
   export AWS_PROFILE=hearts AWS_REGION=ap-northeast-2 AWS_PAGER=""
   bash deploy/plan-files.sh CREATE
   ```

   표에 `Files`와 `FilesPolicy`의 `Add` 두 줄만 있으면 실행하고 설정을 확인합니다.

   ```bash
   change=$(aws cloudformation list-change-sets --stack-name hearts-dev-files \
     --query 'Summaries[?ExecutionStatus==`AVAILABLE`]|[0].ChangeSetId' --output text)
   aws cloudformation execute-change-set --change-set-name "$change"
   aws cloudformation wait stack-create-complete --stack-name hearts-dev-files
   bucket=$(aws cloudformation describe-stacks --stack-name hearts-dev-files \
     --query 'Stacks[0].Outputs[?OutputKey==`FilesBucket`].OutputValue' --output text)
   echo "$bucket"
   aws s3api get-public-access-block --bucket "$bucket"
   aws s3api get-bucket-encryption --bucket "$bucket"
   aws s3api get-bucket-lifecycle-configuration --bucket "$bucket"
   aws s3api get-bucket-versioning --bucket "$bucket"  # 아무것도 나오지 않아야 합니다
   ```

   컨테이너가 호스트 역할을 쓰려면 인스턴스의 응답 홉 제한이 2여야 합니다. [Bedrock을 켠 서버](#기존-공용-서버에서-bedrock-활성화)는 이미 2입니다.

2. 호스트의 Nginx에 [예시](../deploy/playground.nginx.conf.example)의 `location = /api/runs/files` 블록을 추가합니다. `/api/` 정규식 블록은 그대로 둡니다. 백업, 검사와 복구는 [실행 경로 설정](#실행-경로-설정)의 2~3번과 같습니다. 적용하지 않으면 64 KiB를 넘는 파일이 413으로 거절됩니다.
3. 첨부 코드가 `dev`에 배포된 것을 확인하고 `/opt/hearts/.env`에 `HEARTS_FILES_BUCKET=<버킷 이름>`을 추가한 뒤 최신 `dev`를 다시 배포합니다. 이름은 1번의 출력을 그대로 붙여 넣습니다. 형식이 틀리면 새 API는 물론 같은 `.env`를 읽는 직전 API도 시작하지 못합니다.
4. 개인 API 키로 `GET /api/config`의 `attachments`가 `null`이 아닌지 보고, 아래 명령으로 가상 파일을 올렸다 지웁니다. 모델을 부르지 않으므로 요금이 들지 않습니다. 같은 파일을 두 번 올리면 두 번째에는 저장한 원본을 읽으므로 201, 201, 204가 나오면 Nginx의 본문 한도와 버킷의 쓰기, 읽기, 삭제 권한이 모두 맞는 것입니다. 413이면 Nginx, 503이면 버킷 이름과 권한, 홉 제한을 확인합니다.

   ```bash
   base=https://192.0.2.10  # 공용 서버 주소로 교체
   read -rsp '개발자 키 입력 ' key; printf '\n'
   call() { printf 'X-API-Key: %s\n' "$key" | curl -sS -w '\n%{http_code}\n' -H @- "$@"; }
   id=$(uv run --no-project python -c 'import uuid; print(uuid.uuid4())')
   yes 'synthetic attachment' | head -c 200000 > attachment.txt
   for attempt in 1 2; do
     call -H 'Content-Type: text/plain' -H "X-File-Id: $id" -H 'X-File-Name: attachment.txt' \
       --data-binary @attachment.txt "$base/api/runs/files"
   done
   call -X DELETE "$base/api/runs/files/$id"
   unset key
   ```

호스트 역할에는 객체의 쓰기, 읽기, 삭제만 허용하고 목록 권한을 주지 않습니다. 원본의 이름은 DB에만 있는 무작위 값이어서 역할만으로는 어떤 파일이 있는지 알 수 없습니다. 대신 S3는 없는 객체에도 404가 아니라 403을 돌려주므로, 정보만 남고 원본이 없는 파일은 '없는 파일'이 아니라 '저장소를 확인하지 못함'(503)으로 보입니다. 이 파일도 지우기는 됩니다.

첨부 파일은 백업하지 않습니다. [DB를 복구하면](postgres-backup.md#장애-시-복구) 파일의 정보가 돌아오지 않아 사용자가 찾거나 지울 수 없고, 남은 원본은 S3 수명 주기 규칙이 지웁니다.

#### 공용 서버에서 첨부 끄기

`.env`의 `HEARTS_FILES_BUCKET`을 비우고 최신 `dev`를 다시 배포하면 앱이 전송을 막고 업로드는 404가 됩니다. 파일을 첨부했던 대화의 답과 직접 말한 기억은 그대로입니다. **이때 서버의 정리도 멈추므로** 남은 파일을 어떻게 할지 함께 정합니다.

- **잠시 끌 때:** 같은 버킷으로 다시 켜면 그사이 기한이 지난 파일부터 정리합니다. 원본은 켜지 않아도 올린 지 31일이 지나면 S3 수명 주기 규칙이 지웁니다. DB의 이름과 설명은 다시 켜거나 아래 명령을 실행할 때까지 남으므로 30일 안에 결정합니다.
- **완전히 끌 때:** 설정을 비우고 배포한 뒤 원본, DB의 정보, 스택 순서로 지웁니다. 되돌릴 수 없으며 모든 사용자의 첨부 파일이 사라집니다. 버킷에 파일이 남아 있으면 S3가 버킷 삭제를 거부해 스택 삭제가 실패합니다.

```bash
# 관리 권한이 있는 로컬 셸
aws s3 rm "s3://$bucket" --recursive
```

```bash
# EC2의 /opt/hearts
sudo docker compose --profile db exec -T db psql -X -U agent -d agent -v ON_ERROR_STOP=1 \
  -c "DELETE FROM runtime.store WHERE prefix LIKE 'files\_v1.%'"
```

```bash
# 관리 권한이 있는 로컬 셸
aws cloudformation delete-stack --stack-name hearts-dev-files
aws cloudformation wait stack-delete-complete --stack-name hearts-dev-files
```

Nginx의 업로드 블록은 마지막에 지웁니다. 남겨 두어도 업로드는 404입니다.

### 공용 서버의 진단 로그 전송

[저장소를 분리한 이유와 전송 범위](run-logging.md#저장소를-분리한-이유) · [개인정보와 삭제](privacy.md#실행-로그)

1. 서울의 기존 개발 스택에서 [템플릿](../deploy/dev.yml)의 `RuntimeLogGroup`, `RuntimeLogStream`, `RuntimeLogWriter`를 확인합니다. 이 세 리소스만 추가하면 그룹 보관 기간은 30일이고 호스트 역할에는 `api` 스트림의 `logs:PutLogEvents`만 추가됩니다. 기존 파라미터를 유지하고 변경 세트에 호스트 교체나 관련 없는 권한 변경이 있으면 분리하세요. 스택 삭제 시에도 그룹과 스트림을 유지하므로 같은 이름으로 재생성하기 전에 기존 리소스를 확인합니다.
2. 새 역할을 추가할 때는 해당 역할을 허용하는 전송기를 API보다 먼저 반영합니다. 이전 전송기는 `mobile_plan` 등 모르는 역할의 로그를 제외합니다. 호스트에서 Docker Compose 프로젝트가 `hearts`, 서비스가 `api`인지 확인합니다. 키 가명 설정은 끕니다. [전송기](../deploy/runtime_logs.py)와 [systemd 서비스](../deploy/hearts-diagnostics.service)를 검토해 서버에 복사합니다. 앱 자동 배포는 이 두 파일을 호스트에 설치하지 않습니다. 아래 명령은 두 파일이 있는 디렉터리에서 실행합니다. Python 3.12와 AWS CLI v2가 필요합니다. 서비스의 PATH는 Ubuntu의 AWS CLI 설치 경로에 맞춥니다.

```bash
sudo install -o root -g root -m 0644 runtime_logs.py /usr/local/lib/hearts-diagnostics.py
sudo systemd-analyze verify ./hearts-diagnostics.service
sudo install -o root -g root -m 0644 hearts-diagnostics.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable hearts-diagnostics.service
sudo systemctl restart hearts-diagnostics.service
sudo systemctl is-active hearts-diagnostics.service
```

3. 모의 실행으로 활동 요약과 CloudWatch의 실행 시작·종료 이벤트를 대조합니다. 진단에는 대화, 활동 ID, 키, 소유자 정보가 없어야 합니다. 시험 활동만 삭제한 뒤 기존 목록이 유지되는지 확인합니다. 호스트는 인스턴스 역할로 쓰고 CloudWatch 확인에는 별도의 조회 권한을 사용합니다.

서비스는 임시 사용자의 Docker 소켓 접근 권한으로 동작합니다. [Docker 그룹에는 호스트 관리 권한이 있으므로](https://docs.docker.com/engine/install/linux-postinstall/) 설치 파일을 관리자만 변경할 수 있게 유지합니다. 최초 실행 시점부터 수집하며 API 교체 시 서비스가 새 컨테이너를 찾아 다시 연결합니다.

전송이 성공한 묶음마다 마지막 Docker 시각을 나노초 단위로 `/var/lib/hearts-diagnostics/since`에 저장합니다. 재시작하면 그 시각을 포함해 다시 읽고 같은 시각에 이미 보낸 이벤트만 `since.sent`의 지문으로 거릅니다. 교체할 때 두 파일을 유지하세요. 구버전의 숫자 파일만 있거나 두 파일의 시각이 다르면 저장된 위치에서 1나노초 전부터 다시 읽습니다. 새 `CLEANUP_FAILED`를 수집하려면 앱 배포 전에 [전송기](../deploy/runtime_logs.py)를 먼저 갱신합니다.

구버전 전환, 부분 성공 또는 전송 성공 직후 위치 저장 실패로 중복될 수 있으므로 `segment_id`와 `sequence`로 구분합니다. 호스트 장애, Docker 파일 교체, 컨테이너 제거 또는 [CloudWatch 입력 기한](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html)을 넘긴 경우 미전송분이 누락될 수 있습니다. 수집을 중지할 때는 `sudo systemctl disable --now hearts-diagnostics.service`를 사용합니다. 기존 그룹의 보관 기간은 유지됩니다.

### Runtime 승인·복구 시험

CI의 `Runtime DB`, `Runtime Queue DB`, `Booking Phone DB`를 합친 것과 같은 전체 로컬 명령입니다. Memory와 같은 시험 도구를 쓰며 실행할 때마다 독립된 PostgreSQL 컨테이너와 볼륨을 만들고 종료 시 정리합니다. 기존 DB와 `.env`는 변경하지 않습니다.

```bash
uv run --locked python -m tools.memory_lab db test -- -m runtime_db tests/runtime
```

CI의 세 잡별로 따로 실행할 때는 아래 인자를 `--` 뒤에 지정합니다.

- `Booking Phone DB`(예약·전화 7개 통합 파일): `-m "runtime_db and booking_phone_db" tests/runtime`
- `Runtime Queue DB`(7a 큐·워커): `-m "runtime_db and not booking_phone_db" tests/runtime/queue tests/runtime/test_playground_queue.py`
- `Runtime DB`(나머지 승인·제안·복구): `-m "runtime_db and not booking_phone_db" tests/runtime --ignore=tests/runtime/queue --ignore=tests/runtime/test_playground_queue.py`

- [실행 저장소를 다시 여는 `reopen` 픽스처](../tests/runtime/run_helpers.py)는 기본적으로 같은 메모리 저장소를 재사용합니다. 실제 연결을 다시 열거나 DB에 저장된 값을 확인해야 하는 시험에는 `@pytest.mark.runtime_db`를 붙여 PostgreSQL에서만 실행합니다. [제안 확인 저장소 시험](../tests/runtime/test_check_store.py)은 메모리 잠금과 PostgreSQL 행 잠금을 각각 검증합니다.
- [신규 접수 시험](../tests/runtime/test_run_acceptance.py)은 최초 저장 지연·실패, 쓰기 응답 유실, 연결 종료와 동시 재요청을 확인합니다. [강제 종료 시험](../tests/runtime/test_decision_crash.py)은 202 직후에도 서버를 종료해 재기동 후 같은 실행을 조회하고 재전송·승인을 거쳐 가상 도구가 한 번만 호출되는지 확인합니다.
- [보관 기한 시험](../tests/runtime/test_retention.py)은 일회용 PostgreSQL에서 만료 전후의 복원·조회, 그래프 삭제 실패 후 롤백과 재시도, 통화 캐시와 영수증의 독립적인 만료, 모의 전송 직후 강제 종료와 만료 후 재기동을 검증합니다.
- [추가 답변 시험](../tests/runtime/test_answer_recovery.py)은 저장 실패 시 원래 질문과 기한 유지, 응답 유실 후 저장값 대조, 동시 답변과 취소·만료·종료를 검증합니다. 쓰기와 조회가 모두 불확실하면 실행 자리를 반환하고 저장값만 다시 읽습니다. [강제 종료 시험](../tests/runtime/test_decision_crash.py)은 503과 200 직후 각각 재기동해 가상 일정이 한 번만 조회되는지 확인합니다.
- [동시 실행 시험](../tests/runtime/test_decision_concurrency.py)은 같은 프로세스에서 저장소를 다시 열고 복원·만료 처리 중에 승인과 거절을 두 번씩 보내면서 새 실행도 요청합니다. 각 결정은 한 번만 접수하고 중복과 만료에는 409를 반환합니다. 8자리가 찼을 때 429를 받은 결정은 자리가 나면 같은 승인 ID로 다시 보낼 수 있습니다. 각 실행이 한 번씩만 처리되고 승인한 도구만 호출되는지 확인합니다.
- [강제 종료 시험](../tests/runtime/test_decision_crash.py)은 결정 저장 전후, 가상 도구 전송 직후, 취소 저장 전후, 정리 실패 후와 그래프·실행 기록을 각각 삭제한 직후에 로컬 서버를 `SIGKILL`로 종료합니다. 같은 PostgreSQL로 재기동해 종료한 작업의 호출이 없고, 불확실한 승인 건은 새 결정까지 대기하는지 확인합니다.
- [취소 경합 시험](../tests/runtime/test_cancel_recovery.py)은 중복 취소와 정상 완료, 늦은 저장, 서버 종료, 쓰기 응답 유실이 겹쳐도 HTTP·SSE·내 활동에 한 결과만 남는지 확인합니다. 취소 뒤에 조회가 끝나도 승인·질문 대기를 다시 열지 않고 [모델과 도구의 다음 호출](../tests/runtime/test_graph.py)을 시작하지 않는지도 검사합니다. 단계별 도구가 취소 후 세션 저장 없이 닫히고, 음성 답변의 남은 텍스트가 합성기로 넘어가지 않는지도 확인합니다.
- 일반 `pytest`에서는 테스트 DB 주소가 없으면 PostgreSQL 사례를 건너뜁니다. 하나도 빠짐없이 실행하려면 [`db test`](#테스트)를 쓰세요.

### 기억 시험용 Playground

기억을 켠 로컬 Playground를 시험 전용 PostgreSQL과 함께 실행합니다. Docker가 필요하며 위의 `agent` DB와 `.env` 파일은 바꾸지 않습니다.

```bash
uv run --locked --env-file .env python -m tools.memory_lab.playground up
uv run --locked python -m tools.memory_lab.playground down
uv run --locked python -m tools.memory_lab.playground reset
```

- `up`은 [시험용 Playground](http://127.0.0.1:8020/)를 켭니다. 포트는 `--port`로 바꿉니다. 모델 설정은 환경 변수를 그대로 쓰고, 전화 발신에 쓰는 `KAT_` 설정은 전달하지 않습니다.
- 왼쪽 위에서 Bedrock과 OpenAI를 고릅니다. `.env`에 `OPENAI_API_KEY`가 없으면 OpenAI를 고른 뒤 **OpenAI 키 입력**에 키를 넣습니다. 이 키는 서버를 끄면 사라지므로 다시 켠 뒤에 다시 입력합니다.
- **기억 보기**에서 저장된 기억, 만료일, 가장 최근 질문에서 모델에 보낸 기억과 글을 확인합니다. 보낸 글은 서버 메모리에만 두며 서버를 끄면 사라집니다.
- **기억 사용**을 끄면 새로 저장하지도 꺼내 쓰지도 않습니다. 저장된 기억은 남고, 서버를 다시 켜면 기억도 다시 켜집니다.
- **날짜 넘기기**로 기억의 저장, 선별, 답변에 쓰는 시각을 함께 옮깁니다. 옮긴 시각에 멈춰 있으며 승인 만료, 시간 제한, 공공 API 같은 조회 도구는 실제 시각을 씁니다. 모델에는 보낼 기억이 있을 때만 날짜를 보냅니다. 답변 중에는 바꿀 수 없고, 서버를 다시 켜면 실제 시각으로 돌아갑니다. 시각을 되돌려 볼 수 있도록 유효 기간이 끝난 기억을 DB에서 지우지 않습니다.
- `down`은 서버와 DB를 끄고 기억을 남깁니다. `reset`은 켜진 서버를 먼저 끄고 시험 DB를 지웁니다. 다시 `up`을 실행하면 빈 상태로 시작합니다.
- `RUNTIME_DATABASE_URL`에 다른 DB의 주소가 있으면 `up`과 `reset`을 거부합니다. `.env`에 값이 있으면 명령 앞에 `RUNTIME_DATABASE_URL=`를 붙여 비웁니다.
- 가상 정보만 입력합니다. OpenAI나 Bedrock 모드에서는 입력과 저장된 기억이 모델 제공자에게 전송되고 요금이 듭니다. Mock은 기억을 저장하지 않습니다.
- DB 기록과 서버 로그는 작업 폴더의 `data/memory-playground/`에 남습니다. 작업 폴더를 지우기 전에 `reset`을 실행합니다.

### 휴대폰 앱과 함께 시험하기

휴대폰 앱의 로그인, 위젯, 승인, 기억과 제안을 실제 공용 앱 코드로 확인합니다. Google 로그인과 캘린더, 전화만 가상으로 바꾸고 일회용 PostgreSQL을 사용합니다. Docker가 필요하며 공용 서버와 `.env` 파일은 바꾸지 않습니다.

```bash
uv run --locked python -m tools.phone_lab up --scripted
```

- `127.0.0.1:18081`에서 [Nginx 예시](../deploy/playground.nginx.conf.example)와 같은 경로만 엽니다. Android `qa` 빌드를 연결하는 방법은 [휴대폰 시험 서버](../tools/phone_lab/README.md)에 있습니다.
- `--scripted`를 빼면 `OPENAI_API_KEY`로 실제 모델을 호출하고 요금이 듭니다. 가상 정보만 입력합니다.
- 프록시의 인증 헤더와 스트리밍은 `uv run --locked pytest -q tests/test_phone_lab.py`로 확인합니다.

#### Android 채팅의 7a 배정

공용 API에서 [인증된 Android 일반 채팅](interfaces.md#android-일반-채팅에서-7a-시험하기)에 적용합니다. 기본은 꺼짐입니다. [실행 상태 저장](#실행-상태-저장)에 필요한 PostgreSQL을 먼저 준비하세요. 로컬 [휴대폰 시험 서버](../tools/phone_lab/README.md)에서는 `--scripted --android-7a`를 사용합니다.

| 적용 범위 | 설정 | 새 일반 채팅 |
| --- | --- | --- |
| 전체 | `HEARTS_ANDROID_7A_ALL=1` | 기존 계정별 설정과 관계없이 모든 인증 사용자에게 7a를 배정합니다. OpenAI 모드에서 [Gateway 자동 선택](#llm-gateway)을 사용합니다. |
| 한 계정 | 전체 설정이 정확히 `1`이 아니고 `HEARTS_ANDROID_7A_USER_ID`에 앱의 `GET /api/config`가 반환한 `user_id` UUID 한 개를 지정 | 해당 사용자만 7a를 사용합니다. 이메일, API 키, 키 발급 ID, 웹 사용자 ID와 `*`는 대상이 아닙니다. |
| 해제 | 전체 설정을 끄고 대상 UUID를 비움 | 기존 기본 경로를 사용합니다. |

한 계정에만 모델 정책도 지정하려면 `HEARTS_ANDROID_GATEWAY_USER_ID`에 같은 UUID를 넣고 `HEARTS_ANDROID_GATEWAY_POLICY`를 `auto`, `luna`, `terra` 중 하나로 설정합니다. 두 UUID가 다르거나 정책이 유효하지 않으면 서버 기본 모델을 씁니다. 전체 적용 중에도 Bedrock과 전역 `HEARTS_MAIN_MODEL`은 변경하지 않습니다.

1. 진행 중인 턴이 끝나면 설정을 반영해 API를 교체합니다. 전체 적용 시 서로 다른 두 계정에서 일반 채팅을 보내고 OpenAI 응답의 `runtime=7a`, `llm_gateway=auto`와 실행 요약의 역할·모델을 대조합니다. 서버 기본도 자동이면 모델만으로는 구분할 수 없습니다.
2. 추가 질문에 답한 경우 같은 실행 ID에 대해 `runtime.rt_run.result_id`가 일치하는 두 턴과 각 턴의 `runtime.rt_ticket.released`를 확인합니다.
3. 이전 한 계정으로 되돌리려면 기존 UUID와 정책을 유지하고 `HEARTS_ANDROID_7A_ALL=0`으로 API를 교체합니다. 완전히 끌 때는 계정별 설정도 비웁니다. 이미 접수한 실행과 저장된 질문·승인은 최초 배정을 유지합니다. 처리 중 API가 종료된 요청은 처리 여부를 확인하기 전에 다시 보내지 않습니다.


#### Android 일반 채팅의 7b 구독

[7a 대상](#android-채팅의-7a-배정) 중 한 계정의 API `user_id` UUID를 `HEARTS_ANDROID_7B_USER_ID`에 지정합니다. 기본값은 빈 문자열입니다. 7a·7c 전체 설정으로 7b를 넓힐 수 없습니다. [Nginx 예시](../deploy/playground.nginx.conf.example)의 `/api/runs/ws` 전용 위치를 호스트에 별도로 반영하고 구문 검사 후 다시 읽습니다. API 배포와 [7b 수신](interfaces.md#android-일반-채팅의-7b-수신)을 지원하는 Android 앱이 모두 필요합니다.

시험 계정과 다른 계정에서 각각 일반 텍스트를 보냅니다. 시험 계정에서만 연결 101과 같은 실행의 화면 조회를 확인합니다. 연결을 끊으면 같은 실행의 SSE로 이어지고 생성·답변·승인·도구 실행이 늘지 않아야 합니다. 되돌릴 때는 UUID를 비운 후 API를 재배포합니다. 앱에서 설정을 다시 읽으면 SSE로 시작합니다. 이전 설정으로 접속을 시도해도 소켓이 거절되면 SSE로 돌아갑니다.

#### Android 일반 채팅의 7c 조회 판단

기존 Agent Loop의 조회 판단만 바꿉니다. [7a 배정](#android-채팅의-7a-배정)을 받은 인증된 Android 일반 채팅에만 적용하며 모델 선택과 승인 절차는 그대로입니다.

| 적용 범위 | 새 실행의 조건 |
| --- | --- |
| 전체 | `HEARTS_ANDROID_7A_ALL`과 `HEARTS_ANDROID_7C_ALL`이 모두 정확히 `1`이면 계정별 지정과 관계없이 적용합니다. |
| 한 계정 | 전체 조건이 아니면 `HEARTS_ANDROID_7C_USER_ID`와 일치하는 7a 사용자만 선택합니다. 앱의 API `user_id` UUID 하나만 허용하며 목록과 `*`는 무효입니다. |
| 해제 | `HEARTS_ANDROID_7C_ALL=0`으로 두고 7c 사용자 UUID를 비웁니다. 기본 설정입니다. |

1. 진행 중인 턴이 끝나면 API 배포로 반영합니다. 접수된 실행은 재전송하거나 질문·승인 대기에서 복원해도 처음 정책을 유지합니다.
2. 전체 적용 후 서로 다른 두 계정에서 “내일과 모레의 내 일정을 각각 조회해서 비교해 줘”를 보냅니다. 각 [응답의 정책](interfaces.md#기존-그래프의-7c-조회-판단)이 `decision_policy=7c`인지 확인하고 같은 실행의 [조회 판단 기록](run-logging.md#실행-흐름-읽기)과 도구 호출을 대조합니다. 단순 인사, 계산, 지정일 일정 하나처럼 서버가 바로 답하는 요청은 판단을 거치지 않을 수 있습니다.
3. 한 계정으로 되돌릴 때는 기존 대상 UUID와 7a 설정을 유지하고 `HEARTS_ANDROID_7C_ALL=0`으로 API를 다시 배포합니다.

#### 공용 서버에서 Android 시연 준비하기

위의 휴대폰 시험 서버와 달리 실제 모델과 전화를 쓰는 리허설입니다. 발표자가 쓰던 release 앱(`app.hearts.android`)과 Google 로그인을 그대로 씁니다. 서명 키와 OAuth 등록을 바꾸거나 별도 앱, 새 계정을 만들지 않습니다.

[준비 명령](../tools/android_demo.py)은 서버에 지정한 계정에 가상 일정 두 건만 더합니다. 그 계정의 기존 일정과 자료는 고치거나 지우지 않습니다. 제안, 통화 결과, 상품이나 장바구니 자료도 만들지 않습니다. 리허설하는 날이 기준일 D입니다(한국 시간).

| 날짜 | 넣는 일정 |
| --- | --- |
| D+1 | 09:00~12:00 발표 |
| D+1 | 10:00~10:30 건강검진 예약. 문의할 시간은 D+5와 D+6의 10:30~11:00 |

**서버 조건.** [공용 서버](#서버-설정), [Runtime DB](#실행-상태-저장), [대화 모델](#기본-대화-모델-설정), [KAT 결과 수신](kat-calls.md#설정)을 먼저 준비합니다. 아래 값은 서버의 `/opt/hearts/.env`에만 넣고, 바꾼 뒤에는 [API만 다시 생성](#내-활동-보관)합니다.

| 환경 변수 | 값 |
| --- | --- |
| `HEARTS_DEMO_OWNER` | 발표자의 Google 로그인에 이미 연결된 소유자 이름. [`HEARTS_GOOGLE_LOGIN_ALLOW`](developer-api.md)의 `이메일=소유자`에서 오른쪽 값과 같아야 합니다. 이메일, 토큰, 키 원문은 넣지 않습니다. |
| `HEARTS_DEMO_ROUND` | 회차 이름. 영문이나 숫자로 시작하고 영문, 숫자, `_`, `-`로 48자까지 |
| `HEARTS_BOOKING_INQUIRY_NUMBERS` | 시연 전화에 동의한 팀원 한 명의 국내 번호 |
| `HEARTS_KAT_CONFIRM_NUMBERS` | 비워 둡니다. 시연 전화는 가능한 시간만 묻습니다. |
| `KAT_API_KEY`, `KAT_RESULT_URL`, `KAT_RESULT_SECRET` | 발신 키, 외부에서 접속할 수 있는 결과 수신 주소와 전용 비밀값 |

소유자와 회차가 모두 맞을 때만 그 계정의 `GET /api/config`에서 `booking.demo_notices`가 `true`입니다. 둘 중 하나라도 비어 있거나 다른 계정이면 시연용 알림을 받지 않습니다. 요청으로는 켤 수 없습니다. 켜 둔 동안 이 계정에서는 문자 앱의 예약 알림을 읽지 않고 서버도 받지 않습니다. FCM은 필수가 아닙니다. 푸시 토큰이 없어도 앱이 [제안함을 조회](notification-contracts.md#android-예약-알림)해 기기에서 알림을 만듭니다. SSG.com 비교에는 `mobile_use.routing`도 참이어야 합니다([앱 조작 판단](mobile-use.md#채팅에서-앱-조작-판단)).

**설정 확인.** 준비 명령은 API 이미지에 들어 있습니다. 서버의 `/opt/hearts`에서 실행합니다. 아래 `--remote` 검사는 선택 사항이며 운영자만 `HEARTS_DEMO_OWNER`와 소유자가 같은 [API 키](developer-api.md)를 입력합니다. 키는 화면과 명령 기록에 남지 않습니다. 휴대폰에는 키를 입력하지 않습니다.

```bash
read -rsp '같은 소유자의 API 키 입력 ' key
printf '\n'
printf '%s\n' "$key" | sudo docker compose exec -T api sh -c '
  IFS= read -r HEARTS_DEMO_API_KEY
  HEARTS_DEMO_SERVER="https://$PLAYGROUND_HOST"
  export HEARTS_DEMO_API_KEY HEARTS_DEMO_SERVER
  exec python -m tools.android_demo check --remote'
unset key
```

- 항목마다 `확인` 또는 `필요`만 표시하고, 하나라도 `필요`이면 1로 끝납니다. `--remote`를 빼면 키 없이 환경 변수만 검사합니다. 두 방식 모두 DB에 접속하거나 모델과 전화를 호출하지 않습니다.
- 결과 수신 주소에는 인증 없는 빈 요청을 보내 401과 `결과 인증 실패`가 오는지만 봅니다. 서버 안에서 실행했으므로 외부에서도 [같은 응답](kat-calls.md#발신-없이-확인하기)을 확인합니다. KAT 인증과 실제 결과 보고는 통화해야 알 수 있습니다.

**비교, 저장, 조회.** 컨테이너의 DB 주소를 화면에 드러내지 않고 넘기는 함수를 만들어 차례로 실행합니다.

```bash
demo() {
  sudo docker compose exec -T api sh -c \
    'HEARTS_DEMO_DATABASE_URL="$RUNTIME_DATABASE_URL" python -m tools.android_demo "$@"' demo "$@"
}
demo seed                      # 비교만 합니다
demo seed --write --consented  # 팀원에게 동의를 받은 뒤 저장합니다
demo read                      # 저장된 원본을 다시 읽습니다
```

- 옵션 없는 `seed`와 `read`는 DB에 읽기 전용으로 접속합니다. `--write`와 `--consented`를 함께 붙일 때만 저장합니다. `--consented`는 동의를 받았다는 운영자의 확인일 뿐이며 앱에서 하는 발신 승인을 대신하지 않습니다.
- 미리 준비하려면 비교와 저장에 같은 `--day YYYY-MM-DD`를 붙입니다. 오늘부터 3일 뒤까지 지정할 수 있습니다.
- 두 일정은 함께 저장되거나 모두 저장되지 않습니다. 같은 회차, 기준일, 번호로 다시 저장해도 중복되지 않습니다.
- 고친 일정, 다른 기준일이나 번호, 시연 시간과 겹치는 다른 일정이 있으면 덮어쓰지 않고 중단합니다. 본인의 기존 일정과 겹치면 그 일정을 지우지 말고 기준일을 바꿉니다. 방금 지운 일정은 비교에서 `없음`으로 보이지만 저장은 거절됩니다.
- 출력에는 정해 둔 일정 이름, 저장 여부와 시각만 나옵니다. 번호, 키, 주소, 직접 고친 제목은 나오지 않습니다. `docker compose config`나 컨테이너의 `env`는 비밀값을 출력하므로 확인에 쓰지 않습니다.

**검진 알림.** 발표자가 평소 쓰는 Google 계정으로 release 앱에 로그인합니다. 먼저 제안하기를 켭니다. 앱 메뉴의 **예약 알림**에서 연결에 동의하고 Android 알림 접근을 허용한 뒤 **시연 전용** 표시를 확인합니다. 전에 문자용으로 연결했다면 연결을 끊고 다시 연결합니다. 기준일 D에 앱 메뉴의 **가상 검진센터**를 열어 **검진 알림 띄우기**를 누릅니다. 알림은 누른 날의 다음 날 오전 10시 예약을 알리므로 다른 날 누르면 준비한 일정과 맞지 않습니다. 알림 표시 권한이 필요하며 팀원이 문자를 보낼 필요는 없습니다.

버튼은 Android에 원본 알림 하나만 올리고 서버나 감지 기능을 직접 부르지 않습니다. Iris의 알림 수신 서비스가 Android에서 그 알림을 받아 일정과 대조한 뒤 보내는 충돌 알림은 따로 떠야 합니다. 예약 알림 연결을 끊거나 발표를 오후로 옮긴 상태에서는 새 충돌 알림이 없어야 합니다. 전화 문의는 충돌을 확인하고 따로 승인한 뒤에만 시작합니다.

**다시 시연하거나 끝낼 때.** 일정에는 만료가 없고 검진 일정에는 팀원 번호가 남습니다. 끝나면 앱이나 [개인 일정 API](developer-api.md#개인-일정과-마감)로 준비 명령이 넣은 두 건만 지우고, `HEARTS_DEMO_OWNER`와 `HEARTS_DEMO_ROUND`를 비웁니다. 문자 예약 알림을 다시 쓰려면 그 뒤 앱에서 예약 알림 연결을 끊고 다시 연결합니다. `HEARTS_BOOKING_INQUIRY_NUMBERS`는 `HEARTS_BOOKING_INQUIRY_NUMBERS=`처럼 빈 값으로 남겨야 문의 전화가 모두 막힙니다. 줄을 지우면 Android 검진 예약 알림이 아닌 문의의 번호 제한이 풀립니다. 다시 시연할 때는 이전 회차의 두 건을 지우고 새 회차를 씁니다.

**휴대폰에 남은 확인.** 위 명령이 모두 통과해도 시연 성공은 아닙니다. 실제 기기에서 다음을 관찰한 뒤에만 결과를 기록합니다. 모델 요금, 통화와 장바구니 쓰기는 미리 범위를 정해 승인받습니다.

- 앱의 알림 표시, 알림 접근, 먼저 제안하기와 예약 알림 권한
- SSG.com에서 고른 상품과 다시 연 장바구니의 일치
- 버튼이 만든 원본 알림 뒤에 뜨는 충돌 알림, 승인 전 무발신, 승인 후 한 번의 통화, 팀원의 답과 앱에 표시된 시각의 일치

### 기억 실험 재생

가상 사건 묶음을 시험 전용 PostgreSQL에서 도착 순서대로 재생합니다. 실제 모델 대신 발화를 그대로 인용하는 대역을 쓰므로 비용이 없고, 결과는 모델의 정확도가 아닙니다. 묶음의 형식은 [공통 실행 규격 v2](memory-milestones.md)에 있습니다.

```bash
uv run --locked python -m tools.memory_lab validate --input "$DATA"
uv run --locked python -m tools.memory_lab db up --state "$STATE"
source "$STATE/lab.env"
uv run --locked python -m tools.memory_lab replay --input "$DATA" --run "$RUN" --restart-after CASE_ID:SEQ
uv run --locked python -m tools.memory_lab db down --state "$STATE"
```

- `$STATE`와 비어 있는 `$RUN`은 저장소 밖에 둡니다. `$STATE`에는 시험 DB의 비밀번호가 있습니다.
- `replay`는 사례마다 시험 DB의 `runtime` 스키마를 비웁니다. `db up`이 만든 DB가 아니면 접속하지 않습니다.
- `--restart-after`는 그 사건을 저장한 뒤 작업 프로세스를 새로 띄웁니다. 생략하면 중단 없이 재생합니다. 제품 대신 등록한 구현을 재생하려면 `--variant recent`처럼 지정합니다.
- `pilot --run "$RUN"`은 가상 인물 세 명에게 같은 질문을 하고 `iris`, `none`, `recent`의 답을 관측합니다. 답변도 대역이 만들며, 요약은 `$RUN/report/mc21.json`에 남습니다. 근거가 답변 요청에 도착하지 않거나 세 답이 서로 다르지 않으면 1로 끝납니다.
- `grade --input "$RUN/data" --run "$RUN/iris"`는 제품을 다시 부르지 않고 관측을 정답과 비교합니다. 점수는 `report/scores.jsonl`, 최초 실패 단계는 `report/mc05.json`에 남습니다. 제품의 실패를 찾아도 0으로 끝나고, 채점 자료가 잘못됐으면 2로 끝납니다. DB가 필요 없습니다.
- 관측은 `$RUN/observed/trace.jsonl`, 사례별 결과는 `$RUN/report/mc03.json`에 남습니다. 재생에 문제가 있으면 1, 입력이나 DB가 잘못됐으면 2로 끝납니다.
- 기억 DB 시험은 `uv run --locked python -m tools.memory_lab db test -- -m memory_db tests/memory`로 실행합니다. 새 DB를 켜고 시험이 끝나면 지웁니다. 나눠 실행하는 `--workers`는 [테스트](#테스트)를 참고하세요. 건너뛴 시험이 있으면 실패합니다. 일반 `pytest`는 `memory_db` 표시가 있는 시험을 제외합니다.

### 기억 장면 비교

[가상 장면 10개](../examples/memory_cases.py)를 [실행](../examples/memory_scenes.py)한 변경 전후의 JSONL을 저장소 밖에 한 파일씩 둡니다. 로컬에서 가상 정보만 씁니다. 결과를 새로 만들 때는 유료 모델을 호출하므로 먼저 별도 승인을 받습니다. `model`은 기본으로 전달한 Bedrock 모델 ID이지만 `HEARTS_MAIN_MODEL=auto` 또는 `HEARTS_LLM_MODELS` 설정에 따라 선별·답변 요청을 다른 제공자에게도 보낼 수 있으므로 실행 전에 역할별 모델과 비용을 확인하세요. 아래 비교는 모델과 DB를 호출하지 않으며 역할별 모델 설정이 다른 실행은 `fixture_hash`로 구분해 비교에서 제외합니다.

```bash
uv run --locked python -m tools.memory_lab compare-scenes \
  --before "$HOME/memory-before.jsonl" --after "$HOME/memory-after.jsonl"
```

- `planned`는 전체 장면 수, `paired`는 같은 조건에서 두 번 다 채점을 마친 장면 수입니다. `regressions`, `improvements`, `unchanged`는 R1~R4와 미리 정한 정답(10번 맞춤법)을 함께 본 결과가 나빠진, 좋아진, 그대로인 장면 번호입니다. 제품의 합격 판정은 아닙니다.
- `unchanged`라도 위반한 기준이 바뀔 수 있습니다. `failures`에서 장면별로 변경 전후에 확인된 실패 기준(`R1`~`R4`, `task`)을 대조하세요. 비교하지 못한 장면도 확인된 실패는 남기며, 빈 목록은 통과를 뜻하지 않습니다.
- 기본 명령은 모두 비교하면 퇴보가 있어도 종료 코드가 0입니다. 누락, 실행 실패, 승인 대기, 채점 누락, 조건이 없거나 달라진 장면은 `unpaired`에 번호와 이유를 남기고 1로 끝납니다. 파일을 읽을 수 없거나 장면 번호가 중복되는 등 형식 오류가 있으면 2로 끝납니다.

새 실패나 채점 손실도 종료 코드로 확인하려면 위 명령 끝에 `--fail-on-regression`을 붙이세요. 이때만 비교를 마친 장면별로 새로 실패한 기준(`R1`~`R4`, `task`)을 `new_failures`에, `pass` 또는 `fail`에서 `none`으로 바뀐 기준(`R1`~`R4`)을 `lost_grades`에 표시합니다. 같은 장면에서 R1을 고쳤지만 R2가 새로 실패하면 `unchanged`여도 1로 끝납니다. 두 목록과 `unpaired`가 모두 비어 있으면 기존 실패가 남아 있어도 0입니다. 이는 제품 합격을 뜻하지 않습니다. 입력 오류는 그대로 2입니다.

### 제품과 유지보수 효율 비교

작업 중에 근거를 모으려면 [이슈별 작업 기록](work-log.md)을 사용합니다. 아래 두 비교의 계획 형식은 그대로 쓰고, 전후 결과 파일 대신 로컬 기록에서 짝을 찾을 수 있습니다.

[실험 설계](memory-experiments.md#효율-판정)에 따라 실행 전에 계획을 고정하고 기준과 후보를 같은 조건으로 측정합니다. 다음 명령은 저장소 밖의 JSON 세 개를 비교합니다. 모델이나 DB에 접속하지 않습니다.

```bash
uv run --locked python -S -m tools.memory_lab compare-efficiency \
  --plan "$HOME/memory-lab/plan.json" --before "$HOME/memory-lab/before.json" \
  --after "$HOME/memory-lab/after.json"
```

아래는 형식만 보여 주는 가상 자료입니다. 한 쌍은 표본 부족으로 판정을 보류합니다. 계획의 `conditions_hash`는 입력·순서·시계·설정·판정 조건을 고정한 64자리 소문자 16진수입니다. `product`와 `maintenance`는 사례별로 묶어서 뽑을 단위를 지정합니다. 같은 사람의 반복 또는 같은 담당자·문제의 반복은 같은 단위입니다. 각 집단에 독립 단위가 20개 이상 필요하며, 표본 수와 꼬리 지연 추정이 타당한지 따로 검증한 뒤에만 `sample_validated`를 `true`로 둡니다.

```json
{
  "conditions_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "before": "rev1", "after": "rev2", "seed": 42, "sample_validated": false,
  "product": {"p1": "person1"}, "maintenance": {"m1": "worker_problem1"}
}
```

두 결과 파일은 같은 형식입니다. 각 `revision`에는 계획에 정한 해당 버전을 씁니다. 아래 수치는 음수가 아닌 정수입니다.

```json
{
  "conditions_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "revision": "rev1",
  "product": {
    "p1": {
      "quality": "pass", "safe": true, "complete": true, "wall_us": 1000000,
      "request_ledger": {"r1": 2},
      "bedrock": [{"run_key": "r1", "input_tokens": 800, "output_tokens": 200, "total_requests": 2, "retries": 1}],
      "billed_nano_usd": {"setup": 0, "migration": 0, "model": 800, "other": 200}
    }
  },
  "maintenance": {
    "m1": {
      "quality": "pass", "safe": true, "complete": true,
      "person_minutes": {"setup": 1, "migration": 1, "implementation": 4, "review": 1,
                         "rework": 1, "recovery": 1, "operations": 1}
    }
  }
}
```

- `wall_us`는 대기까지 포함한 업무 시작부터 끝까지의 마이크로초입니다. 예를 들어 1.490밀리초는 1490입니다. 밀리초 정수로 반올림하지 않습니다.
- 전송이 있는 Run마다 결과 파일 안에서 유일한 가상 `run_key`를 붙입니다. `request_ledger`는 최종 요약이 아니라 독립적인 전송 기록에서 실패·취소·재시도를 포함해 Run별로 센 건수입니다. 동일 전송의 중복 로그는 한 번만 셉니다. 전송 기록을 확인할 수 없으면 `null`로 둡니다. Run이나 전송 횟수가 `bedrock`과 다르면 제품 판정을 보류합니다.
- `bedrock`에는 최종 `summary.bedrock`에서 예시의 수치만 뽑아 한 번씩 넣습니다. 재개 전의 누계·재시도·캐시 토큰을 다시 더하지 않습니다. 전송이 없고 모델 청구액이 0임을 별도로 확인했을 때만 `"request_ledger": {}, "bedrock": [], "no_requests": true`를 씁니다. 취소·실패한 요청의 사용량을 모르면 `null`로 남깁니다.
- `cache_read_tokens`와 `cache_write_tokens`는 `input_tokens`에 이미 포함된 수이며 선택 항목입니다. 생략하거나 `null`로 두면 모르는 값입니다. 음수가 아닌 정수가 아니면 잘못된 파일(종료 코드 2)입니다. 아는 캐시 값의 합이 입력보다 크면 토큰 판정만 보류합니다(종료 코드 1).
- 전송이 있는 Run의 입력과 출력이 모두 0이면 측정하지 못한 것으로 보고 토큰 판정을 보류합니다. 이 조건은 아래 개발 작업 비교에도 적용합니다. 전송 횟수·재시도·시간·청구액은 그대로 집계합니다.
- 청구 내역에 맞춘 비용은 10억분의 1달러, 공수는 참여자별 시간을 합한 분 단위입니다. 준비와 이전은 한 번만 배분하고, 추정 비용·자동화 실행 시간을 실비·인시 대신 쓰지 않습니다. 도구는 청구 원본이나 검수 서명의 진위를 확인하지 않습니다. 입력에 대화·영수증·계정 정보는 넣지 않습니다.
- `product.metrics`의 `tokens`, `wall_p95_us`, `billed_usd`와 `maintenance.metrics.person_minutes`에서 합계 또는 p95의 전후 값, 비율, 95% 구간, 판정과 사유를 확인합니다. 전부 `met`이면 종료 코드 0, 미달·보류·기각은 1, 잘못된 파일은 2입니다. `scope: product_and_person_minutes`는 제품 세 항목과 유지보수 공수만 뜻합니다. 개발 도구의 토큰·시간·비용이나 MC-50의 제품 합격을 판정하지 않습니다.

### 개발 작업 효율 비교

개발 도구의 사용량은 제품과 유지보수 공수에서 분리합니다. 세 파일 모두 `product`·`maintenance` 대신 `development`만 씁니다. 담당자가 전송 기록·청구 내역·검수 근거를 관리하고, 저장소 밖의 비교 파일에는 가상 키와 측정값만 넣습니다.

아래 세 예시를 각각 `$HOME/memory-lab/`에 저장합니다. `dev-plan.json`은 작업을 담당자·문제 묶음에 연결합니다. 같은 묶음의 반복은 한 단위입니다. 위와 같은 표본 조건을 적용하므로 이 예시는 한 쌍뿐이라 보류됩니다(종료 코드 1).

```json
{
  "conditions_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "before": "rev1", "after": "rev2", "seed": 42, "sample_validated": false,
  "development": {"t1": "worker_problem1"}
}
```

`dev-before.json`:

```json
{
  "conditions_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "revision": "rev1",
  "development": {"t1": {
    "quality": "pass", "safe": true, "complete": true, "wall_us": 900000000,
    "request_ledger": {"r1": 2},
    "runs": [{"run_key": "r1", "total_requests": 2, "retries": 1, "input_tokens": 800, "output_tokens": 200}],
    "billed_nano_usd": {"setup": 0, "migration": 0, "model": 800, "other": 200}
  }}
}
```

`dev-after.json`:

```json
{
  "conditions_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "revision": "rev2",
  "development": {"t1": {
    "quality": "pass", "safe": true, "complete": true, "wall_us": 80000000,
    "request_ledger": {"r2": 1},
    "runs": [{"run_key": "r2", "total_requests": 1, "retries": 0, "input_tokens": 60, "output_tokens": 20}],
    "billed_nano_usd": {"setup": 0, "migration": 0, "model": 60, "other": 20}
  }}
}
```

```bash
python -S -m tools.memory_lab compare-efficiency \
  --plan "$HOME/memory-lab/dev-plan.json" --before "$HOME/memory-lab/dev-before.json" \
  --after "$HOME/memory-lab/dev-after.json"
```

- `scope`가 `development`인 결과의 `development.metrics`에서 토큰·경과 시간·실비를 봅니다. `wall_us`는 요청 접수부터 검증한 결과를 인계할 때까지입니다. 준비·대기·수정·모든 검수·복구를 포함합니다. 검수가 남았다면 `complete`는 `false`입니다.
- 제공자나 역할에 관계없이 `runs`에 실행별 전체 사용량을 한 번씩 넣습니다. 파일 안에서 유일한 `run_key`로 독립 전송 기록인 `request_ledger`와 실패·재시도까지 대조합니다. 전송이 없고 모델 청구액도 0임을 확인한 경우에만 `"request_ledger": {}, "runs": [], "no_requests": true`를 씁니다.
- `input_tokens`에는 캐시 읽기·쓰기 토큰을 포함합니다. 제공자가 입력 합계에서 빼고 따로 보고한 값만 한 번 더합니다. `output_tokens`에는 화면에 보이지 않는 추론 토큰까지 청구 대상인 모든 생성 토큰을 한 번씩 셉니다. 합계를 모르면 화면에 보이는 값 대신 `null`을 씁니다.
- 추정액은 실제 청구액을 증명하지 못합니다. 모르는 청구액은 0 대신 `null`로 남깁니다. 측정이나 검수가 빠진 작업은 절감 목표를 달성한 것으로 세지 않습니다.

### 개발 작업 점검 순서

- PR마다 원인 하나와 담당자 한 명을 정합니다. 정상 사례와 장애 재현 사례를 짝지어 호출부까지 시험합니다. 저장을 바꾸면 재시작 뒤의 상태를, 전송을 바꾸면 마지막에 실제로 나가는 요청을 반드시 확인합니다. 실모델과 유료 검수는 전송 대상과 재시도 포함 비용 상한을 미리 승인받고 한도에서 멈춥니다.
- 매주 환경과 입력을 고정하고 후보를 v11과 직전 정상 버전에 각각 비교합니다. 세 버전 모두 같은 필수 안전 수정을 적용합니다. 매월 쓰지 않는 경로와 의존성을 제거합니다.
- 출시 전 격리 환경에서 백업 복원·삭제·재생을 시험하고 같은 요청을 다시 보내도 외부 작업이 중복되지 않는지 확인합니다. 장애마다 회귀 시험을 남깁니다. 되돌릴 때는 코드를 교체하고 고객이 지운 데이터는 복원하지 않습니다.

#### 매월 첫 PR의 증거 점검

매월 `dev`로 연 첫 PR의 작성자가 Evidence에 그 시점의 증거를 한 번 적습니다. 한국 시간으로 처음 연 시각(`createdAt`)을 기준으로 하며, 같은 초에 열었으면 번호가 작은 PR을 고릅니다. 초안이나 나중에 닫힌 PR도 포함합니다. 대상 브랜치를 바꿔도 처음 열 때의 브랜치로 판단합니다. PR을 연 직후 그 브랜치에서 `gh`와 `jq`로 번호, 시각, 브랜치 이력만 조회합니다.

```bash
(
  set -eo pipefail
  N=$(gh pr view --json number --jq .number)
  gh api graphql --paginate -F owner='{owner}' -F repo='{repo}' -f query='
    query($owner:String!, $repo:String!, $endCursor:String) {
      repository(owner:$owner, name:$repo) {
        pullRequests(first:100, after:$endCursor) {
          pageInfo { hasNextPage endCursor }
          nodes { number createdAt baseRefName
            timelineItems(first:1, itemTypes:[
              BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT
            ]) {
              nodes {
                ... on BaseRefChangedEvent { previousRefName }
                ... on AutomaticBaseChangeSucceededEvent { previousRefName: oldBase }
              }
            }
          }
        }
      }
    }' | jq -ser --argjson n "$N" '
    def month: .createdAt | fromdateiso8601 + 32400 | strftime("%Y-%m");
    def original:
      .timelineItems.nodes as $changes
      | if $changes == [] then .baseRefName else $changes[0].previousRefName end
      // error("처음 대상 브랜치를 확인하지 못했습니다");
    if any(.errors) or .[-1].data.repository.pullRequests.pageInfo.hasNextPage != false
      then error("조회가 끝나지 않았습니다") else . end
    | [.[].data.repository.pullRequests.nodes[]]
    | (first(.[] | select(.number == $n)) // error("대상 PR을 찾지 못했습니다") | month) as $m
    | map(select(month == $m and original == "dev")) | min_by([.createdAt, .number])
    | select(. != null)
    | "\($m) 첫 PR #\(.number) · 현재 PR #\($n)"'
)
```

두 번호가 같고 해당 월 기록이 없을 때만 열려 있는 본인 PR의 Before와 After 밑에 아래 양식을 추가합니다. 명령이 실패하거나 출력이 없으면 담당을 추측하지 말고 확인하지 못했다고 알립니다. 근거를 확인한 칸만 `미판정`을 결과로 바꿉니다.

```markdown
- **월간 점검 YYYY-MM:** 커밋 <SHA> · Backend CI <실행 링크>

  | 효율 항목 | 제품 | 개발 도구 |
  | --- | --- | --- |
  | 토큰 | 미판정: <이유> | 미판정: <이유> |
  | 경과 시간 p95 | 미판정: <이유> | 미판정: <이유> |
  | 실제 청구액 | 미판정: <이유> | 미판정: <이유> |

  유지보수 공수(사람의 작업 시간): 미판정: <이유>

  | 안전 항목 | 결과와 근거 |
  | --- | --- |
  | 품질 | 미판정: <이유> |
  | 개인정보 | 미판정: <이유> |
  | 권한·승인 | 미판정: <이유> |
  | 삭제 | 미판정: <이유> |
  | 취소 | 미판정: <이유> |
  | 재시작·중복 실행 | 미판정: <이유> |
```

- **효율:** 이미 있는 [제품과 유지보수](#제품과-유지보수-효율-비교), [개발 작업](#개발-작업-효율-비교) 비교 결과에서 항목별 `verdict`를 옮깁니다. `met`은 달성, `missed`는 미달, `rejected`는 기각, `inconclusive`는 미판정입니다. 비율, 95% 구간, 비교한 두 버전을 함께 적습니다. 옛 버전의 결과를 현재 `dev`의 결과로 쓰지 않습니다. 한 항목의 결과로 다른 항목을 대신하지 않고, 추정 비용을 청구액으로 쓰지 않습니다.
- **안전:** 이 PR의 [Backend CI](#테스트)에서 해당 항목을 실제로 검사한 작업과 테스트 이름을 적습니다. CI 통과는 그 테스트가 다룬 범위만 뜻합니다. 품질에는 이미 있는 [기억 장면 비교](#기억-장면-비교) 결과도 씁니다. CI가 끝나지 않았으면 미판정으로 둡니다. CI가 끝났을 때 PR이 열려 있고 기록한 커밋이 여전히 최신일 때만 보완합니다. 닫히거나 머지된 PR은 고치지 않고, 커밋이 바뀌어도 점검을 반복하지 않습니다.
- **자료가 없을 때:** `미판정`과 이유만 적습니다. 90% 절감은 `met`인 항목에만 쓰고 전체를 달성했다고 묶어 말하지 않습니다. 이 점검을 위해 모델을 호출하거나 비용을 쓰지 않습니다. 미판정이나 빠진 기록 때문에 머지를 막지 않습니다. 기존 필수 검사와 실패 처리 기준은 그대로입니다.
- **공개 범위:** 판정과 이유, 비율, 구간, 버전, CI 링크와 검사 이름만 적습니다. 대화, 계정, 청구 원본과 금액, 개인별 작업 시간, 비교 입력 파일은 올리지 않습니다.

## 실제 Gmail 수집 확인 (로컬)
개발자 컴퓨터에서 테스트 전용 Gmail 계정으로 새 메일이 Event가 되는지 확인합니다. 서버에는 아직 토큰을 저장하지 않습니다.

1. Google Cloud `hearts-dev`에서 만든 데스크톱 앱 OAuth 클라이언트 JSON을 `secrets/google_oauth_client.json`에 둡니다. 동의 화면은 테스트 모드이고, 테스트 사용자로 등록한 계정만 로그인할 수 있습니다.
2. `uv run --locked python -m app.integration.oauth login`을 실행하고 브라우저에서 테스트 계정으로 로그인합니다. 갱신 토큰은 `secrets/gmail_token.json`에 저장됩니다.
3. `uv run --locked python -m app.integration.connectors.gmail`을 실행하면 지금 위치부터 수집을 시작합니다. 테스트 계정에 메일을 보낸 뒤 다시 실행하면 새 메일이 Event로 출력됩니다.

- 권한은 `gmail.metadata`입니다. 제목과 보낸 사람 같은 머리글만 읽고 본문은 받지 않습니다.
- 받은편지함에 새로 들어온 메일만 수집합니다. 처음 실행할 때 기존 메일은 가져오지 않습니다.
- 테스트 모드의 토큰은 7일 뒤 만료됩니다. 만료되면 2번을 다시 실행합니다.
- 오래 실행하지 않아 Gmail이 이력을 지우면 "수집 위치가 너무 오래되었습니다" 오류가 납니다. `secrets/gmail_cursor.txt`를 지우고 3번을 다시 실행하면 지금부터 수집하며, 그 사이에 온 메일은 수집되지 않습니다.
- `secrets/`는 Git에 추가하지 않습니다. 출력에 실제 메일 주소가 있으므로 공유할 때 가립니다.

### 새 메일을 정해진 간격으로 확인하고 판단하기

위의 1~2번으로 로그인한 뒤 [scheduler.py](../app/proactivity/scheduler.py)를 실행하면 1분마다 새 메일을 가져와 저장하고, 사용자가 알아야 하는 일인지 판단합니다. 콘솔에는 이 계정에서 판단한 소식과 확인한 문제의 건수만 요약합니다. 서버에서는 아직 실행하지 않습니다.

```bash
AWS_PROFILE=<프로필> BEDROCK_PROJECT_ID=<프로젝트 ID> uv run --locked python -m app.proactivity.scheduler
```

- 새 메일이 오면 [역할별로 지정한 모델](#llm-gateway)을 불러 요금이 들고, 제목과 보낸 사람이 해당 제공자에게 갑니다. 기본은 Bedrock이며 메일 역할에 OpenAI를 지정할 수도 있습니다. 테스트 계정으로만 실행합니다.
- 읽은 위치와 판단 결과는 `secrets/proactivity.db`에 저장합니다. 껐다 켜면 이어서 확인하고, 이 파일을 지우면 처음부터 다시 시작합니다. `secrets/gmail_cursor.txt`는 쓰지 않습니다.
- 한 번에 하나만 실행합니다. 둘을 실행하면 같은 소식을 두 번 판단할 수 있습니다.
- 이력이 지워졌으면 로그로 알리고 지금부터 다시 수집합니다.

#### 모델 장애 후 메일 처리

- 메일 분류·사건 묶기·일정 비교와 예약 알림 추출·해석·대조는 [공통 Gateway](../app/core/structured_gateway.py)의 `NoticeGateway.structured_once`를 사용합니다. 용도마다 한 번만 전송합니다. 메일 묶기와 알림 대조는 같은 `Match` 형식이어도 역할·입력·결과를 섞지 않습니다. 진단용 짧은 요청과 형식 보정용 재질문도 하지 않습니다.
- 전체 응답이 완료됐어도 개별 호출이 미완료이거나 여러 호출·거절이 섞이면 파싱된 값을 버립니다. 출력 한도 초과도 마찬가지입니다. 정상 종료 후 형식 오류, 요청 거절, 응답 미확인, 서비스 장애를 구분합니다. 메일은 각각의 단계에서 미확인으로 기록하거나 별도 사건으로 두거나 일정 충돌 판단을 유보합니다.
- 구버전에서 시도 횟수만 남은 미완료 분류·묶기·일정 비교는 기존 상태를 보존합니다. 같은 자료를 다시 보내거나 처리 결과를 자동으로 확정하지 않습니다.
- 이미 시도한 메일은 실패 결과를 저장하면 다음 주기에 다시 보내지 않습니다. 서비스 장애와 원인을 특정할 수 없는 거절(400·422 등)은 이 단계의 남은 소식을 다음 주기로 넘깁니다. 413만 요청 크기 한도 초과로 분류합니다. 초기화·전송 대기·예산에서 막힌 미송신 건은 첫 시도를 보류합니다. 429나 응답 유실만으로 비용이 0이라고 확정하지 않습니다.
- 분류나 묶기에 실패한 소식이 답장을 기다리기 시작한 뒤에 왔다면 그 답장이 오지 않았다고 단정하지 않습니다. 이미 표시한 미수신 알림도 조회에서 제외합니다. 이후 시작한 다른 대기와 기한 알림은 계속 확인합니다.
- 한 서버의 스케줄러 인스턴스 안에서 같은 단계를 직렬화합니다. 전송 후 결과 저장만 실패하면 같은 인스턴스에서 해당 판단을 다시 전송하지 않고 미확인 상태를 기록합니다. 전송과 결과 저장 사이의 강제 종료, 여러 서버의 중복 접수 방지는 별도 영속 실행권이 필요합니다. [예약 알림](notification-contracts.md#등록하지-않은-일을-읽을-때)은 원 요청 ID로 접수 결과를 대조합니다.

## 개발 서버 배포

[의존성 캐시 작업](../.github/workflows/dev-image-cache.yml)은 `dev` 푸시마다 [Dockerfile](../Dockerfile)의
`dependencies` 단계까지만 확인합니다. 기존 캐시를 먼저 읽고 누락되거나 입력이 바뀐 단계만
다시 빌드합니다. 앱 빌드, 테스트, 이미지 배포는 수행하지 않습니다.
배포가 이 작업을 기다리지 않으며 성공 여부도 PR 검사 결과로 사용하지 않습니다.
캐시가 만료됐거나 Python 기반 이미지가 바뀌면 일반 빌드로 검사를 진행합니다.
공용 캐시는 다음 `dev` 푸시에서 다시 채웁니다. 그 전에 갱신하려면 Actions에서
`Dev Docker dependency cache`를 `dev`로 실행합니다.

PR과 격리 재빌드는 `hearts-dev-dependencies`와 기존 `hearts-dev` 캐시를 함께 읽습니다.
PR에서 만든 캐시는 다른 PR과 공유되지 않으므로 PR 빌드에서는 `cache-to` 내보내기를 생략하고,
`dev`·`main` 푸시·수동 실행(`workflow_dispatch`) 빌드와 격리 재빌드에서만 `hearts-dev` 캐시를 갱신합니다. Chromium 설치는 잠금 파일에 맞춰 설치한
Playwright의 드라이버 디렉터리만 읽습니다. Python 버전을 바꾸면 이 경로도 확인하세요.
후속 PR에서 Docker 로그의 의존성 설치와 Chromium 설치 단계가 각각 `CACHED`인지,
머지 후에는 ECR에서 해당 레이어가 재사용됐는지 확인합니다.

같은 저장소에서 `dev`로 보내는 PR은 배포가 설정돼 있으면 Docker 검사를 통과한 이미지를
Actions 아티팩트로 하루 동안 보관합니다. [PR 검사 결과를 재사용](#테스트)할 때는
`Deploy dev`가 해당 PR 실행의 같은 회차에서 이미지를 직접 받습니다. 아티팩트의 다이제스트를 확인하고
`api.tar`만 꺼내 PR의 Docker 작업에 기록된 SHA-256과 대조한 뒤 이미지를 불러와 머지 커밋으로 태그합니다.
이 경로에서는 머지 후 `Docker` 작업과 이미지 재업로드를 생략합니다.

이미지 검증 기록이 없으면 `Docker`가 새로 빌드합니다. `Deploy dev`는 PR 이미지와 새로 빌드한 이미지
모두 다운로드를 최대 3분까지 기다립니다. 시간이 초과되거나 다운로드가 실패하면 부분 파일을 사용하지 않고
배포 권한이 없는 `Rebuild and test Docker image` 작업에서 빌드와 기동·OpenAPI 검사를 한 번 더 실행합니다.
PR 이미지의 해시 대조나 복원에 실패해도 같은 절차를 따릅니다. 실행을 취소하면 재빌드하지 않습니다.

재빌드가 성공하면 `Deploy rebuilt image to dev`가 해당 빌드의 아티팩트와 명세 해시를 사용합니다.
이 다운로드에도 3분 제한이 적용됩니다. 다시 실패하면 추가 재빌드나 AWS 인증 없이 배포가 실패합니다.
재빌드 경로에서는 마지막 배포 작업까지 성공해야 배포가 완료됩니다.

배포 작업은 이미지를 불러온 후에도 대상 커밋이 최신 `dev`인지 다시 확인한 뒤 AWS 인증을 진행합니다.
인증 단계가 반환한 계정 ID로 서울 리전의 비공개 ECR에 로그인합니다.
Compose 원본은 항상 해당 커밋에서 가져옵니다. 이미지를 올리고
이미지 다이제스트, Compose 원본(Base64), 파일의 SHA-256을 SSM `HeartsDevDeploy`에 전달합니다.
배포 후에는 항상 서버의 Swagger와 OpenAPI를 확인하고 배포한 이미지의 명세와 대조합니다.
Compose만 바뀌어도 이 절차를 거치며 SSM 문서를 매번 수정할 필요는 없습니다.
`main`과 PR은 배포하지 않습니다. 최신 `dev`를 다시 배포하려면 Actions에서
`Backend CI` → `Run workflow` → `dev`를 선택합니다.

모든 `dev` 배포 전에 [백업 최신성과 복구 결과](postgres-backup.md#백업-정책-자동-배포)를 확인합니다.
백업 스크립트나 일정·보관 정책을 변경하면 백업 스택도 갱신합니다.
첫 적용 전에는 [GitHub Actions 권한 설정](postgres-backup.md#github-actions-권한-설정)을 완료합니다.
백업 정책과 PR 판정 역할은 `hearts-dev-ci`에서 관리하며 앱 배포로 갱신되지 않습니다.
`auto_merge_sha`를 비운 수동 재배포 때도 백업 구성을 확인합니다.

EC2에서 파일 해시와 Compose 구성, API 이미지 일치 여부를 확인하고 `/opt/hearts/docker-compose.yml`을 교체합니다.
환경 변수는 서버의 `/opt/hearts/.env`에서 읽습니다. 이 파일과 Nginx 설정은 배포 대상에서 제외합니다.
Compose 원본은 SSM 명령에 남습니다. 비밀값은 변수로 참조하고,
호스트에 영향을 주는 볼륨 마운트, 포트, 실행 권한 변경은 머지 전에 검토합니다.
API 기동이나 상태 확인에 실패하면 이전 Compose 파일과 이미지로 복구를 시도하고 배포는 실패로 표시합니다.
PostgreSQL은 교체하지 않습니다. 볼륨은 같은 서버에서 유지되지만 백업이 아니므로
서버를 교체하거나 삭제하기 전에 [공용 PostgreSQL 백업과 복구](postgres-backup.md)에서 마지막 성공 시각과 복구 결과를 확인합니다. 서버에서 `down --volumes`를 실행하지 않습니다.

### 배포 시간 확인

Backend CI의 배포 작업을 열면 이미지 다운로드, 검증·로드, AWS 인증, ECR 로그인·업로드·다이제스트 조회,
SSM 명령 전송, 완료 대기, 외부 명세 검증에 걸린 시간을 단계별로 볼 수 있습니다.
이미지 다운로드나 PR 이미지 복원에 실패한 경우에는 재빌드와 후속 배포 작업도 함께 확인하세요.

[완료 대기 단계](../deploy/wait_for_deploy.py)는 조회에 걸린 시간을 포함해 2초 간격으로
최대 450초 동안 상태를 확인합니다. SSM이 성공을 반환해야 외부 명세 검증으로 넘어갑니다.
Actions 실행 요약과 로그의 **SSM 배포 시간** 표에서 명령 접수부터 서버 실행 시작까지,
서버 실행, 서버 종료부터 러너가 결과를 확인하기까지의 시간을 구분합니다.
러너의 대기 시간은 별도로 측정하며 서버 실행 세부 시간은 서버 실행 시간에 포함됩니다.

[배포 스크립트](../deploy/rollout.sh)의 `DEPLOY_AT` 기록이 있으면 잠금, 이미지 준비, Compose 확인,
DB 기동, 저장소 검사, API·브라우저 기동과 정리 시간도 표시합니다.
서버 세부 시간은 [기존 서버 전환](#기존-서버-전환) 절차로 `RolloutScript`를 반영한 뒤부터 제공됩니다.
이전 SSM 문서나 잘린 출력에서 확인할 수 없는 구간은 생략합니다. 서버 명령의 원문은 Actions 요약에 남기지 않습니다.
[배포 전 저장소 검사](#배포-전-저장소-검사)에서 멈췄으면 실패 코드만 함께 표시합니다.

API와 브라우저 기동 시간에는 두 컨테이너의 교체와 상태 확인이 함께 포함됩니다.
기존 서버에서 세부 시간을 보려면 `RolloutScript`와 `ServiceTimingScript`를 함께 반영합니다.
[시간 수집 스크립트](../deploy/service-timing.sh)는 성공한 배포의 Compose 실행 구간에 한해
Docker 이벤트에서 서비스별 종료 신호부터 종료까지, 종료부터 새 컨테이너 시작까지,
시작부터 상태 검사 통과까지의 시간을 구합니다. 두 서비스가 동시에 진행되므로 합산하지 않습니다.
최초 기동이나 같은 이미지 재사용 등으로 이벤트가 없거나 짝이 불분명하면 해당 값은 생략합니다.
계측 오류는 배포 판정을 바꾸지 않습니다.

API는 처음 3초 동안 1초마다, 브라우저는 처음 10초 동안 0.5초마다 상태를 확인합니다.
처음 성공한 뒤에는 각각 3초와 10초 간격으로 돌아갑니다. API의 HTTP 200과 `status=ok`,
브라우저의 워커 소켓 연결을 모두 확인하며 서비스 교체의 대기 한도는 90초입니다.
[이미지 빌드](../Dockerfile) 시 Python 표준 라이브러리, 의존성, 앱의 바이트코드를 미리 생성합니다.
브라우저 워커는 URL에서 쿼리와 프래그먼트를 제거할 때 LangChain을 불러오지 않습니다.
기동 시간과 함께 이미지 다운로드·로드 시간도 비교하세요.

### 배포 잠금 대기

[배포 스크립트](../deploy/rollout.sh)는 이미지와 Compose를 변경하기 전에 `/opt/hearts/.deploy.lock`을 잡습니다.
다른 작업이 잠금을 잡고 있으면 최대 60초 기다리고, 해제되는 즉시 같은 배포를 계속합니다.
대기 시간은 SSM 명령의 전체 실행 시간에 포함됩니다. DB·원장 검사나 기동 실패까지 자동으로 재시도하지 않습니다.

SSM Run Command에서 해당 `HeartsDevDeploy` 실행의 `deploy` 단계 표준 오류를 확인하세요.

```text
DEPLOY_LOCK waiting pid=1234 comm=bash
DEPLOY_LOCK acquired wait_s=7 rc=0
```

- `waiting`은 경합 시에만 나옵니다. 현재 잠금이 걸린 파일 설명자를 가진 프로세스 중 하나의 PID와 이름만 기록합니다.
  점유자가 먼저 종료되거나 조회할 수 없으면 `unknown`으로 표시합니다. 명령행 인자와 환경변수는 기록하지 않습니다.
- `acquired`는 잠금 획득, `timeout`은 대기 만료(종료 코드 75), `error`는 그 밖의 잠금 명령 오류입니다.
  `wait_s`는 잠금 획득을 시도한 뒤 경과한 초입니다. 즉시 획득하면 보통 0입니다.
- 만료 시 기존 서비스는 그대로 유지됩니다. 잠금 파일을 삭제하지 말고 점유 작업 종료와 최신 `dev` 배포 여부를 확인하세요.
  아직 배포되지 않은 최신 커밋에 한해 실패한 배포 작업만 다시 실행합니다.

기존 서버는 [전환 절차](#기존-서버-전환)에 따라 CloudFormation의 `RolloutScript`와 SSM 기본 문서를 갱신해야 대기가 적용됩니다.

### 배포 전 저장소 검사

[배포 스크립트](../deploy/rollout.sh)는 PostgreSQL 기동 확인 후, 기존 API와 브라우저를 교체하기 전에
새 이미지의 [검사 명령](../app/deploy_check.py)을 일회용 API 컨테이너에서 실행합니다.
실제 API와 동일한 사용자·네트워크·볼륨을 사용합니다. `PLAYGROUND_MODE=off`에서는 저장소 검사를 생략합니다.
공용 모드에서는 [개발자 키 DB 설정](developer-api.md#서버에-처음-적용할-때)과 영속 원장 경로가 필요합니다.

| 실패 코드 (`DEPLOY_CHECK_FAILED` 뒤) | 확인할 항목 |
| --- | --- |
| `playground_mode` | 서버 모드가 `off` 또는 `shared`인지 확인합니다. |
| `phone_config` | `.env`의 `KAT_API_KEY`, `KAT_RESULT_URL`, `KAT_RESULT_SECRET`, `HEARTS_KAT_CONFIRM_NUMBERS` 형식을 확인합니다. 번호 목록 끝에 남은 쉼표도 오류입니다. 비워 둔 값은 통과합니다. |
| `files_config` | `HEARTS_FILES_BUCKET`에 버킷 이름만 적었는지, `HEARTS_FILES_DIR`과 함께 설정하지 않았는지, `RUNTIME_DATABASE_URL`이 있는지 확인합니다. 비워 둔 값은 통과합니다. 버킷 접속과 권한은 확인하지 않습니다. |
| `key_database` | API 전용 계정으로 `developer_keys`의 필수 열을 조회하고 `last_used_at`을 갱신할 수 있어야 합니다. 검사 대상은 0행입니다. |
| `booking_database` | 실행 DB 주소, [마이그레이션](../migrations/README.md)과 6개 표의 조회·추가·수정·삭제 권한을 확인합니다. |
| `budget_config` | 일일 한도 설정과 원장의 절대 경로를 확인합니다. |
| `budget_ledger` | SQLite 비용·예약 테이블의 쓰기, 잔액 조회와 롤백을 확인합니다. |
| `usage_ledger` | 비용 원장과 같은 볼륨의 `.usage` 파일 양쪽에 키별 집계를 쓰고 롤백할 수 있어야 합니다. |
| `phone_reports` | 통화 기록을 조회할 수 없거나, 발신을 준비하거나 진행 중인 통화의 보고를 기다리고 있습니다. 기존 API에서 보고를 받을 수 있도록 배포를 멈춥니다. |

공용 API 교체 직전에, 보관 기한이 남고 마지막 저장 후 5분이 지나지 않은 통화 중 승인을 사용했고 아직 보고가 없는 건을 확인합니다.
발신 요청의 응답을 잃은 경우도 포함합니다. 발신 전 거절·준비 실패, 통화 중(`BUSY`) 등으로 끝난 경우와 이미 보고를 받은 통화는 기다리지 않습니다.
방금 `COMPLETED`가 저장된 통화만 남으면 늦게 오는 보고를 최대 5초 기다립니다. 예약 문의를 재조회해도 이 시간을 연장하지 않습니다.
2초마다 다시 확인하며 전체 대기 한도는 60초입니다. 실패하면 통화 상태와 최신 `dev` 배포 여부를 확인한 뒤 미배포 상태인 최신 작업만 다시 실행합니다.
이 검사는 새 발신을 차단하지 않습니다. 마지막 확인 뒤 시작한 통화, 배포 스크립트를 거치지 않은 재시작이나 터널 장애까지 보호하지는 못합니다.

전화 설정이 잘못되면 새 API도, 같은 `.env`를 쓰는 직전 API도 시작하지 못합니다. 이미지를 배포하지 않고 `.env`만 고쳐
API를 다시 만들 때도 교체하기 전에 같은 검사 명령을 먼저 실행하세요.
활성 키가 없거나 예산이 0이어도 통과할 수 있습니다. 모델 호출·실행 복원·오래된 기록 정리는 하지 않습니다.
새 원장 파일은 생길 수 있지만 검사 데이터는 남기지 않습니다. 검사 실패 시 직전 Compose 파일을 복원하고
기존 서비스를 유지합니다. SSM 명령 출력에서 실패 코드를 확인하고 원인을 해결한 뒤 다시 배포하세요.
`/health`는 계속 프로세스 응답만 확인합니다.

**기존 서버에 처음 반영할 때** [기존 서버 전환](#기존-서버-전환) 절차로 CloudFormation의 `RolloutScript`를 갱신합니다.
이미지와 Compose 배포만으로는 SSM 문서가 바뀌지 않습니다. PR 검사 후 머지 직전에 적용하고,
첫 배포에서 SSM 출력의 `DEPLOY_CHECK_OK`를 확인합니다. 새 스크립트로 `app.deploy_check`가 없는
구버전을 직접 배포하려면 이전 스크립트도 복원해야 합니다. 자동 복구 시에는 직전 이미지에 이 명령을 실행하지 않습니다.

### 개발 이미지 자동 정리

- ECR `hearts-dev`는 태그가 있는 이미지 중 최근에 푸시한 5개를 보관합니다.
  한 번의 배포에 여러 매니페스트가 생성될 수 있어 태그 없는 항목은 별도로 집계합니다.
  푸시한 지 하루가 지난 태그 없는 이미지는 참조가 해제되면 정리 대상이 됩니다.
  [ECR 수명 주기 정책](https://docs.aws.amazon.com/AmazonECR/latest/userguide/LifecyclePolicies.html)은 비동기로 실행됩니다.
  콘솔에서 전체 개수 대신 태그가 있는 이미지와 정책 미리보기의 만료 대상을 확인합니다.
- EC2는 API와 브라우저 워커가 공유하는 이미지 중 현재와 직전 정상 버전 두 개를 보관합니다.
  Compose 상태 검사 통과 후 두 다이제스트와 직전 Compose 원본을
  `/opt/hearts/.hearts-releases.json`에 함께 저장합니다. 같은 이미지로 재배포하면 이전 기록을 유지합니다.
- 새 브라우저 이미지 다운로드 전에 `/var/lib/containerd`의 여유 공간이 2,200MiB 미만이면
  실행 중인 API와 보관 기록이 일치할 때만 미사용 이미지를 먼저 정리합니다.
  그래도 부족하면 서비스를 교체하기 전에 중단합니다. 첫 적용 때 이력이 없으면 선제 삭제하지 않습니다.
- 배포 실패 시 먼저 복구를 시도하고 이번에 새로 받은 미사용 이미지 하나만 정리합니다.
  실행 중이거나 중지된 컨테이너가 참조하는 이미지, 별도 태그가 붙은 이미지, 다른 저장소,
  PostgreSQL과 볼륨은 정리 대상에서 제외합니다. 정리 오류는 SSM에 경고를 남기며 정상 배포를 되돌리지 않습니다.

### 기존 서버 전환

자동 정리를 적용하려면 아래와 같이 두 스크립트를 전달해 CloudFormation 변경 세트를 만듭니다.
GitHub Actions로 앱을 배포해도 `hearts-dev` 스택과 `HeartsDevDeploy` SSM 문서는 자동 갱신되지 않습니다.
기존 VPC, 서브넷, OIDC 설정은 유지합니다. 배포가 진행 중일 때는 전환하지 않습니다.

#### 기존 8GiB 루트 디스크를 20GiB로 확장할 때

이 절차는 원래 8GiB로 생성한 Ubuntu 호스트에 적용합니다. 새 서버는 아래 새 서버 생성 절차를 사용합니다.
기존 인스턴스의 [시작 디스크 설정 변경](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-ec2-instance-ebs.html)은
인스턴스 교체로 이어질 수 있습니다. 기존 호스트에는 반드시 `ExistingRootVolumeId`를 지정해 시작 설정을 8GiB로 유지합니다.
**확장 후에도 해당 값을 유지합니다.** 이 값을 비우면 인스턴스가 교체될 수 있습니다.

1. 배포를 멈춘 상태에서 복구 가능한 DB 백업 또는 스냅샷을 확인합니다. 아래 작업은 백업을 생성하지 않습니다.
2. 변경 세트에서 `DevHost` 교체·삭제가 없는지 확인합니다. `RootExpansionRole`과 `RootExpansionFunction`은 현재 인스턴스의 `/dev/sda1`에 연결된 gp3 볼륨만 확장합니다. EC2 앱 역할에는 권한을 추가하지 않습니다.
3. 실행 시 `ExpandRootDisk`가 EBS를 확장하고 `ExpandRootFilesystem`이 SSM에서 볼륨 일련번호와 루트 마운트를 검사한 뒤 `growpart`, `resize2fs`를 실행합니다. 대상은 `/dev/nvme0n1p1`의 ext4입니다.
4. 스택 완료 후 `lsblk`, `df -h /`로 디스크 20GiB 및 부팅 파티션 등을 제외한 실제 용량을 확인합니다.
   스택이 롤백돼도 [늘린 EBS 용량은 줄어들지 않습니다](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-modify-volume.html).
   파일시스템 확장만 실패한 경우 SSM 실행 결과를 점검하고 같은 볼륨 ID로 다시 진행합니다.

```bash
instance=$(aws cloudformation describe-stack-resource --region ap-northeast-2 \
  --stack-name hearts-dev --logical-resource-id DevHost \
  --query StackResourceDetail.PhysicalResourceId --output text)
root_volume=$(aws ec2 describe-instances --region ap-northeast-2 --instance-ids "$instance" \
  --query "Reservations[0].Instances[0].BlockDeviceMappings[?DeviceName=='/dev/sda1'].Ebs.VolumeId | [0]" \
  --output text)
[[ "$root_volume" =~ ^vol-[0-9a-f]{17}$ ]] &&
aws cloudformation deploy --region ap-northeast-2 --stack-name hearts-dev \
  --template-file deploy/dev.yml --capabilities CAPABILITY_IAM --no-execute-changeset \
  --parameter-overrides ExistingRootVolumeId="$root_volume" RolloutScript="$(cat deploy/rollout.sh)" \
    RetentionScript="$(cat deploy/retention.sh)" ServiceTimingScript="$(cat deploy/service-timing.sh)"
```

CloudFormation에서 `Images`의 수명 주기 정책과 `DeployCommand`의 문서 내용 변경을 확인합니다. 이 문서를 참조하는
`DeployRole`이 함께 표시되면 참조 외에 권한이 추가되거나 역할이 교체되는지 확인합니다.
예상 밖의 변경이 있으면 실행을 보류합니다. EC2 교체가 표시되면 `UbuntuImage`가 기존 AMI와 같은지 확인합니다.
PR 검사를 통과하고 `dev` 배포가 끝난 뒤, 머지 직전에 변경 세트를 실행하고 `UPDATE_COMPLETE`를 확인합니다.
아래 명령으로 기본 문서에 `Digest`, `ComposeBase64`, `ComposeSha256`이 모두 있는지 확인한 뒤
새 워크플로를 `dev`에서 실행합니다. 자동 정리 도입으로 SSM 호출 인자가 바뀌지는 않습니다.

```bash
aws ssm describe-document --region ap-northeast-2 --name HeartsDevDeploy \
  --document-version '$DEFAULT' --query 'Document.Parameters[].Name'
```

이후 `deploy/rollout.sh`, `deploy/retention.sh`, `deploy/service-timing.sh`, `deploy/dev.yml` 중 하나를 수정하면 변경 세트를 다시 검토합니다.

### 새 서버 생성

새 스택은 `ExistingRootVolumeId`를 비워 처음부터 20GiB gp3로 생성합니다. 확장용 리소스는 생성되지 않습니다.
인프라 담당자는 서울 리전의 인터넷 연결이 가능한 서브넷과 해당 VPC를 지정합니다.
계정에 GitHub OIDC 공급자가 있으면 `ExistingOidcProviderArn`에 해당 ARN을 지정합니다.

```bash
aws cloudformation deploy --region ap-northeast-2 --stack-name hearts-dev \
  --template-file deploy/dev.yml --capabilities CAPABILITY_IAM --no-execute-changeset \
  --parameter-overrides VpcId="$VPC_ID" SubnetId="$SUBNET_ID" \
    ExistingOidcProviderArn="${OIDC_ARN:-}" \
    RolloutScript="$(cat deploy/rollout.sh)" RetentionScript="$(cat deploy/retention.sh)" \
    ServiceTimingScript="$(cat deploy/service-timing.sh)"
```

변경 세트를 검토하고 실행한 뒤 SSM에서 서버의 `cloud-init status --wait` 성공을 확인합니다.
GitHub Actions 저장소 변수에 스택 출력 `InstanceId`를 `DEV_INSTANCE_ID`로,
마지막으로 `DeployRoleArn`을 `AWS_DEPLOY_ROLE_ARN`으로 설정하면 배포가 활성화됩니다.
저장소를 이전하면 먼저 `deploy/dev.yml`의 OIDC `sub` 조건을 새 소유자와 저장소에 맞춥니다.

SSM 포트 전달 권한과 Session Manager 플러그인이 있는 팀원은 아래 터널을 열고
다른 터미널에서 `curl http://127.0.0.1:18000/health`로 확인합니다.

```bash
aws ssm start-session --region ap-northeast-2 --target "$DEV_INSTANCE_ID" \
  --document-name AWS-StartPortForwardingSession \
  --parameters 'portNumber=8000,localPortNumber=18000'
```

## 공용 Playground

현재 구성은 EC2 한 대에서 HTTPS를 처리하는 Nginx와 Docker API 한 프로세스를 사용합니다.
팀원은 `https://<공인 IPv4>`에서 개인 API 키로 로그인합니다.
공용 서버는 `app.main:app`에만 화면과 API를 등록합니다. 로컬 앱은 `app.playground:app`을 처음 불러올 때 생성합니다.

```text
팀원 브라우저 → HTTPS 443 → Nginx → 127.0.0.1:8000 → FastAPI 키 검증 및 세션 발급
```

### 서버 설정

1. [Nginx 예시](../deploy/playground.nginx.conf.example)의 문서용 IP와 인증서 경로를 교체합니다.
   서버 IP 인증서와 자동 갱신을 준비합니다. [개발 스택](../deploy/dev.yml)의 `PublicHttpsIngress`는
   모든 IPv4 주소에서 TCP 443 접속을 허용합니다. 적용 전에 관리자 경로의 Basic 인증과
   API 키 검증을 확인하세요. `/health`는 인증 없이 조회할 수 있습니다.
   SSH, HTTP, API 8000과 DB 포트는 외부에 열지 않습니다. 호스트의 API 포트를 바꾸면 `proxy_pass`도 맞춥니다.
2. [Nginx Basic 인증](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) 파일 `/etc/nginx/hearts.htpasswd`에
   관리자 계정을 등록합니다. 일반 팀원에게는 Basic 계정이 필요하지 않습니다. 이름은 영문, 숫자, 점, 밑줄, @, +, - 조합으로 최대 128자입니다.
   파일이 없을 때만 `htpasswd -cB /etc/nginx/hearts.htpasswd dev1`로 만듭니다. 기존 관리자는 그대로 사용할 수 있습니다.
   비밀번호 파일은 Nginx만 읽을 수 있도록 제한합니다. AWS 계정 비밀번호를 사용하지 마세요.
3. 서버에서 `openssl rand -hex 32`로 프록시 키를 한 번 생성합니다. 아래 두 파일의 키 자리에 같은 값을 넣습니다.
   개인 키 로그인에는 [키 DB 설정](developer-api.md#서버에-처음-적용할-때)이 필요합니다. 기존 `/opt/hearts/.env`의 DB 설정은 보존하고 두 파일 모두 root만 읽을 수 있게 관리합니다.
   실제 키를 저장소, 브라우저, 공유 문서에 넣지 않습니다.

```dotenv
# /opt/hearts/.env
PLAYGROUND_MODE=shared
PLAYGROUND_HOST=192.0.2.10
PLAYGROUND_PROXY_KEY=<생성한 소문자 64자리 hex 값>
```

```nginx
# /etc/nginx/hearts-proxy-key.conf
proxy_set_header X-Hearts-Proxy-Key "<동일한 키>";
```

4. `nginx -t`로 설정을 검사합니다. 프록시는 관리자 경로에서만 Basic 사용자 이름을 전달합니다. 팀원 경로에서는 사용자 헤더를 제거하고 세션 쿠키를 전달합니다.
   앱은 지정한 Host와 프록시 정보, POST의 Origin을 검사합니다. SSE는 프록시 버퍼링을 끕니다.
5. [기존 서버 전환](#기존-서버-전환)을 마친 뒤 `dev`를 배포하고 Nginx 설정을 적용합니다.
   서버의 `.env`만 바꿨을 때도 Actions에서 최신 `dev`를 다시 배포해 변경한 환경 변수를 적용합니다.
   `GET /health`는 기존 Docker 상태 검사를 위해 앱 내부에서 인증을 생략합니다. 프록시를 통과하지 않은 Playground 요청은 403입니다.

### 서버 로그 설정

접속 정보와 컨테이너별 상한은 [개인정보 처리 현황](privacy.md#접속-기록과-로그-순환)을 참고하세요.
[Nginx 예시](../deploy/playground.nginx.conf.example)의 두 `map`과 `log_format`은 `http` 안에,
`access_log`와 `error_log`는 Iris의 HTTPS `server` 안에 함께 적용합니다.
기존 인증서와 프록시 설정을 유지하고 `nginx -t` 통과 후 재로드합니다.
정상·미인증·미등록 경로에서 응답 코드가 유지되고 접속 기록에 원본 URL이 없는지 확인하세요.

Docker 로그 옵션은 컨테이너를 다시 만들 때 적용됩니다. [배포 스크립트](../deploy/rollout.sh)는
기존 DB를 재생성하지 않습니다. 운영 DB 변경은 별도 점검 시간에 이미지와 볼륨을 대조하고
진행 중인 작업을 확인한 후 진행하세요. API 교체 시 메모리 활동 내역과 로그인 세션이 초기화됩니다.
적용 후 각 서비스의 `docker inspect --format '{{json .HostConfig.LogConfig}}'` 결과만 확인하세요.

### 실행 경로 설정

[Nginx 예시](../deploy/playground.nginx.conf.example)는 `/runs`, `/api/runs`, `/admin/runs`와 그 하위 경로를
각각 웹 세션, 개발자 키, 관리자 Basic 인증 규칙으로 전달합니다. 각 경로 조각에는 영문, 숫자, `_`, `-`를 씁니다.
실행 ID, 소유자, HTTP 메서드와 동작은 [FastAPI 라우터](../app/runtime/router.py)에서 확인합니다.
새 공개 동작은 이 라우터에 추가하면 됩니다. 세 경로가 공유하므로 내부용 또는 관리자 전용 기능을 여기에 등록하지 마세요.
[팀 사용량 조회](developer-api.md#팀-사용량-조회-권한-설정)는 웹 세션 전용으로 따로 등록하며, 기존 웹 프록시 규칙을 사용합니다.

이미 동작을 열거한 서버에서는 **한 번만** 다음과 같이 전환합니다. 앱 배포는 EC2의 Nginx 설정을 갱신하지 않습니다.

1. Session Manager에서 `sudo nginx -t`가 통과하는지 확인합니다. `sudo grep 'location .*runs' /etc/nginx/conf.d/hearts-https.conf`로
   위 세 규칙을 확인합니다. 이미 아래 새 패턴이면 수정할 필요가 없습니다.
2. 설정을 백업한 뒤 `sudoedit`으로 세 줄의 `runs` 부분만 교체합니다. 전화 경로, 인증 헤더, 요청 제한, 인증서는 유지합니다.

   ```sh
   conf=/etc/nginx/conf.d/hearts-https.conf
   backup="$conf.bak.$(date +%Y%m%d-%H%M%S)"
   sudo cp -a "$conf" "$backup" && sudoedit "$conf"
   ```

   ```diff
   -runs(?:/[0-9a-fA-F-]{36}(?:/(?:events|cancel|decision))?)?
   +runs(?:/[A-Za-z0-9_-]+)*
   ```

   이미 `answer`를 열거했다면 그 목록까지 포함한 기존 `runs` 패턴 전체를 교체합니다.
3. `sudo nginx -t && sudo systemctl reload nginx`를 실행합니다. 실패하면 같은 셸에서
   `sudo cp -a "$backup" "$conf" && sudo nginx -t && sudo systemctl reload nginx`로 복구합니다.
4. 외부에서 인증 없이 세 경로의 `/{run_id}/answer`에 GET을 보내 각각 401인지 확인합니다.
   이 검사는 인증 경계까지만 확인합니다. 앱 배포 후 Playground에서 Mock으로 “일정 알려줘”를 보내고
   요일을 선택했을 때 같은 실행이 재개되는지 확인합니다.

### Swagger 자동 갱신

공용 개발 서버의 `/docs`에서 **Authorize**에 개인 키를 입력합니다. 문서 조회에는 키가 필요 없습니다.
Nginx는 기존 Swagger UI 정적 파일을 제공하고 `/openapi.json` 요청을 API 컨테이너의
`/_hearts/openapi.json`으로 전달합니다. 프록시 설정은 [Nginx 예시](../deploy/playground.nginx.conf.example)를 따릅니다.
구버전 이미지로 복귀하면 기존 정적 명세를 제공하며 응답에 `X-Hearts-Schema: legacy`가 표시됩니다.

공용 앱은 시작할 때 개발자 키로 보호하는 `/api` 라우터에서만 명세를 생성합니다.
요청·응답 모델과 경로를 수정하면 다음 배포부터 반영됩니다. [실행 경로](#실행-경로-설정) 밖의 새 URL은
Nginx의 외부 호출 허용 목록도 함께 검토하세요. 관리자 경로는 공개 명세에 포함하지 않습니다.

GitHub Actions 저장소 변수 `DEV_PUBLIC_HOST`에는 인증서와 일치하는 공인 IPv4만 지정합니다.
Docker 검사에서 빌드한 이미지의 명세를 읽고, 배포 작업은 SSM 배포 후 `/docs`와
`/openapi.json`을 확인합니다. 키 순서를 정렬한 JSON의 SHA-256이 다르면 작업이 실패합니다.
배포 후 비교 실패는 자동 롤백을 실행하지 않습니다. 이때는 Nginx 경로와 구버전 응답 헤더를 확인하세요.

### 개발자별 API 키

[개발자 API 설정](developer-api.md)에 따라 키를 등록합니다. 기존 키를 그대로 사용하며 DB 변경은 필요 없습니다.
이미 운영 중인 서버에서는 새 API를 먼저 배포하고 [Nginx 예시](../deploy/playground.nginx.conf.example)를 반영하세요.
Nginx는 CI/CD 배포 대상에서 제외되어 있습니다. 기존 설정으로는 브라우저에 Basic 로그인 창이 계속 표시됩니다.
앱과 Postman은 기존대로 `/api`에 키를 전달합니다.

### 기본 대화 모델 설정

1. 배포 전에 API 서버의 `/opt/hearts/.env`에서 [대화 모델과 인증 정보](../README.md#iris-agent-playground)를 설정합니다. `HEARTS_MAIN_MODEL`이 없으면 `openai`를 사용합니다. 잘못된 값이나 빈 값을 지정하면 서버 시작을 중단합니다. 팀원은 기존 `HEARTS_API_KEY`를 계속 사용합니다.
2. 변경 후 API 컨테이너를 재생성합니다. 브라우저 워커에는 키를 전달하지 않습니다. 브라우저 행동 판단과 Bedrock 모드에는 아래 AWS 설정이 필요합니다.
3. 로그인 후 Playground를 새로고침하거나 `GET /api/config`에서 `default_mode`와 해당 모델 ID를 확인합니다. 유료 추론을 확인하려면 `mode`를 생략해 가상 일정 한 건을 요청하고 `result.mode`와 `summary.bedrock.models`를 확인합니다.

### 기존 공용 서버에서 Bedrock 활성화

아래 명령은 두 배포 스크립트가 이미 등록된 스택을 기준으로 합니다. 이전 스택에 이 템플릿을 사용하면 이미지 보관 정책도 변경되므로 [기존 서버 전환](#기존-서버-전환)의 스크립트 인자와 변경 범위를 함께 확인하세요.
서울 리전의 팀 프로젝트 ID를 로컬 `.env`에 `BEDROCK_PROJECT_ID=proj_...` 형식으로 저장합니다.
저장소 루트에서 아래 명령을 실행하면 기존 스택 파라미터를 유지하고 변경 세트만 생성합니다.

```bash
(
  set -eu
  project_id=$(sed -nE 's/^BEDROCK_PROJECT_ID=(proj_[A-Za-z0-9_-]+)$/\1/p' .env)
  test -n "$project_id" || { echo 'Check BEDROCK_PROJECT_ID in .env' >&2; exit 1; }
  aws cloudformation deploy --profile hearts --region ap-northeast-2 --stack-name hearts-dev \
    --template-file deploy/dev.yml --capabilities CAPABILITY_IAM --no-execute-changeset \
    --parameter-overrides BedrockProjectId="$project_id"
)
```

- `HostRole` 정책은 Ergo, GPT-6.1 Terra, GPT-6 Luna, Nova 2 Lite의 일반 호출(`bedrock:InvokeModel`)과 스트리밍 호출(`bedrock:InvokeModelWithResponseStream`)을 각 모델의 [글로벌 추론 프로필](https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html) 경유로만 허용합니다. 글로벌 추론은 해외에서 처리될 수 있습니다. IAM이 허용해도 계정별로 모델 이용이 제한될 수 있으므로 전환 전에 실제 호출을 확인합니다.
- 기존 공용 프로젝트를 유지하고 Terra와 Luna 호출에 필요한 기본 프로젝트(`project/default`) 접근도 허용합니다. IAM 권한을 추가해도 앱에서 사용하는 모델이나 프로젝트 설정은 그대로 유지됩니다. Bedrock에서 두 GPT 모델을 시험할 때는 공용 프로젝트 ID를 보내지 않고 [기본 프로젝트](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html)를 사용합니다.
- [음성 출력](interfaces.md#음성-출력)에는 선택한 모델의 스트리밍 추론 권한과 [ElevenLabs API 키](https://elevenlabs.io/app/developers/api-keys)가 필요합니다. Text to Speech 권한을 부여하고 서버의 `.env`(공용 서버는 `/opt/hearts/.env`)에 `ELEVENLABS_API_KEY`를 설정합니다. 키는 API 컨테이너에만 전달합니다. 새 앱에서 보내는 `voice_character` 필드를 처리할 수 있도록 서버를 먼저 업데이트합니다.
- `DevHost`는 IMDSv2를 유지하고 [컨테이너용 응답 홉 제한](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instancedata-data-retrieval.html)을 2로 조정합니다. 같은 EC2에서 메타데이터에 접근할 수 있는 다른 컨테이너도 호스트 역할을 사용할 수 있습니다.
- 실행 전에 변경 세트에서 `DevHost`의 변경이 `MetadataOptions`에 한정되는지 확인합니다. AMI 변경이나 인스턴스 교체가 보이면 실행을 보류합니다.
- `UPDATE_COMPLETE` 이후 EC2의 `/opt/hearts/.env`에 같은 `BEDROCK_PROJECT_ID`를 지정하고 최신 `dev`를 다시 배포합니다. CloudFormation은 서버의 환경 파일을 수정하지 않습니다. 개인 AWS 키나 프로필은 전달하지 않습니다.
- `BedrockProjectId`를 빈 값으로 지정하면 이 템플릿의 Bedrock과 Polly 권한이 제거되고 홉 제한이 1로 복원됩니다. 새 스택의 기본값도 빈 값입니다.

### 운영 범위

- 서버 모드 기본값은 `off`입니다. `shared`에서 IP나 키 형식이 잘못되면 기동을 중단합니다.
  끌 때는 `PLAYGROUND_MODE=off`로 변경하고 API 컨테이너를 재생성합니다.
- Playground는 서버 기본 모델로 열립니다. 서버 키가 없을 때는 Mock으로 화면과 가상 일정을 확인합니다.
- 프로세스가 사용자별 Scope와 실행 이력을 메모리에 보관합니다. 워커 1개로 실행하세요. 재시작하면 이력과 웹 세션이 사라집니다.
  팀원이 같은 계정을 공유하면 실행 권한도 공유됩니다. 단일 API 프로세스에서 Playground와 API를 합쳐 Agent를 최대 8건까지 동시에 실행합니다. 비용 상한은 별도 설정입니다.

### LLM Gateway

Runtime, Memory, Browser Use, Proactivity는 [공통 Gateway](../app/core/gateway.py)를 사용합니다. 모델은 다음 행동을 제안하고 도구 실행과 승인·복구는 Runtime이 담당합니다. 메일 분류나 기억 추출을 위해 새 Agent를 띄우지 않습니다.

[Playground의 LLM Gateway](interfaces.md#playground에서-llm-gateway-고르기)에서 새 OpenAI 실행의 메인 모델을 고를 수 있습니다. 서버 기본은 아래 설정을 따릅니다. Luna·Terra 고정과 자동 선택은 해당 실행에서만 각각 `HEARTS_MAIN_MODEL`을 `luna`·`openai`·`auto`로 설정한 것과 같습니다. 서버 환경, 다른 실행, 역할별 명시 설정, 공통 대기열과 비용 한도는 바꾸지 않습니다.

[7c 실제 조회](interfaces.md#7c--실제-조회)는 웹에서 설정된 상위 모델을 선택하고 공개 브라우저(`HEARTS_BROWSER=1`과 브라우저 워커)나 일정 저장소(`RUNTIME_DATABASE_URL`의 PostgreSQL)를 사용할 때 고를 수 있습니다. 서버 기본값과 앱 설정은 바뀌지 않습니다.

**혼합 · 7c**는 OpenAI와 7c 읽기 전용 또는 7c 실제 조회를 고른 실행에서 사용할 수 있습니다. 최초 계획은 Luna가 세우고 검토가 필요한 항목을 함께 제안합니다. 별도 분류 호출은 없습니다. “월요일과 화요일 일정 알려줘”처럼 여러 건을 읽어도 확인이 끝나면 그대로 마칩니다.

- “월요일 면접 시간과 장소를 교차 확인해 줘”는 혼합 전용 가상 예시입니다. 일정과 초대장을 대조해 시간과 장소가 모두 다르고, Luna가 두 항목을 함께 검토하자고 제안했을 때만 Terra에 확정 자료 선택을 한 번 요청합니다. 제안이 없거나 일부만 다르면 확인된 결과만 남깁니다. Terra에는 검토할 항목과 허용된 조회 방법을 전달합니다. 원문이나 도구 결과는 다시 보내지 않습니다.
- 두 모델의 전송에는 비용이 발생합니다. 혼합에서는 `HEARTS_LLM_BUDGET_PATH`에 공통 비용 원장의 절대 경로가 필요합니다. 키나 원장 경로 설정이 없거나 `reason`을 `openai` 이외의 값으로 지정하면 새 혼합 요청은 422로 거절됩니다. 혼합 계획의 접수와 전송 이력도 같은 원장에 기록하며, 서버 재시작 후 7c 실행을 다시 시작하지 않습니다.

| 고정 모델 모드의 호출 역할 | 역할 설정을 생략하면 |
| --- | --- |
| `agent` (도구 선택과 채팅 답변) | `HEARTS_MAIN_MODEL`로 지정합니다. 기본은 OpenAI Terra입니다. |
| `answer` (음성 최종 답변), `memory_select`, `memory_extract` | 실행의 메인 모델 |
| `propose` ([기억으로 만든 제안](interfaces.md#기억으로-만든-제안)) | 서버의 기본 모델 |
| `notice_read` ([다른 앱의 알림](../app/integration/notices.py)에서 업무명과 시각을 뽑고, 알릴 일인지와 이미 알린 일인지 판단하기) | 서버의 기본 모델 |
| `mobile_plan` (현재 화면 조작과 상품 비교의 다음 행동) | 실행의 메인 모델 |
| `browser_plan` | `BEDROCK_BROWSER_MODEL_ID`의 Nova 2 Lite |
| `mail_classify`, `mail_group`, `mail_compare` | `BEDROCK_MODEL_ID`의 Ergo |

역할별 설정은 서버의 `HEARTS_LLM_MODELS`에 JSON 객체로 지정합니다. 값은 `openai`(Terra), `luna`, `ergo`, `nova` 중 하나입니다. 해당 제공자의 인증 정보도 필요합니다. 예를 들어 기억 선택과 추출만 Luna로 시험하려면 다음처럼 설정합니다.

```dotenv
HEARTS_LLM_MODELS='{"memory_select":"luna","memory_extract":"luna"}'
```

- 설정을 생략하면 기존 경로를 유지합니다. `mode`로 선택한 메인 제공자와 무관하게 역할별 설정이 적용될 수 있으니 [외부 전송 범위](privacy.md#외부로-보내는-정보)를 확인하세요. Mock은 유료 모델을 호출하지 않습니다.
- 고정 모드에서는 채팅 판단 전체가 `agent`입니다. 개별 역할에 모델을 지정해도 해당 역할이 요청될 때만 호출합니다.
- 새 실행은 역할별 선택과 모델 ID를 저장합니다. 승인·추가 질문 이후에도 같은 선택을 복원합니다. 이전 형식은 저장된 모드와 Bedrock 프리셋을 우선하고, 기존 OpenAI 실행은 Terra를 사용합니다. API 키는 저장하지 않습니다.

#### 자동 선택

서버 기본값을 자동으로 바꾸려면 `.env`에 `HEARTS_MAIN_MODEL=auto`를 지정하고 API를 다시 시작하세요. OpenAI에서 두 모델 모두 호출할 수 있어야 합니다. API의 `mode`는 기존 `openai`를 사용합니다. `bedrock`과 `mock`에는 이 정책을 적용하지 않습니다. 이전 설정으로 되돌리려면 `HEARTS_MAIN_MODEL`을 원래 값으로 돌리고 재시작하세요. 대기 중인 실행은 처음 저장한 정책을 유지합니다.

[판단 기준](../app/runtime/routing.py)은 사용자 요청의 표현과 현재 실행 상태를 사용합니다. 별도의 분류 요청은 보내지 않습니다. 표현에 따른 분류에는 오차가 있을 수 있으며 모델이 실제로 제안한 도구와 인자는 기존 Runtime이 검증합니다.

| 판단 시점 | 역할 | 기본 모델 |
| --- | --- | --- |
| 일반 대화 | `chat` | Luna |
| 일정·검색 등 조회 요청, 추가 질문에 답변을 받은 후의 도구 선택, 채팅과 기기 작업 구분 | `tool_select` | Luna |
| 모바일 화면이나 상품 목록에서 다음 행동을 고를 때 | `mobile_plan` | Terra |
| 일반 조회 한 건 이후 답변 또는 다음 도구 결정 | `answer` | Luna |
| 심층 분석·비교·장단점 등 명시적인 추론 요청 | `reason` | Terra |
| 전화·통화 관련 초안 | `phone_draft` | Terra |
| 도구를 두 번 이상 실행했거나 승인 결정을 처리한 뒤의 판단 | `synthesize` | Terra |
| 기억과 일정에서 제안할 일을 고를 때 | `propose` | Terra |
| 다른 앱의 알림에서 업무명과 시각을 뽑고 알릴지 판단할 때 | `notice_read` | Terra |

- 상위 판단에서 Terra를 한 번 사용하면 그 실행의 남은 판단과 음성 최종 답변은 Terra가 맡습니다. Luna에서 Terra로의 전환은 최대 한 번입니다. 승인·추가 질문 후 재개할 때도 전환 지점을 유지합니다. 요청 제한이나 오류를 이유로 모델을 교체하지 않습니다.
- 화면 판단은 `tool_select` 설정을 상속하지 않습니다. 기존에 이 역할로 화면의 수신처를 지정했다면 배포 전에 `HEARTS_LLM_MODELS`에 `mobile_plan`도 지정하세요. 예를 들어 기존 설정에 `"mobile_plan":"luna"`를 추가하면 화면 판단만 Luna로 바뀝니다. iPhone 화면 이미지는 `mobile_plan`이 OpenAI일 때만 보냅니다.
- `HEARTS_LLM_MODELS`에서 `chat`, `tool_select`, `answer`, `phone_draft`는 `luna` 또는 `openai`로 지정할 수 있습니다. `reason`과 `synthesize`는 `openai`로 고정합니다. 역할 설정이 없으면 기억 선택·추출은 Terra, 브라우저 판단은 Nova 2 Lite, 메일 판단은 기존 Bedrock 모델을 유지합니다.
- 별도 제약이 없는 새 텍스트 요청 전체가 아래 형식 중 하나면 기억 저장·삭제 판단과 공공데이터 후보 검색을 생략합니다. [앞의 답에 이어 말한 요청](interfaces.md#앞의-답에-이어-말하기), 중단 후 재개, 승인·추가 답변, 다른 부탁이나 사실이 섞인 문장은 해당하지 않습니다.
  - `17 × 0 = ?`처럼 0 이상 12자리 이하 정수 두 개의 덧셈·뺄셈·곱셈.
  - `안녕하세요`, `안녕하십니까`, `반가워요`, `고마워요`, `감사합니다`, `고맙습니다`. 끝에 `.`, `!`, `~`만 붙일 수 있습니다. `안녕`처럼 뜻이 여러 가지인 말은 제외합니다.
  - 공용 서버에서 `오늘 내 일정을 알려줘.`나 `다음 주 화요일 제 일정 조회`처럼 [하루와 본인을 명시한 일정 조회](../app/integration/connectors/schedule.py). 어제·오늘·내일·모레, `YYYY-MM-DD`, 월요일부터 일요일까지의 요일 하나를 받습니다. 요일만 쓰면 한국 시간으로 오늘을 포함해 처음 돌아오는 날입니다. 요일 앞에 `지난 주`, `이번 주`, `다음 주`를 붙이면 월요일부터 시작하는 해당 주를 기준으로 합니다. `다음주 화요일`처럼 `주` 앞의 공백은 생략할 수 있습니다. 일정 도구로 같은 소유자의 제목과 시각만 한국 시간으로 표시합니다. 날짜가 잘못됐거나 읽지 못하면 빈 일정으로 답하거나 조회를 반복하지 않고 실패로 마칩니다.
- 위 요청에서 Memory가 꺼져 있거나 같은 Scope에 유효한 기억이 없으면 모델 없이 답합니다. 기억이 있으면 SDK 준비 뒤에도 처음 읽은 키와 버전을 다시 확인합니다. 답변에 쓸 기억이 있으면 모델이 표기 선호 등을 반영하고, 없으면 서버에서 바로 답합니다. 기억 조회나 선택이 실패하면 답하지 않습니다.
- [음성 출력](interfaces.md#음성-출력)을 켰을 때는 위 조건 중 계산식과 인사·감사 한마디만 바로 답할 수 있습니다. Memory가 꺼져 있거나 같은 Scope에 유효한 기억이 없으면 공공데이터 후보 검색과 기억 판단, 대화 모델 호출을 생략합니다. 유효한 기억이 하나라도 있으면 답변에 쓸 기억을 고른 뒤 말투 등 선호를 반영해 모델이 답합니다. 음성 일정 조회도 모델을 거칩니다.
- [지원하는 한 요일의 가상 일정](../app/runtime/demo.py)만 묻는 새 텍스트 실행은 Memory가 꺼져 있고 별도 제약이 없을 때만 공공데이터 후보 검색을 생략합니다. 첫 판단에서 일정 도구 하나만 실행하고 요청한 요일·인자·확정 결과가 일치하면 최종 문구를 코드로 만듭니다. 여러 요청, 불완전한 결과, 승인이나 추가 질문을 거친 경우에는 모델이 후속 작업을 판단합니다.
- `summary.model_calls`는 상위 판단 횟수입니다. 전송이 있으면 `summary.bedrock.roles`와 `summary.bedrock.models`에서 역할과 실제 모델별 집계를 확인하세요. 로컬 검증은 `uv run --locked pytest -q -m "not runtime_db" tests/runtime/test_routing.py`로 실행합니다. 모의 전송으로 호출 횟수와 경로를 확인하며 실제 모델의 품질·지연·요금은 따로 측정해야 합니다.

#### 기억 저장·삭제 판단 생략

`HEARTS_MEMORY=1`이면 자동 선택뿐 아니라 OpenAI 모델을 직접 지정한 실행과 Bedrock 모드에서도, 저장하거나 지울 말이 없는 정해진 문장에는 저장·삭제를 판단하는 모델 요청을 보내지 않습니다. 별도 제약 없이 사용자가 보낸 말 전체를 기준으로 합니다. 적용 조건은 [`_reply_options`](../app/runtime/runs.py)가 판단하고, 문장 형식은 [인사와 계산](../app/runtime/routing.py)과 [일정 조회](../app/integration/connectors/schedule.py)에 있습니다.

새 텍스트 요청은 아래 형식을 받습니다.

- [자동 선택](#자동-선택)에서 받는 계산식, 인사나 감사 한마디, 하루와 본인을 명시한 일정 조회. 이 생략은 공용 서버가 아니어도 적용합니다.
- `화요일 일정`, `내일 일정 확인`, `다음 주 화요일 일정을 알려줘.`처럼 본인을 밝히지 않은 하루치 일정 조회. 날짜 표현은 위와 같고, `일정` 뒤에는 `조회`, `확인`, `알려줘`, `보여 주세요` 같은 정해진 말만 받습니다.
- `뭐라고 했지?`와 `내가 뭐라고 했지?`.

새 음성 요청은 위의 인사나 감사 한마디, 덧셈과 곱셈만 받습니다. `1588-1234`처럼 번호일 수 있는 뺄셈은 모델이 답할 때 평소처럼 저장·삭제를 판단합니다.

[앞의 답에 이어 말한 요청](interfaces.md#앞의-답에-이어-말하기)은 텍스트와 음성 모두 인사나 감사 한마디만 받습니다. 앞말이 만료됐어도 모델이 답합니다. `감사합니다`는 앞의 제안을 승인한 것으로 보지 않습니다.

`화요일 일정 있어`, `화요일 팀 회의는 몇 시야?`처럼 형식이 다르거나 사실, 정정, 삭제 부탁, 인용이 섞인 문장은 평소처럼 판단합니다. 서버가 만든 부탁, 중단 후 재개, 승인·추가 답변, 이미 지우기 시작한 요청에도 이 생략을 적용하지 않습니다.

생략하는 것은 저장·삭제 판단뿐입니다. 답변에 쓸 기억 고르기, 공공데이터 후보 검색, 도구 권한, 답변 모델 호출은 바뀌지 않습니다. 모델 없이 답하는 조건도 [자동 선택](#자동-선택)에 적은 그대로이므로, 본인을 밝히지 않은 일정 조회와 `뭐라고 했지?`에는 모델이 답합니다.

[처리한 요청 표시](privacy.md#기억)는 저장·삭제 판단만 생략하는 경로에서 `request_id`가 있을 때 평소처럼 남깁니다. 기억이 있어 모델이 답하는 음성 요청과 앞의 답에 이어 말한 요청도 포함합니다. 자동 선택에서 서버가 바로 답한 요청과, 바로 답할 수 있는 텍스트 요청에서 기억을 반영하려고 모델이 답한 경우에는 이 표시를 남기지 않습니다.

#### 모듈 연동 예시

```python
from pydantic import BaseModel

from app.core import gateway
from app.core.config import ModelRole
from app.core.usage import UsageTracker


class Classification(BaseModel):
    needs_reply: bool


async def classify(text: str, context: UsageTracker) -> Classification:
    return await gateway.structured(
        role=ModelRole.MAIL_CLASSIFY,
        messages=[("system", "회신이 필요한지 판단하세요."), ("user", text)],
        schema=Classification,
        context=context,
        max_tokens=512,
    )
```

한 배치를 따로 실행할 때는 `UsageTracker(background=True)`를 한 번 만들어 공유하고 끝난 뒤 `context.summary()`로 집계합니다. Runtime 내부에서는 `context`를 생략하면 현재 실행을 이어받습니다. `gateway.invoke(..., tools=...)`는 도구 요청까지 반환하며 도구를 실행하지 않습니다. 일반·구조화·스트림 요청은 [모델 장애 복구 규칙](#모델-장애-복구)을 따릅니다.

메일을 한 배치로 처리할 때는 같은 이벤트 루프에서 같은 역할과 응답 형식에 쓸 SDK 설정만 재사용합니다. 소식의 내용과 모델의 답은 재사용하지 않습니다. 전송과 사용량은 소식마다 따로 집계합니다. 호출자가 넘긴 모델에는 적용하지 않습니다.

#### 키별 사용량 저장

[개인 키 사용량](developer-api.md#api-키별-모델-사용량)은 비용 상한과 진단 로그 설정을 켜지 않아도 새로 시작하는 키 인증 실행부터 기록합니다. 이전 로그에서 소급 집계하지 않습니다.
Compose의 `llm-budget` 볼륨에서 예산을 예약한 전송은 `budget.sqlite`에 비용 정산과 키별 집계를 함께 저장합니다. 사용량이 미확인이면 예약액을 유지하고 미확인 건수를 기록합니다. 예약하지 않은 전송과 이전 버전의 집계는 `budget.sqlite.usage`에 있습니다. 조회 시 두 파일의 합계를 더합니다. 이전 버전으로 되돌리면 해당 버전은 `.usage`의 집계만 읽습니다.

컨테이너를 교체할 때 같은 볼륨의 두 파일을 모두 유지하세요. PostgreSQL 백업에는 포함되지 않습니다. 직접 실행할 때는 `HEARTS_LLM_BUDGET_PATH`의 절대 경로와 뒤에 `.usage`를 붙인 경로를 사용하며 절대 경로가 없으면 서버 메모리에만 보관합니다.

[기능별 병목](team-metrics.md#저장과-장애)의 합계도 같은 볼륨의 `budget.sqlite.metrics`에 저장합니다. 비용 정산과 독립적이며 지워도 예산과 키별 사용량에는 영향이 없습니다.

쓰기 실패 시 모델을 다시 호출하지 않고 `settlement` 단계에 `ledger_unavailable`을 기록합니다. 저장 전에 종료되거나 정산이 롤백되면 예약액은 유지되고 해당 전송은 집계에서 빠질 수 있습니다. 조회 시 저장소를 읽을 수 없으면 503을 반환합니다.

#### 비용 상한

서버의 `.env`에 USD 금액을 소수점 9자리까지 입력합니다. 한도를 모두 비우면 사용량만 집계합니다. 명시적인 0은 해당 범위의 호출을 차단합니다. 아래는 서버 하루 5달러, 한 사람당 1달러, 특정 키로 쓸 때만 2달러로 설정하는 예시입니다.

```dotenv
HEARTS_LLM_DAILY_USD=5
HEARTS_LLM_KEY_DAILY_USD=1
HEARTS_LLM_KEY_DAILY_OVERRIDES='{"00000000-0000-4000-8000-000000000001":"2"}'
```

예외가 필요하면 [관리자 키 목록](developer-api.md#api-키별-모델-사용량)의 전체 발급 ID(`id`)를 사용하세요. API 키 원문과 소유자 이름은 사용하지 않습니다. 형식 오류, 중복 ID, 음수는 시작 시 거부합니다. Compose에서는 설정 변경 후 기존 볼륨을 유지해 API 컨테이너를 다시 생성합니다.

| 환경 변수 | 범위 |
| --- | --- |
| `HEARTS_LLM_RUN_USD` | 실행 ID별 누적 한도. Memory·브라우저·재시도·승인 후 재개를 합칩니다. |
| `HEARTS_LLM_DAILY_USD` | 같은 원장을 사용하는 모든 실행의 한국 시간 하루 한도 |
| `HEARTS_LLM_KEY_DAILY_USD` | 사람마다 적용할 하루 기본 한도. 같은 소유자의 모든 키로 시작한 웹과 API 호출을 합산하므로 다시 로그인해 키를 새로 받아도 한도가 새로 생기지 않습니다. |
| `HEARTS_LLM_KEY_DAILY_OVERRIDES` | 발급 UUID별 하루 한도를 지정하는 JSON 객체. 해당 키로 시작한 실행은 기본값 대신 이 금액을 한도로 씁니다. 사용액은 같은 사람의 다른 키와 합산하고, 새로 받은 키에는 기본값을 적용합니다. 기본값 없이 일부 키만 지정할 수도 있습니다. |
| `HEARTS_LLM_BACKGROUND_USD` | 일 한도 안에서 메일 및 백그라운드에 배정할 금액. 일 한도보다 작게 지정합니다. 일 한도만 켜면 배정 전까지 메일을 보류합니다. 알림에서 읽은 먼 마감을 나중에 다시 볼 때도 이 금액을 씁니다. 배정하지 않으면 광고인지 묻지 못한 채 마감을 알립니다. |
| `HEARTS_LLM_BUDGET_PATH` | 직접 실행 시 한도를 설정했다면 쓰기 가능한 전용 디렉터리에 SQLite 파일의 절대 경로를 지정합니다. Compose는 `llm-budget` 볼륨의 `/var/lib/hearts-llm/budget.sqlite`를 사용합니다. |

- 일 한도는 한국 시간 자정에 새로 시작합니다. 예산 기능을 켜기 전의 사용량 기록을 소급해 더하지 않습니다. 승인이나 추가 질문 후 재개 시에도 처음 실행을 시작한 키를 사용합니다. 관리자와 독립 배치처럼 개인 키 없는 요청에는 키별 한도가 적용되지 않습니다.
- 정산액이 80%에 도달하면 경고합니다. 100%에 도달하면 해당 키 또는 서버 전체의 새 모델 전송을 차단합니다. 한 번에 두 기준을 넘으면 소진 안내를 보냅니다. 잔액보다 예상 예약액이 크면 한도에 도달하기 전에도 그 호출을 보류합니다. [응답 규격](interfaces.md#일일-예산-안내)과 [진단 로그](run-logging.md#로컬-확인)를 참고하세요.
- 현재는 **한 서버에서 API와 배치가 같은 SQLite 파일과 같은 한도 설정**을 써야 합산됩니다. 컨테이너 재생성 시 볼륨과 경로를 유지하세요. 서버를 분리하려면 모든 전송 경로가 한 번에 잔액을 확인하고 예약할 수 있는 공유 원장이 필요합니다.
- [관리자 화면](developer-api.md#basic-관리자)은 기존 백그라운드 일별 합계를 유지합니다. 구버전에서 사용액과 분리해 기록하지 않은 미정산 예약은 사용액에 포함될 수 있습니다. 새 버전을 적용한 뒤 예약한 금액부터 따로 표시합니다.
- [비용을 예약할 때](#예약과-전송-시작)는 대화 이력과 도구 정의의 UTF-8 바이트 수, 형식 여유분, 최대 출력 토큰으로 비용을 추정합니다. 캐시 읽기 할인은 제외하고 일반 입력보다 비싼 쓰기 단가와 해당 모델의 장문 할증은 반영합니다.
- 단가나 출력 상한을 모르거나 원장을 열지 못하면 한도가 적용되는 요청을 보내지 않습니다. 전송 후 사용량이 없거나 캐시 요금이 불확실하면 예약액을 유지합니다. 실제 사용량이 추정치를 넘으면 전액 반영하고 다음 전송부터 잔액을 검사합니다. **청구액을 보장하는 한도는 아닙니다.** 음성 합성, 실시간 전화, 임베딩과 외부 도구 요금은 제외합니다.
- 전송하지 않았고 뒤늦게 전송될 수도 없을 때만 미사용 예약액을 돌려줍니다. 전송 후 요청 제한이나 결제 한도 오류가 나면 스트림 조각의 임시 사용량도 확정하지 않습니다. [미결 비용 정산](#미결-비용-정산)을 참고하세요.
- 상위 모델의 비용 확보 실패는 `BUDGET_EXCEEDED`로 종료합니다. 브라우저는 `model_budget`으로 탐색을 중단합니다. 메일은 처리 완료로 표시하지 않고 다음 점검 때 다시 확인합니다. [실행별 사용량](interfaces.md#실행별-모델-사용량)과 전송 보류 로그를 확인하세요.

#### 예약과 전송 시작

1. **준비** 적용할 한도가 있으면 [Gateway](../app/core/usage.py)가 `reserve`로 모델 호출 한 번에 필요한 최대 예상액을 확보합니다. [SQLite 원장](../app/core/budget.py)은 시도마다 UUID를 발급하고 적용되는 모든 한도를 한 트랜잭션에서 확인합니다. 이때는 아직 전송할 수 없습니다.
2. **내부 시작 확정** `start`에서 한국 날짜·단가·출력 상한과 현재 한도를 다시 확인합니다. 낮아진 한도는 바로 적용하고, 한도를 올려도 이미 예약한 시도에는 기존 상한을 유지합니다. 적용하던 한도가 사라지거나 원장 경로가 바뀌면 보류합니다. 자정이 지났다면 새 날짜의 확정액과 다른 예약액을 모두 반영한 뒤 잔액이 충분할 때만 같은 UUID로 예약을 옮깁니다. 실행 누적액은 자정에 초기화하지 않습니다.
3. **SDK의 마지막 확인** OpenAI의 HTTP 요청 훅과 Bedrock의 `before-send` 훅에서 [전송 조건](../app/core/send_guard.py)을 다시 확인합니다. 전송 기한과 입력 근거를 확인한 뒤 요금제·한도와 다른 시도의 확정액을 조회합니다. 조회 대기 중에 변한 기한과 입력 근거를 다시 검사하고, 마지막으로 해당 시도와 잔액을 읽기 전용으로 대조합니다. 마지막 읽기에서 원장 잠금을 기다려야 하면 전송을 보류합니다. 시작 확정 후 한국 날짜나 단가가 달라졌거나 한도가 부족하면 HTTP 전송부로 넘기지 않습니다. 같은 시도를 새 날짜로 옮겨 다시 시작하지 않습니다.

Gateway가 확인하는 마지막 시점은 SDK가 HTTP 전송부에 요청을 넘기기 직전입니다. 첫 바이트가 네트워크에 나간 시각이나 업체의 접수 시각은 확인하지 못합니다. 인계 후 자정을 넘어 응답을 받아도 시작할 때 확인한 한국 날짜와 단가로 [사용량을 정산](interfaces.md#캐시-적용-비용-계산)합니다.

최종 인계에 적용한 일 한도로 80%·100% 경고를 계산합니다. 자정 전의 잔액 부족은 다음 날의 경고로 표시하지 않습니다. 두 SDK에서 취소 시 전송부에 넘기지 않았고 지연 송신도 차단했다면 예약을 해제하고 요청을 집계하지 않습니다. 인계 후에는 취소만으로 환급하지 않습니다.

#### 미결 비용 정산

[원장에 남은 시작 표시](privacy.md#키별-사용량)만으로 업체 접수 여부를 알 수 없습니다. 구버전 기록에 시작 표시가 없어도 미전송으로 판단하지 않습니다. 중단된 시도와 미결 예약은 자정이나 일반 정리 기한이 지나도 자동으로 풀거나 재사용하지 않습니다. 구버전의 일별 보류액도 특정 시도에 임의로 연결하지 않습니다.

사후 정산 함수 `reconcile_charge`는 원 업체·계정·모델과 단건 청구를 별도로 인증한 로컬 증빙을 입력으로 받습니다. 원 시도 UUID와 영수증 가명 UUID, 보유·정산 기한을 확인하고 최종 비용을 원래 한도 항목에 한 번만 반영합니다. 0원도 같은 증빙이 필요합니다. 원래 날짜의 키별 집계가 보유 기간 안에 있으면 비용과 비용 미확인 건수만 조정하고 요청 수와 토큰 누락 건수는 유지합니다.

사용량 집계 쓰기만 실패한 429는 원 예약과 집계 누락 여부를 함께 보존합니다. 유효한 증빙이 오면 보유 기간 안에서 빠진 요청 한 건을 비용과 함께 기록합니다. 원장 전체가 중단돼 미결 상태를 저장하지 못한 경우에는 예약을 유지하며 송신 중인 시도와 구분하기 전까지 자동 정산하지 않습니다.

실제 업체 영수증 발급·인증 연동은 지원하지 않습니다. [미결 기록의 장기 보유 근거와 만료 후 격리](privacy.md#키별-사용량), 분리된 서버 간 정산은 후속 검증(V-4) 대상입니다.

#### Quota Manager와 계정별 한도

[QuotaManager](../app/core/quota.py)는 실행·서버·백그라운드 한도와 개인 한도를 함께 확인합니다. Gateway가 [예약과 전송 시작](#예약과-전송-시작)을 관리하고 호출이 끝나면 예약에 대해 `settle`을 호출합니다. 모듈에서는 같은 `UsageTracker`를 전달하세요. 각 모듈이 별도로 예약하면 한 호출이 두 번 차감됩니다.

| 서버가 정한 개인 한도 대상 | 한도 출처 | 잔액을 함께 쓰는 범위 |
| --- | --- | --- |
| `QuotaSubject.key(usage_key_id)` | 위 환경 변수의 개별 설정 또는 기본값 | 공용 서버에서는 같은 소유자의 모든 키. 키 DB가 없으면 같은 키로 인증한 웹과 API |
| `QuotaSubject.user(user_id)` | `PlanProvider.daily_limit_nano(user_id)` | 같은 계정에서 시작한 모든 실행 |
| `None` | 개인 한도 없음 | 실행·서버·백그라운드 한도는 계속 검사 |

현재 Runtime은 실행을 시작한 키의 집계 가명을 복원합니다. 공용 서버의 `QuotaManager`는 [키 DB](../app/core/developer_keys.py)에서 그 키의 소유자를 찾아 잔액을 묶습니다. 소유자를 확인하지 못하면 모델 전송을 보류합니다. Google, Apple, 카카오 계정은 서로 다른 소유자이므로 한도도 따로입니다. 계정별 정책은 향후 회원 인증을 위한 연결 지점입니다. 지금은 회원 DB나 요금제 DB에 접속하지 않습니다. 웹과 API에서 각각 만든 `Scope.user_id`는 같은 사람도 다를 수 있습니다. 계정 연동 시 인증 서버에서 확인한 고정 UUID를 사용하고, 승인·추가 질문 후 재개할 때도 최초 실행의 계정으로 복원하세요. 클라이언트가 보낸 식별자나 소유자 표시 이름으로 한도를 정하지 않습니다.

아래 예시는 계정 인증이 연결된 호출부에서 사용합니다. `plans`는 DB에서 해당 사용자의 현재 요금제를 조회하는 구현체입니다.

```python
from uuid import UUID

from app.core.quota import PlanProvider, QuotaManager, QuotaSubject
from app.core.usage import UsageTracker


def account_context(user_id: UUID, plans: PlanProvider) -> UsageTracker:
    return UsageTracker(
        quotas=QuotaManager(plans=plans),
        quota_subject=QuotaSubject.user(user_id),
    )
```

- `daily_limit_nano`는 동기 함수이며 1달러를 정수 `1_000_000_000`으로 반환합니다. 전송 시 별도 스레드에서 조회하며 원장 쓰기 잠금은 조회 후에 잡습니다. 조회 실패·미등록·잘못된 금액은 전송을 보류합니다. 한도가 0인 요금제도 추가 전송을 차단합니다.
- 계정 요금제를 실제 SDK에 연결할 때는 변경 주체가 관리하는 `current_generation(user_id)`도 구현해야 합니다. 요금제가 바뀔 때마다 증가하는 0 이상의 정수를 대기 없이 반환해야 합니다. SDK에서 요금제를 조회하기 직전과 최종 인계 시점의 값이 다르거나 확인할 수 없으면 보류합니다. 기존 키별 예산에는 이 요건이 적용되지 않습니다.
- 계정 한도만 사용하는 경우에도 `HEARTS_LLM_BUDGET_PATH`가 필요합니다. 예약·내부 시작 확정·SDK 인계 직전에 현재 요금제를 조회합니다. 요금제를 바꿔도 계정별로 그날 정산액과 진행 중인 예약을 유지합니다. 요금제 조회와 SQLite 잔액 확인은 별도 작업이므로 두 작업 사이의 변경을 원장 잠금으로 막을 수는 없습니다. 자격·기억 저장소와 원장도 서로 다른 트랜잭션을 씁니다. 분리 서버에서는 변경 순서를 공유하는 전송 권한과 공통 원장을 함께 검증해야 합니다.
- 인증한 대상의 오늘 예산은 `manager.daily_budgets([subject])`로 조회합니다. 동기 함수이므로 비동기 호출부에서는 `asyncio.to_thread`를 사용합니다. 기존 30일 키별 사용량 통계는 개인 한도와 별도로 유지합니다. [모의 연동 테스트](../tests/runtime/test_quota.py)에서 한 계정에 속한 두 키의 예산과 통계를 비교할 수 있습니다.

### 공통 실행 로그

[모듈별 적용 범위와 사용 예시](run-logging.md)에서 기존 도구·모델 호출 확인, 새 단계 연결과 키별 사용량 집계 방법을 확인하세요.

### 모델 장애 복구

OpenAI와 Bedrock의 [오류 분류](../app/core/llm_recovery.py)를 Runtime, Memory, 브라우저 판단, 메일 처리에서 공유합니다. 모델 장애로 제공자를 바꾸거나 도구와 브라우저 행동을 다시 실행하지 않습니다.

| 오류 | Agent Loop·Memory·브라우저가 Gateway를 통해 호출한 경우 |
| --- | --- |
| 일시적인 HTTP 429 또는 Bedrock `ThrottlingException` | 해당 호출을 중단합니다. `Retry-After`는 같은 모델의 후속 요청이 기다릴 시간을 정할 때만 사용합니다. |
| 연결 실패, 502·503·504, 모델 준비 중 | 접수 여부가 불명확하므로 즉시 중단합니다. `Retry-After`가 있어도 다시 보내지 않습니다. |
| 응답 시간 초과, 408·500 등 결과가 불확실한 오류 | 첫 조각을 받기 전에도 추가 대기·비용 예약·송신을 하지 않습니다. 사용량을 모르면 원래 예약을 유지합니다. |
| 요청 형식, 인증·접근 권한, 결제 한도, 비용 예산, 미분류 오류 | 즉시 중단합니다. OpenAI의 크레딧 부족도 여기에 포함됩니다. |

- 공통 Gateway의 일반·구조화·스트림 호출에 적용됩니다. 첫 조각을 받기 전에도 같은 요청을 자동 재전송하지 않습니다. 429만으로 접수 여부나 최종 비용을 알 수 없으므로 [예약액을 유지합니다](#미결-비용-정산).
- [메일·예약 알림](#모델-장애-후-메일-처리)과 [브라우저 행동 계획·미리보기](#브라우저-실행과-진단)에도 같은 원칙을 적용합니다.
- Bedrock이 424로 감싼 모델 오류는 원래 상태를 확인합니다. Bedrock 오류 코드가 접근 거절이면 HTTP 429가 함께 와도 재시도를 허용하지 않고 비용은 미확인 상태로 둡니다. OpenAI의 결제 한도·크레딧 부족은 HTTP 429여도 `OPENAI_QUOTA`로 구분하며 공용 대기를 늘리지 않습니다.
- OpenAI 비동기 전송과 Bedrock Converse는 SDK 재시도와 환경 프록시를 끄며 OpenAI는 HTTP 리다이렉트도 따르지 않습니다. 프록시가 필수인 환경에서는 배포 전에 전송 경로와 중복 송신 여부를 따로 확인하세요.

### 모델 호출 제한

- API 워커 하나에서 OpenAI와 Bedrock 모델이 동시 호출 8자리를 공유합니다. Agent 동시 실행 한도와 별도로 적용합니다. 스트림은 종료까지 한 자리를 사용합니다. 취소하면 진행 중인 OpenAI 비동기 요청과 스트림 읽기도 중단을 요청합니다. 스레드에서 동작하는 Bedrock 호출은 응답을 기다립니다. 두 경우 모두 SDK 작업이 끝나야 자리를 반환합니다. 이미 보낸 요청의 사용량을 모르면 예약액을 유지합니다.
- `BEDROCK_MIN_INTERVAL`의 기본값은 `0.0`초입니다. 빈자리가 있고 429 대기 중이 아니면 같은 모델의 요청도 고정 간격 없이 시작합니다.
- [공통 대기열](../app/core/model_queue.py)은 원 업무를 기준으로 직접 요청과 배경 작업을 구분합니다. 직접 질문의 브라우저·기억 후속 판단은 공용 대화 차례를 씁니다. 독립 메일·주기 작업은 배경 차례를 유지합니다. 양쪽 모두 전송 가능하면 직접 2회, 배경 1회로 순환합니다. 한쪽만 준비되면 경합 순번을 보존합니다.
- 각 부류 안에서는 서버가 확인한 소유자별로 차례를 돌립니다. 같은 소유자의 여러 키는 한 차례를 공유합니다. 소유자 조회기를 쓰지 않는 환경은 인증된 키 단위입니다. 개인 한도 대상이 없는 작업은 부류 안에서 하나의 차례를 공유하고 전용 자리에는 들어가지 않습니다. 한 소유자당 최대 4건 동시 실행, 대기 포함 16건입니다. 짧은 첫 답변·그 밖의 직접 요청·배경 작업은 각각 최대 64건까지 받습니다. 대기 한도 초과 시 기존 `QUEUE_TIMEOUT` 경로로 종료합니다. 비용 예약은 전송 자리를 확보한 뒤 시작합니다.
- 같은 차례에서는 먼저 준비된 요청의 모델을 기준으로 첫 시도와 준비된 재시도의 기존 순서를 적용합니다. 첫 시도를 최대 4회 우선한 뒤 재시도에 기회를 줍니다. 새 재시도 권한은 생기지 않습니다. 대기 중 취소하면 줄에서 빠집니다.
- `HEARTS_LLM_ALLOCATION`은 이벤트 루프의 제한기를 처음 만들 때 읽습니다. 빈 값이나 알 수 없는 이름은 전송 전 정책 오류로 처리합니다. 설정을 고치면 미송신 건의 첫 전송이 가능합니다. 기본 `shared`는 8개 전체를 공용으로 순환합니다. `reserved`는 짧은 직접 대화에 1개를 남깁니다. `adaptive`는 해당 대기자가 준비됐을 때부터 전용 배정 후 100ms까지 한 자리를 보호합니다. 동작 중인 전송은 빼앗지 않습니다. 전체가 1개면 항상 공용입니다. 전용 배정을 못 받은 짧은 대화는 원래 순번으로 공용 차례에도 참여합니다.
- [전용 후보 판별](../app/core/usage.py)은 인증된 직접 요청의 첫 `chat` 판단에 한정합니다. 새 자동 선택 실행이며 기억·파일·이전 대화·음성 없이 시스템 지침 4,096자 이하와 사용자 입력 256자 이하, 최대 출력 1,024토큰 이하인 경로가 대상입니다. 첫 대화에서 기본 도구 `get_schedule`, `ask_user`와 일반 대화의 계획 도구 `plan_task`를 유지합니다. 추가 도구, 도구 선택 판단, 후속 판단, 고정 `agent` 역할은 공용입니다. 짧은 답변을 만들려고 도구를 빼거나 출력을 자르지 않습니다.
- `python -m tools.gateway_queue_bench`로 [동일한 모의 입력](../tools/gateway_queue_bench.py)을 정책별로 세 번씩 비교할 수 있습니다. 외부 업체 호출 없이 실제 제한기에서 전송 대기와 모의 응답 완료를 측정합니다. 각 API 프로세스 안에서만 유효합니다. 기능별 서버를 추가할 때는 같은 한도를 공유할 단일 배정 주체가 필요합니다.
- 일시적인 HTTP 429 또는 `ThrottlingException`을 받으면 해당 모델의 새 전송을 1초간 멈춥니다. 대기 시작 전에 보낸 요청이 5건 모두 요청 제한을 받아도 한 단계만 올립니다. 대기가 끝난 뒤 새 요청이 다시 제한될 때마다 2초, 4초, 8초, 최대 16초까지 늘립니다. 늦게 도착한 응답도 더 긴 `Retry-After`를 지정하면 종료 시각을 연장합니다. 대기 후 시작한 호출이 성공하거나 진행 중인 호출 없이 60초가 지나면 다음 제한은 다시 1초부터 시작합니다.
- `Retry-After`와 `retry-after-ms`를 함께 받으면 더 긴 쪽을 적용합니다.
- 모델 판단마다 전송을 최대 30초 기다립니다. 이미 전송한 요청의 응답 시간은 제외합니다.
- 대기·도구 실행·사용자 승인 중에는 모델 호출 자리를 쓰지 않습니다. 대체 모델을 사용하려면 도구 및 스트리밍 지원, 프로젝트 권한, 비용을 먼저 확인해야 합니다.
- 기준값은 [공통 설정](../app/core/config.py)에서 관리합니다. 제한 상태는 API 프로세스의 이벤트 루프에만 유지됩니다. 여러 워커나 다른 서버에서 발생한 요청, 계정의 분당 토큰 사용량은 합산하지 않습니다.
- Playground 실행 요약에서 기억 처리까지 포함한 요청 합계와 재시도 횟수를 확인하세요. **모델별 예상 비용**을 펼치면 모델별 요청 수와 입출력 토큰을 볼 수 있습니다. [실행별 모델 사용량과 단가 기준](interfaces.md#실행별-모델-사용량)

### 공용 브라우저 배포

브라우저 워커는 시작 후 최대 10초 동안 1초 간격으로 기존 Unix 소켓 연결 검사를 실행합니다.
첫 성공 이후에는 10초 간격을 사용합니다. 검사 제한 시간 3초와 연속 실패 기준 5회는 유지합니다.
기동 중 검사 간격을 적용하려면 Docker Engine 25 이상과 `start_interval`을 지원하는 Compose가 필요합니다.

공용 실행 경로는 `/runs`입니다. 개인 테스트 API `/preview/tasks`와 별개입니다. `PLAYGROUND_MODE=shared`와 Bedrock이 설정된 dev 서버에 배포할 때 같은 이미지 다이제스트로 API와 브라우저 워커를 실행합니다. 기존 워커가 없는 Compose도 배포할 수 있습니다.

- 처음에는 [기존 서버 전환](#기존-서버-전환) 절차에 따라 `deploy/dev.yml`과 `RolloutScript`, `RetentionScript`, `ServiceTimingScript`를 함께 갱신합니다. 이후에는 dev 머지 시 [개발 서버에 자동 배포](#개발-서버-배포)합니다. PR에서는 서버를 변경하지 않습니다.
- 새 브라우저 이미지를 내려받기 전에 여유 공간이 2,200MiB 이상인지 확인합니다. 공간이 부족할 때의 처리와 롤백 이미지 보관 기준은 [개발 이미지 자동 정리](#개발-이미지-자동-정리)를 참고하세요.
- 워커는 별도 포트를 열지 않습니다. API가 제공하는 Unix 소켓에 공개 HTTPS 트래픽만 전달합니다. CI는 샌드박스에서 Chromium을 실행하고 화면을 캡처합니다. 배포 시 워커와 API 상태를 확인하고 실패하면 이전 Compose와 이미지로 복귀를 시도합니다.
- 배포 후 OpenAI 또는 Bedrock 모드에서 실행 설정의 `browser_use`와 웹 조회 예시를 확인합니다. 브라우저가 없어도 로컬 기본 모드와 Mock은 동작합니다.
- 요청당 상위 모델은 최대 22회, 전체 도구는 최대 20회 호출합니다. 한 응답의 도구들을 각각 셉니다. 도구를 하나씩 20회 호출한 뒤에도 음성 모드의 조회 종료 판단과 최종 답변 생성에 필요한 두 번의 호출이 남습니다.
- `browser_use` 한 번에 행동 30단계, 내부 모델 판단 20회, 대기 포함 120초까지 허용합니다. 도구를 다시 호출하면 이 한도도 새로 시작합니다. 워커는 한 번에 세션 하나를 처리합니다. 한도는 `app/core/config.py`에서 관리합니다.

#### 브라우저 실행과 진단

- 공용 워커가 시작할 때 Chromium을 미리 실행합니다. 요청마다 새 브라우저 컨텍스트를 열고 닫습니다. 프로세스가 끊기거나 이전 컨텍스트가 남아 있으면 새 프로세스로 교체합니다.
- 검색 결과 영역을 기준으로 로딩을 확인합니다. 링크에서 HTTP 오류가 나면 남은 한도 안에서 한 번만 이전 화면으로 돌아가 다른 링크를 찾습니다. 접근 차단 시 중단하며 조회 양식을 다시 제출하지 않습니다. 모델의 429·503·응답 유실로는 이전 화면으로 돌아가거나 같은 모델 요청을 다시 보내지 않습니다.
- [브라우저 판단](../app/interaction/computer_use/agent.py)은 화면마다 [공통 Gateway](../app/core/browser_gateway.py)를 통해 `browser_plan` 역할로 도구 하나를 강제합니다. `NextStep` 한 동작 또는 같은 검색 양식의 `NextPlan` 1~3개를 모두 검사합니다. 응답이 잘리거나 잘못된 선택이 있으면 첫 동작도 보내지 않고 `invalid_action`으로 중단합니다. 이미 확보한 근거가 있으면 `partial`, 없으면 `failed`입니다.
- 전송 직전과 응답 수신 뒤 관찰과 허용 후보가 같은지 대조합니다. 명령은 해당 화면에서 한 번만 전달하고, 양식을 편집한 뒤에는 새 화면이 예상과 일치해야 남은 동작을 이어 갑니다. 화면이 달라지면 남은 계획을 버립니다. 새 판단도 이전까지 사용한 모델 호출·행동 횟수와 기한을 이어받습니다.
- 미리보기의 도구 선택과 최종 답변은 기존 Agent Runtime이 각각 한 번 요청합니다. 미리보기용 비용을 따로 예약하지 않습니다. 정상적인 상위 두 판단과 내부 계획 하나의 합계는 [모델 전송 3회](interfaces.md#실행별-모델-사용량)입니다. 상태가 불명확한 전송의 비용은 미결로 남습니다.
- API 로그의 `browser_use` 이벤트에서 `task_id`, `steps`, `model_calls`, 중단 사유 `reason`을 확인합니다. `ms`에는 전체 시간과 측정한 단계별 누적 시간(`queue`, `setup`, `action`, `wait`, `observe`, `capture`, `plan`)을 밀리초로 기록합니다. Chromium 기동 시간은 워커 로그의 `chromium_start_ms`에 남습니다. 이 로그에는 검색어, 주소, 페이지 본문, 화면 이미지를 남기지 않습니다.

#### 브라우저 모델 전환

선택한 대화 모델이 도구를 고르고 답변합니다. 브라우저 행동 판단은 두 모드 모두 `BEDROCK_BROWSER_MODEL_ID=global.amazon.nova-2-lite-v1:0`과 기존 AWS 프로젝트를 사용합니다. 브라우저 컨테이너에는 모델 설정이나 인증 정보를 전달하지 않습니다.

1. 배포 전에 기존 [스택 갱신 절차](#기존-서버-전환)로 `deploy/dev.yml`의 역할 변경을 확인합니다. 공용 이미지 배포만으로 IAM은 갱신되지 않습니다. 기존 프로젝트는 유지하고, 다른 작업의 역할이나 배포 스크립트가 되돌아가지 않는지 확인합니다.
2. 서울에서 [Nova 2 Lite](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-nova-2-lite.html)를 호출할 때는 글로벌 추론 프로필을 사용합니다. 아시아·태평양 이외의 리전에서도 처리될 수 있습니다. 기존 `.env`에 1세대 모델을 지정했다면 `BEDROCK_BROWSER_MODEL_ID` 항목을 삭제하거나 새 프로필 ID로 변경합니다. 명시한 값이 기본값보다 우선합니다.
3. 권한 적용 후 API와 워커를 같이 배포합니다. 명시적 링크로 바로 이동하면 내부 모델을 생략할 수 있으므로, 여러 후보 중에서 링크를 골라야 하는 요청으로 확인합니다. 실행 결과의 `summary.bedrock.models`에서 브라우저 모델 ID와 호출 수를 확인합니다. 모델 호출이 거절되면 확인한 페이지와 중단 사유를 반환합니다. 1세대로 되돌리려면 `BEDROCK_BROWSER_MODEL_ID=apac.amazon.nova-lite-v1:0`을 설정하고 API를 재생성합니다.

#### 공개 검색 양식과 로컬 검증

[사이트별 브라우저 안내](browser-guides.md)는 현재 주소와 사용자 요청에 맞는 안내를 최대 한 건 골라 내부 모델에 전달합니다. 안내를 추가해도 워커의 허용 동작과 도구 호출 한도는 유지됩니다.

사용자가 사이트를 지정하면 시작 주소와 동일한 호스트의 [공개 검색창](browser-widgets.md#일반-사이트의-검색창)에서 검색창, 정렬 목록, 날짜와 재고 체크박스를 조작할 수 있습니다. [프레임·동적 입력·달력·탭과 국내 서비스별 지원 범위](browser-widgets.md)는 별도 문서에 정리했습니다. 가려진 요소, 비활성 필드, 숨은 입력, 계정 프로필, 임의의 전송 버튼에는 새 조작을 허용하지 않습니다.

공개 검색의 각 단계에서는 다음 순서로 동작을 고릅니다.

1. 사이트와 검색어가 명확하면 빈 검색창에 직접 입력합니다. 예를 들어 `네이버에서 연필 검색`이나 `네이버에서 "색 연필" 검색`처럼 요청합니다. 자동완성은 입력한 단어와 정확히 일치하는 후보가 하나일 때만 고릅니다.
2. 허용된 검색 양식에서 `제일 싼 순`과 `낮은 가격순`, `품절 제외`와 `재고 있음` 같은 표현을 연결합니다. 날짜는 연도까지 적힌 날짜나 시작일·종료일이 명확한 범위를 사용합니다. 열린 달력에서는 연도를 생략해도 해당 월·일이 하나면 선택할 수 있습니다. 선택지가 중복되거나 조건이 모호하면 내부 모델에 판단을 맡깁니다.
3. 내부 모델은 같은 화면의 정적인 GET 검색 양식에서 `NextPlan` 한 번으로 최대 3개 동작을 제안합니다. 전체 계획을 먼저 검사하고 한 동작씩 워커에 보냅니다. 검색 버튼은 활성화된 경우 마지막에만 누를 수 있습니다. 동적 입력·페이지 이동·대기·완료는 한 번씩 판단합니다.
4. 입력마다 실제 요소와 값, URL, 화면 버전, 선택 목록을 다시 확인합니다. 팝업이 열리거나 요소가 바뀌면 남은 계획을 버리고 다시 판단합니다. 로딩이 계속되면 한 번 더 기다리며 제출을 반복하지 않습니다.

계획 한 번으로 3개를 실행하면 내부 모델 판단 1회와 브라우저 행동 3회를 사용합니다. 각 행동의 화면과 진행 상황은 기존처럼 전달합니다. 계획은 해당 조회가 끝나면 남지 않습니다.

아래 테스트는 가상 쇼핑몰의 응답과 모델 대역을 씁니다. 실제 Chromium에서 검색 조건을 적용하고 750ms 후 갱신된 가격만 상위 모델에 전달되는지 확인합니다. AWS 키와 실제 사이트 계정이 필요 없습니다.

```bash
uv sync --locked --extra browser
uv run --locked --extra browser playwright install chromium --only-shell
HEARTS_CHROMIUM_TESTS=1 uv run --locked --extra browser pytest -q tests/interaction/computer_use tests/runtime/test_bedrock.py
```
