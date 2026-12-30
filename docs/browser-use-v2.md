# Browser Use: 공개 웹에서 선택한 링크를 다시 확인하기

[공통 판정 기준](agent-use-validation.md)을 서버의 Chromium 워커에 적용합니다. 서버와 클라이언트 모두 `feature/browser-use-v2`에서 작업합니다. 출발점은 서버 `7788a6c7`, 클라이언트 `99c5416`입니다. 아래 절차는 실제 모델로 검증한 결과가 아닙니다.

## 첫 실험

1. [기존 Chromium 검증 절차](development.md#공개-검색-양식과-로컬-검증)를 먼저 확인합니다. 서버에서 워커와 API의 연결, `HEARTS_BROWSER` 설정, `browser_use` 제공 여부, [브라우저 모델 설정](development.md#브라우저-모델-전환)을 구분합니다. 휴대폰 시험 서버가 켜졌다고 워커나 모델까지 준비된 것은 아닙니다.
2. 로그인 없이 열리는 공개 HTTPS 문서에서 링크 후보가 여럿인 시작 페이지와 예상 목적지를 미리 고릅니다. 예: “https://playwright.dev/python/ 에서 브라우저 설치 명령을 설명하는 문서를 찾아 열어 줘.” 시작 페이지에 답이 이미 있거나 규칙이 바로 링크를 고르면 내부 모델 판단을 확인할 다른 사례를 씁니다. 로그인, 다운로드, 양식 제출은 하지 않습니다.
3. PC에서 워커 검증과 합성 사례 재현을 먼저 진행할 수 있습니다. 최종 확인은 사용자가 휴대폰에서 같은 요청을 보내고, 표시된 진행 상황과 답을 서버의 동일 실행에 대조합니다. 휴대폰의 브라우저나 쇼핑 WebView를 조작하는 실험이 아닙니다.
4. 워커가 새로 읽은 페이지 제목과 본문에 설치 명령이 있는지, 어떤 근거가 다음 판단 또는 상위 모델의 답변에 전달됐는지 확인합니다. 미리보기 이미지, 링크 클릭 성공, 채팅 `completed` 중 어느 하나만으로는 판정하지 않습니다.

## 누가 결정했는가

| 확인 지점 | 구분할 근거 |
| --- | --- |
| 상위 모델 | `POST /api/runs`의 요청에서 `browser_use(target)`를 실제로 골랐는지 확인합니다. `web_search`나 텍스트 답변은 다른 경로입니다. |
| [BrowserDriver](../app/interaction/computer_use/driver.py) | 첫 주소 열기, 명시된 링크나 필터 선택, 대기·복구처럼 규칙이 정한 행동은 내부 모델의 선택으로 세지 않습니다. |
| [내부 모델](../app/interaction/computer_use/agent.py) | `browser_plan` 호출 직전 목표, 방문 기록, 페이지 문구, 링크와 조작 후보의 인덱스를 확인합니다. 실제 `NextStep` 또는 `NextPlan`과 이후 검사를 구분합니다. 계획 하나에 여러 행동이 들어갈 수 있습니다. |
| [워커](../app/interaction/computer_use/worker.py)와 [검증](../app/interaction/computer_use/verification.py) | 각 행동 전후의 페이지와 실행 결과를 짝지어 봅니다. 화면이 달라져 남은 계획을 폐기했는지, 다시 판단했는지, 근거를 반환하고 종료했는지 구분합니다. |
| 클라이언트 | Android `HeartsApi.kt`와 iOS `BrowserPreview.swift`의 미리보기는 사용자에게 보여 주는 화면입니다. 모델이 받은 후보 목록의 증거는 서버에서 확인합니다. |

## 가장 작은 재현

[공개 검색 테스트](../tests/interaction/computer_use/test_public_search.py)의 `test_run_uses_separate_planner_and_verifies_delayed_results`를 사용합니다. 실제 Chromium에서 합성 페이지의 가격이 늦게 갱신될 때 이전 가격이 아닌 새 결과가 전달되는지 확인합니다. 상위 모델과 내부 모델은 모두 대역입니다. 규칙이 선택한 경우와 모델 대역이 선택한 경우의 기록을 비교할 수 있습니다.

링크 선택 오류라면 합성 페이지에서 후보 위치를 바꾸거나 목표 링크를 제거합니다. 재관찰 오류라면 갱신 전후의 페이지와 대기 조건부터 재현합니다. [기존 공개 사이트 점검](browser-widgets.md)은 실제 사이트에 대한 접근 기록이지 실제 모델의 판단 정확도는 아닙니다.
