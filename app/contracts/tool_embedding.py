"""도구 검색에서만 사용하는 공개 업무 유형과 카탈로그 벡터 규격."""

import math
from enum import Enum


class ToolTopic(Enum):
    INTERCITY = "시외버스 시간표"
    EXPRESS = "고속버스 시간표"
    PARKING = "인천공항 주차 현황"


DIMENSIONS = 512


def catalog_vector(values: list[float] | tuple[float, ...]) -> bool:
    return (
        len(values) == DIMENSIONS
        and all(type(v) in (int, float) and -1 <= v <= 1 for v in values)
        and math.isclose(math.hypot(*values), 1, abs_tol=1e-4)
    )
