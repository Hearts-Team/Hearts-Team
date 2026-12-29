"""쓱닷컴에서 기기가 관찰한 상품과 모델이 고른 다음 행동 하나."""

import re
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StrictBool, StrictInt, model_validator

from ._base import Contract, NonBlank

# 100mL 또는 100g당 가격을 비교하는 상품 종류다. Android의 목록과 같다.
Category = Literal[
    "바디워시",
    "샴푸",
    "린스",
    "컨디셔너",
    "트리트먼트",
    "핸드워시",
    "폼클렌징",
    "바디로션",
    "핸드크림",
    "선크림",
]
Won = Annotated[StrictInt, Field(ge=1, le=99_999_999)]
Milliliters = Annotated[StrictInt, Field(ge=1, le=999_999)]
MAX_ROWS = 12
Direction = Literal["down", "up"]
Action = Literal["search", "scroll", "open", "compare", "add", "stop"]
RowNumber = Annotated[StrictInt, Field(ge=1, le=MAX_ROWS)]


def _public_query(value: str) -> str:
    # 기기 입력과 같은 기준을 쓴다. 계약 모듈을 읽을 때 화면 판단 모듈까지 불러오지 않는다.
    from app.interaction.mobile_use import PRIVATE

    if PRIVATE.search(value):
        raise ValueError("검색어에 개인정보를 넣을 수 없습니다.")
    return value


Query = Annotated[str, Field(max_length=40), AfterValidator(_public_query)]


class ShoppingRow(Contract):
    """검색 결과(candidate)도 ml을 알면 비교한다. 담기 전에는 상세 확인(verified)이 필요하다."""

    title: str = Field(min_length=1, max_length=200)
    price: Won
    ml: Milliliters | None
    state: Literal["candidate", "verified"]
    on_screen: StrictBool

    @model_validator(mode="after")
    def check_volume(self) -> Self:
        if self.state == "verified" and self.ml is None:
            raise ValueError("확인한 상품에는 용량이 필요합니다.")
        return self


class ShoppingHistory(Contract):
    """이미 실행한 행동의 순번은 그때의 목록을 기준으로 한다."""

    action: Action
    query: Query | None
    rows: list[RowNumber] = Field(max_length=3)

    @model_validator(mode="after")
    def check_arguments(self) -> Self:
        if (self.action == "search") != (self.query is not None):
            raise ValueError("검색할 때만 검색어가 필요합니다.")
        if self.action == "open":
            valid = len(self.rows) == 1
        elif self.action == "compare":
            valid = len(self.rows) >= 2 and len(set(self.rows)) == len(self.rows)
        elif self.action == "add":
            valid = self.rows == [1]
        else:
            valid = not self.rows
        if not valid:
            raise ValueError("행동과 상품 순번이 맞지 않습니다.")
        return self


class ShoppingTurn(Contract):
    """기기가 지금 보고 있는 상품 전체. 이전 관측의 순번은 이어 쓰지 않는다."""

    goal: NonBlank = Field(min_length=1, max_length=400)
    category: Category
    page: Literal["start", "results", "product", "approved"]
    query: Query | None
    max_price: Won | None
    min_ml: Milliliters | None
    rows: list[ShoppingRow] = Field(max_length=MAX_ROWS)
    can_scroll: list[Direction] = Field(max_length=2)
    history: list[ShoppingHistory] = Field(max_length=24)
    visits_left: StrictInt = Field(ge=0, le=8)

    @model_validator(mode="after")
    def check_page(self) -> Self:
        if (self.page == "start") != (self.query is None):
            raise ValueError("검색 전 화면에서만 검색어가 없어야 합니다.")
        if self.page == "start" and self.rows:
            raise ValueError("검색 전에는 상품이 없습니다.")
        if self.page == "approved" and (len(self.rows) != 1 or self.rows[0].state != "verified"):
            raise ValueError("승인한 상품 한 개만 보냅니다.")
        if self.can_scroll and (
            self.page in ("start", "approved") or len(set(self.can_scroll)) != len(self.can_scroll)
        ):
            raise ValueError("스크롤 방향을 확인하세요.")
        for row in self.rows:
            if (self.max_price is not None and row.price > self.max_price) or (
                self.min_ml is not None and row.ml is not None and row.ml < self.min_ml
            ):
                raise ValueError("조건에 맞지 않는 상품입니다.")
        return self


class ShoppingAction(ShoppingHistory):
    """이번 목록에서 실행할 행동 하나. note는 화면에 표시할 설명일 뿐이다."""

    max_price: Won | None
    min_ml: Milliliters | None
    direction: Direction | None
    note: str = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def check_action(self) -> Self:
        if self.query is not None:
            if not re.fullmatch(r"[가-힣A-Za-z0-9 ]{2,40}", self.query):
                raise ValueError("검색어 형식을 확인하세요.")
        elif self.max_price is not None or self.min_ml is not None:
            raise ValueError("검색할 때만 가격과 용량 조건을 정합니다.")
        if (self.action == "scroll") != (self.direction is not None):
            raise ValueError("스크롤할 때만 방향이 필요합니다.")
        if (
            not self.note.isprintable()
            or not re.search(r"[가-힣]", self.note)
            or re.search(r"\d{9}|://|www\.|[a-z0-9-]+\.[a-z]{2,}\b", self.note, re.I)
        ):
            raise ValueError("화면에 표시할 설명을 확인하세요.")
        return self
