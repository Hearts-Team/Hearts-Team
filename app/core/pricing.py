"""표준 추론의 토큰당 나노달러. 단가 출처와 적용 범위는 docs/interfaces.md."""

from dataclasses import dataclass
from fractions import Fraction

from .config import LUNA_MODEL_ID, OPENAI_MODEL_ID


@dataclass(frozen=True)
class Price:
    input: int
    output: int
    read: int | Fraction
    write: int | None
    long_context: bool = False

    def _input_multiplier(self, inputs: int) -> int:
        # 장문 할증은 실행 합계가 아니라 개별 전송의 전체 입력에 따라 결정된다.
        return 2 if self.long_context and inputs > 272_000 else 1

    def standard(self, inputs: int, outputs: int) -> int:
        multiplier = self._input_multiplier(inputs)
        output = self.output * 3 // 2 if multiplier == 2 else self.output
        return inputs * self.input * multiplier + outputs * output

    def savings(self, inputs: int, reads: int, writes: int) -> int | None:
        # SDK의 입력 합계에는 읽기와 쓰기가 이미 들어 있다. 차액만 한 번 반영한다.
        difference = reads * (self.input - self.read)
        if writes:
            if self.write is None:
                return None
            difference += writes * (self.input - self.write)
        return round(difference * self._input_multiplier(inputs))

    def reserve(self, inputs: int, outputs: int) -> int:
        total = self.standard(inputs, outputs)
        # 전송 전에는 읽기 할인을 가정하지 않고 기본 보관 시간의 쓰기 할증을 포함한다.
        if self.write is not None and self.write > self.input:
            total += inputs * (self.write - self.input) * self._input_multiplier(inputs)
        return total


PRICES = {
    ("openai", LUNA_MODEL_ID): Price(100, 500, 10, 125, long_context=True),
    ("openai", OPENAI_MODEL_ID): Price(1000, 5000, 50, 1250, long_context=True),
    ("ap-northeast-2", "global.amazon.ergo-1.0"): Price(1000, 3000, 30, 1250),
    ("ap-northeast-2", "global.amazon.nova-2-lite-v1:0"): Price(360, 2960, 90, 0),
    ("ap-northeast-2", "apac.amazon.nova-lite-v1:0"): Price(71, 284, Fraction(71, 4), None),
}
