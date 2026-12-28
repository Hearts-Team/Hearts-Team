"""실행과 재채점이 공유하는 가상 장면과 독립 과업 판정."""

from dataclasses import dataclass
from typing import Literal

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
