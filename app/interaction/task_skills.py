"""사용자 지시에서 고르는 업무별 확인 기준. 화면이나 도구 권한을 해석하지 않는다."""

import re

# 같은 수준의 업무가 겹치면 하나를 임의로 고르지 않는다. 검색은 더 구체적인 업무가 없을 때만 쓴다.
_SKILLS = {
    "shopping/review": (
        r"주문서|결제직전|결제전(?:단계|화면)|\bcheckout\b|\border review\b",
        "담기, 장바구니 확인, 주문서 조회, 주문 확정은 서로 다른 결과다. 주문서 조회에는 실제 주문서의 "
        "제목과 주문 내역 등 화면 근거가 필요하다. 진입 버튼이나 최소 금액 안내만으로 도달했다고 보지 않는다.",
    ),
    "shopping/compare": (
        r"최저가|가격|얼마야|배송비|단가|상품비교|\b(?:prices?|cheapest|pricing)\b",
        "상품명·용량·옵션·묶음 수를 맞추고 표시 가격과 결제 총액을 구분한다. 최저가를 요청하면 "
        "비교한 판매처와 배송비·할인 조건을 확인하고 보지 못한 범위는 구분한다.",
    ),
    "maps/route": (
        r"길찾기|가는법|경유지|이동경로|대중교통|환승|\b(?:directions|route)\b",
        "출발지와 목적지의 지점·순서, 교통수단, 경유지, 기준 시각을 요청과 대조한다. "
        "장소가 검색된 것과 실제 이동 경로가 나온 것을 구분한다.",
    ),
    "travel/timetable": (
        r"시간표|열차조회|출발시간|\btimetable\b",
        "출발·도착 지점과 날짜, 시간대, 편명을 대조한다. 조회한 운행 시간과 예약 가능한 좌석은 다른 정보다.",
    ),
    "research/source": (
        r"출처|원문|공식홈페이지|공식문서|\b(?:sources?|official documentation)\b",
        "요청한 발행처와 문서 제목·날짜를 원문에서 대조한다. 검색 요약과 실제 본문을 구분하고 "
        "요청한 사실이 어느 문구에 있는지 확인한다.",
    ),
    "calculator/evaluate": (
        r"계산기|\bcalculator\b",
        "표시된 수식과 요청한 연산 순서를 대조하고 이미 반영된 숫자와 연산자를 중복 입력하지 않는다. "
        "수식 입력 상태와 계산 결과를 구분한다.",
    ),
}
_CART = (
    "상품명·옵션·수량과 요청한 범위를 대조한다. 조회와 담기는 다르다. 필수 옵션은 묶음별로 확인하고 "
    "선택을 맡긴 경우에만 조건 안에서 고른다. 임의로 상품을 대체하지 않는다. 담기 알림이나 개수 증가는 "
    "담기만 뒷받침한다. 장바구니 내용 확인에는 실제 상품 행과 수량을 보고 다른 탭과 추천을 구분한다."
)
_FOOD = (
    "요청한 가게·메뉴·단품과 세트·필수 옵션·수량을 대조한다. 선택을 맡긴 경우에만 영업 중인 가게와 "
    "조건에 맞는 구성을 고른다. 최소 주문 금액 때문에 상품을 더하거나 다른 종류로 바꾸지 않는다. "
    "담기와 주문 가능 여부는 다르다."
)
_SEARCH = (
    "요청한 검색어와 범위가 적용된 결과인지 확인한다. 추천 검색어·최근 기록·광고와 실제 결과를 구분한다. "
    "상세 조회라면 같은 이름의 다른 항목이 아닌지 제목과 주변 정보를 대조한다."
)


def task_skill(goal: str) -> dict[str, str] | None:
    """화면이나 URL 대신 사용자의 요청에서 한 건을 고른다."""
    text = re.sub(r"https?://\S+", " ", goal.casefold())
    # 영문 단어 경계를 유지하면서 한국어 띄어쓰기 차이를 없앤다.
    text = re.sub(r"(?<=[가-힣])\s+(?=[가-힣])", "", text)
    selected = None
    for key, (pattern, hint) in _SKILLS.items():
        if re.search(pattern, text):
            if selected:
                return None
            selected = {"id": key, "hint": hint}
    if selected:
        return selected
    if re.search(r"음식주문|배달음식|최소주문|필수옵션|메뉴.{0,16}담|\bfood delivery\b", text):
        return {"id": "food/order", "hint": _FOOD}
    if re.search(r"장바구니|담(?:아|기|고|을|자|은|긴|았)|\b(?:cart|basket)\b", text):
        return {"id": "shopping/cart", "hint": _CART}
    if re.search(r"검색|찾아|상세화면|상세보기|\b(?:search|find)\b", text):
        return {"id": "search/lookup", "hint": _SEARCH}
    return None
