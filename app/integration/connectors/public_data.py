"""공공데이터포털의 승인된 읽기 전용 조회. 키와 원본 응답은 도구 밖으로 보내지 않는다."""

import asyncio
import json
import math
import os
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import partial
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from app.contracts import ToolOutcome

from ._api import ApiAttempt, ProviderError

HOST = "apis.data.go.kr"
ODCLOUD = "api.odcloud.kr"
_APPLYHOME = "/api/ApplyhomeInfoDetailSvc/v1/"
_OD_PATHS = {
    "15113968": "/api/gov24/v3/serviceList",
    "15098547": _APPLYHOME + "getAPTLttotPblancDetail",
    "15081808": "/api/nts-businessman/v1/status",
}
MAX_BYTES = 512 * 1024
# 행안부 미용업 조회는 지역을 좁혀도 첫 응답에 10초 이상 걸릴 수 있다.
EARTHQUAKES = "15000420"
JEONSE_RATES = "15082033"
AIR_QUALITY = "15156659"
_TIMEOUTS = {"/1741000/beauty_salons_v2/info_v2": 16}
# 식약처 e약은요와 복지 서비스의 여러 줄짜리 안내문은 중간에서 자르지 않는다.
_LONG_TEXT = {
    "efcyQesitm",
    "atpnWarnQesitm",
    "atpnQesitm",
    "depositMethodQesitm",
    "지원대상",
    "지원내용",
    "신청방법",
    "servDgst",
}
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


def _today() -> datetime:
    return datetime.now(timezone(timedelta(hours=9)))


def _xml(raw: bytes) -> list[dict[str, str]]:
    # 허용한 공공 API는 UTF-8로만 응답한다. DTD와 외부 엔티티는 필요 없다.
    text = raw.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
        raise ValueError("허용되지 않은 XML")
    if "\x00" in text:
        raise ValueError("잘못된 인코딩")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("공공 API XML 오류") from exc
    if root.tag.split("}")[-1].lower() == "html":
        raise ValueError("잘못된 XML 응답")
    rows = []
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag == "resultCode" and (node.text or "").strip() in {"03", "NODATA_ERROR", "INFO-200"}:
            return []
        if tag in {"returnAuthMsg", "returnReasonCode", "errMsg"} or (
            tag == "resultCode"
            and (node.text or "").strip() not in {"0", "00", "000", "0000", "INFO-000"}
        ):
            raise ProviderError("공공 API 처리 오류")
        if tag in {"item", "servList"}:
            rows.append({k.tag.split("}")[-1]: (k.text or "").strip() for k in node if not len(k)})
    return rows


def _get(
    path: str,
    params: dict,
    *,
    attempt: ApiAttempt,
    host: str = HOST,
    xml: bool = False,
    body: bytes | None = None,
) -> dict | list:
    # 요청 URL에는 인증키가 포함된다. URL을 기록하거나 리디렉션을 따라가지 않는다.
    headers = {"Accept": "application/xml" if xml else "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    with closing(HTTPSConnection(host, timeout=_TIMEOUTS.get(path, 10))) as conn:
        conn.request(
            "GET" if body is None else "POST",
            path + "?" + urlencode(params),
            body=body,
            headers=headers,
        )
        with conn.getresponse() as response:
            attempt.http_status = response.status
            if response.status != 200:
                raise ValueError("공공 API 응답 오류")
            raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("응답 크기 제한 초과")
    if xml:
        return _xml(raw)
    data = json.loads(raw)
    if isinstance(data, dict):
        # 포털 자체의 오류는 200과 함께 다른 모양으로 온다. 빈 결과로 알리지 않는다.
        if "OpenAPI_ServiceResponse" in data:
            raise ProviderError("공공데이터포털 처리 오류")
        envelope = data.get("response", data)
        header = envelope.get("header") if isinstance(envelope, dict) else None
        if isinstance(header, dict) and "resultCode" in header:
            code = str(header["resultCode"])
            if code in {"03", "NODATA_ERROR", "INFO-200"}:
                return []
            if code not in {"0", "00", "000", "0000", "200", "INFO-000"}:
                raise ProviderError("공공 API 처리 오류")
    return data


def _prepare(item: dict, params: dict) -> partial:
    req = item["request"]
    sid = item["source"]["id"]
    url = urlsplit(req["url"])
    path = url.path
    if (
        url.scheme != "https"
        or url.query
        or url.fragment
        or ".." in path
        or not re.fullmatch(r"/[a-zA-Z0-9_][a-zA-Z0-9_./-]*", path)
    ):
        raise ValueError("허용되지 않은 경로")
    if sid in _OD_PATHS:
        if url.netloc != ODCLOUD or path != _OD_PATHS[sid]:
            raise ValueError("허용되지 않은 서비스")
        # 사업자 상태 한 건만 조회한다. 대표자 정보 등 진위 확인용 인자는 받지 않는다.
        if sid == "15081808":
            number = params.pop("business_number", "")
            if req["method"] != "POST" or not re.fullmatch("[0-9]{10}", number):
                raise ValueError("잘못된 사업자 조회")
            return partial(
                _get, path, params, host=ODCLOUD, body=json.dumps({"b_no": [number]}).encode()
            )
        if req["method"] != "GET":
            raise ValueError("잘못된 요청 방식")
        if sid == "15098547" and params.pop("supply", "apt") == "remaining":
            path = _APPLYHOME + "getRemndrLttotPblancDetail"
        return partial(_get, path, params, host=ODCLOUD)
    if url.netloc != HOST or req["method"] != "GET":
        raise ValueError("허용되지 않은 서비스")
    if sid == "15098541":
        # 터미널을 검색하거나, 확인한 두 ID로 시간표를 조회한다.
        route = {"depTerminalId", "arrTerminalId"}
        if "terminalNm" in params:
            if (route | {"depPlandTime"}) & params.keys():
                raise ValueError("터미널 이름만 입력하세요")
            path = "/1613000/SuburbsBusInfo/GetSuberbsBusTrminlList"
        elif not route <= params.keys():
            raise ValueError("출발 및 도착 터미널 ID가 필요합니다")
    if sid == EARTHQUAKES:
        # 기관은 두 날짜를 모두 요구하고 최근 3일만 준다.
        today = _today()
        params.setdefault("fromTmFc", (today - timedelta(days=2)).strftime("%Y%m%d"))
        params.setdefault("toTmFc", today.strftime("%Y%m%d"))
    if req.get("format") == "xml":
        return partial(_get, path, params, xml=True)
    return partial(_get, path, params)


def _select(source_id: str, data):
    """기관이 준 순서대로 앞의 5건만 읽으면 답이 틀리는 조회에서 쓸 항목을 먼저 고른다."""
    body = data.get("body") if isinstance(data, dict) else None
    items = body.get("items") if isinstance(body, dict) else None
    if source_id not in (AIR_QUALITY, JEONSE_RATES) or not isinstance(items, list):
        return data
    if source_id == AIR_QUALITY:
        # 이틀 치 측정값을 오래된 것부터 준다.
        return max(items, key=lambda item: str(item.get("msrmtYmd") or ""), default=[])
    # 취급하지 않는 은행은 금리를 0으로 보낸다.
    rates = [(float(item.get("interest4_1") or 0), item) for item in items]
    return [item for rate, item in sorted(rates, key=lambda x: x[0]) if rate > 0]


def _rows(data, fields: dict, key: str):
    """기관별로 다른 응답에서 허용된 단순 값만 최대 5건 추출한다."""
    rows = []

    def visit(node, depth):
        if depth > 10 or len(rows) >= 5:
            return
        if isinstance(node, dict):
            row = {}
            for field in fields.keys() & node.keys():
                value = node[field]
                if isinstance(value, str):
                    limit = 200
                    if field in _LONG_TEXT:
                        value = re.sub(r"[\r\n\t]+", " ", value).strip()
                        limit = 1500
                    if (
                        len(value) > limit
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
            for key_name, child in node.items():
                if key_name != "header" and isinstance(child, (dict, list)):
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
    if source["id"] == "15098541" and args.get("depPlandTime"):
        today = _today().strftime("%Y%m%d")
        if args["depPlandTime"] != today:
            return "시외버스는 한국 시간 기준 당일 배차만 제공합니다.", ToolOutcome.UNKNOWN
    key = os.environ["PUBLIC_DATA_SERVICE_KEY"].strip()
    params = dict(req["defaults"])
    fields = item["input_schema"]["properties"]
    if "page" in fields:
        # 도구 호출자가 입력하지 않은 선택 인자는 LangChain에서 빠질 수 있다.
        page = args.get("page", fields["page"]["default"])
        if type(page) is not int or page < 1:
            return failure
        args = {**args, "page": page}
    for name, value in args.items():
        # 일부 기관은 선택 조건을 "None" 문자열로 받으면 결과가 0건이 된다.
        if value is None and name in fields:
            if name in item["input_schema"]["required"]:
                return failure
            continue
        if name not in fields or _PRIVATE.search(str(value)) or key in str(value):
            return "공개 조회 조건만 입력하세요.", ToolOutcome.FAILED
        params[req["aliases"].get(name, name)] = value
    params[req["key_param"]] = key
    try:
        timeout = _TIMEOUTS.get(urlsplit(req["url"]).path, 10)
        request = _prepare(item, params)
        provider = "odcloud" if source["id"] in _OD_PATHS else "public_data"
        # 바깥 기한이 먼저 끝나면 작업 스레드가 뒤늦게 성공해도 다시 기록하지 않는다.
        with ApiAttempt(provider, "lookup") as attempt:
            with attempt.response_wait():
                async with asyncio.timeout(timeout + 2):
                    data = await asyncio.to_thread(request, attempt=attempt)
            rows = _rows(_select(source["id"], data), item["output_fields"], key)
            attempt.empty = not rows
            if isinstance(data, dict) and "error" in data:
                attempt.reason = "provider_error"
            elif not isinstance(data, (dict, list)):
                attempt.reason = "parse_error"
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
    if "page" in args:
        result["requested_page"] = args["page"]
    return json.dumps(result, ensure_ascii=False, separators=(",", ":")), ToolOutcome.SUCCEEDED
