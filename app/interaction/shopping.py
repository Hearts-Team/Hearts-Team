"""상품 비교의 다음 도구를 모델이 고른다. 서버는 선택을 검사할 뿐 대신 고르지 않는다."""

import json
from itertools import chain, pairwise

from langchain_core.messages import HumanMessage, SystemMessage

from app.contracts.shopping import ShoppingAction, ShoppingTurn
from app.core import gateway
from app.core.config import ModelRole
from app.core.usage import UsageTracker

RULES = """너는 휴대폰에서 상품을 비교하는 에이전트다. 현재 관측을 보고 다음 도구 하나만 고른다.
목표는 사용자가 허락한 category에서 조건에 맞고 100mL당 가격이 가장 낮은 상품을 찾는 것이다.
관측은 매번 새 목록이다. rows의 순번(row)은 이번 관측에서만 유효하다. 가격은 원, 용량은 mL다.
won_per_100ml은 100mL당 가격이고 용량을 모르면 null이다. 값이 비슷해도 끝자리까지 비교한다.
candidate는 검색 결과에서 읽은 값이라 틀릴 수 있다. verified는 상세 화면에서 다시 확인한 값이다.

phase별로 쓸 수 있는 도구:
- search: search는 허락받은 category를 검색한다. rows는 []이다.
- results:
  inspect는 candidate 1~3개의 상세 화면을 열어 가격과 용량을 확인한다. rows에 그 순번을 넣는다.
  compare는 verified 2~3개를 사용자에게 보여 주고 고르게 한다. rows는 won_per_100ml이 낮은
  순서다. 첫 순번은 모든 verified 중 가장 낮아야 한다. 값이 같으면 어느 쪽이 먼저여도 된다.
- approved: 사용자가 이 상품 한 개를 담도록 승인했다. add는 이 상품을 장바구니에 담는다.
  rows는 [1]이다.
- 어느 단계에서든 진행할 근거가 없으면 stop을 고른다. rows는 []이다.

results에서는 더 확인할지 지금 보여 줄지 스스로 판단한다. 확인하지 않은 candidate가 더 저렴할 수
있거나 용량을 모르면 inspect를 고려한다. 상세 확인은 비교 한 번에 모두 8개까지만 할 수 있으므로
가능성이 높은 상품부터 고른다. verified가 2개 이상이고 더 확인할 이유가 없으면 compare를 고른다.
verified가 2개보다 적고 확인할 candidate도 없으면 stop을 고른다."""

TOOLS = {"search": ("search",), "results": ("inspect", "compare"), "approved": ("add",)}


def _evidence(turn: ShoppingTurn) -> str:
    data = turn.model_dump()
    for number, row in enumerate(data["rows"], 1):
        # 반올림하면 다른 단가가 같아 보인다. 허용 범위의 나눗셈은 단가의 순서와 동률을 보존한다.
        row["won_per_100ml"] = row["price"] * 100 / row["ml"] if row["ml"] else None
        row["row"] = number
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _check(choice: ShoppingAction, turn: ShoppingTurn) -> None:
    """현재 관측에서 할 수 없는 선택이면 거부한다. 다른 상품으로 바꾸지 않는다."""
    if choice.action == "stop":
        return
    if choice.action not in TOOLS[turn.phase]:
        raise ValueError("현재 단계에서 쓸 수 없는 도구입니다.")
    if choice.action == "inspect":
        candidates = {n for n, row in enumerate(turn.rows, 1) if row.state == "candidate"}
        if not candidates.issuperset(choice.rows):
            raise ValueError("확인할 수 있는 후보가 아닙니다.")
    elif choice.action == "compare":
        verified = {
            n: (row.price, row.ml)
            for n, row in enumerate(turn.rows, 1)
            if row.state == "verified" and row.ml is not None
        }
        if not verified.keys() >= set(choice.rows):
            raise ValueError("상세 화면에서 확인한 상품이 아닙니다.")
        picked = [verified[n] for n in choice.rows]
        ordered = chain(pairwise(picked), ((picked[0], other) for other in verified.values()))
        # 나누지 않고 정수끼리 곱해 비교한다.
        if any(price * other_ml > other * ml for (price, ml), (other, other_ml) in ordered):
            raise ValueError("100mL당 가격 순서가 아닙니다.")


async def choose(turn: ShoppingTurn, tracker: UsageTracker) -> ShoppingAction:
    """관측 한 번에 모델을 한 번만 부른다. 잘못된 선택도 다시 묻지 않는다."""
    choice = await gateway.structured(
        role=ModelRole.TOOL_SELECT,
        context=tracker,
        schema=ShoppingAction,
        messages=[SystemMessage(content=RULES), HumanMessage(content=_evidence(turn))],
        delays=(),
    )
    _check(choice, turn)
    return choice
