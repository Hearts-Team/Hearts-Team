"""네이버 쇼핑에서 생활용품 하나를 장바구니에 담으라는 말에서만 검색어를 얻는다."""

import re
import unicodedata

from langchain_core.exceptions import OutputParserException
from pydantic import ValidationError

from app.contracts.mobile_use import RouteRequest
from app.core.usage import UsageTracker
from app.interaction import mobile_route

# 브랜드나 개인 사정이 드러나지 않는 일반 상품명만 둔다. 값은 부르는 다른 이름이다.
_ITEMS = {
    "바디워시": ("보디워시",),
    "샴푸": (),
    "린스": (),
    "컨디셔너": (),
    "트리트먼트": (),
    "핸드워시": (),
    "비누": (),
    "폼클렌징": ("클렌징폼",),
    "바디로션": ("보디로션",),
    "핸드크림": (),
    "선크림": (),
    "치약": (),
    "칫솔": (),
    "치실": (),
    "샤워볼": (),
    "면봉": (),
    "화장솜": (),
}
_QUERIES = {name: query for query, others in _ITEMS.items() for name in (query, *others)}
_APPS = {"네이버쇼핑", "네이버플러스스토어", "플러스스토어"}

# 정해 둔 공개 단어로만 이루어진 말인지 확인한다. 다른 말이 섞이면 모델에도 보내지 않는다.
_APP = r"(?:네이버 ?쇼핑|(?:네이버 ?)?플러스 ?스토어)(?: ?앱)?(?:에서|에)?"
_ITEM = (
    "(?P<item>"
    # '바디 워시'처럼 띄어 말한 이름도 받는다.
    + "|".join(" ?".join(name) for name in _QUERIES)
    + ")[을를]?(?: 좀)?"
)
_ONE = r"(?:딱 ?)?(?:하나|(?:한|1) ?(?:개|통|병))(?:만|를|을)?(?: 좀)?"
_GIVE = r"(?:줘|줘요|줘라|주라|주세요|(?:줄래|줄래요|주실래요)\??)"
_BUY = (
    rf"(?:(?:사|사다|구매 ?해|구입 ?해|담아|장바구니에 ?(?:담아|넣어)) ?{_GIVE}"
    r"|장바구니에 ?(?:담아|넣어))"
)
_REQUESTS = tuple(
    re.compile(rf"(?:[허하]츠야,? ?)?{' ?'.join(parts)} ?{_BUY}[.!~]*")
    for parts in ((_APP, _ITEM, _ONE), (_ITEM, _ONE, _APP), (_ITEM, _APP, _ONE))
)


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFC", text).split())


def _query(message: str) -> str | None:
    for pattern in _REQUESTS:
        if match := pattern.fullmatch(message):
            return _QUERIES[_compact(match["item"])]
    return None


async def shopping_query(text: str, *, model, tracker: UsageTracker) -> str | None:
    """담아도 되는 요청이면 검색어를, 아니면 None을 준다. 모델 호출 오류는 그대로 올린다."""
    message = " ".join(unicodedata.normalize("NFC", text).split())
    query = _query(message)
    if query is None:
        return None
    try:
        route = await mobile_route.classify(
            RouteRequest(message=message), tracker, model=model, cart_only=True
        )
    except (ValidationError, OutputParserException):
        # 형식이 틀린 판단은 허락으로 보지 않는다.
        return None
    if (
        route.kind != "device"
        or _compact(route.app).removesuffix("앱") not in _APPS
        or route.cart_quantity != 1
        or _compact(route.goal) != _compact(message)
    ):
        return None
    return query
