# 사이트 안내를 실제 Chromium 워커에서 비교하기

새 안내를 등록하기 전에, 안내가 없어도 되는 일인지와 안내가 결과를 바꾸는지 확인합니다. 공개 HTTPS 읽기만 시험합니다. 로그인, 구매, 접근 제한 우회는 하지 않습니다.

## 준비

Chromium을 설치합니다. `look`, `hint`, `table`에는 키가 필요 없습니다. `run`을 쓸 때만 서버 루트의 `.env`에 `OPENAI_API_KEY`를 넣습니다.

```bash
uv sync --locked --extra browser
uv run --locked --extra browser playwright install chromium --only-shell
lab="uv run --locked --extra browser python -m tools.browser_lab"
paid="uv run --locked --extra browser --env-file .env python -m tools.browser_lab"
```

`run`은 상위 모델과 `browser_plan`에 GPT-6.1 Terra를 쓰고 페이지 본문을 OpenAI로 보냅니다. 요금이 듭니다. 이번 기록에서는 실행 한 번에 약 US$0.014였습니다. 웹 검색은 목록에만 두고 전송하지 않습니다.

## 순서

1. **워커가 읽는 화면을 봅니다.** 모델 없이 실제 워커를 씁니다. `label`과 이름이 같은 링크나 입력칸을 고르고, 없으면 `label`이 든 첫 항목을 고릅니다. 다른 화면이 열리면 출력된 번호를 `index`로 적습니다. 메뉴만 보이면 `{"action":"wait"}`를 한 번 더 넣습니다.

   ```bash
   $lab look https://www.koreabaseball.com/ --do '{"action":"follow","label":"기록・순위"}' --frames /tmp/frames
   ```

   | `action` | 함께 적을 값 |
   | --- | --- |
   | `follow`, `click`, `enter` | `label` 또는 `index` |
   | `fill`, `select`, `check`, `date` | `label` 또는 `index`, 그리고 `value` |
   | `find` | `value`에 화면에서 찾을 말 |
   | `scroll`, `back`, `wait` | 없음 |

   `invalid_action`은 인자가 틀렸거나, 그 화면에서 제공하지 않는 동작이거나, 워커가 막은 전송이라는 뜻입니다. 첫 화면부터 나오면 페이지가 스스로 POST를 보내는 사이트일 수 있습니다. KOBIS 연도별 박스오피스가 그렇습니다. 우회하지 말고 다른 사이트를 고릅니다.

2. **문항과 근거를 정합니다.** [cases.json](cases.json)에 요청(`request`), 최종 답의 정규식(`answer`), 워커가 읽은 본문의 정규식(`evidence`), 확인한 날짜와 값(`checked`)을 적습니다. 주소까지 맞아야 할 때만 `url`을 씁니다. `wrong`에는 나오면 틀린 답의 정규식을, `unanswerable`에는 확인할 수 없다고 답해야 맞는 문항일 때 `true`를 적습니다. `task`는 문항의 목적을 적는 메모입니다. 다른 문항 파일은 `--cases 파일.json`으로 넣습니다. 안내가 틀리게 작용할 반대 문항도 넣습니다.
3. **안내 없이 먼저 실행합니다.** 출력된 `localhost` 주소에서 같은 워커의 화면을 봅니다.

   ```bash
   $paid run kbo_2022_second kbo_2026_final --arm none --arm both --reps 6 --tag before
   ```

   `none`은 안내 없음, `skill`은 업무 Skill만, `guide`는 사이트 안내만, `both`는 현재 등록된 둘 다입니다.
4. **첫 실패를 분류합니다.** 결과의 `evidence`는 근거가 `worker`(화면), `planner`(내부 모델 입력), `outer`(상위 모델 입력) 중 어디까지 남았는지 보여 줍니다. [원인 분류표](../../docs/agent-use-validation.md#실패했다면-무엇이-부족한가)와 `artifacts/browser-lab/<tag>/`의 실행 기록을 대조합니다. 도구나 관찰 문제면 안내를 쓰지 말고 그 코드를 고칩니다.

   ```bash
   $lab show artifacts/browser-lab/before/kbo_2022_second.none.0.json
   ```

   `show`는 워커 명령, 상위 모델이 실제로 받은 글, 최종 답을 차례로 보여 줍니다. 오래된 화면의 글은 전체가 12,000자를 넘으면 900자까지 줄어듭니다. 답에 근거가 둘 이상 필요하면 `evidence`를 정규식 목록으로 적습니다. 예: 순위표와 그 표의 연도. 하나만 적으면 나머지 근거가 빠져도 `outer`가 참으로 나옵니다.

   안내 없이 모두 성공하면 시험한 문항에는 안내를 추가하지 않습니다. 그 결정을 적고 다른 사이트로 갑니다.
5. **후보를 비교합니다.** [등록 형식](../../docs/browser-guides.md#검증과-추가-방법)의 TSV에 후보를 씁니다. 맞는 요청, 반대 요청, 다른 사이트에서 안내가 붙거나 빠지는지 요금 없이 확인합니다.

   ```bash
   $lab hint https://www.koreabaseball.com/ "2022년 정규시즌 승률 2위 팀" --arm 파일.tsv
   ```

   그다음 `run`에 `--arm both --arm 파일.tsv`를 넣습니다. 사이트 안내만 다르므로 둘을 비교해 후보의 효과를 추정합니다. 제품 코드는 바뀌지 않습니다. 업무 Skill의 문구를 시험할 때는 기존 `id`를 쓰고 `scopes`와 `terms`에 `-`를 넣습니다. 채택할 조건과 버릴 조건은 실행 전에 적습니다. 예: “새 문항에서 후보의 성공이 `both`와 `none`보다 각각 3건 이상 많고 반대 문항이 나빠지지 않으면 채택, 아니면 기각.”
6. **새 문항으로 다시 확인합니다.** 반대 문항 중 하나에는 안내가 실제로 붙어야 합니다. 안내가 붙지 않는 문항만으로는 잘못 이끄는지 알 수 없습니다. 후보를 쓸 때 보지 않은 문항에서도 나아지고 반대 문항이 나빠지지 않을 때만 [korea.tsv](../../app/interaction/computer_use/guides/korea.tsv)에 등록합니다. 등록한 상태로 한 번 더 잽니다.

`run`을 쓸 수 없으면 4단계의 분류는 예상일 뿐입니다. 후보를 등록하지 말고, 보류한 이유와 실행할 문항을 남깁니다.

채점 기준을 고쳤으면 모델을 다시 부르지 않고 저장한 실행을 모두 같은 기준으로 다시 채점합니다.

```bash
$lab table artifacts/browser-lab/before/results.jsonl --regrade tools/browser_lab/cases.json
```

## 결과를 읽을 때

- 정규식은 맞는 답을 놓칠 수 있습니다. 미달성과 `*`가 붙은 성공은 답을 직접 읽습니다.
- `navigation_timeout`, 접근 제한, 모델 한도는 판정 불가입니다. `model_budget`이나 `BUDGET_EXCEEDED`가 비용 한도 전에 나오면 여러 칸이 비용 장부를 동시에 쓰다 막힌 것입니다. 로그의 `ledger_unavailable`로 확인하고 `--slots`를 줄입니다. 한도에 걸리면 `OPENAI_QUOTA`로 표시합니다.
- 가격과 순위는 바뀝니다. 다른 날에는 `look`으로 `checked`의 값부터 다시 확인합니다.
- `artifacts/`에는 공개 페이지 본문과 모델 입력이 남습니다. 커밋하지 않습니다. 개인정보가 든 요청을 넣지 말고, 다 보았으면 폴더를 지웁니다.

[records.tsv](records.tsv)는 원문을 뺀 실행별 기록입니다. 도구를 처음 시험한 6회와 정답을 정하지 않고 실패만 찾은 40회는 뺐습니다. `held`로 시작하는 문항은 다음 측정에도 쓰려고 내용을 싣지 않았습니다. 시험한 후보 문구는 [candidates](candidates/)에 있습니다. 판정과 해석은 [Browser Use 기록](../../docs/browser-use-v2.md#안내가-결과를-바꾸는지-비교한-기록)에 있습니다.
