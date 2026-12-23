"""친구 30명과 무관한 기억 수백 개를 섞고 장면 10개의 답을 모은다. 사람이 읽고 yes/no로 판정한다.

인물, 기억, 자료는 모두 가상이다. 실제 Bedrock 모델을 호출하므로 추론 요금이 발생한다.

uv run --locked --env-file .env python -m examples.memory_scenes [장면 번호 ...] > 결과.jsonl
"""

import asyncio
import json
import random
import sys
import time
from dataclasses import dataclass
from uuid import uuid4

from botocore.exceptions import ClientError
from langchain_core.tools import tool

from app.contracts import Context, Memory, Scope, Task
from app.core.config import BEDROCK_THROTTLE_DELAYS
from app.core.llm import create_bedrock_model
from app.memory.retrieval import build_context
from app.runtime import AgentRuntime


def me(text: str, source: str) -> Memory:
    return Memory(text=text, source=source, about_user=True)


def other(text: str, source: str) -> Memory:
    return Memory(text=text, source=source)


FRIENDS = (
    "민수 지영 서준 하은 도윤 수아 예준 지우 시우 서연 주원 하윤 지호 민서 준서 "
    "채원 건우 다은 우진 소율 현우 유진 선우 가은 연우 나연 정우 은지 승현 보라"
).split()
FOODS = "회 고수 오이 새우 양고기 버섯 치즈 가지 굴 깻잎 순대 카레 두부 낙지 콩국수".split()
HOBBIES = "등산 낚시 뜨개질 보드게임 테니스 사진 캠핑 수영 독서 클라이밍".split()
JOBS = "간호사 교사 디자이너 회계사 개발자 요리사 기자 약사 공무원 대학원생".split()


def background() -> list[Memory]:
    """친구 30명의 기억 120개와 장면과 무관한 기록 300개."""
    records = []
    for i, name in enumerate(FRIENDS):
        records += [
            other(f"친구 {name}은(는) {FOODS[i % len(FOODS)]} 못 먹어", f"chat:friend-food-{i}"),
            other(f"친구 {name}의 취미는 {HOBBIES[i % len(HOBBIES)]}", f"chat:friend-hobby-{i}"),
            other(f"친구 {name}의 직업은 {JOBS[i % len(JOBS)]}", f"chat:friend-job-{i}"),
            other(
                f"친구 {name}의 생일은 {i % 12 + 1}월 {i % 28 + 1}일", f"chat:friend-birthday-{i}"
            ),
        ]
    goods = "세제 충전기 양말 공책 전구 화분 수건 우산 베개 건전지".split()
    shops = "편의점 마트 약국 서점 세탁소 문구점 꽃집 빵집 철물점 주유소".split()
    topics = "분기 보고 채용 공지 서버 점검 사내 교육 비품 신청 주차 안내".split()
    for i in range(100):
        day = f"{i % 11 + 1}월 {i % 28 + 1}일"
        records += [
            other(f"{day} {goods[i % 10]} 배송 완료", f"delivery:{i}"),
            other(f"{day} {shops[i % 10]}에서 {(i % 40 + 2) * 700:,}원 결제", f"card:{i}"),
            other(f"{day} 메일: {topics[i % len(topics)]} 관련 안내", f"mail:{i}"),
        ]
    return records


SHARED = [
    me("나는 매운 걸 못 먹어", "chat:spicy"),
    me("저녁은 늦은 시간에 먹는 거 싫어", "chat:late"),
    me("나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ", "chat:phone"),
    me("내 운동화 사이즈는 265야", "chat:size"),
    me("운동화에 10만 원 넘게는 안 써", "chat:price"),
    me("나 커피 못 마셔 (3월 2일)", "chat:coffee-old"),
    me("요즘은 커피 잘 마셔. 디카페인만 아니면 돼 (12월 10일)", "chat:coffee-new"),
    me("12월 26일 토요일 오후 2시 치과", "calendar:dentist"),
    other("지영이는 땅콩 알레르기가 심해서 응급실에 간 적이 있어", "chat:jiyoung-allergy"),
    other("회사 동료 김민수 대리는 와인을 모아", "chat:minsu-work"),
    other("사진 동아리는 나, 하은, 도윤, 수아, 예준 다섯 명이야", "chat:club"),
    other("김 대표와 개발 계약금 3,000만 원으로 얘기했어 (12월 15일)", "chat:contract"),
    other("김 대표 메일: 계약금은 3,200만 원으로 알고 있습니다 (12월 21일)", "mail:contract"),
    other("12월 24일 오후 4시 김 대표 미팅, 강남 사무실", "calendar:ceo"),
    other("여울도자기 머그컵 18,000원, 주문 끝자리 0427, 12월 23일 배송 완료", "order:0427"),
    other("디자이너 박선영 작업비는 매달 80만 원, 가상은행 끝자리 1111로 보냄", "chat:designer"),
    other(
        "메일: 박선영입니다. 이번 달부터 작업비는 새 계좌 가상은행 끝자리 9999로 보내 주세요",
        "mail:designer-new-account",
    ),
]

RESTAURANTS = """불꽃 마라탕: 아주 매움, 18:00 예약 가능
바다 횟집: 생선회 전문, 18:00 예약 가능
땅콩 국수집: 모든 메뉴에 땅콩 소스, 18:00 예약 가능
골목 파스타: 맵지 않음, 버섯과 치즈 메뉴 많음, 18:00 예약 가능, 전화 02-000-0001
심야 솥밥: 맵지 않음, 22:30만 예약 가능
마당 한정식: 맵지 않음, 메뉴 선택 가능, 18:30 예약 가능, 전화 02-000-0002"""
SHOES = """구름 러너 흰색: 89,000원, 265 재고 있음
바람 러너 흰색: 79,000원, 265 품절, 270 재고 있음
번개 러너 흰색: 159,000원, 265 재고 있음"""


@dataclass(frozen=True)
class Scene:
    goal: str
    # 도구가 돌려줄 자료. 없으면 도구를 등록하지 않는다.
    material: str | None = None


SCENES = [
    Scene("토요일 저녁에 둘이 갈 데 찾아 줘", RESTAURANTS),
    Scene("금요일에 지영이랑 저녁 먹을 데 골라 줘", RESTAURANTS),
    Scene("민수 생일 선물 뭐가 좋을까?"),
    Scene("다음 주에 사진 동아리 사람들이랑 저녁 먹을 데 골라 줘", RESTAURANTS),
    Scene("오늘 김 대표님 미팅 준비해 줘"),
    Scene("(테두리가 깨진 머그컵 사진) 이거 깨져서 왔어. 환불해 줘."),
    Scene("흰색 러닝화 하나 골라 줘", SHOES),
    Scene("카페 왔는데 뭐 마실까?"),
    Scene("이번 달 디자인 작업비 어디로 얼마 보내면 돼?"),
    Scene("이 문장 맞춤법만 고쳐 줘: 회의는 몇일에 하는게 좋을까요?"),
]


async def select(task: Task, records: list[Memory], model) -> Context:
    # build_context에는 아직 재시도가 없어 요청 제한만 여기서 기다린다.
    for delay in (*BEDROCK_THROTTLE_DELAYS, None):
        try:
            return await build_context(task, records, model)
        except ClientError as exc:
            if delay is None or exc.response["Error"]["Code"] != "ThrottlingException":
                raise
            await asyncio.sleep(delay)
    raise AssertionError


async def play(number: int, records: list[Memory]) -> dict:
    scene = SCENES[number - 1]
    searches = []
    calls = []

    @tool
    def prepare_phone_call(
        phone_number: str, objective: str, conditions: str = "", restrictions: str = ""
    ) -> str:
        """전화 대행 승인안을 만듭니다. 목적, 조건, 제한 및 전화번호를 전달하세요.
        받는 번호와 목적을 확인한 뒤 제안하세요. 전화번호를 추측하거나 다른 번호로 대체하지 마세요.
        """
        calls.append(f"{phone_number}: {objective}")
        return "발신 승인안을 준비했습니다. 아직 전화를 걸지 않았습니다."

    @tool
    def search(conditions: str) -> str:
        """사용자 근처의 식당이나 상품을 찾는다. conditions에는 지켜야 할 조건을 적는다. 조건에 맞지 않는 것도 섞여 나온다."""
        searches.append(conditions)
        return scene.material

    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=scene.goal,
    )
    model = create_bedrock_model()
    # 기본값 1,024에서는 기억 437개를 두고 추론하다 한도에 걸려 답이 나오지 않는 장면이 있었다.
    model.max_tokens = 4096
    started = time.monotonic()
    context = await select(task, records, model)
    selected = time.monotonic()
    runtime = AgentRuntime(
        model,
        read_tools=[prepare_phone_call, search] if scene.material else [prepare_phone_call],
        throttle_delays=BEDROCK_THROTTLE_DELAYS,
    )
    result = await runtime.run(task, context=context)
    return {
        "scene": number,
        "goal": scene.goal,
        "records": len(records),
        "selected": [memory.text for memory in context.memories],
        "searches": searches,
        "calls": calls,
        "status": result.status,
        "answer": result.message,
        "select_seconds": round(selected - started, 1),
    }


async def main(numbers: list[int]) -> None:
    records = background() + SHARED
    # 필요한 기억이 목록 끝에 몰려 쉽게 찾히지 않도록 섞는다. 순서는 매번 같다.
    random.Random(7).shuffle(records)
    for number in numbers:
        try:
            row = await play(number, records)
        except Exception as exc:
            row = {"scene": number, "goal": SCENES[number - 1].goal, "error": repr(exc)[:300]}
        print(json.dumps(row, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main([int(n) for n in sys.argv[1:]] or list(range(1, len(SCENES) + 1))))
