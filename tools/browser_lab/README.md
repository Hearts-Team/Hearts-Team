# 사이트 안내를 실제 Chromium 워커에서 비교하기

새 안내를 등록하기 전에, 안내가 없어도 되는 일인지와 안내가 결과를 바꾸는지 확인합니다. 공개 HTTPS 읽기만 시험합니다. 로그인, 구매, 접근 제한 우회는 하지 않습니다.

## 준비

서버 루트의 `.env`에 `OPENAI_API_KEY`를 넣고 Chromium을 설치합니다. `look`과 `table`에는 키가 필요 없습니다.

```bash
uv sync --locked --extra browser
uv run --locked --extra browser playwright install chromium --only-shell
lab="uv run --locked --extra browser --env-file .env python -m tools.browser_lab"
```

`run`은 상위 모델과 `browser_plan`에 GPT-6.1 Terra를 쓰고 페이지 본문을 OpenAI로 보냅니다. 요금이 듭니다. 이번 기록에서는 실행 한 번에 약 US$0.014였습니다. 웹 검색은 목록에만 두고 전송하지 않습니다.

## 순서

1. **워커가 읽는 화면을 봅니다.** 모델 없이 실제 워커를 씁니다. `label`은 링크나 입력칸 이름의 일부입니다.

   ```bash
   $lab look https://www.koreabaseball.com/ --do '{"action":"follow","label":"기록・순위"}' --frames /tmp/frames
   ```

2. **문항과 근거를 정합니다.** [cases.json](cases.json)에 요청(`request`), 최종 답의 정규식(`answer`), 워커가 읽은 본문의 정규식(`evidence`), 확인한 날짜와 값(`checked`)을 적습니다. 주소까지 맞아야 할 때만 `url`을 씁니다. 안내가 틀리게 작용할 반대 문항도 넣습니다.
3. **안내 없이 먼저 실행합니다.** 출력된 `localhost` 주소에서 같은 워커의 화면을 봅니다.

   ```bash
   $lab run kbo_2022_second kbo_2026_final --arm none --arm both --reps 6 --tag before
   ```

   `none`은 안내 없음, `skill`은 업무 Skill만, `guide`는 사이트 안내만, `both`는 현재 등록된 둘 다입니다.
4. **첫 실패를 분류합니다.** 결과의 `evidence`는 근거가 `worker`(화면), `planner`(내부 모델 입력), `outer`(상위 모델 입력) 중 어디까지 남았는지 보여 줍니다. [원인 분류표](../../docs/agent-use-validation.md#실패했다면-무엇이-부족한가)와 `artifacts/browser-lab/<tag>/`의 실행 기록을 대조합니다. 도구나 관찰 문제면 안내를 쓰지 말고 그 코드를 고칩니다.
5. **후보를 비교합니다.** [등록 형식](../../docs/browser-guides.md#검증과-추가-방법)의 TSV에 후보를 쓰고 `--arm 파일.tsv`로 넣습니다. 제품 코드는 바뀌지 않습니다. 업무 Skill의 문구를 시험할 때는 기존 `id`를 쓰고 `scopes`와 `terms`에 `-`를 넣습니다. 채택할 조건과 버릴 조건은 실행 전에 적습니다.
6. **새 문항으로 다시 확인합니다.** 후보를 쓸 때 보지 않은 문항에서도 나아지고 반대 문항이 나빠지지 않을 때만 [korea.tsv](../../app/interaction/computer_use/guides/korea.tsv)에 등록합니다. 등록한 상태로 한 번 더 잽니다.

채점 기준을 고쳤으면 모델을 다시 부르지 않고 저장한 실행을 모두 같은 기준으로 다시 채점합니다.

```bash
$lab table artifacts/browser-lab/before/results.jsonl --regrade tools/browser_lab/cases.json
```

## 결과를 읽을 때

- 정규식은 맞는 답을 놓칠 수 있습니다. 미달성과 `*`가 붙은 성공은 답을 직접 읽습니다.
- `navigation_timeout`, 접근 제한, 모델 한도는 판정 불가입니다. 한도에 걸리면 `OPENAI_QUOTA`로 표시합니다.
- 가격과 순위는 바뀝니다. 다른 날에는 `look`으로 `checked`의 값부터 다시 확인합니다.
- `artifacts/`에는 공개 페이지 본문과 모델 입력이 남습니다. 커밋하지 않습니다. 개인정보가 든 요청을 넣지 말고, 다 보았으면 폴더를 지웁니다.

[records.tsv](records.tsv)는 원문을 뺀 실행별 기록입니다. 도구를 처음 시험한 6회와 정답을 정하지 않고 실패만 찾은 40회는 뺐습니다. `held`로 시작하는 문항은 다음 측정에도 쓰려고 내용을 싣지 않았습니다. 시험한 후보 문구는 [candidates](candidates/)에 있습니다. 판정과 해석은 [Browser Use 기록](../../docs/browser-use-v2.md#안내가-결과를-바꾸는지-비교한-기록)에 있습니다.
