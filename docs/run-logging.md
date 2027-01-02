# 내 활동과 개발자 진단 로그

Playground 상단의 **내 활동**에서 종료된 실행을 최신순으로 확인하고 한 건씩 삭제할 수 있습니다. 전화 발신처럼 외부 결과가 미확인인 경우에는 답변이 완료돼도 작업을 다시 시도하기 전에 실제 처리 여부를 확인하세요.

| 목적 | 확인 경로 | 공용 개발 서버의 저장소와 보관 기간 | 내용 |
| --- | --- | --- | --- |
| 사용자가 한 일 확인 | 내 활동 · [목록과 삭제 API](interfaces.md#내-활동) | PostgreSQL · 저장 후 30일 | 종료 시각, 요청 출처, 실행 상태, 마지막 승인 상태, 고정 업무명과 도구별 결과 |
| 팀이 병목과 배포 전후 변화 확인 | [기능별 병목](team-metrics.md) | SQLite · 한국 날짜 기준 90일 | 단계별 횟수, 시간, 실패, 토큰과 예상 비용의 합계. 실행이나 사람을 구분하지 않음 |
| 개발자가 프롬프트, Skill, 플레이북, 코드를 개선 | [개선용 사용 기록](#개선용-사용-기록) | PostgreSQL · 기록 시각부터 30일 | 동의한 사용자의 요청, 모델 입력과 답, 도구 인자와 결과, 기기 명령, 결말의 원문 |
| 담당자가 장애 분석 | CloudWatch Logs · `/hearts/dev/runtime` 그룹의 `api` 스트림 | CloudWatch Logs · 이벤트 시각부터 30일 | 실행·호출 관계, 단계, 소요 시간, 허용한 오류 코드, 모델 사용량 |

활동 내역은 [완료된 실행의 미리보기](../app/runtime/activity.py)에서 정해진 값만 골라 만듭니다. 개발자 로그를 읽어 복원하지 않습니다. 업무명을 추가하려면 고정된 표시 이름인지 확인하고 `ActivityKind`에 등록합니다. 미등록 이름은 ‘도구’로 표시합니다. 사용자 입력이나 외부 서비스 응답에서 표시 이름을 만들지 마세요.

새 대화는 화면을 비웁니다. 내 활동에서 항목을 삭제하면 그 항목만 없어집니다. [정보별 보관과 삭제 범위](privacy.md#내-활동)를 참고하세요.

## 관리자 대시보드

허용 목록의 관리자는 [Iris 대시보드](https://admin.heyiris.xyz/)에 [이메일로 인증](dashboard-access.md)합니다. 기존 Playground 키 관리자에게는 실행 설정에 바로가기가 보이며 대시보드 권한은 별도로 검증합니다. [전체 흐름과 검토 기준](dashboard-records.md)에서 경로와 단계별 병목을, [AWS 조회 설정](dashboard-aws.md)에서 수집량과 서버 상태를 확인합니다. 사용 기록에 동의하지 않은 실행도 팀 지표와 진단 이벤트에 포함될 수 있으므로 각 화면의 모집단을 확인하세요.

## 개선용 사용 기록

동의한 사용자의 실행을 요청부터 결말까지 원문으로 남깁니다. "어제 담기가 이상했다"는 말만으로 그 실행을 찾아, 모델이 무엇을 보고 무엇을 골랐는지 읽을 때 씁니다. [저장하는 코드](../app/runtime/run_records.py)는 진단 로그와 분리돼 있고 CloudWatch로 보내지 않습니다. `RUNTIME_DATABASE_URL`이 없는 서버와 Mock 실행에서는 남기지 않습니다.

| `kind` | 남기는 때 | 볼 것 |
| --- | --- | --- |
| `request` | 실행이나 기기 작업 분류를 시작할 때 | 사용자가 한 말, 앞 대화 |
| `model` | 모델에 한 번 보낼 때마다 | 입력, 답, 역할(`role`), 업무별 Skill(`skill`), 플레이북(`guide`), 모델, 오류 코드, 시간 |
| `attachment` | 업로드, 모델 입력 준비, 전송 전 재검사 | 파일 ID, 형식, 크기, 거절·생략·잘림 이유. `included`는 입력 준비일 뿐 실제 전송 확인은 아님 |
| `tool`, `refused` | 도구가 끝나거나 잘못된 인자를 거절할 때 | 호출 ID, 인자, 결과, 소요 시간 또는 거절 이유 |
| `api` | 검색, 공공데이터, Iris 일정(`iris_agenda`), Google Calendar를 호출할 때 | 제공자, 동작, 소요 시간, 받은 HTTP 상태와 실패 이유. 재시도와 검증은 시도마다 한 행 |
| `browser` | 워커에 보낸 동작, 응답, 종료 | 동작을 고른 주체, 대상 순번, 필터 전 링크와 조작 항목 수, 화면 상태나 실패 이유. 모델에 준 항목은 `model`에서 대조 |
| `observation`, `command`, `receipt`, `refused` | 기기 화면을 받거나 명령을 발급·거절하고 결과를 받을 때 | 화면 순번과 항목 수, 제외한 동작 수, 선택 대상, 명령 ID, 기기 처리 결과와 다음 화면. 처리 성공과 목표 달성은 별개 |
| `wait`, `decision` | 승인이나 질문을 기다리고 답을 받을 때 | 승인안, 질문, 사용자의 결정 |
| `end` | 끝날 때 | 상태, 종료 주체(`by`), 이유(`reason`), 마지막 답. 근거가 없으면 주체는 `unknown` |
| `note` | 개발자가 덧붙일 때 | 확인한 원인, 고친 PR |

`skill`과 `guide`는 그 판단의 입력에 실제로 넣은 ID입니다. 한 실행에서도 화면마다 달라집니다. 배포한 버전은 `release`에 남습니다. 서버는 실패 원인을 판정하지 않습니다. `completed`여도 답이 틀릴 수 있으므로 원문을 읽고 `note`로 남기세요.

```bash
# 공용 서버. 비밀번호를 명령 기록에 남기지 않는다.
export HEARTS_URL=https://<서버 주소> HEARTS_ADMIN_USER=<키 관리자>
read -rs HEARTS_ADMIN_PASSWORD && export HEARTS_ADMIN_PASSWORD

uv run --locked python -m tools.run_records find "바나나우유" --days 2
uv run --locked python -m tools.run_records find --role mobile_plan --guide product/add --status failed
uv run --locked python -m tools.run_records find --input-type image --feature chat
uv run --locked python -m tools.run_records find --feature api --tool web_search --reason timeout
uv run --locked python -m tools.run_records find --feature mobile --app org.example.shop
uv run --locked python -m tools.run_records find --feature browser
uv run --locked python -m tools.run_records find --request-key <연결 키>
uv run --locked python -m tools.run_records find --file-id <파일 ID>
uv run --locked python -m tools.run_records show <run_id>
uv run --locked python -m tools.run_records show <run_id> --full   # 모델 입력 전체
uv run --locked python -m tools.run_records note <run_id> "목록의 담기를 두고 상세 화면을 엶. PR #000에서 수정"
```

로컬 DB는 위 세 값 대신 `RUNTIME_DATABASE_URL`로 읽습니다. `find` 조건은 한 실행 안에서 각각 맞으면 됩니다. 예를 들어 `--reason timeout`은 실행이 성공했어도 도중에 시간 초과가 있었다면 찾습니다. `--status`는 실행의 마지막 상태만 봅니다.

- 분류와 후속 실행의 ID는 다릅니다. 앱이 분류에 [같은 요청 ID](interfaces.md)를 보내야 `--request-key`로 함께 찾을 수 있습니다. 예전 기록이나 헤더가 없는 요청은 문장이나 시간으로 연결하지 않습니다.
- 업로드는 별도 기록이라 `end`가 없습니다. 유효한 파일 ID가 있으면 `--file-id`로 첨부 실행과 함께 찾습니다. 파일을 읽지 못해 형식을 모르면 `file`로 표시합니다.
- `show`는 같은 기록 구간에서 순번이 건너뛰면 누락 수를 표시합니다. 마지막 행이 빠졌거나 구간 전체가 없으면 개수를 알 수 없습니다. 종료 행이 없다고 실패한 것은 아닙니다.

- 쓰기는 실행과 분리돼 있습니다. DB가 느리거나 멈추면 기록만 빠지고 실행은 계속됩니다. 서버가 강제로 종료되면 저장을 기다리던 마지막 기록이 없을 수 있습니다.
- 비밀번호, 인증번호, 카드번호, 토큰처럼 [형식으로 알아볼 수 있는 값](../app/memory/extraction.py)은 가리고 이미지와 파일은 저장하지 않습니다. 이름, 메일, 주문 내용은 그대로 남습니다. 출력을 Git, PR, 다른 외부 서비스에 붙이지 마세요.
- 동의, 철회, 열람 권한과 삭제는 [개인정보 처리 현황](privacy.md#개선용-사용-기록)을 따릅니다.

## 저장소를 분리한 이유

**내 활동**은 사용자가 자신의 기록을 최신순으로 읽고 한 건씩 삭제하는 기능입니다. 기존 PostgreSQL에서 서버가 확인한 사용자·비서·계정별로 저장하면 조회와 삭제에 같은 소유권 검사를 적용할 수 있습니다. 목록을 다시 열어도 보관 기간은 늘어나지 않습니다.

**진단 로그**는 서비스 DB의 장애 원인을 파악할 때도 필요합니다. 예를 들어 DB 연결 풀이 고갈되면 같은 DB에 오류를 쓰거나 조사하려는 요청도 지연될 수 있습니다. 테이블만 나누면 DB가 멈췄을 때 양쪽 모두 읽을 수 없습니다. CloudWatch Logs에 이미 전송된 이벤트는 팀의 EC2나 PostgreSQL이 중단돼도 AWS에서 조회할 수 있습니다. 서버와 전송 경로가 살아 있으면 DB에 연결하지 않고도 새 이벤트를 보냅니다.

진단 이벤트의 대량 쓰기, 인덱스 유지, 기간별 검색과 만료 처리가 서비스 DB의 디스크와 연결을 두고 사용자 요청과 경쟁하는 일도 줄어듭니다. 별도 PostgreSQL 서버로 분리할 수도 있지만 그러면 팀이 서버와 정리 작업을 추가로 운영해야 합니다. CloudWatch는 로그 그룹 단위 보관과 검색을 제공하며 [수집·저장·검색량에 따라 비용](https://aws.amazon.com/cloudwatch/pricing/)이 발생할 수 있습니다.

[전송기](../deploy/runtime_logs.py)는 API 컨테이너 출력에서 `hearts.run.v1` 형식과 필드별 허용값을 확인합니다. 원문 예외, HTTP 접속 기록, 키 가명, 미등록 필드를 포함한 행은 전송하지 않습니다. 이 범위에 일반 라이브러리 출력이나 개발자 PC의 스케줄러 로그는 포함되지 않습니다. 새 단계를 추가할 때 [허용 목록 검사](../tests/deploy/test_runtime_logs.py)와 [공용 서버의 전송기](development.md#공용-서버의-진단-로그-전송)도 함께 갱신하세요.

## 개발자 진단 로그

**[ToolSpec](tool-framework.md)으로 등록한 도구와 [Gateway](development.md#llm-gateway)로 전송하는 모델 호출은 자동으로 기록됩니다.** 별도 작업이나 도구 내부의 중단 지점을 확인하려면 [`log_phase`](../app/core/usage.py)로 그 구간만 감싸세요. 같은 작업의 시작과 종료를 다시 기록할 필요는 없습니다.

## 기존 코드에 적용된 범위

| 담당 | 이미 기록하는 경로 | 무엇을 확인할 수 있나요? |
| --- | --- | --- |
| Runtime | [실행](../app/runtime/trace.py) · [승인과 질문](../app/runtime/graph.py) | 실행·중단·복원, 모델 판단과 도구 호출, 승인·거절·만료, 추가 질문과 재개 |
| Interaction | [브라우저](../app/runtime/steps.py) · [전화](../app/interaction/phone.py) · [음성](../app/interaction/voice.py) | 계획·행동·검증, 발신 요청, 음성 합성 구간. 발신 요청 완료만으로 통화 성공을 판단할 수 없습니다. |
| Integration | [공공데이터 후보 선택](../app/integration/public_tools.py) · [연결별 수집](../app/proactivity/scheduler.py) | 후보 검색과 실제 도구 실행을 구분합니다. `kr_`로 시작하는 도구는 `public_data`로 묶습니다. |
| Memory | [대화 기억](../app/memory/conversation.py) | 활성 기억 조회와 변경, Gateway의 기억 선택·추출 사용량. 대상이나 기억 본문은 남기지 않습니다. |
| Proactivity | [스케줄러](../app/proactivity/scheduler.py) · [판단](../app/proactivity/watch.py) · [워커](../app/proactivity/worker.py) | 한 회차의 병렬 수집, 분류·그룹화·비교·시각 점검. 한 수집 경로가 실패해도 나머지 진행을 확인할 수 있습니다. 워커는 업무마다 실행을 하나씩 엽니다. |

적용 후 시작한 실행부터 확인할 수 있습니다. 이전 로그를 변환하지 않습니다. 기존 모듈의 진단 로그는 유지합니다. [개인정보 처리 범위와 가명 설정](privacy.md#실행-로그)을 확인하세요.

## 새 단계 연결

일반 함수와 비동기 함수에서 같은 `with` 구문을 씁니다. 별도 인자로 실행 ID나 인증 정보를 전달할 필요가 없습니다.

```python
from app.core.usage import log_phase


async def read_source(read):
    with log_phase("collect"):
        return await read()
```

독립 배치는 가장 바깥에서 한 번만 실행을 엽니다. 이미 실행 중인 경우 현재 사용량과 로그 문맥을 이어받습니다. 안쪽에서 새 `UsageTracker`를 만들면 같은 실행의 합계가 나뉠 수 있습니다.

```python
from app.core.usage import log_phase


async def check_once(read, classify):
    with log_phase("scheduler", background=True) as tracker:
        with log_phase("collect"):
            items = await read()
        with log_phase("mail_classify"):
            await classify(items)
        return tracker.summary()
```

- `log_phase`는 시작과 종료 시각·소요 시간을 기록합니다. 예외나 취소가 블록 밖으로 나가면 실패·취소를 기록하고 호출자에게 그대로 전달합니다. 예외를 처리하는 코드는 블록 바깥에 두세요.
- 병렬 작업은 같은 `run_id` 안에서 각각 다른 `call_id`를 받습니다. 안쪽 단계와 Gateway 전송에는 바로 위 단계의 `call_id`가 `parent_call_id`로 붙습니다. 작업이 끝나면 이전 문맥으로 돌아갑니다.
- 새로운 단계·상태는 [허용 목록](../app/core/logging.py)에 등록하고 [가상 입력으로 검사](../tests/runtime/test_logging.py)하세요. 새 단계, 도구, 모델 역할의 화면 이름은 [기능별 병목](team-metrics.md#새-단계나-도구를-추가할-때)에도 한 줄 더합니다. 등록되지 않은 단계와 필드는 기록이 생략됩니다. 미등록 도구명·모델 ID·오류 코드는 `other`로 남습니다. 문자열 원문이나 예외 객체를 로그에 넘기지 마세요.

## 로컬 확인

Uvicorn과 기본 스케줄러에서는 `uvicorn.error.hearts.events` 로거가 JSON 한 줄씩 출력합니다. 별도 실행 파일은 Python 로깅 핸들러를 설정하고 이 로거의 INFO 수준을 켜세요. 일반 이벤트는 INFO, 실패와 예산 보류·경고는 WARNING입니다.

[일일 예산](development.md#비용-상한)을 설정하면 `budget` 단계에서 정산액이 80%에 도달할 때 `warning`, 100% 이상이 되면 `exhausted`를 기록합니다. 한 번에 소진되면 `exhausted`만 기록합니다. `error_code`는 개인 키에 `key_daily`, 서버에 `daily`, 계정별 정책을 연결한 경우 해당 계정에 `user_daily`를 사용합니다. 추가 전송 차단은 `llm.deferred`입니다. 계정 한도를 확인할 수 없으면 전송을 보류하고 `policy_unavailable`을 기록합니다. 계정 ID와 요금제 조회 오류 원문은 기록하지 않습니다. 호스트 전송기의 허용 목록도 갱신해야 CloudWatch에서 새 경고를 받을 수 있습니다.

다음 명령은 모의 전송과 메모리 저장소를 사용합니다. 모델 키나 공용 서버 접근 없이 실행할 수 있습니다.

```bash
uv run --locked pytest -q -m 'not runtime_db' tests/runtime/test_logging.py --log-cli-level=INFO
```

테스트에서 `run_logs` 픽스처를 쓰면 공통 이벤트만 딕셔너리 목록으로 확인할 수 있습니다. [병렬 수집 예시](../tests/proactivity/test_scheduler.py)와 [공공데이터 조회 예시](../tests/integration/test_public_tools.py)를 참고하세요.

## 실행 흐름 읽기

1. `schema=hearts.run.v1`에서 같은 `run_id`를 찾습니다. `task_id`는 업무, `at`은 UTC 시각, `sequence`는 실행 로그 전용 순번입니다. 공개 SSE 순번은 바뀌지 않습니다.
2. `stage`와 `status`를 순서대로 읽습니다. 예를 들어 `approval.waiting → task.suspended → task.restored → approval.approved → task.resumed → tool.started`는 승인 대기 중 종료한 서버가 복원된 뒤 사용자가 승인한 경우입니다. `clarification`은 추가 질문입니다. 승인된 작업의 결과를 재확인할 때는 `approval.recovering`이 남습니다.
3. 같은 `call_id`로 시작과 종료를 짝짓고 `parent_call_id`로 상위 호출을 찾습니다. 승인 ID는 해당 도구의 상위 ID입니다. 단계형 도구는 `plan`, `action`, `verify`와 단계 번호 `step`을 남깁니다. 다음 동작을 정하는 모델 요청의 상위는 도구가 아니라 그 `plan`입니다. 재관찰은 `tool.reopened`입니다. 브라우저의 구체적인 중단 사유는 같은 상위 ID의 [browser_use 요약](development.md#브라우저-실행과-진단)에서 확인합니다.
4. `duration_ms`와 `error_code`로 지연·실패 지점을 확인합니다. 도구 반환과 외부 반영 여부는 각각 `status`와 `tool_outcome`으로 구분합니다. 실행 중 프로세스가 강제로 종료되면 마지막 저장 이후 순번이 반복될 수 있습니다. 복원마다 새로 발급하는 `segment_id`와 시각을 함께 보세요. 종료 로그가 없으면 결과는 미확인입니다.

[단계별 시간](team-metrics.md)에서 전화 결과(`phone_result_wait`), 기기 응답(`device_response_wait`), 웹 검색·공공데이터·캘린더 API 응답(`search_api_wait`, `public_api_wait`, `calendar_api_wait`), 실행 슬롯 재확보(`slot_reacquire_wait`) 대기를 구분합니다. 같은 `call_id`로 시작과 끝을 연결합니다. 대기 종료는 업무 성공을 보장하지 않습니다. API 대기 진단에는 URL, 검색어, 응답 내용이나 공공데이터 상세 도구명을 넣지 않습니다. 동의한 실행의 `api` 부가 기록은 기존 부모와 범위를 유지합니다. CloudWatch에서 새 단계를 보려면 서버와 별도로 배포하는 `deploy/runtime_logs.py`에도 해당 단계가 허용되어야 합니다.

Android의 `decision_policy=7c`는 배정을 나타냅니다. 같은 실행의 API 진단 로그 `decision_7c.completed`는 조회 요청이나 계획을 실제로 판단한 기록이며 `decision_7c.stopped`는 연속 중복 조회나 단계를 구분할 수 없는 조회를 생략한 기록입니다. 도구 실행 횟수는 `tool` 단계로 확인합니다. 전송기 교체 전에는 새 단계가 CloudWatch에서 빠질 수 있습니다.

`llm` 로그의 `attempt`는 같은 모델 판단 안의 전송 순번입니다. 예를 들어 첫 전송이 일시적인 429로 끝나면 `attempt=1`, `status=throttled`와 `OPENAI_THROTTLED` 또는 `BEDROCK_THROTTLED`가 남습니다. 상위 대화와 기억 판단은 이 요청을 자동으로 다시 보내지 않습니다. OpenAI의 결제 한도는 `OPENAI_QUOTA`로 구분합니다. 두 경우 모두 조각의 임시 사용량이나 0원을 기록하지 않고 토큰과 비용을 미확인으로 둡니다.

503은 `MODEL_UNAVAILABLE`입니다. [메일·예약 알림](development.md#모델-장애-후-메일-처리)과 [브라우저 행동 계획·미리보기](development.md#브라우저-실행과-진단)에서는 같은 판단의 다음 `attempt`가 없습니다. 새 화면에서 계획하면 별도 `call_id`를 씁니다. 제공자의 오류 원문은 저장하지 않습니다.

모바일 탐색의 `task.failed`는 [등록한 종료 주체와 사유](../app/core/logging.py)를 `error_code`로 표시합니다. 예를 들어 `model_handoff`는 모델이 사용자에게 확인을 넘겼다는 뜻입니다. 이 코드만으로 직전 조작의 성공 여부를 판단할 수 없습니다. `device_receipt_unknown`은 기기가 직전 명령의 결과를 미확인으로 보고한 경우이고 `system_time_limit`은 탐색 시간 초과입니다. 등록한 종료 사유가 없으면 기존 [모델 오류 코드](../app/core/throttling.py)를 쓰고 둘 다 없으면 `unknown`을 유지합니다. 새 오류 코드를 허용하는 [호스트 전송기](development.md#공용-서버의-진단-로그-전송)를 API보다 먼저 설치해야 해당 행이 CloudWatch에 전달됩니다.

종료 후 그래프나 종료 표시 삭제에 실패하면 `stage=cleanup`, `status=failed`, `error_code=CLEANUP_FAILED`가 남습니다. 예를 들어 `task.completed → cleanup.failed`는 답변이 완료됐지만 저장소 정리가 남았다는 뜻입니다. 다음 기동 때 종료 표시가 남아 있으면 정리만 다시 시도합니다. 이때도 실패하면 새 `segment_id`로 기록합니다. 종료 표시에는 업무 ID가 없어 재기동 후 정리 로그는 `task_id`에도 `run_id`를 사용합니다. 원래 실행은 `run_id`로 찾으세요.

단계형 도구가 `plan`이나 `action` 도중 제한 시간을 넘기면 `status=failed`, `error_code=TIMEOUT`이 남습니다. 시작 전에 이미 기한이 지났다면 같은 로그를 남기고 해당 동작을 건너뜁니다. 사용자가 취소하면 해당 단계에 `status=cancelled`만 남습니다. 서버 종료로 작업이 중단된 경우에도 단계가 취소될 수 있으므로 같은 실행의 `task.cancelled` 또는 `task.suspended`를 함께 확인하세요.

재시작 때 `checkpoint.stopped`가 보이면 [복원 검사](development.md#실행-상태-저장)에서 제외된 기록입니다. 이때는 저장된 업무 ID를 신뢰할 수 없어 `task_id`에도 저장소의 실행 UUID를 씁니다. 실행 ID 형식까지 잘못된 경우에는 식별자 없는 경고만 남습니다.

## 키별 모델 사용량

Playground와 API에서는 [키별 사용량 조회](developer-api.md#api-키별-모델-사용량)를 사용합니다. 아래 명령은 진단 로그를 분석할 때만 쓰며, 두 집계의 가명은 서로 다릅니다.

```bash
docker compose logs --no-color --no-log-prefix --since 1h api 2>&1 | uv run --locked python -m tools.log_usage
```

- [집계 도구](../tools/log_usage.py)는 입력 구간의 `llm` 이벤트 중 실제 전송(`attempt >= 1`)만 합산합니다. 동일한 실행·호출·시도 번호는 한 번만 셉니다. 상위 `model` 이벤트, 전송 전 보류(`attempt=0`), 정산 보류는 제외합니다. `requests_by_role`과 전체 `requests`에는 재시도가 포함됩니다.
- `HEARTS_LOG_KEY_ID`의 기본값은 `0`입니다. 진단 로그 가명을 켜지 않았거나 키가 없는 요청은 `key_id: null`로 묶입니다. 같은 키의 API와 웹 실행은 같은 가명으로 집계됩니다. 실행 소유권 검사는 기존 인증 경로를 따릅니다.
- 토큰이나 단가가 일부라도 불확실하면 해당 합계는 `null`입니다. `missing_usage`와 `missing_cost`는 미확인 전송 건수입니다. 비용은 Gateway가 계산한 `cost_nano_usd`를 합친 뒤 달러로 환산합니다. 수집되지 않은 로그는 합계에 포함할 수 없습니다. 청구액 대조에는 공급자 내역을 사용하세요.
- [Gateway](development.md#llm-gateway) 전송만 비용에 포함합니다. 임베딩, 전화, 음성 합성, 외부 도구 비용은 포함하지 않습니다.
