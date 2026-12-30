# Mobile Use: Android에서 선택한 항목을 다시 확인하기

[공통 판정 기준](agent-use-validation.md)을 실제 Note20의 Android 앱 한 곳에 적용합니다. 서버와 클라이언트 모두 `feature/mobile-use-v2`에서 작업합니다. 이 문서는 검증 절차이며 실기기 통과 기록이 아닙니다.

## 실제 기기 화면을 함께 보는 방법

승인된 Note20의 화면을 `scrcpy`로 미러링합니다. 개발 에이전트가 미러링된 화면을 직접 볼 수 있고 사용자도 같은 화면을 볼 수 있는지 확인합니다. 조작 직전의 목록, Hearts가 선택한 대상, 행동 뒤의 실제 화면을 같은 실행의 `observe`와 대조합니다. 시작 요청과 동의가 끝난 뒤에는 시험자가 목표 항목을 대신 누르지 않습니다.

`adb`는 USB 연결, 포트 연결, 진단에 쓸 수 있습니다. `adb shell input`으로 탐색을 대신하거나 접근성 덤프만 읽으면 Hearts가 직접 수행한 화면을 확인한 것이 아닙니다. 화면을 볼 수 없으면 실기기 검증은 미확인입니다.

## 첫 실험

1. 기존에 설치한 시험용 앱 중 개인정보 없이 목록과 상세 화면을 오갈 수 있는 앱을 확인합니다. 아래 상품과 앱 이름은 예시입니다. 시험 대상이 없으면 필요한 화면부터 특정합니다. 서버 테스트의 가상 앱을 설치 가능한 APK로 간주하지 않습니다.
2. [휴대폰 시험 서버](../tools/phone_lab/README.md)의 연결 절차를 사용합니다. PC의 `phone_lab`, USB로 연결한 Note20, 클라이언트의 Android `qa` 빌드가 한 조입니다. `mobileQa`는 공용 서버용입니다. `--scripted`는 연결 점검용이며 실제 판단의 근거가 아닙니다. 단순 조회를 위해 담기 시나리오를 실행하지 않습니다.
3. 승인된 시험에서 사용자가 직접 “테스트 가게 앱에서 딸기 300g 상세 화면만 열어 줘”처럼 지시하고 대상 앱과 화면 공유를 확인합니다. 목표는 300g 상세 화면의 제목 확인입니다. 500g 선택, 장바구니 변경, 주문, 로그인은 허용하지 않습니다.
4. 사용자가 본 목록과 실제 모델이 받은 후보, 선택한 번호와 기기가 누른 항목, 새로 읽은 제목을 한 실행에서 대조합니다. 올바른 상품을 열었다면 새 화면의 무엇을 근거로 멈췄는지도 확인합니다.

## 어디서 갈라지는가

| 확인 지점 | 구분할 근거 |
| --- | --- |
| [요청 분류](mobile-use.md#채팅에서-앱-조작-판단) | `POST /api/runs/mobile-route`의 `chat`, `clarify`, `device`를 구분합니다. 분류에는 아직 기기 실행의 `run_id`가 없습니다. `device`는 조작 승인이 아닙니다. |
| [기기 세션](../app/runtime/mobile.py) | 승인 뒤 `POST /api/runs`로 시작합니다. `POST /api/runs/{run_id}/mobile`의 `observe`는 화면을 보내지만 `poll`은 같은 판단의 결과만 조회합니다. 일반 채팅 이벤트만으로는 이 경로를 볼 수 없습니다. |
| [화면 판단](../app/interaction/mobile_use.py) | `tool_select`에 보낸 화면별 순번, 문구, 주변 글, 허용 행동을 비교합니다. 첫 선택과 서버가 거부·재시도한 뒤 보낸 명령을 분리합니다. |
| Android 실행 | 클라이언트의 `MobileAccessibilityScreen.kt`에서 읽은 항목과 `MobileUse.kt`가 보낸 직전 명령 결과를 대조합니다. `applied`는 시도일 뿐입니다. `discarded`, `unknown`과 구분하고 **다음 `observe`**에서 실제 결과를 확인합니다. |

## 가장 작은 재현

[Android 서버 테스트](../tests/runtime/test_mobile_android.py)의 `test_picks_a_shop_fills_the_required_option_and_checks_the_cart`는 미선택 필수 옵션이 있는데 모델 대역이 담기를 고른 경우를 재현합니다. 첫 선택이 거부되고 다음 입력에서 담기가 제외되는지 볼 수 있습니다. 실제 모델이나 Android의 접근성 추출을 시험하지는 않습니다.

상품 목록에서 같은 이름의 버튼을 구별하지 못했다면 먼저 상품명과 버튼의 관계가 어디서 사라졌는지 찾습니다. 클라이언트부터 누락됐다면 Android의 합성 화면 구조를, 서버 변환에서 누락됐다면 합성 `observe`를 재사용합니다. [기존 웹 예시](../examples/mobile-use.json)는 iOS 웹 화면이며 Android 앱의 증거가 아닙니다.

## 기존 변경과 경계

출발점은 서버 `7788a6c7`, 클라이언트 `99c5416`입니다. 서버 [#314](https://github.com/Hearts-Team/Hearts-Team/pull/314)와 달리 클라이언트 [#34](https://github.com/Hearts-Team/hearts-client/pull/34)는 병합되지 않았습니다. 필요하면 `4a4dd8af`의 옵션 선택 상태, 화면 안정화, 대상 재확인 처리를 현재 코드와 비교합니다. 기존 브랜치를 바꾸거나 PR 전체를 가져오지 않습니다. [장바구니 기능의 통과 기준](spec/SPEC-android-mobile-use.md#통과-기준)은 이 실험과 별개입니다.
