"""공공데이터포털의 승인된 읽기 전용 조회. 키와 원본 응답은 도구 밖으로 보내지 않는다."""

import asyncio
import json
import math
import os
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from app.contracts import ToolOutcome

HOST = "apis.data.go.kr"
MAX_BYTES = 512 * 1024
# 임의 URL, 인증 정보, 연락처와 주민등록번호를 공개 조회에 쓰지 않는다.
_PRIVATE = re.compile(
    r"@|://|[\x00-\x1f\x7f]|\b(?:bearer\s|password|servicekey|token|api[_-]?key)"
    r"|(?:^|\D)(?:0\d{1,2}|\+82[ -]?\d{1,2})[ .-]?\d{3,4}[ .-]?\d{4}(?!\d)"
    r"|\b\d{6}-[1-8]\d{6}\b|[a-z0-9_-]{32,}",
    re.I,
)


def approved_ids() -> set[str]:
    if not os.getenv("PUBLIC_DATA_SERVICE_KEY", "").strip():
        return set()
    return {s.strip() for s in os.getenv("PUBLIC_DATA_API_IDS", "").split(",") if s.strip()}


def _get(path: str, params: dict) -> dict | list:
    # URL에 인증키가 들어간다. 요청 URL을 기록하거나 리디렉션을 따라가지 않는다.
    with closing(HTTPSConnection(HOST, timeout=4)) as conn:
        conn.request("GET", path + "?" + urlencode(params), headers={"Accept": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError("공공 API 응답 오류")
            raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("응답 크기 제한 초과")
    return json.loads(raw)


def _rows(data, fields: dict, key: str):
    """기관별로 다른 JSON 응답에서 허용된 단순 값만 최대 5건 추출한다."""
    rows = []

    def visit(node, depth):
        if depth > 10 or len(rows) >= 5:
            return
        if isinstance(node, dict):
            row = {}
            for field in fields.keys() & node.keys():
                value = node[field]
                if isinstance(value, str):
                    if (
                        len(value) > 200
                        or not value.strip()
                        or key in value
                        or _PRIVATE.search(value)
                    ):
                        continue
                elif type(value) not in (int, float) or not math.isfinite(value):
                    continue
                row[field] = value
            if row:
                rows.append(row)
            for child in node.values():
                if isinstance(child, (dict, list)):
                    visit(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                visit(child, depth + 1)

    visit(data, 0)
    return rows


async def lookup(item: dict, args: dict) -> tuple[str, ToolOutcome]:
    source = item["source"]
    req = item["request"]
    failure = ("공공데이터를 확인하지 못했습니다.", ToolOutcome.FAILED)
    if source["id"] not in approved_ids():
        return failure
    prefix = f"https://{HOST}/"
    if req["method"] != "GET" or not req["url"].startswith(prefix):
        return failure
    path = "/" + req["url"].removeprefix(prefix)
    if not re.fullmatch(r"/[a-zA-Z0-9_][a-zA-Z0-9_./-]*", path) or ".." in path:
        return failure
    key = os.environ["PUBLIC_DATA_SERVICE_KEY"].strip()
    params = dict(req["defaults"])
    for name, value in args.items():
        if (
            name not in item["input_schema"]["properties"]
            or _PRIVATE.search(str(value))
            or key in str(value)
        ):
            return "공개 조회 조건만 입력하세요.", ToolOutcome.FAILED
        params[req["aliases"].get(name, name)] = value
    params[req["key_param"]] = key
    try:
        async with asyncio.timeout(6):
            data = await asyncio.to_thread(_get, path, params)
        rows = _rows(data, item["output_fields"], key)
    except (ValueError, OSError, HTTPException, RecursionError, OverflowError):
        return failure
    if not rows:
        return (
            "확인 가능한 공개 항목이 없습니다. 조건과 자료 범위를 확인하세요.",
            ToolOutcome.UNKNOWN,
        )
    result = {
        "source": source["title"],
        "url": source["url"],
        "fields": item["output_fields"],
        "rows": rows,
    }
    return json.dumps(result, ensure_ascii=False), ToolOutcome.SUCCEEDED
