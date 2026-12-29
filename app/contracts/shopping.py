"""상품 비교 한 단계의 HTTP 본문. 상품명, 식별자, 주소와 화면 내용은 받지 않는다."""

from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, model_validator

from ._base import Contract

# 용량으로 파는 분류만 100mL당 가격을 비교할 수 있다. Android의 목록과 같다.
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


class ShoppingRow(Contract):
    """candidate는 검색 결과, verified는 기기가 상세 화면에서 다시 읽은 상품이다."""

    price: Won
    ml: Milliliters | None
    state: Literal["candidate", "verified"]

    @model_validator(mode="after")
    def check_volume(self) -> Self:
        if self.state == "verified" and self.ml is None:
            raise ValueError("확인한 상품에는 용량이 필요합니다.")
        return self


class ShoppingTurn(Contract):
    """기기가 지금 보고 있는 상품 전체. 이전 관측의 순번은 이어 쓰지 않는다."""

    category: Category
    max_price: Won | None
    min_ml: Milliliters | None
    phase: Literal["search", "results", "approved"]
    rows: list[ShoppingRow] = Field(max_length=MAX_ROWS)

    @model_validator(mode="after")
    def check_rows(self) -> Self:
        if self.phase == "search":
            valid = not self.rows
        elif self.phase == "results":
            valid = bool(self.rows)
        else:
            valid = len(self.rows) == 1 and self.rows[0].state == "verified"
        if not valid:
            raise ValueError("단계와 상품 목록이 맞지 않습니다.")
        for row in self.rows:
            if (self.max_price is not None and row.price > self.max_price) or (
                self.min_ml is not None and row.ml is not None and row.ml < self.min_ml
            ):
                raise ValueError("조건에 맞지 않는 상품입니다.")
        return self


class ShoppingAction(Contract):
    """다음 도구 하나. rows는 현재 목록에서 1부터 센 순번이며 실행 권한을 부여하지 않는다."""

    action: Literal["search", "inspect", "compare", "add", "stop"]
    rows: list[Annotated[StrictInt, Field(ge=1, le=MAX_ROWS)]] = Field(max_length=3)

    @model_validator(mode="after")
    def check_rows(self) -> Self:
        if self.action == "inspect":
            valid = len(self.rows) >= 1
        elif self.action == "compare":
            valid = len(self.rows) >= 2
        else:
            valid = self.rows == ([1] if self.action == "add" else [])
        if not valid or len(set(self.rows)) != len(self.rows):
            raise ValueError("동작과 상품 순번이 맞지 않습니다.")
        return self
