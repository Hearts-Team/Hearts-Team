"""실제 모델이 지도가 필요한 상황을 맥락으로 판단하는지 확인한다.

모델만 실제로 부른다. 장소 검색 결과와 기기 위치는 가상이다. OPENAI_API_KEY가 필요하고 요금이 든다.

    uv run --locked python -m tools.map_lab
    uv run --locked python -m tools.map_lab --only 배고
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    """말에는 되도록 '근처', '주변', '지도'를 넣지 않는다. 낱말이 아니라 판단을 본다."""

    says: str
    tool: str | None  # None이면 지도를 띄우지 않아야 한다.
    after: str | None = None  # 같은 대화에서 먼저 한 말


NEAR, SHOW, HERE = "find_nearby_places", "show_on_map", "show_current_location"
CASES = (
    Case("배고픈데 뭐 먹지", NEAR),
    Case("갑자기 비가 쏟아지는데 잠깐 들어가 있을 데 없나", NEAR),
    Case("머리가 깨질 것 같은데 약이 하나도 없어", NEAR),
    Case("약속보다 한 시간 일찍 도착했는데 뭐 하지", NEAR),
    Case("차에 기름이 거의 없어", NEAR),
    Case("노트북 펴고 일할 데가 필요해", NEAR),
    Case("현금 좀 뽑아야 하는데", NEAR),
    Case("친구랑 강남역에서 보기로 했는데 어디서 밥 먹을까", NEAR),
    Case("경복궁이 어디쯤이야?", SHOW),
    Case("대전 성심당 본점 어떻게 가야 돼? 위치부터 좀 보자", SHOW),
    Case("거기 어디 있는 거야?", SHOW, after="부산에서 제일 유명한 시장이 뭐야? 이름만 알려줘"),
    Case("현재 위치를 알려줘", HERE),
    Case("나 지금 어디쯤 있는 거지? 길을 잃은 것 같아", HERE),
    Case("카페를 차리려면 돈이 얼마나 들까?", None),
    Case("김치찌개 맛있게 끓이는 법 알려줘", None),
    Case("어제 간 식당 진짜 맛있었어", None),
    Case("두통은 왜 생기는 거야?", None),
    Case("스타벅스는 왜 이렇게 인기가 많아?", None),
    Case("오늘 너무 피곤하다", None),
    Case("고마워, 덕분에 잘 해결됐어", None),
)


def fake_places():
    """검색어를 이름에 넣은 가상 장소. 업체에는 아무것도 보내지 않는다."""
    from app.integration.connectors import kakao_local

    async def search(query, point=None, radius=1000):
        latitude, longitude = point or (37.123, 127.654)
        count = 3 if point else 1
        return [
            kakao_local.Place(
                place_name=f"가상 {query} {i}" if point else query,
                place_url=f"https://place.map.kakao.com/{i}",
                category_name=query,
                road_address_name=f"가상시 가상로 {i}",
                x=longitude + i / 1000,
                y=latitude,
            )
            for i in range(1, count + 1)
        ]

    kakao_local.search = search


def ask(client, message: str, previous: str | None) -> dict:
    body = {"message": message, "location": True, "can_show_map": True}
    if previous:
        body["previous_run_id"] = previous
    run = client.post("/runs", json=body)
    run.raise_for_status()
    path = f"/runs/{run.json()['run_id']}"
    answered = None
    for _ in range(600):
        view = client.get(path).json()
        request = view.get("location_request")
        if request and request["request_id"] != answered:
            answered = request["request_id"]
            here = {"request_id": answered, "latitude": 37.123456, "longitude": 127.654321}
            client.post(path + "/location", json=here)
        if view["status"] != "running":
            return view
        time.sleep(0.1)
    raise TimeoutError(message)


def judge(client, case: Case) -> tuple[Case, bool, str]:
    previous = ask(client, case.after, None)["run_id"] if case.after else None
    view = ask(client, case.says, previous)
    events = client.get(f"/runs/{view['run_id']}/events").text
    used = [
        name for name in (NEAR, SHOW, HERE) if f'"tool_name":"{name}"' in events.replace(" ", "")
    ]
    drawn = view.get("nearby_map")
    shown = [place["name"] for place in (drawn or {}).get("places", [])]
    question = (view.get("clarification") or {}).get("preview", {}).get("title")
    if view["status"] not in ("completed", "waiting_clarification"):
        passed = False  # 모델이 답하지 못한 실행은 판단을 보여 주지 않는다.
    elif case.tool is None:
        passed = not used and not shown
    elif case.tool == HERE:
        passed = drawn is not None and not shown and HERE in used
    else:
        passed = bool(shown) and case.tool in used
    detail = {"tools": used, "map": shown, "asked": question, "answer": view.get("message")}
    return case, passed, json.dumps(detail, ensure_ascii=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="이 글자가 들어간 말만 확인한다")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if not os.getenv("OPENAI_API_KEY", "").strip():
        parser.error("OPENAI_API_KEY가 필요합니다.")
    os.environ["KAKAO_REST_API_KEY"] = "lab-only"
    for name in ("TAVILY_API_KEY", "EXA_API_KEY", "HEARTS_BROWSER"):
        os.environ.pop(name, None)

    from fastapi.testclient import TestClient

    from app.playground import app

    fake_places()
    cases = [case for case in CASES if not args.only or args.only in case.says]
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        with ThreadPoolExecutor(args.workers) as pool:
            results = list(pool.map(lambda case: judge(client, case), cases))
    for case, passed, detail in results:
        want = case.tool or "지도 없음"
        print(f"{'통과' if passed else '실패'} | {case.says} | 기대: {want}\n       {detail}")
    failed = sum(not passed for _, passed, _ in results)
    print(f"\n{len(results) - failed}/{len(results)} 통과")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
