# 사이트별 브라우저 안내

“네이버에서 국립중앙박물관 공식 홈페이지 찾아줘”를 실행하면 검색 화면에서만 네이버 안내가 붙는다. 박물관 홈페이지로 넘어가면 네이버 안내가 사라진다.

## 동작

1. 기존 `browser_use(target)`가 공개 HTTPS 주소를 열거나 네이버에서 검색한다. 도착하기 전에 안내가 주소나 검색어를 생성하는 일은 없다.
2. 다음 행동을 모델이 판단해야 할 때 [Planner.choose](../app/interaction/computer_use/agent.py)가 [검색 함수](../app/interaction/computer_use/guides/__init__.py)를 호출한다. 공개 링크를 코드로 바로 따라가거나 마지막 페이지에서 끝나면 이 과정을 생략한다.
3. 실제 도착한 호스트와 등록한 경로가 일치하는 후보만 남긴다. 예를 들어 `www.google.com/maps`와 `www.google.com/travel/flights`는 별개다. 사용자 요청에서 URL을 제외한 뒤 한국어는 띄어쓰기를 합쳐 비교하고 영문은 단어로 비교한다. 페이지 본문·링크 문구는 검색 조건에 들어가지 않는다.
4. 경로가 더 구체적인 후보, 일치한 키워드가 더 많은 후보 순으로 고른다. 동점이나 미등록 작업에는 기존 방식으로 탐색한다. `*`는 해당 범위의 기본 안내다.
5. 범용 조작 지시 뒤에 사용자 요청으로 고른 [업무별 Skill](agent-use-validation.md#판단에-필요한-지식) `task_skill`과 현재 페이지의 플레이북 `site_guide`를 각각 최대 한 건 넣는다. 둘 다 `id`와 `hint`만 보낸다. 사이트가 바뀌면 업무는 유지하되 이전 사이트 안내는 버린다. 허용 동작과 입력값은 기존 코드가 검사하며, 상위 모델에는 실제 페이지 관찰과 중단 사유만 돌아간다.

안내 전체는 앱에 포함된 작은 로컬 색인으로 한 번 읽는다. 매 단계 원문 다운로드, 임베딩, 별도 모델 호출이 없다. 내부 모델 호출 시 선택된 안내만큼 입력 토큰은 늘어난다. 사용자가 지시하지 않은 로그인, 제출, 결제 권한을 부여하지 않는다. 기존 [공개 검색 양식 조건](development.md#공개-검색-양식과-로컬-검증)이 그대로 적용된다.

## 해외 원문과 실행용 안내

[브라우저 하네스](https://github.com/browser-use/browser-harness/tree/7e378be413d4d16eefd72b7592453b8d5cafea17/agent-workspace/domain-skills)의 210개와 [UI 하네스](https://github.com/browser-use/ui-harness/tree/fcb0b1820c876b264834bea36d5fb8b81c240ece/agent-workspace/domain-skills)의 181개를 상대 경로로 묶었다. 같은 경로 125개 중 93개는 내용이 같고 32개는 달랐다. 경로 266개와 원문 298개가 남았다. 같은 사이트에 여러 작업이 있고, 다른 문서로 연결하는 짧은 안내도 있다.

- [해외 실행용 안내](../app/interaction/computer_use/guides/overseas.tsv)는 원문 경로당 한 행이다. 공개 화면에서 확인할 항목을 한국어로 정리했다. 계정 전용·쓰기 작업에는 중단 기준을 적었다. 원문 속 스크립트, API 호출법과 세션 조작은 모델에 전달하지 않는다.
- [원문 대조표](../tools/browser_guide_sources.tsv)는 저장소별 SHA-256을 기록한다. `-`는 해당 저장소에 파일이 없다는 뜻이다. 두 저장소의 [MIT 고지](../app/interaction/computer_use/guides/LICENSE.browser-use)는 동일하다.
- 아래 명령으로 [수집 도구](../tools/browser_guide_sources.py)가 고정 커밋의 파일 목록과 해시, 라이선스를 확인하고 `artifacts/browser-guide-sources.zip`을 만든다. ZIP에는 원문과 출처별 경로를 연결한 `catalog.json`, 원문 298개와 실행용 안내 두 파일이 들어간다. 원문은 검토용으로 보관하며 서버 이미지에서는 제외한다.

```bash
python3 tools/browser_guide_sources.py
```

오프라인에서는 두 커밋의 GitHub 소스 압축 파일을 각각 `browser-harness.tgz`, `ui-harness.tgz`로 저장한 뒤 `--cache <디렉터리>`를 붙인다. 원문을 갱신할 때는 커밋, 변경된 원문의 해시와 해당 안내를 함께 검토한다.

## 국내 공개 화면 확인 기록

아래는 사이트 안내를 처음 만들 때의 기록이다. 프레임·검색창·달력·팝업 지원을 추가한 뒤의 결과는 [국내 15개 서비스 재시험](browser-widgets.md)에서 확인할 수 있다.

2026-12-23 한국 시간에 로컬 Playwright Chromium으로 15개 서비스를 열었다. 로그인 정보가 없는 새 세션에 Hearts의 공개 HTTPS 프록시와 GET·HEAD 제한을 적용했다. 7곳은 화면 조작이 가능했고 네이버쇼핑은 오류 화면, 7곳은 HTTP 403이었다. [국내 안내](../app/interaction/computer_use/guides/korea.tsv)는 네이버 지도와 카카오맵의 장소·길찾기를 나눠 17개였다. 이후 [KBO 역대 성적](browser-use-v2.md#등록한-예시-kbo-역대-성적)을 더해 18개다.

표의 **도구**는 실제 `browser_use`와 워커를 통과한 단계다. **직접 조작**은 같은 세션 정책 아래 Playwright로 화면을 확인한 범위다. 워커는 현재 링크와 제한된 조회 양식만 다루므로 직접 조작한 모든 버튼을 모델이 누를 수 있는 것은 아니다. **제한**은 안내에 확인 기준만 남긴 경우다. 환경과 시점에 따라 결과가 달라질 수 있다.

| 서비스 | 확인한 동작 | 검증 범위와 한계 |
| --- | --- | --- |
| [네이버 통합검색](https://www.naver.com/) | **도구**로 국립중앙박물관 검색 후 [공식 홈페이지](https://www.museum.go.kr/MUSEUM/main/index.do) 이동 | 검색 결과의 `naver/search`가 공식 페이지에서는 빠졌다. 직접 조작으로도 홈 검색창에서 Enter를 확인했다. |
| [네이버쇼핑](https://shopping.naver.com/ns/home) | **도구**가 HTTP 200의 오류 페이지로 이동했다. 별도 직접 조작에서 [고객센터](https://help.pay.naver.com/)의 가격비교 소개까지 확인했다. | `shopv.pstatic.net/web/maintenance/internal-error.html`은 증거에 넣기 전에 `site_unavailable`로 종료한다. 상품 가격은 미확인이다. |
| [네이버 지도](https://map.naver.com/) | **직접 조작**으로 서울역 카페 검색, 별도 세션에서 길찾기와 네 가지 이동수단 확인 | 검색 제목은 바뀌었지만 장소 목록 프레임은 접근 제한이었다. 출발지와 도착지 입력칸까지 확인했다. |
| [카카오맵](https://map.kakao.com/) | **직접 조작**으로 서울역 카페와 서울역을 검색했다. 길찾기에서 출발지·도착지·경유지 추가를 확인했다. | 두 검색 모두 빈 결과가 표시됐다. 장소 상세나 경로는 확인하지 못했다. |
| [코레일](https://www.korail.com/) | **직접 조작**으로 서울 → 부산 열차조회 후 날짜와 차종 필터 확인 | 해당 스케줄에 열차가 없다는 안내까지 확인했다. 매진 여부와 좌석은 미확인이다. |
| [SRT](https://etk.srail.kr/main.do) | **직접 조작**으로 수서·부산을 선택하고 달력 열기 새 창 확인 | 조회 양식이 POST이므로 전송 전에 중단했다. |
| [배달의민족](https://www.baemin.com/) | **직접 조작**으로 앱 다운로드와 QR 버튼 확인 | 공개 소개 화면까지만 확인했다. 메뉴와 주문 가능 여부는 미확인이다. |
| [디시인사이드](https://www.dcinside.com/) | 홈에서 기차를 검색했다. 그 결과 주소를 **도구**로 열어 게시물 탭으로 이동했다. | 두 화면에 `dcinside/search`만 들어갔다. 최신순·정확도순 문구를 확인했다. |
| [쿠팡](https://www.coupang.com/) | **제한** 403 | 판매자·옵션·할인 조건 대조만 안내한다. |
| [다나와](https://www.danawa.com/) | **제한** 403 | [가격비교 공개 목록](https://search.danawa.com/dsearch.php?query=1%EC%9D%BC%EB%B0%B0%EC%86%A1)을 참고해 정렬과 배송비 포함 여부를 구분했다. |
| [NOL](https://nol.yanolja.com/) | **제한** 403 | 숙박일·인원·객실 총액 대조만 안내한다. |
| [여기어때](https://www.yeogi.com/) | **제한** 403 | 국내·해외와 대실·숙박 조건 구분만 안내한다. |
| [캐치테이블](https://app.catchtable.co.kr/) | **제한** 국내·글로벌 모두 403 | [공개 매장 안내](https://biz.catchtable.co.kr/n/knowhow/chuseok-guide)를 참고해 영업시간·예약 가능 시간·웨이팅을 분리했다. |
| [에브리타임](https://everytime.kr/) | **제한** 403 | 공개 안내와 학교 인증이 필요한 내용의 경계만 안내한다. |
| [블라인드](https://www.teamblind.com/kr/) | **제한** 403 | 공개 채널과 기업 리뷰를 구분하고 로그인 요구 시 중단한다. |

HTTP 403이면 기존 워커가 `site_blocked`를 반환하고 모델이 호출되기 전에 종료한다. 이 7개 서비스의 안내는 나중에 공개 화면을 정상적으로 읽었을 때만 후보가 된다.

## 검증과 추가 방법

- 추가하기 전에 [비교 도구](../tools/browser_lab/README.md)로 안내 없음, 현재 안내, 후보를 같은 문항에서 실행한다. [후보 네 개 중 하나만 등록한 기록](browser-use-v2.md#안내가-결과를-바꾸는지-비교한-기록)을 예로 참고한다.
- 실제 사이트에서는 모델 응답을 고정한 테스트 대역으로 `browser_use`의 모델 입력과 페이지 이동을 확인했다. 해외에서는 [GitHub](https://github.com/browser-use/browser-harness)와 [위키백과](https://ko.wikipedia.org/wiki/서울특별시)에서 각각 `github/scraping`과 `wikipedia/scraping`만 선택됐다. 실제 Bedrock의 판단 품질이나 AWS 배포 환경에서의 성공률은 측정하지 않았다.
- 국내 안내를 추가할 때는 공개 화면에서 직접 확인한 범위와 제한을 적고, `korea.tsv`에 고유 ID, 정확한 호스트와 선택적 경로, 의도 키워드, 한국어 안내를 탭으로 구분해 넣는다. 한 행의 안내는 최대 180자다. 개인 정보, 원문 코드와 실행할 주소는 넣지 않는다.
- [회귀 테스트](../tests/interaction/computer_use/test_guides.py)에 예시와 제외할 요청을 추가한다. 현재 호스트를 벗어나면 이전 안내가 빠지는지, 조작 권한과 근거에 영향이 없는지 확인한다.

```bash
uv run --locked pytest -q tests/interaction/computer_use/test_guides.py
```
