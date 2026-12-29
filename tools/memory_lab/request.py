"""모델 대역이 받은 기억을 전송 형식과 관계없이 같은 형태로 읽는다."""

import json


def read_memory_request(text: str) -> dict:
    request = json.loads(text)
    if "memory_fields" not in request:
        return request

    fields = request.pop("memory_fields")
    if fields not in (["id", "text"], ["id", "text", "source", "about_user"]):
        raise ValueError("기억 요청의 열 이름이나 순서가 다릅니다.")
    rows = request["memories"]
    for i, row in enumerate(rows):
        rows[i] = dict(zip(fields, row, strict=True))
    return request
