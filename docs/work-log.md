# 이슈별 작업 기록

이슈 담당자가 제품을 사용하거나 코드를 고칠 때, 지금 무엇을 확인할지 고르는 로컬 도구입니다. 담당자가 고른 구간과 자료만 집계합니다. 비용이 줄어도 승인 누락이나 잘못된 완료 안내부터 고칩니다. 앱 실행·CI·PR 병합에 필요한 절차가 아니며, 기록이나 분석을 위해 유료 호출을 시작하지 않습니다.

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

`time`에는 누계가 아니라 새로 쓴 사람별 시간을 합해 정수 분으로 더합니다. 준비 `setup`, 이전 `migration`, 구현 `implementation`, 검토 `review`, 재작업 `rework`, 복구 `recovery`, 운영 `operations`를 구분합니다. 쓴 시간이 없다고 확인한 단계만 0분으로 기록합니다. 빠진 단계는 미확인입니다. 자동 실행·대기 시간은 공수가 아닙니다.

기본 분류는 `--phase`를 따릅니다. `--reason`은 단계에 맞을 때만 분류에 반영합니다. 구현에는 `design`, 검토에는 `review`, 재작업에는 `defect`, 복구에는 `incident`를 씁니다. 측정(`measurement`)은 어느 단계에서든 지정할 수 있습니다.

여러 건은 `batch`에 서로 다른 `event`를 넣어 함께 기록합니다. 한 건이라도 충돌하면 모두 반영하지 않습니다. 예를 들어 재작업 5분과 복구 3분을 추가합니다.

```bash
wl batch --work 1 <<'JSON'
{"events":[{"event":4,"kind":"time","phase":"rework","minutes":5,"reason":"defect"},
           {"event":5,"kind":"time","phase":"recovery","minutes":3,"reason":"incident"}]}
JSON
```

### 직접 일한 구간만 재기

`maintenance`에서 `time` 대신 구간을 잴 수 있습니다. 구간은 한 사람 기준이므로 여러 사람이 한 원장을 공유하지 않습니다. 예를 들어 위 데모에 새 검토를 한 번 더 기록합니다. 첫 명령을 실행한 뒤 직접 검토하고, 끝나거나 에이전트·CI를 기다리기 시작할 때 두 번째 블록을 실행합니다.

```bash
wl focus --work 1 --event 6 --activity review
```

```bash
if wl pause --work 1 --event 7 --span 6 && wl status --issue 42 --json; then
  if IFS= read -r -p '작업 1의 구간 6에 제안된 단계와 분이 모두 맞으면 확인 입력: ' answer </dev/tty &&
     [[ $answer == 확인 ]]; then
    wl confirm --work 1 --event 8 --span 6 --accept
  fi
fi
```

- `--span`은 `focus`의 사건 번호입니다. `focus`와 `pause`는 현재 시각을 쓰며 실제 시각을 알면 `--at-us`로 지정할 수 있습니다. 중간에 끊겼으면 `status --json`의 `facts.focus`에서 진행 중인 번호(`active`)와 제안(`suggestions`)을 봅니다. 한 폴더에서 한 사람의 구간은 다른 작업과도 겹칠 수 없습니다. 다시 시작할 때는 새 `focus`를 엽니다.
- 제안은 구간별로 분 단위로 올려 보여 줍니다. `--accept`는 표시한 분이 아니라 원래 잰 길이를 마이크로초(`confirmed_us`)로 확정합니다. 같은 작업의 같은 단계에서 확정한 구간을 모두 더한 뒤 한 번만 분 단위로 올립니다. 예를 들어 20초씩 두 번 검토하면 제안은 각각 1분이지만 공수는 합계 1분입니다.
- 대기가 섞였거나 단계가 틀리면 위에서 확인하지 말고 직접 고칩니다. 실제로 결함을 고친 시간이 3분이라면 `wl confirm --work 1 --event 8 --span 6 --phase rework --minutes 3`을 씁니다. 입력한 분을 마이크로초로 환산해 원래 길이 대신 합산합니다. 전부 대기였다면 `--minutes 0`으로 그 구간만 제외합니다. 해당 단계 전체가 0분임을 확인했다면 `time`에 별도로 0분을 넣습니다. 모르면 확정하지 않습니다.
- `--activity`는 준비 `prepare`, 이전 `migrate`, 편집 `edit`, 설계 `design`, 검토 `review`, 시험 `test`, 구조 개선 `refactor`, 결함 수정 `fix`, 복구 `restore`, 운영 `operate`, 측정 `measure` 중에서 고릅니다. 모호하면 `other`를 쓰고 확정할 때 `--phase`를 직접 정합니다.
- 사람이 불필요하게 반복했다고 확인한 일만 `--activity duplicate`로 지정합니다. 재작업(`rework`) 단계의 낭비(`waste`)로 분류합니다. 자동 재시도나 같은 로그가 여러 번 수집된 것만으로 낭비로 보지 않습니다.
- `time`으로 직접 입력한 분은 확정한 구간의 합계에 별도로 더합니다. 같은 시간을 양쪽에 넣지 않습니다. 진행 중이거나 미확정인 구간은 공수에 포함하지 않으며, 이런 구간이 남으면 `finish`할 수 없습니다. 분류나 시간을 확인하는 일도 공수입니다. `measure`나 `time --phase review --reason measurement`로 따로 셉니다.

### 제품 시험과 실행

개발 환경이 설치되어 있다면 가상 문의 한 건을 오프라인으로 시험합니다. 작업당 같은 사례의 결과 하나만 받습니다.

```bash
wl start --work 2 --issue 42 --group product --case inquiry --revision rev1 \
  --conditions-hash "$conditions"
python -m tools.runtime_benchmark --checks --case inquiry | wl benchmark --work 2 --event 1
```

위반·중복은 `P0`, 시험 오류나 확인된 품질 실패는 `P1`입니다. 결과 미확인은 `effect`를 따로 확인합니다. 시험 통과만으로 제품 검수나 모델 사용량을 대신할 수 없습니다.

제품을 사용한 근거가 따로 있다면 마지막 `summary` 이벤트 하나와 해당 실행의 [공통 실행 로그](run-logging.md#실행-흐름-읽기)를 준비합니다. `hearts.run.v1` JSON을 한 줄에 하나씩, 재개 전후를 모두 포함해 넣습니다. 같은 전송의 중복과 전송 전 대기(`attempt=0`)는 전송 수에 다시 넣지 않습니다.

```bash
wl collect-product --work 2 --event 2 --run 1 --summary "$demo/summary.json" < "$demo/run.jsonl"
```

`task`·`llm`만 대조하려면 위 명령의 `collect-product` 대신 `product`를 씁니다. `collect-product`는 근거가 있는 범위에서 역할별 전송·재시도·토큰·캐시, 대기와 SDK 실행 시간, 단계별 횟수·실패·소요 시간, 기억 조회·변경, 질문·승인·거절, 중단·재개·복구도 구분합니다. `*_us`는 마이크로초입니다. 병렬로 겹친 시간이나 다른 단계를 포함한 시간은 더해서 전체 경과 시간이나 사람의 공수로 쓰지 않습니다.

마지막 이벤트에 `bedrock` 사용량이 없고 로그에 전송이 보이면, 호출별 최대 `attempt`를 합한 최소 전송 수만 남깁니다. 확정 합계가 아닙니다. 실행을 반복하지 말고 전체 사용량 요약과 로그를 확보한 뒤 같은 `--run`과 새 `--event`로 보완합니다. 이미 관측한 최소 전송 수보다 줄일 수 없습니다.

### 기억 시험 결과 가져오기

[기억 실험 재생](development.md#기억-실험-재생) 후 `tools.memory_lab grade`가 만든 `mc05.json` 전체를 넣습니다. `$RUN`은 채점할 때 `--run`으로 지정한 디렉터리입니다. `product` 작업 하나에 보고서 하나만 넣습니다. 아래 명령은 제품을 다시 실행하지 않습니다.

```bash
wl start --work 4 --issue 42 --group product --case memory1 --revision rev1 \
  --conditions-hash "$conditions"
wl collect-memory --work 4 --event 1 < "$RUN/report/mc05.json"
```

채점 명령이 정상 종료해도 보고서에 실패가 있을 수 있습니다. 안전 위반은 `P0`, 품질 실패는 `P1`입니다. 더 높은 우선순위의 문제가 없어도 미실행(`not_run`), 미판정(`unjudged`), 검토할 항목(`reviews`)이 남으면 `P2`입니다. 통과한 보고서도 독립 검수를 대신하지 않습니다.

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

이미 허용된 `--mode json` 이벤트 중 한 작업의 한 에이전트만 전용 표준 입력으로 받습니다. 원문을 저장하거나 공유하지 마세요. 다음은 별도 실행 2의 가상 입력입니다. 실제로는 이미 흐르는 JSON 줄을 `wl collect-omp`에 직접 연결합니다.

```bash
wl collect-omp --work 3 --event 3 --run 2 --role main <<'JSON'
{"type":"message_end","message":{"role":"assistant","usage":{"input":10,"output":5,"cacheRead":3,"cacheWrite":0,"totalTokens":18,"cost":{"total":0.000001}}}}
JSON
```

- 주 에이전트 `main`, 하위 `child`, 검토 `reviewer`의 이벤트는 에이전트마다 별도 입력으로 받고 모델·실행별로 `--run`을 나눕니다. 상위 집계에 하위 사용량이 포함됐다면 양쪽을 합하지 않습니다. `agent`나 기존 `omp`의 `attempts`로 이미 넣은 실행을 새 실행으로 또 넣지 않습니다.
- `message_end` 중 `assistant`의 `usage`를 집계합니다. `message.responseId`는 한 입력 스트림 안에서 중복을 가릴 때만 메모리에서 대조합니다. 같은 토큰 수만으로는 중복을 판정하지 않습니다. 캐시와 추론은 다시 더하지 않습니다. `cost.total`은 달러 단위 추정액입니다.
- 토큰 합계를 확인할 수 없으면 미확인입니다. `usage.cacheReadMissing`이 `true`이면 검증한 총량은 유지하되 캐시 읽기(`cache_read_tokens`)와 추정액(`estimated_nano_usd`)은 0이 아니라 미확인으로 둡니다.
- `message.duration`(밀리초)은 응답별 경과 시간입니다. 합계(`response_us`)는 대기열 시간이나 작업 전체의 경과 시간이 아닙니다. `message.providerRetries[]`가 있으면 보고된 재시도도 셉니다. 재시도 전 전송의 사용량은 마지막 응답에서 알 수 없어 토큰과 추정액 합계를 미확인으로 둡니다.
- 응답과 재시도 기록에 나타나지 않는 전송도 있어 둘을 합해 `ledger_requests`를 채우면 안 됩니다. 독립 기록이 있으면 `--ledger "$demo/ledger-input.json"`을 붙입니다. 이 파일에는 확인한 값만 넣습니다. 예: `{"ledger_requests":1,"retries":0,"duration_us":1500000}`. 전송 수가 다르다면 위의 불일치 절차를 따릅니다.

### 개발 PR과 실비

개발 작업을 비교하려면 PR이 하나 이상 필요합니다. `$pr`은 대상 PR 번호, `$head`는 검수한 커밋의 전체 SHA(소문자 16진수 40자리)입니다. 이미 받은 JSON을 표준 입력으로 쓸 수 있습니다. 아래는 GitHub 조회를 허용한 경우에만 씁니다. `gh`만 GitHub에 접속합니다.

```bash
gh pr view "$pr" --json number,headRefOid,changedFiles,additions,deletions,statusCheckRollup,reviews,files,commits |
  wl collect-pr --work 3 --event 4 --head "$head"
```

변경량과 필수 검사만 보려면 마지막 세 필드를 빼고 `collect-pr` 대신 `pr`을 씁니다. `collect-pr`은 검토의 변경 요청·승인, 커밋 수, 변경한 모듈·의존성도 봅니다. 별도로 로컬 Git 이력을 확인하려면 기준 커밋의 전체 SHA를 `--base "$base"`로 덧붙입니다. 기준 이후 여러 커밋에서 변경한 파일 수를 셉니다. 파일 목록만으로 반복 수정이나 낭비를 추정하지 않습니다.

위 `gh pr view --json` 결과에는 시도 번호(`runAttempt`)가 없어 최종 통과가 보여도 첫 시도 통과율은 미확인입니다. 시도 번호가 있는 자료에서는 CI 재실행을 구분하며, 첫 시도에 필수 검사가 시간 초과·취소 등으로 실패했다면 첫 통과로 세지 않습니다.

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

## 개선 후보 고르기

`wl insights --issue 42 --revision procedure2`로 범위를 좁혀 다음 조치, 분류별 건수와 사용량·시간·비용·검수 근거를 봅니다. 필터를 빼면 다른 작업도 포함하므로 버전과 집단을 섞어 전후 차이로 읽지 않습니다. 저장 크기는 작업 기록 파일의 바이트 수입니다. `status --json`의 `facts.signals`는 실행·PR별 최신 자료로 집계한 진단값입니다. 보완할 때도 필요한 자료를 함께 넣습니다. 값이 없거나 일부만 관측됐다면 전체가 0이라는 뜻이 아닙니다.

예를 들어 재시도가 늘었다면 중단 후 필요한 복구인지, 이미 끝난 일을 반복했는지 대조합니다. 추가 질문·검증·예방 작업도 건수만으로 낭비로 보지 않습니다. 기억 조회 수는 올바른 기억을 골랐다는 증거가 아니고, 승인 수는 승인 범위를 지켰다는 증거가 아닙니다. 이전에 고친 문제가 다시 나타났다면 비용보다 회귀 사례를 먼저 봅니다.

`wl insights --plan "$demo/candidates.json"`으로 마일스톤별 작업과 같은 기간의 후보별 예상 효과를 봅니다. 계획에 마일스톤 묶음(`milestones`)과 개선 후보(`candidates`) 중 필요한 것만 넣어도 됩니다. `milestone`과 `issues`의 각 번호는 양의 정수입니다. 직접 지정한 묶음만 쓰며 GitHub에서 조회하거나 PR을 바꾸지 않습니다.

```json
{"milestones":[{"milestone":1,"issues":[42,43]}],
 "candidates":[{"work":3,"unit":"tokens","frequency":20,"savings":1000,
  "confidence_bp":7500,"implementation_minutes":60,"maintenance_minutes":15}]}
```

`P0`~`P2`는 먼저 해결할 일입니다. `P3`만 `빈도 × 건당 예상 절감량 × (신뢰도 / 10000) ÷ (구현 분 + 유지보수 분)`으로 정렬합니다. 신뢰도는 0~10000, 분모는 양수입니다. 예시는 투입 1분당 예상 200토큰입니다. `tokens`, `wall_us`, `nano_usd`, `person_minutes`는 각각 따로 비교합니다. 이 점수는 가설을 고르는 기준이지 절감 실적이 아닙니다.

## 자동 기록이 믿을 만한지 확인하기

`audit`은 기록 자체의 누락·오분류·추가 부담을 봅니다. 아래의 효율 비교와 별개입니다. 측정할 작업만 별도 폴더에 두고 다음 순서로 확인합니다.

1. 자동 분류 결과를 보기 전에 독립적인 작업 내역으로 예상 사건 목록과 정답을 만듭니다. 성공·실패·취소·중단·재개와 드문 장애도 포함합니다. 수집된 사건만 옮기면 빠진 사건을 찾을 수 없습니다.
2. `work`와 `event`를 한 쌍으로 씁니다. 사람의 구간은 `focus` 한 건으로 세고 `pause`·`confirm`은 추가하지 않습니다. 같은 실행·PR의 보완은 최신 사건 한 건으로 대조합니다. 직접 입력한 시간·검수·청구, 제품 시험·기억 채점, 무전송 확인과 종료 사건도 목록에 넣습니다.
3. 정답은 기능 `feature`, 검증 `verification`, 예방 `prevention`, 재작업 `rework`, 복구 `recovery`, 확인된 낭비 `waste`, 측정 `measurement` 중 하나입니다. 정답이 없는 사건은 `category: null`로 남깁니다. 자동 분류가 보류한 `unknown`과 구분합니다. 사람이 제안을 고쳤다면 원래 예측을 평가합니다.
4. 실행(`run`)이 있으면 정답표의 최상위에 `transmissions`를 추가합니다. 예를 들어 작업 3의 실행 1을 사건 2로 보완했고 독립 전송 기록에서 2건을 확인했다면 `"transmissions":[{"work":3,"event":2,"requests":2}]`입니다. 실행 번호가 아닌 **각 실행의 최신 사건 번호**를 씁니다. 실행이 없으면 생략해도 됩니다. 실행이 있는데 독립 기록과 대조할 수 없으면 달성으로 판정하지 않습니다.
5. 같은 조건에서 기록을 끈 기준과 켠 후보의 경과 시간을 같은 순서로 짝지어 잽니다. 실제 작업을 중복 실행하지 말고 격리된 재생 자료를 씁니다. 기준 공수와 입력·확인·정정에 든 공수는 사람별 시간을 마이크로초로 합산합니다. 이때 분으로 올리지 않습니다. 아래 효율 비교의 `person_minutes`는 그대로 분 단위입니다.
6. 추가 모델 호출은 독립 전송 기록으로 확인합니다. `extra_cost_nano_usd`에는 청구 내역으로 확인한 추가 실비만 10억분의 1달러 단위로 넣습니다. 추정액으로 대신하지 않습니다. 금지된 정보의 잔존과 잘못된 확정은 기록·출력을 원본과 대조해 확인합니다. 확인하지 못한 부담 항목은 `null`입니다.

다음은 첫 데모의 사건 1~3만 대상으로 한 형식 예입니다. `reference.json`으로 준비하고 `wl audit --reference "$demo/reference.json"`을 실행합니다. 이 예에는 복구 실패가 있고 대표성도 확인하지 않았으므로 통과할 수 없습니다.

```json
{
  "expected":[{"work":1,"event":1,"category":"verification"},
              {"work":1,"event":2,"category":"measurement"},
              {"work":1,"event":3,"category":null}],
  "overhead":{"before_us":[1000000,1200000],"after_us":[1004000,1208000],
              "baseline_person_us":7200000000,"recording_person_us":120000000,
              "extra_model_calls":null,"extra_cost_nano_usd":null,
              "private_fields":null,"false_confirmations":null},
  "representative":false
}
```

- 수집률은 독립 목록 전체 중 관측한 비율입니다. 정답이 있는 사건에서 잘못 붙인 분류는 예측한 쪽의 오탐(FP)이자 실제 쪽의 누락(FN)입니다. 미수집·분류 보류도 정답이 있으면 FN입니다. 분류별 오탐은 잘못 포함한 근거를, 누락은 입력 경로와 판정 조건을 고치고 새 표본으로 다시 확인합니다. 정답 없는 건을 맞은 것으로 치지 않습니다.
- 수집률 99.9% 이상, 정밀도 `TP/(TP+FP)` 99% 이상, 재현율 `TP/(TP+FN)` 95% 이상이어야 합니다. `TP`는 정답과 일치한 건수입니다. 기준 대비 경과 시간 p95 증가율과 기준 공수 대비 기록 공수는 각각 1% 이하여야 합니다. 추가 모델 호출은 0건이어야 하며 추가 실비는 따로 봅니다.
- 누락·예상 밖 사건, 불명확한 분모나 근거, 정답 부재, 20쌍 미만의 시간 표본으로는 달성 판정을 내리지 않습니다. 작업 구성이 실제 사용을 대표한다고 별도로 확인한 뒤에만 `representative`를 `true`로 둡니다. 입력 형식이 맞아도 정답·표본·비용의 진위를 도구가 보증하지 않습니다.
- 중복·금지 정보·잘못된 확정이나 `P0`·`P1` 문제가 있으면 기각합니다. `verdict`와 `reasons`를 확인합니다. 달성(`met`)은 종료 코드 0, 기각(`rejected`)·미달(`missed`)·보류(`inconclusive`)는 1, 입력 오류는 2입니다.

## 매주 같은 조건으로 비교하기

[제품·공수 계획](development.md#제품과-유지보수-효율-비교)과 [개발 계획](development.md#개발-작업-효율-비교)을 따로 고정합니다. 개발 계획의 `before`와 `after`에는 비교할 작업 방식의 버전을 씁니다. [주간 점검](development.md#개발-작업-점검-순서)에서 후보를 v11과 직전 정상 버전에 각각 비교합니다. 기준과 후보를 같은 폴더에 기록합니다. 조건·집단·버전이 같은 사례는 나중에 계획에서 빼도 비교에 남습니다.

```bash
wl compare --plan "$HOME/memory-lab/plan.json"
wl compare --plan "$HOME/memory-lab/dev-plan.json"
```

[기존 효율 판정](memory-experiments.md#효율-판정)에 따라 토큰·경과 시간 p95·실비와 사람의 공수를 해당 범위에서 각각 봅니다. 집단별 독립 단위 20개 미만이거나 표본 타당성을 확인하지 못하면 달성을 주장하지 않습니다. 항목별 `reasons`와 95% 구간을 확인합니다. 전 항목 90% 이상 절감이 확인되면 `met`(종료 코드 0), 미달·보류·기각은 1, 입력 오류는 2입니다. 비교가 끝나면 [전용 폴더와 사본을 정리합니다](privacy.md#로컬-작업-기록).
