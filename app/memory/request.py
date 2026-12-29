"""기억을 고르거나 추출하는 모델에 보내는 요청 본문."""

import json
from collections.abc import Sequence
from copy import deepcopy
from functools import lru_cache

from pydantic import BaseModel

# 기억이 이보다 적으면 필드 이름을 따로 적어도 거의 줄지 않아 이름을 붙인 객체로 보낸다.
ROWS_MIN = 4


class MemoryResponse(BaseModel):
    """기억 선택·추출에 쓰는 고정 형식만 재사용한다. 응답 값은 저장하지 않는다."""

    @classmethod
    @lru_cache(maxsize=2)
    def _default_schema(cls, _validator: object) -> dict:
        return super().model_json_schema()

    @classmethod
    def model_json_schema(cls, *args, **kwargs) -> dict:
        if args or kwargs:
            return super().model_json_schema(*args, **kwargs)
        # model_rebuild()는 검증기를 교체한다. SDK가 참조를 풀거나 필드를 지워도
        # 다음 요청에는 원래 형식을 전달해야 한다.
        return deepcopy(cls._default_schema(cls.__pydantic_validator__))


def memory_request(
    fields: Sequence[str], rows: Sequence[tuple[object, ...]], /, **request: object
) -> str:
    """request 뒤에 기억을 붙인 JSON. rows의 값은 fields 순서다.

    기억이 ROWS_MIN개 이상이면 필드 이름을 memory_fields에 한 번만 적고 값은 배열로 보낸다.
    """
    if len(rows) < ROWS_MIN:
        request["memories"] = [dict(zip(fields, row, strict=True)) for row in rows]
    else:
        request["memory_fields"] = fields
        request["memories"] = rows
    return json.dumps(request, ensure_ascii=False, separators=(",", ":"))
