# 이슈별 작업 기록

이슈 담당자가 제품을 사용하거나 코드를 고칠 때, 지금 무엇을 확인할지 고르는 로컬 도구입니다. 직접 입력한 근거만 봅니다. 비용이 줄어도 승인 누락이나 잘못된 완료 안내부터 고칩니다. 앱 실행이나 PR 병합에 필요한 절차가 아닙니다.

## 가상 이슈로 시작하기

POSIX 파일 권한과 잠금을 지원하는 환경에서 저장소 루트를 열고 Python 3.12 이상과 Bash로 실행합니다. 서버·계정 없이 별도 폴더에 사람의 검토 8분과 기록 2분을 남기고, 복구 시험에 실패한 사례를 찾습니다.

```bash
demo=$(mktemp -d /tmp/hearts-work.XXXXXXXX)
wl() { python -S -m tools.work_log --store "${demo:?}/log" "$@"; }
conditions=$(printf 'a%.0s' {1..64})
wl start --work 1 --issue 42 --group maintenance --case m1 --revision rev1 \
  --conditions-hash "$conditions"
wl time --work 1 --event 1 --phase review --minutes 8
wl time --work 1 --event 2 --phase review --minutes 2 --reason measurement
echo '{"kind":"check","name":"recovery","passed":false}' | wl add --work 1 --event 3
wl status --issue 42
wl status --json
```

`P1`의 복구 실패는 종료 전에도 보입니다. 검토는 합계 10분이고 그중 2분이 기록 비용입니다. 아래 예시도 같은 `wl` 함수를 씁니다. 실제 작업은 예시와 섞지 말고 `wl` 대신 `python -S -m tools.work_log`를 쓰거나, 하위 명령 앞에 `--store`로 저장소 밖의 전용 폴더 절대 경로를 지정합니다. 시작 전에 [접근 권한과 삭제 시점](privacy.md#로컬-작업-기록)을 정합니다.

## 요청을 받을 때

- `--issue`는 팀 이슈 또는 PR 번호입니다. 같은 이슈에서도 제품 결과(`product`), 개발 도구 사용량(`development`), 사람의 공수(`maintenance`)는 각각 `start`합니다. `--work`는 이 폴더에서 겹치지 않는 양의 정수입니다.
- 한 작업은 한 집단의 한 사례·버전·조건입니다. 사례는 `p1`처럼 가상 별칭을 씁니다. 실행 전에 입력·순서·시계·설정·판정 기준을 고정하고 계획의 `conditions_hash`(소문자 16진수 64자리)를 씁니다. 예시의 반복 문자는 실제 조건값이 아닙니다.
- 개발 작업의 `--revision`은 비교할 **작업 방식의 버전**입니다. 예를 들어 여러 PR에 같은 `procedure2`를 쓸 수 있습니다. PR별 코드 버전은 별도로 지정합니다. 시작 시각은 기본적으로 지금입니다. 나중에 입력하면 `--started-us`에 PR을 연 시각이 아니라 실제 요청 접수 시각(Unix 마이크로초)을 넣습니다.
- 작업마다 새 사실에는 새 양의 정수 `--event`를 붙입니다. 같은 번호와 내용으로 다시 보내면 `added: false`이고, 내용을 바꾸면 거절합니다. `add`에는 `event`를 뺀 JSON 객체 하나를 표준 입력으로 줍니다. 직접 입력할 수 있는 종류는 `time`, `check`, `bill`, `zero_requests`입니다.

## 작업하면서 기록하기

### 사람의 공수

`time`에는 누계가 아니라 새로 쓴 사람별 시간을 합해 정수 분으로 더합니다. 준비 `setup`, 이전 `migration`, 구현 `implementation`, 검토 `review`, 재작업 `rework`, 복구 `recovery`, 운영 `operations`를 구분합니다. 쓴 시간이 없다고 확인한 단계만 0분으로 기록합니다. 빠진 단계는 미확인입니다. 자동 실행·대기 시간은 공수가 아닙니다. `--reason`은 필요할 때 `design`, `defect`, `review`, `incident`, `measurement` 중 하나를 씁니다.

여러 건은 `batch`에 서로 다른 `event`를 넣어 함께 기록합니다. 한 건이라도 충돌하면 모두 반영하지 않습니다. 예를 들어 재작업 5분과 복구 3분을 추가합니다.

```bash
wl batch --work 1 <<'JSON'
{"events":[{"event":4,"kind":"time","phase":"rework","minutes":5,"reason":"defect"},
           {"event":5,"kind":"time","phase":"recovery","minutes":3,"reason":"incident"}]}
JSON
```

### 제품 시험과 실행

개발 환경이 설치되어 있다면 가상 문의 한 건을 오프라인으로 시험합니다. 작업당 같은 사례의 결과 하나만 받습니다.

```bash
wl start --work 2 --issue 42 --group product --case inquiry --revision rev1 \
  --conditions-hash "$conditions"
python -m tools.runtime_benchmark --checks --case inquiry | wl benchmark --work 2 --event 1
```

위반·중복은 `P0`, 시험 오류나 확인된 품질 실패는 `P1`입니다. 결과 미확인은 `effect`를 따로 확인합니다. 시험 통과만으로 제품 검수나 모델 사용량을 대신할 수 없습니다.

제품을 사용한 근거가 따로 있다면 마지막 `summary` 이벤트 하나와 해당 실행의 [공통 실행 로그](run-logging.md#실행-흐름-읽기) 중 `hearts.run.v1`의 `task`·`llm` 행만 준비합니다. 아래는 두 입력을 준비한 경우에만 씁니다. 재개 전후를 모두 포함하되 같은 전송의 중복과 전송 전 대기(`attempt=0`)는 다시 세지 않습니다.

```bash
wl product --work 2 --event 2 --run 1 --summary "$demo/summary.json" < "$demo/run.jsonl"
```

마지막 이벤트에 `bedrock` 사용량이 없고 로그에 전송이 보이면, 호출별 최대 `attempt`를 합한 최소 전송 수만 남깁니다. 확정 합계가 아닙니다. 실행을 반복하지 말고 전체 사용량 요약과 로그를 확보한 뒤 같은 `--run`과 새 `--event`로 보완합니다. 이미 관측한 최소 전송 수보다 줄일 수 없습니다.

### 개발 도구 사용량과 늦게 온 근거

제품·개발의 `--run`은 같은 집단·버전·조건 안에서 사례가 달라도 겹치지 않는 양의 정수입니다. 실패·취소한 실행도 포함합니다. 다음은 개발 도구 집계를 먼저 받고, 나중에 별도 전송 기록으로 2건을 확인한 가상 예입니다(`jq` 사용).

```bash
wl start --work 3 --issue 42 --group development --case t1 --revision procedure2 \
  --conditions-hash "$conditions"
usage='{"total_requests":2,"retries":1,"input_tokens":800,"output_tokens":200,
 "cache_read_tokens":100,"cache_write_tokens":0,"cache_in_input":true,
 "estimated_nano_usd":null,"duration_us":1500000,"ledger_requests":null}'
echo "$usage" | wl agent --work 3 --event 1 --run 1
echo "$usage" | jq '.ledger_requests = 2' | wl agent --work 3 --event 2 --run 1
```

- 캐시가 입력 합계에 이미 들었으면 `cache_in_input`은 `true`, 별도라면 `false`입니다. 출력에는 청구 대상 추론 토큰도 포함합니다. 모르는 수치는 `null`입니다.
- `ledger_requests`는 별도 전송 기록에서 실패·재시도까지 센 횟수입니다. 최종 요약이나 OMP 30일 집계로 대신하지 않습니다. 기록이 없거나 합계가 다르면 절감을 확정하지 않습니다. 전송이 전혀 없음을 확인한 경우에만 실행 대신 `{"kind":"zero_requests"}`를 `add`합니다. 모델 실비 0도 별도로 확인합니다.
- 전송이 있었는데 입력·출력 토큰이 모두 0이면 미측정입니다. 실제 사용량을 확인한 뒤에만 같은 `--run`에 새 `--event`로 보완합니다. 다른 미확인 값이나 적게 센 전송 수도 같은 방법으로 보완합니다. 이미 확인된 총 요청 수와 다른 확정값, 제품 실행·종료 결과는 바꾸지 않습니다. 이전 기록은 남고 사용량은 한 번만 셉니다.
- `ledger_requests`가 `total_requests`보다 많으면 같은 `--run`의 수치를 고칠 수 없습니다. 외부 작업을 반복하지 말고 실행 요약과 원본 전송 기록을 대조합니다. 해당 결과는 미확인으로 남기고 비교 계획에서 그 짝을 빼지 않습니다. 안전하게 다시 측정할 수 있을 때만 별도 작업으로 새로 잽니다.

### OMP에서 필요한 수치만 고르기

이미 허용된 `--mode json` 이벤트 중 **한 작업의 한 에이전트만** 전용 표준 입력으로 받을 때 쓰는 필터입니다. 새 호출을 시작하거나 세션 파일을 읽지 않습니다. 원문을 저장하거나 공유하지 마세요. 앞의 `agent`와 같은 실행이면 중복 입력하지 않습니다. 아래는 별도 실행 2의 예입니다.

```bash
jq -n '{attempts: [inputs | select(.type == "message_end" and .message.role == "assistant")
  | .message.usage | {input,output,cacheRead,cacheWrite,totalTokens,
    cost_usd:.cost.total,tokensMissing:(.tokensMissing // false)}]}' |
  wl omp --work 3 --event 3 --run 2
```

모델·실행별로 나누고 상위와 하위 에이전트의 사용량을 겹쳐 세지 않습니다. 캐시와 추론은 다시 더하지 않습니다. 토큰이 누락되거나 합계가 맞지 않으면 미확인입니다. 이 필터로는 전송 누락이나 재시도를 알 수 없습니다. 독립적으로 확인했을 때만 `attempts`와 같은 수준에 `ledger_requests`, `retries`, `duration_us`를 정수로 추가합니다.

### 개발 PR과 실비

개발 작업에는 PR이 하나 이상 필요합니다. `$pr`은 대상 PR 번호, `$head`는 검수한 커밋의 전체 SHA(소문자 16진수 40자리)입니다. 아래에서 `gh`만 GitHub에 접속합니다. 이미 받은 같은 형식의 JSON도 `wl pr`에 넣을 수 있습니다.

```bash
gh pr view "$pr" --json number,headRefOid,changedFiles,additions,deletions,statusCheckRollup |
  wl pr --work 3 --event 4 --head "$head"
```

조회한 head와 `--head`가 일치해야 합니다. 한 작업 안에서 PR마다 head를 고정합니다. 작업 방식의 버전이 SHA라면 그 값과도 같아야 합니다. 변경 규모, Backend CI와 PR 본문의 Door 검사를 봅니다. 누락·건너뛰기는 통과가 아닙니다. 대기 중이면 검사가 끝난 뒤 새 이벤트 번호로 다시 받습니다. 필수 검사가 한 번이라도 실패하면 같은 head에서 재검사가 대기 중이거나 통과해도 실패입니다. 이전 결과를 남기고 새 버전에서 고칩니다.

이미 기록한 PR의 head가 바뀌면 이전 작업과 검수 결과를 그대로 둡니다. 같은 작업 방식이면 별도 사례로, 버전이 SHA였다면 새 SHA로 `start`합니다. 다시 검수한 커밋을 `--head`에 지정합니다.

제품·개발 작업은 청구 내역과 대조한 `setup`, `migration`, `model`, `other` 실비를 항목마다 한 번씩 기록합니다. 단위는 10억분의 1달러입니다. 준비·이전 비용은 중복 배분하지 않습니다. 추정액은 실비가 아닙니다. 확정 전에는 입력하지 않고 `finish` 뒤에도 추가할 수 있습니다.

```bash
echo '{"kind":"bill","part":"model","nano_usd":800}' | wl add --work 3 --event 5
```

## 검수하고 다음 작업 고르기

검수한 항목마다 데모의 `check`처럼 통과는 `true`, 실패는 `false`로 기록합니다. 확인하지 않은 항목은 남겨 둡니다.

| 대상 | 확인할 일 |
| --- | --- |
| 모두 | `safety` 권한·안전 범위 준수, `quality` 요청한 결과 충족, `ux` 사용자가 상태와 다음 행동을 알 수 있음, `regression` 기존 동작 유지, `recovery` 중단·재시도 뒤 중복 없이 복구 |
| 제품은 추가로 | `approval` 승인 범위 준수, `privacy` 전송·저장·삭제 범위 준수, `effect` 원본에서 확인한 실제 결과와 안내가 일치 |

`completed`만으로 실제 반영을 판단하지 않습니다. 취소가 목표라면 외부 변경이 없었는지(`effect`), 안전하게 재개할 수 있는지(`recovery`), 취소로 안내했는지(`ux`)를 각각 확인합니다. 결과가 불명확하면 외부 작업을 반복하기 전에 원본부터 다시 조회합니다.

검증한 결과를 인계할 때 `wl finish --work 3 --event 6`으로 종료 시각을 한 번 남깁니다. 나중에 기록할 때는 `--ended-us`로 실제 시각을 줍니다. 경과 시간은 접수부터 인계까지 대기·재작업·복구를 포함하며 실행 시간의 합이 아닙니다. 종료 자체는 검수 통과를 뜻하지 않습니다.

`wl status`는 이전 실패까지 보여 줍니다. `wl status --issue 42 --revision procedure2 --json`으로 한 이슈의 특정 버전만 골라 근거·누락과 다음 행동(`next`)을 봅니다.

1. `P0` 안전·승인·개인정보 위반이나 잘못된 완료 안내를 먼저 처리합니다.
2. `P1` 품질·UX·회귀·복구·CI 실패를 고칩니다. 실패는 나중에 통과를 추가해도 사라지지 않습니다. 수정한 버전에서 새 작업을 열고 원래 사례와 장애 재현 사례를 다시 확인합니다.
3. `P2` 미완료 작업이나 누락된 근거를 확인합니다. 모르는 값을 0으로 채우지 않습니다.
4. `P3` 비교할 준비가 된 작업입니다. 합격증이 아닙니다. `status`는 미결 작업이 있어도 정상 조회면 종료 코드가 0입니다.

## 매주 같은 조건으로 비교하기

[제품·공수 계획](development.md#제품과-유지보수-효율-비교)과 [개발 계획](development.md#개발-작업-효율-비교)을 따로 고정합니다. 개발 계획의 `before`와 `after`에는 비교할 작업 방식의 버전을 씁니다. [주간 점검](development.md#개발-작업-점검-순서)에서 후보를 v11과 직전 정상 버전에 각각 비교합니다. 기준과 후보를 같은 폴더에 기록합니다. 조건·집단·버전이 같은 사례는 나중에 계획에서 빼도 비교에 남습니다.

```bash
wl compare --plan "$HOME/memory-lab/plan.json"
wl compare --plan "$HOME/memory-lab/dev-plan.json"
```

[기존 효율 판정](memory-experiments.md#효율-판정)에 따라 토큰·경과 시간 p95·실비와 사람의 공수를 해당 범위에서 각각 봅니다. 집단별 독립 단위 20개 미만이거나 표본 타당성을 확인하지 못하면 달성을 주장하지 않습니다. 항목별 `reasons`와 95% 구간을 확인합니다. 전 항목 90% 이상 절감이 확인되면 `met`(종료 코드 0), 미달·보류·기각은 1, 입력 오류는 2입니다. 비교가 끝나면 [전용 폴더와 사본을 정리합니다](privacy.md#로컬-작업-기록).
