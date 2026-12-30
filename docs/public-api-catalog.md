# 공공 API 134개와 도구 선택

공공 API 후보는 서버 안에서 검색한다. 질문 키워드와 보완 검색에서 상위 3개씩 가져와 중복을 제거한 명세를 기존 도구와 함께 모델에 전달한다. 한 질문에 추가되는 공공 API는 최대 6개다. 모델이 조회할 도구와 인자를 고른다. 후보에 들어도 모델이 선택하지 않으면 호출하지 않는다.

예를 들어 “용인에서 커트 잘하는 미용실 찾아줘”는 현재 키워드 후보를 최대 3개 전달한다. 저장한 합성 질문 벡터까지 쓴 [과거 비교](#후보-검색-평가)에서는 중복 제거 후 4개였다. 반경 조회에는 좌표와 반경, 인허가 조회에는 개방 자치단체 코드가 필요하다. 자료만으로 커트 실력이나 후기는 알 수 없다. 확인되지 않은 코드를 지어내지 않고 웹 검색이나 추가 질문을 활용한다.

- [입력 명세, 요청 매핑과 출력 허용 필드](../app/integration/catalog/tools.jsonl) · [Titan 벡터](../app/integration/catalog/titan-v2-512.jsonl) · [검색 로직](../app/integration/tool_registry.py) · [도구 등록](../app/integration/public_tools.py)
- [API별 원문과 개발계정 트래픽](#서비스-목록) · [서비스별 질문 134건](../tests/integration/catalog_queries.jsonl) · [기존 질문 32건](../tests/integration/tool_queries.jsonl)

## 사용 조건과 확인 범위

2026-12-24 공공데이터포털에서 비용 무료, 이용허락범위 제한 없음, 개발계정 자동승인으로 표시된 서비스만 선별했다. 서비스 ID와 기본 경로가 각각 134개다. 79개는 Swagger, 55개는 상세 페이지의 요청·응답 표에서 명세를 작성했다. 개발용도 서비스별 활용 신청과 인증키가 필요하다. 운영계정은 100개가 자동승인, 34개가 심의승인이다. 최신 조건과 한도는 아래 서비스 링크에서 확인한다.

공개 사실을 추려 답변 생성에 쓸 수 있다고 판단한 목록이다. 기관별 LLM 전송 승인을 따로 받지 않았다. [공공데이터포털 이용정책](https://www.data.go.kr/ugs/selectPortalPolicyView.do)에 따라 제3자 권리가 포함된 자료의 권리는 별도로 확인한다. 이미지, 대표자명, 연락처, 원문 문서 등은 출력 허용 목록에서 제외했다.

공용 dev에 선정한 50개는 개발계정으로 활용 승인을 받았다. 본문에서 **굵게 표시한 도구**가 대상이다. 아래 표는 선정 당시의 목록이며 실제 실행 범위는 서버 환경 변수로 제한한다. [활용신청 현황](https://www.data.go.kr/iim/api/selectAcountList.do)에서 승인 상태와 만료일을 확인한다. 운영 전환 시 별도로 조건을 확인한다.

[공통 커넥터](../app/integration/connectors/public_data.py)는 고정된 HTTPS 경로만 사용한다. `apis.data.go.kr`은 GET으로 JSON 또는 지정한 8개 서비스의 XML을 읽는다. `api.odcloud.kr`은 정부24와 청약홈에 GET을 사용하고 국세청 사업자 상태 조회만 공개 사업자등록번호 한 건을 POST로 보낸다. 인증키, 사업자번호, 원본 응답은 모델의 도구 결과에 포함하지 않는다. 허용한 필드와 출처만 최대 5건 전달한다. 리디렉션, DTD가 있는 XML, 512 KiB 초과 응답은 거부한다.

[카탈로그](../app/integration/tool_registry.py)에 페이지와 건수가 함께 있는 GET 도구 128개는 선택 인자 `page`를 받는다. 예를 들어 `kr_icn_parking`에 `{"page": 2}`를 보내면 기존 주차장 API에 `pageNo=2&numOfRows=5`로 요청한다. 생략하면 1페이지다. 양의 정수만 허용하며 페이지당 최대 5건과 서비스별 조회 조건은 그대로다. 다음 페이지가 필요하면 같은 조건으로 페이지 번호만 바꿔 호출한다. 도구를 한 번 호출하면 외부 요청도 한 번만 보낸다. 결과의 `requested_page`는 요청한 번호다. 응답의 일부만 보고 나머지 자료나 끝 페이지를 추정하지 않는다.

빈 응답으로 대상이 없다고 단정하지 않는다. 예를 들어 시외버스는 터미널명으로 ID를 확인한 뒤 두 ID로 [당일 시간표](https://www.data.go.kr/data/15098541/openapi.do)를 조회한다. 터미널 검색 성공만으로 운행 여부를 알 수 없다. 에어코리아는 영문 측정소명을 받는다. 시각과 농도가 확인되지 않으면 수치를 추정하지 않는다.

## 실행

저장소 루트에서 전체 목록을 대상으로 검색과 비교를 할 수 있다. CLI의 `search`는 기본적으로 키워드만 사용한다. `evaluate`는 저장한 질문 벡터로 두 방식과 중복 제거 결과를 비교한다. 두 명령 모두 아래 형태로 실행하면 네트워크나 키를 사용하지 않는다.

```sh
uv run --locked python -m tools.public_catalog search '인천공항 주차 가능 대수와 입국장 혼잡도'
uv run --locked python -m tools.public_catalog evaluate
```

[Playground](../README.md#hearts-agent-playground)의 OpenAI와 Bedrock 실행에서는 인증키와 승인 ID를 모두 설정해야 공공 조회가 켜진다. 계정이 선택되지 않은 실행에 한해 다음 서버 환경 변수를 읽는다. 키를 소스나 대화에 넣지 않는다.

| 변수 | 동작 |
| --- | --- |
| `PUBLIC_DATA_SERVICE_KEY` | 공공데이터포털의 디코딩된 인증키. 비워 두면 꺼진다. |
| `PUBLIC_DATA_API_IDS` | 해당 키로 활용 승인받은 서비스의 숫자 ID를 쉼표로 구분한다. 비워 두면 꺼진다. |
| `PUBLIC_DATA_SEARCH` | 기본값 `hybrid`는 서버 안에서 키워드 검색을 보완한다. `keyword`와 미등록 설정은 키워드만 쓴다. 어떤 설정도 외부 임베딩을 열지 않는다. |

1. 승인한 ID로 후보를 제한한다. 빈 질문과 단독 인사·감사는 건너뛴다. 답변이나 사용자 질문 벡터는 캐시하지 않는다.
2. 서버 메모리에서 두 글자 단위 BM25 검색을 먼저 한다. 혼합 검색은 캐리어·번호가 붙은 버스 등 일상어를 카탈로그 용어로 보완한다. 등록 문구 전체가 일치하고 해당 분류의 후보가 없으면 공개 업무 유형으로 다시 찾는다. 이 단계의 입력은 서버 안에 둔다.
3. 양수 점수를 받은 각 상위 3개를 순위별로 번갈아 넣는다. 같은 도구가 다시 나오면 건너뛴다. 4위 이하로 채우지 않는다. 반환 직전에 활용 승인 목록을 다시 확인한다.
4. [Runtime](../app/runtime/runs.py)이 도구 명세를 등록하고 [공통 실행 규칙](tool-framework.md)을 적용한다. 서로 독립적인 일반 조회는 병렬로 실행할 수 있다. 모델이 호출할 때 서비스 허용 목록을 다시 확인한다.
5. 공공 조회 직후에는 여러 결과와 출처를 종합할 수 있게 기본 응답 한도를 1,024에서 3,072토큰으로 늘린다. 호출별로 지정한 한도와 더 큰 모델 설정은 유지한다.

서울에서 [Titan Text Embeddings V2](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-titan-embed-text.html)로 분류, 설명, 예시를 임베딩했다. 총 6,948 입력 토큰으로 정규화한 512차원 벡터 134개를 생성했다. 벡터는 소수점 7자리까지 저장한다. 텍스트 해시와 벡터의 이름, 차원, 길이를 로드할 때 확인한다.

실제 Titan 전송은 중지했다. CLI의 `search --mode titan`과 같은 자격을 쓰던 `rebuild`는 요청 전에 종료한다. `search --mode hybrid`와 저장 벡터를 읽는 `evaluate`는 오프라인에서 동작한다. 재개하려면 실제 수신처의 미보관·학습 제외, 전용 자격, 시도별 비용 예약·감사와 전송 전 검사를 확인해야 한다.

예를 들어 `ICN parking availability`는 혼합 검색에서 ‘인천공항 주차 현황’으로도 찾을 수 있다. 같은 문구 뒤에 개인 메모나 추가 조건이 붙으면 전체 문구가 달라지므로 이 보완을 적용하지 않는다.

## 후보 검색 평가

아래 수치는 저장한 합성 질문과 과거 Titan 벡터를 비교한 결과다. 현재 제품의 로컬 검색 성능은 따로 측정해야 한다.

전체 134개 명세에서 기대한 도구가 최종 후보에 포함되는지 확인했다. 서비스별 질문은 도구마다 새로 작성한 가상 질문 1개를 사용했다. 기존 질문 32건 중 정답을 지정한 30건에는 복수 도구가 필요한 5건이 있어 기대 도구가 총 35개다. 나머지 2건은 적중률에서 제외했다.

| 후보를 고르는 방식 | 서비스별 질문 | 기존 질문 |
| --- | ---: | ---: |
| 키워드 상위 3개 | 116/134 | 33/35 |
| Titan 벡터 상위 3개 | 127/134 | 31/35 |
| 두 목록에서 중복 제거 | 132/134 | 34/35 |
| 중복 제거 후 질문당 평균 후보 수 | 4.69개 | 4.34개 |

서비스별 질문에서는 야영장과 주변 상가, 기존 질문에서는 동물미용업을 놓쳤다. 대응하는 API가 없는 질문도 후보가 나올 수 있어 모델이 도구를 쓰지 않고 답하는 경로를 유지한다. 이 실험은 합성 질문으로 후보 포함 여부를 측정했다. 실제 API 호출 성공률과 최종 답변 정확도는 측정하지 않았다.

## 서비스 목록

서비스 ID를 누르면 활용 신청 및 상세 명세 페이지로 이동한다. 개발 트래픽은 포털에 표시된 개발계정 신청 가능 수치다. **굵은 도구명**은 dev에 선정한 50개다. 같은 서비스의 여러 기능을 중복 집계하지 않았다.

### 교통 27개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_bus_arrivals`** | 정류장별 실시간 시내버스 도착 예정 시간과 남은 정류장 수 | [15098530](https://www.data.go.kr/data/15098530/openapi.do) | 10,000 | 자동승인 |
| **`kr_nearby_bus_stops`** | 위도와 경도로 가까운 버스 정류소 이름과 ID 찾기 | [15098534](https://www.data.go.kr/data/15098534/openapi.do) | 10,000 | 자동승인 |
| **`kr_bus_route`** | 시내버스 노선의 기점·종점과 첫차·막차 정보 | [15098529](https://www.data.go.kr/data/15098529/openapi.do) | 10,000 | 자동승인 |
| `kr_bus_positions` | 노선별 운행 중인 버스의 현재 위치 | [15098533](https://www.data.go.kr/data/15098533/openapi.do) | 10,000 | 자동승인 |
| `kr_gyeonggi_arrivals` | 경기도 정류장 버스 도착 예정 정보 | [15080346](https://www.data.go.kr/data/15080346/openapi.do) | 1,000 | 자동승인 |
| `kr_gyeonggi_routes` | 경기도 버스 번호로 노선 목록과 노선 ID 검색 | [15080662](https://www.data.go.kr/data/15080662/openapi.do) | 1,000 | 자동승인 |
| **`kr_express_buses`** | 고속버스 출발지와 도착지 사이 시간표와 운임 | [15098522](https://www.data.go.kr/data/15098522/openapi.do) | 10,000 | 자동승인 |
| **`kr_express_eta`** | 운행 중인 고속버스의 현재 위치와 도착 예상 시간 | [15098516](https://www.data.go.kr/data/15098516/openapi.do) | 10,000 | 자동승인 |
| **`kr_intercity_buses`** | 시외버스 터미널명으로 ID 검색 또는 출발·도착 터미널 ID로 당일 시외버스 시간표와 운임 조회 | [15098541](https://www.data.go.kr/data/15098541/openapi.do) | 10,000 | 자동승인 |
| **`kr_trains`** | 국내 기차역 간 열차 시간표와 요금 | [15098552](https://www.data.go.kr/data/15098552/openapi.do) | 10,000 | 자동승인 |
| **`kr_subway_schedule`** | 지하철역 방향별 평일·주말 시간표와 첫차 막차 | [15098554](https://www.data.go.kr/data/15098554/openapi.do) | 10,000 | 자동승인 |
| **`kr_metro_notices`** | 서울교통공사 지하철 장애 지연 및 운행 알림 | [15144070](https://www.data.go.kr/data/15144070/openapi.do) | 10,000 | 심의승인 |
| `kr_korail_operations` | 코레일 여객열차 운행일과 정차역별 도착·출발 기록 | [15125762](https://www.data.go.kr/data/15125762/openapi.do) | 10,000 | 자동승인 |
| `kr_station_shops` | 철도역 안 임대 매장 정보 | [15125773](https://www.data.go.kr/data/15125773/openapi.do) | 10,000 | 자동승인 |
| **`kr_ferries`** | 국내 항구 간 여객선 운항 시각 | [15098523](https://www.data.go.kr/data/15098523/openapi.do) | 10,000 | 자동승인 |
| **`kr_domestic_flights`** | 국내 공항 사이 항공편 운항 일정 | [15098526](https://www.data.go.kr/data/15098526/openapi.do) | 10,000 | 자동승인 |
| `kr_car_sharing` | 좌표 주변 카셰어링 차고지 이름과 주소 | [15098557](https://www.data.go.kr/data/15098557/openapi.do) | 10,000 | 자동승인 |
| `kr_scooter_operators` | 도시별 공유 전동킥보드 운영 업체 | [15117668](https://www.data.go.kr/data/15117668/openapi.do) | 10,000 | 자동승인 |
| `kr_daejeon_bikes` | 대전 공공자전거 타슈 대여소 위치 | [15109253](https://www.data.go.kr/data/15109253/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_parking` | 부산광역시 공영주차장 위치와 요금 정보 | [15004683](https://www.data.go.kr/data/15004683/openapi.do) | 10,000 | 자동승인 |
| `kr_haeundae_parking` | 해운대구 주차장 명칭과 주소 | [15070822](https://www.data.go.kr/data/15070822/openapi.do) | 10,000 | 심의승인 |
| `kr_pocheon_parking` | 포천시 주변 주차장과 장애인 주차구역 정보 | [15109341](https://www.data.go.kr/data/15109341/openapi.do) | 1,000 | 자동승인 |
| `kr_gwangju_station_parking` | 광주 도시철도 역 인근 주차장 정보 | [15109254](https://www.data.go.kr/data/15109254/openapi.do) | 10,000 | 자동승인 |
| `kr_suwon_chargers` | 수원시 전기차 충전소 위치와 충전기 상태 | [15144026](https://www.data.go.kr/data/15144026/openapi.do) | 10,000 | 심의승인 |
| `kr_ev_energy` | 전기차 충전소별 충전 시간과 충전량 통계 | [15153595](https://www.data.go.kr/data/15153595/openapi.do) | 10,000 | 심의승인 |
| `kr_bike_stations` | 지자체 공영자전거 대여소 위치 조회 | [15126639](https://www.data.go.kr/data/15126639/openapi.do) | 5,000 | 자동승인 |
| `kr_yongin_bus_stops` | 용인시 버스 정류장 이름과 위치 | [15097227](https://www.data.go.kr/data/15097227/openapi.do) | 10,000 | 자동승인 |

### 공항 11개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_icn_parking`** | 인천국제공항 여객 주차장별 주차 대수와 수용 규모 | [15095047](https://www.data.go.kr/data/15095047/openapi.do) | 1,000 | 자동승인 |
| `kr_icn_arrival_crowds` | 인천공항 입국장별 혼잡도 | [15095061](https://www.data.go.kr/data/15095061/openapi.do) | 500 | 심의승인 |
| **`kr_icn_departure_crowds`** | 인천공항 터미널별 출국장 혼잡도 | [15148225](https://www.data.go.kr/data/15148225/openapi.do) | 1,000 | 심의승인 |
| `kr_icn_passenger_forecast` | 인천공항 시간대별 출입국 예상 승객 수 | [15095066](https://www.data.go.kr/data/15095066/openapi.do) | 1,000 | 자동승인 |
| `kr_icn_airport_stats` | 인천공항과 상대 공항 간 항공 수송 실적 통계 | [15095069](https://www.data.go.kr/data/15095069/openapi.do) | 1,000 | 자동승인 |
| `kr_icn_weekly_arrivals` | 인천공항 주간 도착 예정 항공편 | [15095074](https://www.data.go.kr/data/15095074/openapi.do) | 500 | 심의승인 |
| `kr_icn_arrival_weather` | 인천공항 도착 여객편 관련 날씨 정보 | [15095086](https://www.data.go.kr/data/15095086/openapi.do) | 1,000 | 자동승인 |
| **`kr_icn_arrival_details`** | 인천국제공항 도착 여객기 편명별 시각과 수하물 수취대 | [15112968](https://www.data.go.kr/data/15112968/openapi.do) | 500 | 심의승인 |
| `kr_icn_rail` | 인천공항 공항철도 운행 정보 | [15098226](https://www.data.go.kr/data/15098226/openapi.do) | 500 | 자동승인 |
| `kr_regional_airport_crowds` | 김해·청주·대구공항 혼잡도 | [15159598](https://www.data.go.kr/data/15159598/openapi.do) | 5,000 | 자동승인 |
| `kr_takeoff_forecast` | 국내 공항 항공기 이륙 기상 예보 | [15095109](https://www.data.go.kr/data/15095109/openapi.do) | 10,000 | 자동승인 |

### 여행 14개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_festivals`** | 국내 지역별 행사 축제 공연과 개최 기간 검색 | [15101578](https://www.data.go.kr/data/15101578/openapi.do) | 1,000 | 심의승인 |
| **`kr_accessible_travel`** | 키워드로 무장애 여행 관광지 찾기 | [15101897](https://www.data.go.kr/data/15101897/openapi.do) | 1,000 | 심의승인 |
| `kr_campsites` | 지역이나 이름으로 캠핑장과 야영장 시설 검색 | [15101933](https://www.data.go.kr/data/15101933/openapi.do) | 1,000 | 심의승인 |
| `kr_walking_trails` | 두루누비 걷기 여행 코스와 거리 난이도 | [15101974](https://www.data.go.kr/data/15101974/openapi.do) | 1,000 | 심의승인 |
| **`kr_pet_travel`** | 관광지별 반려동물 동반 조건과 준비물 | [15135102](https://www.data.go.kr/data/15135102/openapi.do) | 1,000 | 심의승인 |
| `kr_visitor_counts` | 광역시도별 관광 방문자 수 추이 | [15101972](https://www.data.go.kr/data/15101972/openapi.do) | 1,000 | 심의승인 |
| **`kr_travel_alerts`** | 외교부 국가별 여행경보 단계와 적용 지역 | [15076237](https://www.data.go.kr/data/15076237/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_walks` | 부산 도보여행 코스와 명소 | [15063454](https://www.data.go.kr/data/15063454/openapi.do) | 10,000 | 심의승인 |
| `kr_busan_festivals` | 부산 지역 축제 일정과 장소 | [15063500](https://www.data.go.kr/data/15063500/openapi.do) | 10,000 | 심의승인 |
| `kr_busan_themes` | 부산 테마 여행 코스와 관광지 | [15063506](https://www.data.go.kr/data/15063506/openapi.do) | 10,000 | 심의승인 |
| `kr_daejeon_events` | 대전광역시 문화축제 및 행사 | [15006969](https://www.data.go.kr/data/15006969/openapi.do) | 10,000 | 자동승인 |
| `kr_gyeongju_festivals` | 경주시 축제 현황 | [15109399](https://www.data.go.kr/data/15109399/openapi.do) | 10,000 | 자동승인 |
| `kr_gyeongju_performances` | 경주시 문화 공연 현황 | [15109402](https://www.data.go.kr/data/15109402/openapi.do) | 10,000 | 자동승인 |
| `kr_gyeongju_camping` | 경주 오토캠핑장과 야영장 | [15109390](https://www.data.go.kr/data/15109390/openapi.do) | 10,000 | 자동승인 |

### 날씨·환경 8개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_air_quality`** | 에어코리아 측정소별 실시간 미세먼지 초미세먼지 오존 농도 | [15156659](https://www.data.go.kr/data/15156659/openapi.do) | 10,000 | 심의승인 |
| `kr_busan_air` | 부산 지역 대기질 측정소별 대기오염 수치 | [15057173](https://www.data.go.kr/data/15057173/openapi.do) | 10,000 | 자동승인 |
| `kr_dust_metals` | 미세먼지 금속 성분 실시간 측정 결과 | [15016368](https://www.data.go.kr/data/15016368/openapi.do) | 10,000 | 자동승인 |
| **`kr_uv_index`** | 기상청 시간대별 자외선 지수 예보 | [15085288](https://www.data.go.kr/data/15085288/openapi.do) | 10,000 | 자동승인 |
| `kr_beach_weather` | 기상청 해수욕장 초단기 날씨 예보 | [15102239](https://www.data.go.kr/data/15102239/openapi.do) | 10,000 | 자동승인 |
| `kr_mountain_weather` | 산악 기상 관측값과 강수량 | [15084696](https://www.data.go.kr/data/15084696/openapi.do) | 10,000 | 자동승인 |
| **`kr_wildfire_index`** | 전국 산불 위험지수와 예보 | [15084817](https://www.data.go.kr/data/15084817/openapi.do) | 1,000 | 자동승인 |
| **`kr_earthquakes`** | 기상청 지진 통보문과 진앙 위치 규모 | [15000420](https://www.data.go.kr/data/15000420/openapi.do) | 10,000 | 자동승인 |

### 상권·생활 23개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_nearby_shops`** | 주변 반경 내 업종별 상가 이름과 주소 검색. 미용실 음식점 카페 등 | [15012005](https://www.data.go.kr/data/15012005/openapi.do) | 10,000 | 자동승인 |
| **`kr_salons`** | 지역과 상호로 미용업 인허가 및 영업 상태 조회 | [15154918](https://www.data.go.kr/data/15154918/openapi.do) | 1,000 | 자동승인 |
| **`kr_restaurants`** | 일반음식점 인허가 현황과 식당 주소 | [15154916](https://www.data.go.kr/data/15154916/openapi.do) | 3,000 | 자동승인 |
| `kr_tourist_lodging` | 관광숙박업 등록 현황과 소재지 | [15155090](https://www.data.go.kr/data/15155090/openapi.do) | 500 | 자동승인 |
| **`kr_lodging`** | 일반 숙박업 영업 상태와 주소 | [15155124](https://www.data.go.kr/data/15155124/openapi.do) | 500 | 자동승인 |
| `kr_yongin_pay` | 용인 지역화폐 와이페이 결제 가능 가맹점 | [15097365](https://www.data.go.kr/data/15097365/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_business_change` | 부산 상권 변화지표 | [15095252](https://www.data.go.kr/data/15095252/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_shop_history` | 부산 상권 내 점포 이력 | [15095253](https://www.data.go.kr/data/15095253/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_attractions` | 부산 상권별 방문객을 모으는 집객시설 | [15095255](https://www.data.go.kr/data/15095255/openapi.do) | 10,000 | 자동승인 |
| `kr_sejong_prices` | 세종 전통시장 품목별 물가 | [15098471](https://www.data.go.kr/data/15098471/openapi.do) | 5,000 | 심의승인 |
| `kr_sejong_markets` | 세종시 전통시장 현황 | [15098472](https://www.data.go.kr/data/15098472/openapi.do) | 5,000 | 심의승인 |
| `kr_gyeongbuk_markets` | 경상북도 전통시장 정보 | [15143770](https://www.data.go.kr/data/15143770/openapi.do) | 10,000 | 심의승인 |
| `kr_paldal_stores` | 대구 팔달시장 점포와 판매 품목 | [15109846](https://www.data.go.kr/data/15109846/openapi.do) | 5,000 | 자동승인 |
| `kr_daegu_market_toilets` | 대구 서구 전통시장 공용화장실 주소 | [15110536](https://www.data.go.kr/data/15110536/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_kids_cafes` | 부산광역시 키즈카페 현황 | [15088938](https://www.data.go.kr/data/15088938/openapi.do) | 10,000 | 자동승인 |
| `kr_chuncheon_coffee` | 춘천 지역 커피전문점과 위치 영업시간 | [15109248](https://www.data.go.kr/data/15109248/openapi.do) | 10,000 | 심의승인 |
| `kr_gyeongju_views` | 경주 전망 좋은 카페 이름과 주소 | [15109383](https://www.data.go.kr/data/15109383/openapi.do) | 10,000 | 자동승인 |
| `kr_daegu_accessible_cafes` | 대구 서구 교통약자를 위한 카페 출입 편의시설 | [15110499](https://www.data.go.kr/data/15110499/openapi.do) | 10,000 | 심의승인 |
| `kr_pet_registration` | 반려동물 등록 대행기관 주소 찾기 | [15098916](https://www.data.go.kr/data/15098916/openapi.do) | 10,000 | 자동승인 |
| `kr_pet_grooming` | 동물미용업 인허가 업체 및 영업 상태 | [15154944](https://www.data.go.kr/data/15154944/openapi.do) | 500 | 자동승인 |
| `kr_sejong_fuel` | 세종시 주유소 현황과 위치 | [15098490](https://www.data.go.kr/data/15098490/openapi.do) | 5,000 | 심의승인 |
| `kr_gumi_prices` | 경북 구미시 생활 물가 자료 | [15097233](https://www.data.go.kr/data/15097233/openapi.do) | 10,000 | 자동승인 |
| `kr_chungbuk_prices` | 충청북도 지역별 물가 정보 | [15097597](https://www.data.go.kr/data/15097597/openapi.do) | 1,000 | 자동승인 |

### 도서·교육 12개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| `kr_yongin_new_books` | 용인시 도서관 신간 도서 목록과 대출 정보 | [15097224](https://www.data.go.kr/data/15097224/openapi.do) | 10,000 | 자동승인 |
| `kr_yongin_ebooks` | 용인시 도서관 전자책 목록 대출 가능 여부 | [15097292](https://www.data.go.kr/data/15097292/openapi.do) | 10,000 | 자동승인 |
| `kr_seoul_books` | 서울시교육청 도서관별 자료명으로 책 소장 검색 | [15158835](https://www.data.go.kr/data/15158835/openapi.do) | 1,000 | 자동승인 |
| `kr_busan_libraries` | 부산광역시 도서관명과 지역별 시설 정보 | [15088653](https://www.data.go.kr/data/15088653/openapi.do) | 10,000 | 자동승인 |
| `kr_sejong_libraries` | 세종시 공공도서관 현황 | [15098368](https://www.data.go.kr/data/15098368/openapi.do) | 5,000 | 심의승인 |
| `kr_gyeongnam_libraries` | 경상남도 지역 도서관 목록 | [15062509](https://www.data.go.kr/data/15062509/openapi.do) | 10,000 | 자동승인 |
| `kr_daegu_small_libraries` | 대구 서구 작은도서관 도서 목록 | [15110416](https://www.data.go.kr/data/15110416/openapi.do) | 10,000 | 자동승인 |
| `kr_daegu_periodicals` | 대구 북구 도서관 정기간행물 | [15095974](https://www.data.go.kr/data/15095974/openapi.do) | 10,000 | 자동승인 |
| **`kr_kmooc`** | 한국형 온라인 공개강좌 K-MOOC 강의와 수강 기간 | [15042355](https://www.data.go.kr/data/15042355/openapi.do) | 10,000 | 자동승인 |
| `kr_busan_classes` | 부산 시민 대상 교육 강좌명과 개설 정보 | [15034069](https://www.data.go.kr/data/15034069/openapi.do) | 10,000 | 자동승인 |
| `kr_gyeongnam_schools` | 경상남도 학교 수 및 교육 통계 | [15062926](https://www.data.go.kr/data/15062926/openapi.do) | 10,000 | 심의승인 |
| `kr_yongin_daycare` | 용인 어린이집 유형과 야간 연장 휴일 보육 정보 | [15097863](https://www.data.go.kr/data/15097863/openapi.do) | 10,000 | 자동승인 |

### 금융·주거 11개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_jeonse_rates`** | 한국주택금융공사 전세자금대출 금리 정보 | [15082033](https://www.data.go.kr/data/15082033/openapi.do) | 1,000 | 자동승인 |
| **`kr_didimdol_rates`** | 디딤돌 주택 구입 대출 기간별 금리 | [15082028](https://www.data.go.kr/data/15082028/openapi.do) | 1,000 | 자동승인 |
| **`kr_lh_housing`** | LH 분양 및 임대주택 모집 공고 검색 | [15058530](https://www.data.go.kr/data/15058530/openapi.do) | 10,000 | 자동승인 |
| `kr_lh_notices` | LH 청약센터 공지사항 | [15058222](https://www.data.go.kr/data/15058222/openapi.do) | 10,000 | 자동승인 |
| `kr_yongin_apartments` | 용인 아파트 단지별 세대수와 사용검사일 | [15097291](https://www.data.go.kr/data/15097291/openapi.do) | 10,000 | 자동승인 |
| `kr_daegu_apartments` | 대구 동구 의무관리 대상 아파트와 주소 | [15110518](https://www.data.go.kr/data/15110518/openapi.do) | 10,000 | 자동승인 |
| **`kr_companies`** | 법인명 또는 법인등록번호로 기업 개요와 주요 사업 확인 | [15043184](https://www.data.go.kr/data/15043184/openapi.do) | 10,000 | 자동승인 |
| **`kr_financial_firms`** | 금융회사명으로 법인 기본정보 확인 | [15043232](https://www.data.go.kr/data/15043232/openapi.do) | 10,000 | 자동승인 |
| **`kr_income_statements`** | 사업연도별 기업 손익계산서와 매출 영업이익 | [15043459](https://www.data.go.kr/data/15043459/openapi.do) | 10,000 | 자동승인 |
| **`kr_dividend_disclosures`** | 금융위원회 배당 공시 내역 | [15059649](https://www.data.go.kr/data/15059649/openapi.do) | 10,000 | 자동승인 |
| `kr_domestic_banks` | 국내 은행 일반 현황과 금융 통계 | [15061304](https://www.data.go.kr/data/15061304/openapi.do) | 10,000 | 자동승인 |

### 일자리·사업 6개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| `kr_yongin_jobs` | 용인시 채용 공고와 시험 접수 일정 | [15097328](https://www.data.go.kr/data/15097328/openapi.do) | 10,000 | 자동승인 |
| **`kr_startup_spaces`** | 창업센터 입주 공간과 이용 조건 | [15125365](https://www.data.go.kr/data/15125365/openapi.do) | 10,000 | 자동승인 |
| `kr_startup_agencies` | 정부 창업 지원사업 주관기관 목록 | [15125366](https://www.data.go.kr/data/15125366/openapi.do) | 10,000 | 자동승인 |
| **`kr_franchise_costs`** | 가맹 브랜드별 창업에 드는 초기 금액 | [15110265](https://www.data.go.kr/data/15110265/openapi.do) | 10,000 | 심의승인 |
| `kr_food_franchise_costs` | 외식업종별 가맹점 창업 비용 현황 | [15110293](https://www.data.go.kr/data/15110293/openapi.do) | 10,000 | 심의승인 |
| `kr_daejeon_employment` | 대전 여성취업넷 자치구별 업종 현황 | [15109436](https://www.data.go.kr/data/15109436/openapi.do) | 10,000 | 자동승인 |

### 지역·환경 8개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| `kr_yongin_welfare` | 용인시 구별 복지시설 명칭과 위치 | [15097222](https://www.data.go.kr/data/15097222/openapi.do) | 10,000 | 자동승인 |
| `kr_yongin_news` | 용인시청 지역 소식과 게시일 | [15097862](https://www.data.go.kr/data/15097862/openapi.do) | 10,000 | 자동승인 |
| `kr_yongin_tourism` | 용인시 구별 관광사업체 상호와 소재지 | [15097226](https://www.data.go.kr/data/15097226/openapi.do) | 10,000 | 자동승인 |
| `kr_sejong_cooling` | 세종시 무더위쉼터 위치와 시설 정보 | [15098376](https://www.data.go.kr/data/15098376/openapi.do) | 5,000 | 심의승인 |
| `kr_yangcheon_parks` | 서울 양천구 공원 현황 | [15111253](https://www.data.go.kr/data/15111253/openapi.do) | 10,000 | 자동승인 |
| `kr_haeundae_parks` | 부산 해운대구 공원명 검색 | [15070837](https://www.data.go.kr/data/15070837/openapi.do) | 10,000 | 심의승인 |
| `kr_sejong_parks` | 세종시 도시공원과 공원 시설 | [15098369](https://www.data.go.kr/data/15098369/openapi.do) | 5,000 | 심의승인 |
| `kr_busan_waste` | 부산 구군별 생활폐기물 발생량 | [15164344](https://www.data.go.kr/data/15164344/openapi.do) | 1,000 | 자동승인 |

### 지원·주거 6개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_gov_benefits`** | 정부24 공공서비스 지원금과 신청 대상, 신청 기한 및 신청 방법 조회 | [15113968](https://www.data.go.kr/data/15113968/openapi.do) | 10,000 | 자동승인 |
| **`kr_apartment_rents`** | 아파트 전월세 실거래가 보증금과 월세 조회. 해당 시군구 계약월 일부 사례 | [15126474](https://www.data.go.kr/data/15126474/openapi.do) | 10,000 | 자동승인 |
| **`kr_apartment_sales`** | 아파트 매매 실거래가와 거래 해제 여부 조회. 해당 시군구 계약월 일부 사례 | [15126469](https://www.data.go.kr/data/15126469/openapi.do) | 10,000 | 자동승인 |
| **`kr_villa_rents`** | 빌라 연립 다세대 전월세 실거래가 보증금과 월세 조회. 해당 시군구 계약월 일부 사례 | [15126473](https://www.data.go.kr/data/15126473/openapi.do) | 10,000 | 자동승인 |
| **`kr_welfare`** | 복지로 중앙부처 복지서비스 지원 대상과 사업 요약 검색 | [15090532](https://www.data.go.kr/data/15090532/openapi.do) | 100 | 자동승인 |
| **`kr_applyhome`** | 청약홈 아파트 분양 공고와 무순위 잔여세대 청약 접수 일정 조회 | [15098547](https://www.data.go.kr/data/15098547/openapi.do) | 40,000 | 심의승인 |

### 의료·안전 7개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_clinics`** | 전국 병원·의원 진료과별 진료 요일과 운영시간, 주소 조회. 당일 접수·재고 확인 불가 | [15000736](https://www.data.go.kr/data/15000736/openapi.do) | 1,000 | 자동승인 |
| **`kr_pharmacies`** | 전국 약국 영업 요일과 운영시간, 주소 조회. 당일 접수·재고 확인 불가 | [15000576](https://www.data.go.kr/data/15000576/openapi.do) | 1,000 | 자동승인 |
| **`kr_emergency_beds`** | 응급실 병원별 보고된 가용 병상 수와 입력 시각 조회. 수용 보장 불가, 응급 시 119 우선 | [15000563](https://www.data.go.kr/data/15000563/openapi.do) | 1,000 | 자동승인 |
| **`kr_otc_drugs`** | 식약처 e약은요 일반의약품 제품명으로 효능·주의사항·보관법 조회. 복용 판단 금지 | [15075057](https://www.data.go.kr/data/15075057/openapi.do) | 10,000 | 심의승인 |
| **`kr_drug_recalls`** | 식약처 의약품 회수·판매중지 대상 제품과 사유 조회 | [15059114](https://www.data.go.kr/data/15059114/openapi.do) | 10,000 | 자동승인 |
| **`kr_aed_locations`** | 전국 자동심장충격기 AED 설치 기관과 상세 위치 조회. 응급 시 119 우선 | [15000652](https://www.data.go.kr/data/15000652/openapi.do) | 1,000 | 자동승인 |
| **`kr_food_recalls`** | 식약처 수입식품 리콜 회수·판매중지 제품과 사유 조회 | [15095378](https://www.data.go.kr/data/15095378/openapi.do) | 10,000 | 심의승인 |

### 거래·사업 1개

| 도구 | 용도 | 서비스 ID | 개발 트래픽 | 운영 |
| --- | --- | --- | ---: | --- |
| **`kr_business_status`** | 국세청 사업자등록번호로 계속사업·휴업·폐업 상태 조회. 사기 여부 판단 불가 | [15081808](https://www.data.go.kr/data/15081808/openapi.do) | 1,000,000 | 자동승인 |
