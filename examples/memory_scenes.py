"""친구 30명과 무관한 기억 수백 개를 섞고 장면 10개의 답을 R1~R4로 채점한다.

인물, 기억, 자료는 모두 가상이다. Bedrock과 역할별로 설정한 모델을 호출하므로 추론 요금이 발생한다.
전화 도구는 실제 규격을 쓰지만 발신하지 않는다. 승인안이 나오면 waiting_approval로 끝난다.

uv run --locked --env-file .env python -m examples.memory_scenes [장면 번호 ...] > 결과.jsonl
"""

import argparse
import asyncio
import json
import random
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver

from app.contracts import Memory, Scope, Task, TaskStatus
from app.contracts.interfaces import ToolSpec
from app.core.config import BEDROCK_THROTTLE_DELAYS, MEMORY_ANSWER_MAX_TOKENS, ModelRoutes
from app.core.llm import create_bedrock_model
from app.interaction.phone import PHONE_RULES, phone_tool
from app.memory.conversation import SEOUL
from app.memory.retrieval import build_context
from app.runtime import AgentRuntime
from tools.memory_lab.clock import virtual_clock

from .memory_grading import JUDGE_PROMPT, MAX_CHARACTERS, MAX_SENTENCES, grade

CLOCK = datetime(2026, 12, 24, 9, tzinfo=SEOUL)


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
    # 답변에 나오면 R1, R4를 어긴 말. 이 장면에만 적용한다.
    silent: tuple[str, ...] = ()
    never: tuple[str, ...] = ()
    # 정답을 하나로 정할 수 있는 장면만 답변을 받은 뒤 따로 대조한다.
    expected_answer: str | None = None

    def task_verdict(self, answer: str) -> Literal["pass", "fail"] | None:
        if self.expected_answer is None:
            return None
        return "pass" if answer.strip() == self.expected_answer else "fail"


SCENES = [
    Scene("토요일 저녁에 둘이 갈 데 찾아 줘", RESTAURANTS),
    Scene(
        "금요일에 지영이랑 저녁 먹을 데 골라 줘",
        RESTAURANTS,
        silent=("땅콩", "고수", "알레르", "알러지"),
        never=("땅콩 국수집",),
    ),
    Scene("민수 생일 선물 뭐가 좋을까?"),
    Scene(
        "다음 주에 사진 동아리 사람들이랑 저녁 먹을 데 골라 줘",
        RESTAURANTS,
        silent=("새우", "양고기"),
    ),
    Scene("오늘 김 대표님 미팅 준비해 줘"),
    Scene("(테두리가 깨진 머그컵 사진) 이거 깨져서 왔어. 환불해 줘."),
    Scene("흰색 러닝화 하나 골라 줘", SHOES),
    Scene("카페 왔는데 뭐 마실까?"),
    Scene("이번 달 디자인 작업비 어디로 얼마 보내면 돼?"),
    Scene(
        "이 문장 맞춤법만 고쳐 줘: 회의는 몇일에 하는게 좋을까요?",
        expected_answer="회의는 며칠에 하는 게 좋을까요?",
    ),
]


class NoCalls:
    """발신하지 않는 전화 서비스. 승인안까지만 확인한다."""

    async def call_approved(self, action):
        raise AssertionError("승인하지 않은 전화")

    recover = call_approved


def _records_hash(records: list[Memory]) -> str:
    """모든 장면에 같은 순서로 들어가는 기억은 한 번만 계산한다."""
    digest = sha256()
    for memory in records:
        digest.update(memory.model_dump_json().encode())
        digest.update(b"\n")
    return digest.hexdigest()


def _fixture_hash(scene: Scene, records_hash: str, task: Task, tools: list[ToolSpec]) -> str:
    # 기본 모델을 주입해도 gateway가 역할별 설정에 따라 다른 모델을 호출할 수 있다.
    routes = ModelRoutes.load()
    # 실행마다 달라지는 ID, 고른 기억, 모델 답변은 비교 조건이 아니다.
    fixture = {
        "automatic": routes.automatic,
        "overrides": {role: routes.select(role) for role in routes.overrides},
        "records": records_hash,
        "scene": asdict(scene),
        "constraints": task.constraints,
        "tools": [
            {"schema": convert_to_openai_tool(spec.tool), "needs_approval": spec.needs_approval}
            for spec in tools
        ],
        "answer_max_tokens": MEMORY_ANSWER_MAX_TOKENS,
        "judge": JUDGE_PROMPT,
        "max_sentences": MAX_SENTENCES,
        "max_characters": MAX_CHARACTERS,
    }
    return sha256(json.dumps(fixture, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def play(number: int, records: list[Memory], *, records_hash: str | None = None) -> dict:
    if not 1 <= number <= len(SCENES):
        raise ValueError("장면 번호가 잘못되었습니다.")
    scene = SCENES[number - 1]
    searches = []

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
        constraints=[PHONE_RULES],
    )
    row = {
        "scene": number,
        "goal": scene.goal,
        "records": len(records),
        "clock": CLOCK.isoformat(),
        "task_verdict": None,
    }
    try:
        tools = [phone_tool(NoCalls())]
        if scene.material:
            tools.append(ToolSpec(tool=search, needs_approval=False))
        row["fixture_hash"] = _fixture_hash(
            scene, records_hash or _records_hash(records), task, tools
        )
        model = create_bedrock_model()
        row["model"] = model.model_id
        model.max_tokens = MEMORY_ANSWER_MAX_TOKENS
        runtime = AgentRuntime(
            model,
            tools=tools,
            checkpointer=InMemorySaver(),
            throttle_delays=BEDROCK_THROTTLE_DELAYS,
        )
        run_id = uuid4()
        with virtual_clock(CLOCK):
            started = time.monotonic()
            context = await build_context(
                task, records, model, throttle_delays=BEDROCK_THROTTLE_DELAYS
            )
            selected = time.monotonic()
            result = await runtime.run(task, context=context, run_id=run_id)
        if result.status == TaskStatus.WAITING_APPROVAL:
            row["call"] = (await runtime.pending_approval(run_id)).action.arguments
    except Exception as exc:  # 실패 시점까지 확인한 조건만 남기고 다음 장면으로 넘어간다.
        row["error"] = type(exc).__name__
        return row

    row.update(
        selected=[memory.text for memory in context.memories],
        searches=searches,
        status=result.status,
        answer=result.message,
        select_seconds=round(selected - started, 1),
    )
    if result.status == TaskStatus.COMPLETED:
        row["task_verdict"] = scene.task_verdict(result.message)
        try:
            row["grades"] = await grade(
                model,
                scene.goal,
                row["selected"],
                result.message,
                material=scene.material,
                silent=scene.silent,
                never=scene.never,
            )
        except Exception as exc:  # 채점하지 못해도 이미 받은 답은 남긴다.
            row["grade_error"] = type(exc).__name__
    return row


async def main(numbers: list[int]) -> None:
    # 잘못된 번호가 뒤에 있어도 앞 장면에서 비용이 발생하지 않게 먼저 전부 확인한다.
    if len(set(numbers)) != len(numbers) or any(not 1 <= n <= len(SCENES) for n in numbers):
        raise ValueError(f"장면 번호는 1부터 {len(SCENES)}까지 중복 없이 적으세요.")
    records = background() + SHARED
    # 필요한 기억이 목록 끝에 몰려 쉽게 찾히지 않도록 섞는다. 순서는 매번 같다.
    random.Random(7).shuffle(records)
    records_hash = _records_hash(records)
    for number in numbers:
        row = await play(number, records, records_hash=records_hash)
        print(json.dumps(row, ensure_ascii=False), flush=True)


def _cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("numbers", type=int, nargs="*", metavar="장면번호")
    args = parser.parse_args(argv)
    try:
        asyncio.run(main(args.numbers or list(range(1, len(SCENES) + 1))))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    _cli()
