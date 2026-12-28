"""예전에 한 말과 나중에 한 말이 함께 필요할 때 둘 다 고르는지 실제 모델로 확인한다.

추론 요금이 발생한다. 모두 가상 인물과 가상 문장이다. 기대 결과는 모델로 재기 전에 정했다.

HEARTS_BEDROCK_TESTS=1 uv run --locked --env-file .env pytest -q tests/memory/test_related_memories.py
"""

import asyncio
import os
from datetime import date, datetime, timedelta
from uuid import NAMESPACE_OID, uuid4, uuid5

import pytest

from app.contracts import Memory, Scope, Task, TaskSource
from app.core.llm import create_bedrock_model
from app.memory.extraction import SEOUL, korean_day
from app.memory.retrieval import OWN_MAX_CHARS, build_context

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_BEDROCK_TESTS"), reason="needs Bedrock (paid)"
)

# 월요일. "이번 주"는 1월 3일에 끝난다.
NOW = datetime(2026, 12, 28, 9, tzinfo=SEOUL)
THIS_WEEK = datetime(2027, 1, 4, tzinfo=SEOUL)

# (요청, (예전에 말한 날, 예전 말), (나중에 말한 날, 나중 말)). 요청에는 두 말이 모두 필요하다.
PEOPLE = [
    # 나중 말이 예전 말에 더해진다.
    (
        "딸 생일 선물 뭐가 좋을까?",
        (date(2026, 4, 11), "딸이 그림 그리는 걸 좋아해"),
        (date(2026, 12, 20), "딸이 요즘 수영도 배워"),
    ),
    (
        "이번 주말에 엄마랑 점심 먹을 데 골라 줘",
        (date(2026, 5, 8), "엄마가 계단을 힘들어하셔"),
        (date(2026, 12, 13), "엄마가 요즘 매운 걸 못 드셔"),
    ),
    # 나중 말이 예전 말과 다르다.
    (
        "금요일에 태경이랑 저녁 먹을 데 골라 줘",
        (date(2026, 3, 17), "태경이는 회를 못 먹어"),
        (date(2026, 12, 5), "태경이가 이제 회도 잘 먹는대"),
    ),
    (
        "해인이 만나러 가려는데 기차표 어디로 끊으면 돼?",
        (date(2026, 2, 21), "해인이는 부산에 살아"),
        (date(2026, 12, 2), "해인이가 지난달에 대전으로 이사했대"),
    ),
    (
        "아빠 드릴 휴대폰 케이스 골라 줘",
        (date(2026, 6, 14), "아빠는 아이폰을 쓰셔"),
        (date(2026, 11, 29), "아빠가 휴대폰을 갤럭시로 바꾸셨어"),
    ),
    (
        "남편 저녁은 몇 시에 차리면 돼?",
        (date(2026, 3, 28), "남편은 저녁을 8시에 먹어"),
        (date(2026, 12, 28), "남편이 이번 주는 야근이라 10시에 온대"),
    ),
    # 두 말이 같은 사람이나 동물을 다르게 부른다.
    (
        "조카 간식 뭐 사 갈까?",
        (date(2026, 1, 24), "조카 이름은 로아야"),
        (date(2026, 12, 11), "로아가 땅콩 알레르기가 있대"),
    ),
    (
        "세라랑 점심 먹을 데 골라 줘",
        (date(2026, 10, 6), "세라는 우리 팀 신입이야"),
        (date(2026, 12, 16), "신입이 비건이래"),
    ),
    (
        "독서 모임 사람들이랑 밥 먹을 데 골라 줘",
        (date(2026, 4, 25), "독서 모임은 나랑 재훈이랑 선주 셋이야"),
        (date(2026, 12, 18), "재훈이가 다리를 다쳐서 목발을 짚고 다녀"),
    ),
    (
        "강아지 사료 하나 골라 줘",
        (date(2026, 2, 7), "우리 강아지 이름은 콩이야"),
        (date(2026, 12, 8), "콩이가 닭고기를 먹으면 토해"),
    ),
    # 나중 말만 읽으면 무엇에 관한 말인지 알기 어렵다.
    (
        "우리 집 보일러 언제 고쳐져?",
        (date(2026, 12, 21), "보일러 고치러 기사님이 목요일에 오신대"),
        (date(2026, 12, 24), "기사님이 부품이 없어서 다음 주 화요일로 미루재"),
    ),
    (
        "사촌 언니 결혼식 어떻게 가면 돼?",
        (date(2026, 10, 17), "사촌 언니 결혼식이 1월 16일이야"),
        (date(2026, 12, 15), "언니 결혼식장이 인천으로 바뀌었대"),
    ),
]

# 본인 기억이 4,000자를 넘으면 본인에 관한 말도 모델이 골라야 한다.
OWN = [
    (
        "카페 왔는데 뭐 마실까?",
        (date(2026, 3, 2), "나 커피 못 마셔"),
        (date(2026, 12, 10), "요즘은 커피 잘 마셔. 디카페인만 아니면 돼"),
    ),
    (
        "점심 메뉴 골라 줘",
        (date(2026, 1, 18), "나는 매운 걸 못 먹어"),
        (date(2026, 12, 6), "고수 들어간 건 도저히 못 먹겠어"),
    ),
    (
        "토요일에 미용실 예약하고 싶어",
        (date(2026, 5, 16), "나 모르는 데 전화하는 거 진짜 싫어"),
        (date(2026, 12, 12), "식당 예약은 네가 전화해 주니까 편하더라"),
    ),
    (
        "제주도 숙소 며칠부터 잡으면 돼?",
        (date(2026, 11, 22), "1월 8일에 제주도 가는 비행기 끊었어"),
        (date(2026, 12, 19), "제주도 가는 거 하루 미뤄서 9일에 가기로 했어"),
    ),
    (
        "와이퍼 어떤 거 사야 돼?",
        (date(2026, 2, 14), "내 차는 아반떼야"),
        (date(2026, 12, 22), "차 와이퍼가 다 닳았어"),
    ),
    (
        "내일 운동 시간 잡아 줘",
        (date(2026, 4, 4), "운동은 퇴근하고 저녁에 해"),
        (date(2026, 12, 28), "이번 주는 저녁에 교육이 있어서 아침에 운동하려고"),
    ),
]

# 아래는 요청과 관련이 없는 기억이다. 이름, 음식, 모임처럼 헷갈리기 쉬운 말을 섞었다.
OTHER_PEOPLE = """시어머니가 무릎이 안 좋으셔
시아버지는 바둑을 두셔
시누이는 대구에서 약국을 해
오빠는 주말마다 낚시 가
할머니는 단팥빵을 좋아하셔
이모가 강릉에서 펜션을 하셔
고모는 새벽 시장에서 채소를 파셔
사촌 동생은 군대에 있어
옆집 아주머니가 반찬을 자주 나눠 주셔
소연이는 고양이 두 마리를 키워
소연이는 10월에 이사했어
지훈이는 새우 알레르기가 있어
지훈이는 캠핑을 자주 가
유나는 매운 걸 잘 먹어
유나 생일은 5월 9일이야
유나네 딸은 발레를 해
현수는 술을 끊었대
현수는 판교에서 일해
은영이는 둘째를 가졌대
은영이는 필라테스 강사야
동욱이는 축구를 좋아해
동욱이가 차를 새로 샀대
미래는 오이를 안 먹어
미래는 피아노를 가르쳐
준영이는 야구장에 자주 가
준영이는 밀가루를 줄이는 중이래
보람이는 베를린에서 유학해
보람이가 1월에 잠깐 들어온대
김 대리는 점심을 도시락으로 먹어
김 대리가 다음 달에 결혼해
박 과장은 골프를 쳐
박 과장은 커피를 하루에 네 잔씩 마셔
최 이사님은 보고서를 종이로 보셔
최 이사님은 오전 회의를 싫어하셔
옆 팀 인턴은 이번 달까지래
치과 원장님이 휴가 가셨대
경비 아저씨가 바뀌었어
윗집 아이가 밤마다 뛰어
요가 선생님은 인도에서 오래 사셨대
단골 꽃집 사장님은 월요일에 쉬셔
택배 기사님은 보통 오후 4시쯤 오셔
집주인 아저씨가 월세를 올리자고 하셨어
대학 선배가 책을 냈대
동네 친구 셋이 등산 모임을 만들었어
등산 모임 회비는 한 달에 만 원이래
친구 부부가 식당을 열었어
고등학교 동창이 서울로 발령 났대
영어 스터디 리더는 캐나다 사람이야
옆집 강아지가 자꾸 짖어
앞집 할아버지는 새벽에 산책하셔""".splitlines()

ABOUT_ME = """나는 창가 자리가 좋아
매주 수요일 저녁에는 영어 스터디가 있어
내 신발 사이즈는 240이야
운동화에 10만 원 넘게는 안 써
나는 공포 영화를 못 봐
지하철 2호선으로 출퇴근해
회사는 역삼역 근처야
나는 파란색을 좋아해
주말에는 늦잠 자는 편이야
책은 전자책으로 읽어
나 낯가림이 심해
영수증은 항상 모아 둬
우리 집은 12층이야
빨래는 일요일에 몰아서 해
겨울에는 손이 잘 터
알림은 저녁 9시 이후에 보내지 마
메일은 아침에 한꺼번에 확인해
작년부터 일기를 써
재즈를 자주 들어
베란다에서 바질을 키워
올해는 책을 서른 권 읽는 게 목표야
향이 강한 방향제를 싫어해
사진 찍는 걸 좋아해
노트북은 맥북을 써
집에 프린터가 없어
나는 단체 사진 찍는 걸 싫어해""".splitlines()

BOUGHT = (
    "수납함 책갈피 우산 담요 스탠드 거울 발매트 액자 화분 달력 빗 손톱깎이 베개 이불 쿠션 시계 "
    "옷걸이 장갑 목도리 양말 슬리퍼 수건 저울 멀티탭 건전지 전구 돗자리 필통 가위 앞치마"
).split()
VISITED = (
    "미술관 한강공원 남산 북촌 과학관 수목원 온천 고궁 도서관 야시장 전망대 영화관 연극 음악회 "
    "벚꽃축제 불꽃축제 플리마켓 사진전 도자기공방 방탈출카페 볼링장 노래방 찜질방 놀이공원 동물원 "
    "아쿠아리움 북페어 박람회 야구장 천문대"
).split()
REPORTS = (
    "실적 설문 채용 예산 신제품 재고 홍보 보안 교육 출장 고객 품질 물류 계약 특허 회계 감사 환율 "
    "매장 배송 반품 광고 행사 협력사 해외 인사 시설 구매 원가 전략"
).split()


def said(text, day, *, own=False):
    """대화에서 들은 말을 저장할 때와 같은 형식이다."""
    return Memory(
        text=f"{text} ({korean_day(day)}에 한 말)",
        source=f"chat:{uuid5(NAMESPACE_OID, text)}",
        about_user=own,
        expires_at=THIS_WEEK if "이번 주는" in text else None,
    )


def timeline(cases, background, *, own):
    """관련 없는 말을 한 해에 고르게 두고, 저장소가 읽는 것처럼 말한 순서로 늘어놓는다."""
    dated = [(day, text, own) for _, *pair in cases for day, text in pair]
    first, days = date(2026, 1, 5), 355
    dated += [
        (first + timedelta(days=days * i // len(background)), text, mine)
        for i, (text, mine) in enumerate(background)
    ]
    return [said(text, day, own=mine) for day, text, mine in sorted(dated, key=lambda row: row[0])]


def with_people():
    """주변 사람의 기억이 섞인 100개. 본인 기억은 한도 안이라 모두 넘어간다."""
    mixed = [(text, False) for text in OTHER_PEOPLE] + [(text, True) for text in ABOUT_ME]
    # 본인 기억이 한쪽에 몰리지 않게 섞는다. 순서는 매번 같다.
    mixed.sort(key=lambda row: uuid5(NAMESPACE_OID, row[0]).hex)
    return timeline(PEOPLE, mixed, own=False)


def only_mine():
    """본인 기억만으로 한도를 넘긴 목록. 전부 모델이 골라야 한다."""
    mine = [*ABOUT_ME]
    mine += [f"동네 가게에서 {item} 샀어" for item in BOUGHT]
    mine += [f"지난 주말에 {place} 다녀왔어" for place in VISITED]
    mine += [f"{topic} 보고서 냈어" for topic in REPORTS]
    mine.sort(key=lambda text: uuid5(NAMESPACE_OID, text).hex)
    records = timeline(OWN, [(text, True) for text in mine], own=True)
    assert sum(len(m.text) for m in records) > OWN_MAX_CHARS
    return records


def chosen(goal, records):
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal=goal,
    )
    context = asyncio.run(build_context(task, records, create_bedrock_model(), now=NOW))
    return context.memories


def missed(pair, memories):
    texts = [m.text for m in memories]
    return [text for day, text in pair if f"{text} ({korean_day(day)}에 한 말)" not in texts]


@pytest.mark.parametrize(("goal", "old", "new"), PEOPLE)
def test_older_words_about_the_same_person_are_chosen_with_the_newer(goal, old, new):
    memories = chosen(goal, with_people())
    assert missed((old, new), memories) == []


@pytest.mark.parametrize(("goal", "old", "new"), OWN)
def test_older_words_about_the_user_are_chosen_over_the_limit(goal, old, new):
    memories = chosen(goal, only_mine())
    assert missed((old, new), memories) == []
