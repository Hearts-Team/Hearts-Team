"""기억을 고르거나 추출하는 모델에 보내는 요청 본문."""

import json
from collections.abc import Sequence

# 기억이 이보다 적으면 필드 이름을 따로 적어도 거의 줄지 않아 이름을 붙인 객체로 보낸다.
ROWS_MIN = 4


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
