# 공개 브라우저 조작과 국내 사이트 재시험

## 실사이트에서 확인한 변화

2026-12-23 한국 시간에 [첫 점검](browser-guides.md#국내-공개-화면-확인-기록)과 같은 15개 서비스에 로컬 Chromium으로 접속했다. 매번 비로그인 세션을 열고 공개 HTTPS 프록시와 GET·HEAD 제한을 적용했다. 검색어, 탭 전환, 날짜 선택은 모두 `browser_use` → 소켓 → `worker.operate` 경로로 보냈다. 테스트용 모델은 매 화면에서 정해 둔 이름의 항목을 한 개 찾을 때만 해당 인덱스를 반환했다. 실제 Bedrock의 판단 정확도나 AWS IP에서의 접근 가능성은 측정하지 않았다.

| 서비스 | 첫 점검 | 새 워커에서 확인한 범위 |
| --- | --- | --- |
| [네이버](https://www.naver.com/) | 검색 결과에서 공식 페이지 이동 | 홈 검색창에 국립중앙박물관 입력 → 검색 → 공식 홈페이지가 새 탭에서 열림. 홈페이지에서 검색 안내가 빠짐 |
| [디시인사이드](https://www.dcinside.com/) | 결과 주소부터 워커 실행 | 홈 입력창에 기차 입력 → 통합검색 → 게시물 탭 이동. 최신순·정확도순 문구 확인 |
| [네이버 지도](https://map.naver.com/) | 검색 제목은 변경됐지만 목록 프레임에서 접근 제한 | 서울역 카페 검색 → `pcmap.place.naver.com/restaurant/list`에서 영업 관련 문구가 있는 목록을 별도 출처로 읽음. 길찾기에서 출발·도착·대중교통 확인. 실제 경로와 개별 가게의 운영 여부는 미확인 |
| [SRT](https://etk.srail.kr/main.do) | 달력 창 열기까지 직접 확인 | 수서 → 부산 선택 → 달력 팝업 → 2026-12-25 선택 → 원래 페이지에서 두 역과 날짜 재확인. POST 제출 전 중단. `partial / conditions_only` |
| [카카오맵](https://map.kakao.com/) | 검색 결과 없음 표시 | 길찾기에서 출발·도착·경유지 확인. 장소 검색은 입력과 Enter 이후 POST가 차단돼 `unsupported_request`로 종료. 실제 장소 수 미확인 |
| [코레일](https://www.korail.com/) | 해당 스케줄에 열차가 없다고 표시 | 워커가 열차조회를 선택한 뒤 목록 화면에서 POST가 차단돼 `unsupported_request`로 종료. 시간표·매진 여부 미확인 |
| [배달의민족](https://www.baemin.com/) | 앱 소개와 다운로드 안내 | 공개 소개 페이지 확인. 앱 전환·메뉴 조회·주문은 실행하지 않음 |
| [네이버쇼핑](https://shopping.naver.com/ns/home) | HTTP 200 오류 화면 | 검색과 쇼핑 홈 양쪽에서 점검 화면으로 이동해 `site_unavailable`로 종료 |
| [쿠팡](https://www.coupang.com/) | 403 | 403으로 중단 |
| [다나와](https://www.danawa.com/) | 403 | 403으로 중단 |
| [NOL](https://nol.yanolja.com/) | 403 | 403으로 중단 |
| [여기어때](https://www.yeogi.com/) | 403 | 403으로 중단 |
| [캐치테이블](https://app.catchtable.co.kr/) | 403 | 국내·글로벌 페이지 모두 403으로 중단 |
| [에브리타임](https://everytime.kr/) | 403 | 403으로 중단 |
| [블라인드](https://www.teamblind.com/kr/) | 403 | 403으로 중단 |

접근 결과는 환경과 시점에 따라 달라질 수 있다. 특히 네이버 지도는 첫 점검과 이번에 서버가 보낸 문서가 달랐다. 권한 제한이나 인증 절차를 우회하지 않았다.

## 코드와 적용 범위

외부 도구는 기존 `browser_use(target)` 하나다. [내부 모델](../app/interaction/computer_use/agent.py)은 매번 최신 화면의 링크 또는 조작 후보에서 인덱스를 고른다. [명령 검사](../app/interaction/computer_use/actions.py)와 [워커](../app/interaction/computer_use/worker.py)가 모두 현재 동작과 인덱스를 검사한다. 워커만 실제 요소를 가지고 있다.

| 동작 | 구현과 확인 기준 |
| --- | --- |
| 프레임 | [observation.py](../app/interaction/computer_use/observation.py)가 화면에 보이는 중첩 프레임의 문서와 링크를 각각 읽는다. 외부 도메인의 프레임은 출처를 분리하며 입력 권한은 주지 않는다. 상위 화면·프레임·요소가 달라지면 기존 명령을 거부한다. |
| 동적 입력과 목록 | [interactions.py](../app/interaction/computer_use/interactions.py)가 포커스와 최종 입력값을 확인한다. 연결된 검색 목록 안으로 포커스가 옮겨가면 그 검색칸만 허용한다. [widgets.js](../app/interaction/computer_use/widgets.js)가 확인한 `aria-controls`와 `listbox`·`option` 관계를 바탕으로 `view`와 `pick`을 노출한다. |
| 긴 페이지 | `find`는 Ctrl+F처럼 화면에 보이는 문서 전체에서 단어를 찾아 그 위치로 옮긴다. 같은 단어를 다시 찾으면 다음 일치로 가고 끝에서 처음으로 돌아온다. 숨은 글, 입력값, 프레임 안은 찾지 않으며 없으면 `found: false`로 알리고 화면을 그대로 둔다. 단어는 사이트로 보내지 않고 로그에도 남기지 않는다. `scroll`은 본문 4,800자와 링크 32개 한도에 걸려 빠진 첫 항목부터 이어 읽는다. 공개 조회에서는 보이는 선택 상자의 현재 값만 `[선택: 2026]`처럼 본문의 제자리에 넣는다. 나머지 선택지는 넣지 않는다. 비밀번호·이메일·전화번호 칸이 있는 양식, 개인정보를 묻는 이름의 상자, 로그인한 계정 화면에서는 현재 값도 넣지 않는다. 공통 도우미는 [reading.js](../app/interaction/computer_use/reading.js)에 있다. |
| 검색 실행 | 사이트를 가리지 않고 [공개 검색창](#일반-사이트의-검색창)에 입력하고 버튼(`click`)이나 Enter(`enter`)로 조회한다. 실제로 나가는 GET 요청을 다시 확인한다. 네이버 홈·네이버 지도·구글 지도·디시인사이드에서는 `fill` 후 `enter`가 확인된 입력값으로 고정 공개 검색 경로를 연다. 구글 지도는 구글 웹 검색과 호스트가 같아 `/maps` 경로에서만 적용한다. 카카오맵에서는 실제 Enter를 보낸다. |
| 날짜 | 브라우저 기본 날짜·시각·월·주·현지 일시 입력은 형식과 유효 범위, 변경 후의 값을 확인한다. 별도 달력은 연결된 그리드에서 연월일을 구별할 수 있는 셀과 SRT의 날짜 버튼을 지원한다. 사용자가 날짜를 지정해야 한다. |
| 탭·팝업 | 새 탭 링크는 검증된 공개 주소를 새 페이지에서 열고 `back`으로 부모 탭에 돌아간다. 사이트가 직접 여는 팝업은 SRT 달력만 허용한다. 클릭 응답 전에 창이 닫혀도 부모 페이지에서 선택한 날짜가 확인돼야 성공한다. |
| 제한과 근거 | 미확정 입력과 오래된 결과를 근거에서 빼고 결과 영역의 갱신을 확인한다. SRT는 조회 조건과 좌석 결과를 구분한다. 네이버 지도의 접근 제한 문구와 식별 정보가 있는 화면은 결과로 전달하지 않는다. |

## 일반 사이트의 검색창

검색창인지는 [snapshot.js](../app/interaction/computer_use/snapshot.js)가 화면 구조로 정한다. `type=search`, `role=searchbox`·`combobox`, 검색 영역 안의 입력칸, 이름·라벨·안내 문구에 검색이나 search가 있는 입력칸만 해당한다. 로그인, 비밀번호, 이메일, 전화번호, 주소, 쿠폰, 주문번호, 생년월일을 묻는 칸과 그런 칸이 있는 양식, POST 양식은 제외한다. 숨은 입력이나 모르는 필드는 사이트가 정한 값 그대로 둔다.

요청은 [worker.py](../app/interaction/computer_use/worker.py)의 `_approved`와 [interactions.py](../app/interaction/computer_use/interactions.py)의 `SearchFields`가 검사한다. 같은 사이트인지는 Chromium의 공개 접미사 목록으로 [판정](../app/interaction/computer_use/sites.py)한다. `www.example.co.kr`과 `search.example.co.kr`은 같고 `a.co.kr`과 `b.co.kr`은 다르다.

| 검색창 | 결과가 확인되기 전에 통과하는 요청 |
| --- | --- |
| 양식에 주소가 있음 | 그 주소로 가는 GET. 검색어 한 번과 양식의 원래 값. 다른 검색어가 함께 들어 있으면 보내지 않는다. 지금 페이지 주소에 있는 검색어는 결과 내 재검색이므로 예외다. 제출할 때 사이트가 붙인 필드는 3개까지 |
| 양식이나 주소가 없음 | 전송한 뒤에 같은 사이트로 가는 GET 이동과 `fetch`·`xhr`. 검색어 한 번과 다른 필드 3개까지 |
| 공통 | 같은 사이트의 스크립트와 스타일. 주소에 검색어나 그 앞 두 글자가 없을 때만 |

추가 필드는 값이 64자 이하이고 검색어의 앞부분이나 `cart`, `confirm`, `delete` 같은 동작 단어가 없어야 한다. 새 결과 문서가 열리거나 결과가 확인되면 이 제한이 풀리고 다른 페이지처럼 불러온다. 남은 위험은 두 가지다. 사이트는 자기 검색 주소에 자기 매개변수를 붙일 수 있다. 주소가 정해지지 않은 검색창에서는 Hearts가 일반 검색 매개변수와 이례적인 매개변수를 구분할 수 없다.

## 이식 출처와 테스트

- [browser-use 1.0.12의 ax.py](https://github.com/browser-use/browser-use/blob/68dd14f0b5203a086dac0f50acee6b3322e4bd7f/browser_use/ax.py)는 프레임 수집, 클릭 전 대상 확인, 기본 날짜 입력의 setter와 이벤트, 포커스 전환과 입력 확인에 참고했다. [MIT 라이선스](../app/interaction/computer_use/LICENSE.browser-use)
- [browser-harness 0.1.16의 helpers.py](https://github.com/browser-use/browser-harness/blob/7e378be413d4d16eefd72b7592453b8d5cafea17/src/browser_harness/helpers.py)와 [목록 조작 안내](https://github.com/browser-use/browser-harness/blob/7e378be413d4d16eefd72b7592453b8d5cafea17/interaction-skills/dropdowns.md)를 바탕으로 프레임·탭 선택과 입력 동작을 Playwright에 맞췄다. [MIT 라이선스](../app/interaction/computer_use/guides/LICENSE.browser-use)
- 기존 Chromium 프로세스와 Playwright 핸들을 활용한다. 외부 데몬과 클라우드 계정은 추가하지 않았다. 모델에 임의의 자바스크립트, 선택자, 네트워크 요청을 실행할 권한은 주지 않는다.

[로컬 테스트](../tests/interaction/computer_use/test_widgets.py)는 네트워크를 모의 응답으로 대체한다. 일반 사이트의 검색은 [별도 테스트](../tests/interaction/computer_use/test_site_search.py)에 있다. 실제 Chromium에서 프레임 재생성, 다른 도메인 링크, 탭 복귀, 연결된 자동완성 창, 잘못된 포커스, 날짜 교체, 비활성 날짜, 팝업 종료 시점을 확인한다.

```bash
HEARTS_CHROMIUM_TESTS=1 uv run --locked --extra browser pytest -q tests/interaction/computer_use
```
