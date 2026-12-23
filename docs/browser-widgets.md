# 공개 브라우저 조작과 국내 사이트 재시험

## SRT 조회용 POST

2026-12-23에 비로그인 Chromium으로 [SRT](https://etk.srail.kr/main.do)에서 수서 → 부산, 2026-12-25를 선택했다. 기존 `browser_use`에서 실제 ‘조회’ 버튼을 눌렀고 POST 한 건이 전송됐다. HTTP 200 응답 본문은 일시적 접속 제한 안내였다. 이 시점에 실사이트 시험을 중단했다. **시간표와 잔여석은 확인하지 못했다.** 정상 시간표의 추출과 이 안내문의 `site_blocked` 판정은 [모의 응답을 쓴 Chromium 테스트](../tests/interaction/computer_use/test_timetable.py)로 확인했다. 모델은 아래와 같은 테스트 대역을 사용했다.

- 일반 요청은 GET·HEAD만 허용한다. POST 예외는 로그인 정보가 없는 SRT 공개 홈의 열차 조회에 한정한다. 코레일의 로그인 확인과 용도가 불분명한 요청, 카카오맵의 접속 확인은 계속 차단한다.
- [API](../app/interaction/computer_use/actions.py)가 사용자 요청에 적힌 사이트, 역 순서, 날짜와 조회 의도를 검사한다. 워커가 두 역을 직접 선택하고 달력 팝업에서 고른 날짜를 부모 페이지에서 재확인해야 `lookup`이 열린다. 모델은 현재 버튼 번호만 지정할 수 있다.
- [양식 검사](../app/interaction/computer_use/srt_form.js)는 페이지와 분리된 실행 환경에서 클릭 전과 전송 시점의 시간표 양식, 역 코드, 날짜, 시간과 성인 1명 조건을 확인한다. 사이트가 일회용 주소와 본문으로 바꾸면 그 내용을 해석하지 않고 해당 클릭에서 관찰한 주소·바이트와 실제 요청이 일치하는지 검사한다. 이 경우 조회 용도 확인은 원본 양식과 SRT의 자체 변환에 의존한다.
- [워커](../app/interaction/computer_use/timetable.py)는 해당 세션의 최상위 문서 요청 한 건만 전송한다. 다른 호스트, 프레임, 재시도, 리다이렉트, 첨부 파일은 거부한다. 결과가 확인되면 공식 입력 화면 주소와 선택한 날짜·구간의 출발 및 도착 시각만 전달하고 종료한다. 일회용 주소, 전송 본문, 후속 버튼과 응답 화면 캡처는 전달하지 않는다.

## POST 예외 적용 전 실사이트 확인 기록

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
| 검색 실행 | 승인된 조회 양식은 동일 호스트의 GET 요청과 입력값을 다시 확인한다. 네이버 홈·네이버 지도·디시인사이드에서는 `fill` 후 `enter`가 확인된 입력값으로 고정 공개 검색 경로를 연다. 카카오맵에서는 실제 Enter를 보낸다. |
| 날짜 | 브라우저 기본 날짜·시각·월·주·현지 일시 입력은 형식과 유효 범위, 변경 후의 값을 확인한다. 별도 달력은 연결된 그리드에서 연월일을 구별할 수 있는 셀과 SRT의 날짜 버튼을 지원한다. 사용자가 날짜를 지정해야 한다. |
| 탭·팝업 | 새 탭 링크는 검증된 공개 주소를 새 페이지에서 열고 `back`으로 부모 탭에 돌아간다. 사이트가 직접 여는 팝업은 SRT 달력만 허용한다. 클릭 응답 전에 창이 닫혀도 부모 페이지에서 선택한 날짜가 확인돼야 성공한다. |
| 제한과 근거 | 미확정 입력과 오래된 결과를 근거에서 빼고 결과 영역의 갱신을 확인한다. SRT는 조회 조건과 좌석 결과를 구분한다. 네이버 지도의 접근 제한 문구와 식별 정보가 있는 화면은 결과로 전달하지 않는다. |

## 이식 출처와 테스트

- [browser-use 1.0.12의 ax.py](https://github.com/browser-use/browser-use/blob/68dd14f0b5203a086dac0f50acee6b3322e4bd7f/browser_use/ax.py)는 프레임 수집, 클릭 전 대상 확인, 기본 날짜 입력의 setter와 이벤트, 포커스 전환과 입력 확인에 참고했다. [MIT 라이선스](../app/interaction/computer_use/LICENSE.browser-use)
- [browser-harness 0.1.16의 helpers.py](https://github.com/browser-use/browser-harness/blob/7e378be413d4d16eefd72b7592453b8d5cafea17/src/browser_harness/helpers.py)와 [목록 조작 안내](https://github.com/browser-use/browser-harness/blob/7e378be413d4d16eefd72b7592453b8d5cafea17/interaction-skills/dropdowns.md)를 바탕으로 프레임·탭 선택과 입력 동작을 Playwright에 맞췄다. [MIT 라이선스](../app/interaction/computer_use/guides/LICENSE.browser-use)
- 기존 Chromium 프로세스와 Playwright 핸들을 활용한다. 외부 데몬과 클라우드 계정은 추가하지 않았다. 모델에 임의의 자바스크립트, 선택자, 네트워크 요청을 실행할 권한은 주지 않는다.

[로컬 테스트](../tests/interaction/computer_use/test_widgets.py)는 네트워크를 모의 응답으로 대체한다. 실제 Chromium에서 프레임 재생성, 다른 도메인 링크, 탭 복귀, 연결된 자동완성 창, 잘못된 포커스, 날짜 교체, 비활성 날짜, 팝업 종료 시점을 확인한다.

```bash
HEARTS_CHROMIUM_TESTS=1 uv run --locked --extra browser pytest -q tests/interaction/computer_use
```
