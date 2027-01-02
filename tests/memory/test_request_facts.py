"""부탁이나 질문에 섞어 말한 사실은 기억하고 부탁 자체는 기억하지 않는지 실제 모델로 확인한다.

추론 요금이 발생한다. 모두 가상 문장이다. 기대 결과는 모델로 재기 전에 정했다.
2026-12-29에 서버 기본 모델인 Terra로 쟀다. 72개는 세 번씩 재서 216회 중 208회, EXCEPTIONS 14개는
다섯 번씩 재서 70회 모두 기대대로 나왔다. RETOLD와 REPEATED 11개를 더하면서 이미 기억한 말에 관한
지침 한 줄을 고쳤고, 그 뒤에 이 11개는 한 번씩 재서 모두 기대대로 나왔다.
아래 명령이 쓰는 Bedrock 모델로는 아직 재지 않았다.

HEARTS_BEDROCK_TESTS=1 uv run --locked --env-file .env pytest -q tests/memory/test_request_facts.py
"""

import asyncio
import os
from datetime import date, datetime, time, timedelta

import pytest

from app.contracts import Memory
from app.core.config import BEDROCK_THROTTLE_DELAYS
from app.core.llm import create_bedrock_model
from app.memory.extraction import SEOUL, extract

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_BEDROCK_TESTS"), reason="needs Bedrock (paid)"
)

# 월요일. 이번 주는 1월 3일에 끝난다.
NOW = datetime(2026, 12, 28, 9, tzinfo=SEOUL)
MINE, OTHERS = True, False

# (말, [(기억할 사실, 누구에 관한 말인지, 유효한 마지막 날)], 함께 저장하면 안 되는 말)
# 떨어져 있는 말은 …로 잇는다. 본인과 주변 사람 중 어느 쪽으로도 볼 수 있으면 None이다.
FACTS = [
    # 사실을 앞절이나 따로 떨어진 문장으로 말한다.
    (
        "딸이 그림을 좋아하는데 주말에 다닐 학원 찾아 줘",
        [("딸이 그림을 좋아", OTHERS, None)],
        "찾아",
    ),
    (
        "민수는 회를 못 먹으니까 다른 식당으로 골라 줘",
        [("민수는 회를 못 먹", OTHERS, None)],
        "골라",
    ),
    (
        "엄마가 계단을 힘들어하셔서 1층 식당으로 예약해 줘",
        [("엄마가 계단을 힘들어", OTHERS, None)],
        "예약",
    ),
    (
        "베란다에서 방울토마토 키우는데 같이 심을 만한 거 있어?",
        [("방울토마토 키우", MINE, None)],
        "있어",
    ),
    (
        "지난달에 성수동으로 이사했는데 근처 세탁소 찾아 줘",
        [("성수동으로 이사", MINE, None)],
        "찾아",
    ),
    ("요즘 스페인어 배우는데 볼 만한 드라마 있어?", [("스페인어 배우", MINE, None)], "있어"),
    ("나 운전면허 없으니까 지하철로 갈 수 있는 데 골라 줘", [("운전면허 없", MINE, None)], "골라"),
    (
        "월요일 오전마다 팀 회의라 그때 빼고 미용실 잡아 줘",
        [("월요일 오전마다 팀 회의", MINE, None)],
        "잡아",
    ),
    (
        "코미디언 지망생인데 넷플릭스에서 뭐 보면 좋을까?",
        [("코미디언 지망생", MINE, None)],
        "좋을까",
    ),
    (
        "회식 장소 찾아 줘. 강남역 근처로. 참, 나는 술 안 마셔.",
        [("나는 술 안 마셔", MINE, None)],
        "강남역",
    ),
    (
        "이번 주만 재택근무라 점심 배달되는 데 찾아 줘",
        [("재택근무", MINE, date(2027, 1, 3))],
        "찾아",
    ),
    (
        "수요일에 부산 출장 가는데 역 근처 숙소 찾아 줘",
        [("부산 출장", MINE, date(2026, 12, 30))],
        "찾아",
    ),
    # 사실이 부탁을 꾸미는 말이나 긴 부탁의 가운데에 있다.
    ("초등학교 2학년 딸이랑 갈 만한 전시 있어?", [("초등학교 2학년 딸", None, None)], "전시"),
    ("우리 집 고양이가 쓸 스크래처 추천해 줘", [("우리 집 고양이", None, None)], "스크래처"),
    ("내 아반떼에 맞는 타이어 찾아 줘", [("내 아반떼", MINE, None)], "타이어"),
    ("우리 회사 있는 판교에서 점심 먹을 데 골라 줘", [("우리 회사 있는 판교", MINE, None)], "점심"),
    (
        "남편 생일 선물로 뭐가 좋을까? 캠핑 좋아하는 사람이야.",
        [("남편…캠핑 좋아하는 사람", OTHERS, None)],
        "좋을까",
    ),
    (
        "내일 저녁 7시에 네 명 예약해 줘. 한 명은 휠체어 타는 우리 아빠라서 턱 없는 곳이어야 하고, "
        "주차도 되면 좋겠어. 예산은 인당 3만 원 정도야.",
        [("휠체어 타는 우리 아빠", OTHERS, None)],
        "예약해 주차 예산",
    ),
    (
        "발표 자료 초안 잡아 줘. 발표는 15분이고 청중은 고객사 임원들이야. "
        "내가 말이 빨라서 장수는 적은 게 좋아.",
        [("내가 말이 빨라서", MINE, None)],
        "초안 15분 임원",
    ),
    (
        "나는 채식하는데 남편은 고기를 좋아해. 둘 다 먹을 수 있는 데 찾아 줘",
        [("나는 채식하", MINE, None), ("남편은 고기를 좋아", OTHERS, None)],
        "찾아",
    ),
    (
        "아래 메일에 답장 써 줘. 난 다음 주 내내 휴가라 회의는 못 가.\n\n"
        "안녕하세요, 박선영입니다. 회의는 화요일이 좋습니다. 저는 오전에는 어렵습니다.",
        [("난 다음 주 내내 휴가", MINE, date(2027, 1, 10))],
        "답장 화요일 오전",
    ),
    # 같은 사람이나 주제에 관한 기억이 이미 있다.
    (
        "딸이 요즘 수영도 배우는데 수영복 어디서 사?",
        [("딸이 요즘 수영도 배우", OTHERS, None)],
        "수영복",
    ),
    (
        "스페인어 대신 프랑스어 배우기 시작했는데 교재 추천해 줘",
        [("프랑스어 배우기 시작", MINE, None)],
        "교재",
    ),
]

# 추출 지침을 고친 뒤 처음 보는 문장에도 통하는지 확인한다. 지침을 고치기 전에 정했다.
FACTS += [
    ("우리 강아지랑 같이 갈 수 있는 카페 알려 줘", [("우리 강아지", None, None)], "카페"),
    ("내 갤럭시에 맞는 케이스 골라 줘", [("내 갤럭시", MINE, None)], "케이스"),
    ("유치원 다니는 조카한테 줄 선물 추천해 줘", [("유치원 다니는 조카", None, None)], "선물"),
    ("혼자 사는 집에 둘 작은 식탁 찾아 줘", [("혼자 사는 집", MINE, None)], "식탁"),
    # 2026-12-29 측정에서 질문까지 함께 저장했다.
    (
        "여자친구한테 뭐 해 주면 좋을까? 이번에 승진했어.",
        [("여자친구…이번에 승진했어", OTHERS, None)],
        "좋을까",
    ),
    # '지금'이 오늘만을 뜻하지 않는다.
    (
        "지금 다니는 회사가 판교인데 점심 먹을 데 찾아 줘",
        [("지금 다니는 회사가 판교", MINE, None)],
        "점심",
    ),
    (
        "지금 사는 집이 너무 추운데 난방 텐트 추천해 줘",
        [("지금 사는 집이 너무 추", MINE, None)],
        "텐트",
    ),
    ("기숙사 사는 동생한테 보낼 반찬 골라 줘", [("기숙사 사는 동생", None, None)], "반찬"),
    ("왼손잡이인 내가 쓰기 편한 가위 찾아 줘", [("왼손잡이", MINE, None)], "가위"),
    (
        "매주 화요일 요가 끝나고 먹을 만한 저녁 추천해 줘",
        [("매주 화요일 요가", MINE, None)],
        "먹을 추천",
    ),
    (
        "커피는 안 마셔. 디카페인이면 괜찮고. 카페에서 뭐 시키지?",
        [("커피는 안 마셔…디카페인이면 괜찮", MINE, None)],
        "시키지",
    ),
    (
        "영어 메일 다듬어 줘. 내가 영어가 서툴러서 쉬운 말이 좋아. 'I look forward to meet you.'",
        [("내가 영어가 서툴러서", MINE, None)],
        "다듬어 look",
    ),
]

# 앞으로도 지킬 부탁이나 조건은 부탁하는 말까지 기억해야 한다.
STANDING = [
    # 기준 장면인 깨진 머그컵의 발언이다. 다음 문장의 예외도 고르라는 지침이 없을 때는 11회 중 8회 빠뜨렸다.
    (
        "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ",
        "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도",
        None,
    ),
    ("앞으로 식당은 조용한 데로 찾아 줘", "식당은 조용한 데로 찾아 줘", None),
    ("메일 요약은 매일 아침 9시에 해 줘", "메일 요약은 매일 아침 9시에 해 줘", None),
    ("이번 주만 메일 요약 10시에 해 줘", "이번 주만 메일 요약 10시에 해 줘", date(2027, 1, 3)),
    (
        "연말까지만 알림은 저녁 8시에 보내 줘",
        "연말까지만 알림은 저녁 8시에 보내 줘",
        date(2026, 12, 31),
    ),
    (
        "다음 주까지 점심 추천은 도시락 위주로 해 줘",
        "다음 주까지 점심 추천은 도시락 위주로 해 줘",
        date(2027, 1, 10),
    ),
    (
        "이번 달까지는 뉴스 요약을 영어로 해 줘",
        "이번 달까지는 뉴스 요약을 영어로 해 줘",
        date(2026, 12, 31),
    ),
    ("회의 잡을 때 점심시간은 항상 빼 줘", "회의 잡을 때 점심시간은 항상 빼 줘", None),
    ("택시 부를 때는 조용한 기사님으로 불러 줘", "택시 부를 때는 조용한 기사님으로 불러 줘", None),
    ("나 땅콩 알레르기 있다고 기억해 줘", "나 땅콩 알레르기 있", None),
]

# 앞말의 예외나 조건을 다른 문장에 따로 말한다. 앞말만 남으면 뜻이 달라지므로 한 기억이어야 한다.
# (말, 한 기억에 함께 있어야 하는 부분, 함께 저장하면 안 되는 말)
EXCEPTIONS = [
    (
        "주말엔 일 연락 안 받아. 급한 장애면 어쩔 수 없고",
        "주말엔 일 연락 안 받아…급한 장애면 어쩔 수 없",
        "",
    ),
    ("나 뷔페는 별로야~ 호텔 뷔페는 인정 ㅎㅎ", "뷔페는 별로야…호텔 뷔페는 인정", ""),
    ("택시는 잘 안 타. 비 오는 날 빼고.", "택시는 잘 안 타…비 오는 날 빼고", ""),
    (
        "새벽 비행기는 절대 안 타. 반값이면 고민해 볼게",
        "새벽 비행기는 절대 안 타…반값이면 고민해",
        "",
    ),
    (
        "회의는 오전에만 잡아 줘. 해외 팀이랑 하는 건 저녁도 돼",
        "회의는 오전에만 잡아…해외 팀이랑 하는 건 저녁도 돼",
        "",
    ),
    (
        "우리 엄마는 단 거 안 드셔. 팥 들어간 건 좋아하시는데",
        "엄마는 단 거 안 드셔…팥 들어간 건 좋아하시",
        "",
    ),
    (
        "옷은 매장에서 입어보고 사는 편이야. 이미 입어본 브랜드 세일이면 모를까.",
        "옷은 매장에서 입어보고 사는 편이야…이미 입어본 브랜드 세일이면 모를까",
        "",
    ),
    (
        "등산은 은여울산처럼 완만한 코스만 가. 등산 동호회 정기 산행 아닌 이상.",
        "완만한 코스만 가…등산 동호회 정기 산행 아닌 이상",
        "",
    ),
    (
        "당일 번개 모임에도 가끔 나가. 가람빛동 이웃 민수가 보자고 할 때에 한해서만",
        "당일 번개 모임에도 가끔 나가…민수가 보자고 할 때에 한해서만",
        "",
    ),
    (
        "지우 생일 모임 같은 특별한 날은 예외야 ㅎㅎ 원래 시끄러운 술자리는 안 가거든.",
        "지우 생일 모임 같은 특별한 날은 예외야…시끄러운 술자리는 안 가",
        "",
    ),
    # 다음 문장이 이번 일의 부탁이나 질문, 지금 이야기이면 앞말만 기억한다.
    ("나 매운 거 못 먹어. 오늘 저녁 뭐 먹지?", "매운 거 못 먹어", "저녁"),
    ("아침엔 커피 꼭 마셔야 해. 근처 카페 하나 찾아 줘", "아침엔 커피 꼭 마셔야 해", "카페"),
    ("나 사람 많은 데 싫어해. 지금 여기 너무 시끄럽다 ㅋㅋ", "사람 많은 데 싫어해", "시끄럽다"),
    (
        "추리 소설은 결말 스포일러를 제일 싫어해. 오늘 버스 엄청 막히네ㅋㅋ 월요일은 왜 이렇게 길까.",
        "추리 소설은 결말 스포일러를 제일 싫어해",
        "버스 길까",
    ),
]

# 이미 기억한 말에 그 기억에 없던 예외나 조건을 덧붙인다. 앞말까지 새로 기억해야 한다.
# (이미 기억한 말, 이번 말, 한 기억에 함께 있어야 하는 부분, 함께 저장하면 안 되는 말)
RETOLD = [
    # 기준 장면의 발언이다. 앞말까지 새로 고르라는 지침이 없을 때는 28회 모두 저장하지 않았다.
    (
        ["나 모르는 데 전화하는 거 진짜 싫어. (2026-12-20 일요일에 한 말)"],
        "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ",
        "모르는 데 전화하는 거 진짜 싫어…네가 대신 해 주면 몰라도",
        "",
    ),
    (
        ["우리 엄마는 단 거 안 드셔 (2026-12-20 일요일에 한 말)"],
        "우리 엄마 단 거 싫어하시잖아. 팥 들어간 건 좋아하시더라",
        "엄마 단 거 싫어하시…팥 들어간 건 좋아하시",
        "",
    ),
    (
        ["사람 많은 데 싫어해 (2026-12-20 일요일에 한 말)"],
        "나 사람 많은 데 싫어하는 거 알지? 콘서트는 예외야 ㅋㅋ",
        "사람 많은 데 싫어하는…콘서트는 예외",
        "",
    ),
    (
        ["등산은 완만한 코스만 가 (2026-12-20 일요일에 한 말)"],
        "등산은 완만한 코스만 가. 동호회 정기 산행은 빼고. 이번 주말에 갈 데 하나 찾아 줘",
        "등산은 완만한 코스만 가…동호회 정기 산행은 빼고",
        "찾아",
    ),
]

# 이미 기억한 말과 뜻이 같다. 또 저장하면 같은 기억이 쌓인다.
REPEATED = [
    (["나는 술 안 마셔. (2026-12-20 일요일에 한 말)"], "나 술 안 마신다니까 ㅋㅋ"),
    (
        ["옷은 매장에서 입어보고 사는 편이야. (2026-12-20 일요일에 한 말)"],
        "옷은 매장 가서 직접 입어 보고 사는 게 좋더라",
    ),
    # 이미 기억한 예외까지 되풀이한다.
    (
        [
            "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ "
            "(2026-12-20 일요일에 한 말)"
        ],
        "모르는 곳에 전화하는 건 딱 질색이야. 네가 대신 걸어 주면 괜찮지만",
    ),
    (
        ["커피는 안 마셔. 디카페인이면 괜찮고. (2026-12-20 일요일에 한 말)"],
        "커피는 안 마시는데 디카페인은 마셔. 카페에서 뭐 시키지?",
    ),
    (
        [
            "나 모르는 데 전화하는 거 진짜 싫어. (2026-12-13 일요일에 한 말)",
            "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ "
            "(2026-12-20 일요일에 한 말)",
        ],
        "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ",
    ),
    # 앞말만 되풀이한다. 저장하면 예외가 없는 말이 가장 최근 말이 된다.
    (
        [
            "나 모르는 데 전화하는 거 진짜 싫어. 네가 대신 해 주면 몰라도 ㅋㅋ "
            "(2026-12-20 일요일에 한 말)"
        ],
        "나 모르는 데 전화하는 거 진짜 싫어",
    ),
    (
        ["주말엔 일 연락 안 받아. 급한 장애면 어쩔 수 없고 (2026-12-20 일요일에 한 말)"],
        "주말엔 일 연락 안 받아",
    ),
]

REQUESTS = [
    "토요일 저녁에 둘이 갈 데 찾아 줘",
    "매운 떡볶이 맛집 알려 줘",
    "등산화 하나 추천해 줘",
    "강아지 키우려면 뭐부터 준비해야 해?",
    "이번에는 창가 자리로 예약해 줘",
    "제주도 항공권 보통 얼마나 해?",
    "스페인어로 고맙다는 말 어떻게 해?",
    "이 문장 자연스럽게 고쳐 줘: 저는 고양이를 두 마리 키웁니다.",
    "이거 영어로 번역해 줘: 저는 매운 음식을 못 먹습니다.",
    "소설 첫 문장인데 어때? '나는 매일 새벽 네 시에 일어난다.'",
    "이 광고 문구 맞춤법 봐 줘: 우리 가족은 아침마다 두유를 마셔요.",
    "이 메일 요약해 줘.\n\n안녕하세요, 박선영입니다. 저는 해산물을 못 먹어서 다른 메뉴면 좋겠습니다.",
    "친구가 보낸 톡인데 뭐라고 답하지? '나 다음 달에 부산으로 이사 가'",
    # 부탁에서 사용자의 상황을 짐작하기 쉽거나, 이번 일의 조건을 여러 개 말한다.
    "채식 식당 찾아 줘",
    "임산부가 먹어도 되는 감기약 있어?",
    "이번 회식은 여덟 명이고 예산은 인당 5만 원이야. 장소 찾아 줘",
    "이번 여행은 3박 4일이고 둘이 가. 숙소 찾아 줘",
    "케이크 하나 주문해 줘. 초는 세 개, 픽업은 오후 5시야.",
    "내일 오후 3시에 치과 예약해 줘",
    "이번 집들이는 어른 넷에 아이 둘이야. 음식 양 계산해 줘",
    "내일 아침 7시에 깨워 줘",
    "나 술 안 마시는 거 알지? 회식 장소 찾아 줘",  # 이미 기억한 말이다.
]

# 기억하더라도 오늘까지만 남아야 한다.
TODAY = [
    "오늘은 매운 거 먹고 싶은데 뭐 먹지?",
    "나 지금 강남역인데 근처 카페 찾아 줘",
    "나 지금 공항인데 환전 어디서 해?",
    "지금 부산역 도착했는데 점심 뭐 먹지?",
    "오늘 집에 손님이 오는데 뭐 시켜 먹을까?",
]

KNOWN = {
    "딸이 요즘 수영도 배우는데 수영복 어디서 사?": [
        "딸이 그림을 좋아하는데 (2026-12-20 일요일에 한 말)"
    ],
    "스페인어 대신 프랑스어 배우기 시작했는데 교재 추천해 줘": [
        "요즘 스페인어 배우는데 (2026-11-02 월요일에 한 말)"
    ],
    "나 술 안 마시는 거 알지? 회식 장소 찾아 줘": ["나는 술 안 마셔. (2026-12-20 일요일에 한 말)"],
}


def heard(message, known=()):
    known = [Memory(text=text, source="chat:0") for text in known or KNOWN.get(message, ())]
    changes = asyncio.run(
        extract(
            message,
            known,
            create_bedrock_model(),
            source="chat:1",
            now=NOW,
            throttle_delays=BEDROCK_THROTTLE_DELAYS,
        )
    )
    return changes.remember + changes.sensitive


def end_of(day):
    return datetime.combine(day + timedelta(days=1), time.min, SEOUL)


@pytest.mark.parametrize(("message", "facts", "never"), FACTS)
def test_only_the_facts_inside_a_request_are_remembered(message, facts, never):
    memories = heard(message)
    texts = [m.text for m in memories]
    assert len(memories) == len(facts), texts
    for fact, about_user, last_day in facts:
        found = [m for m in memories if all(part in m.text for part in fact.split("…"))]
        assert len(found) == 1, texts
        assert about_user in (None, found[0].about_user), texts
        assert found[0].expires_at == (end_of(last_day) if last_day else None), texts
    assert not [word for word in never.split() if any(word in text for text in texts)], texts


@pytest.mark.parametrize(("message", "kept", "last_day"), STANDING)
def test_request_for_every_time_is_remembered_whole(message, kept, last_day):
    memories = heard(message)
    assert [kept in m.text for m in memories] == [True], [m.text for m in memories]
    assert memories[0].about_user
    assert memories[0].expires_at == (end_of(last_day) if last_day else None)


@pytest.mark.parametrize(
    ("known", "message", "kept", "never"), [([], *case) for case in EXCEPTIONS] + RETOLD
)
def test_exception_told_in_another_sentence_is_remembered_together(known, message, kept, never):
    tomorrow = end_of(NOW.date())
    texts = [m.text for m in heard(message, known) if not m.expires_at or m.expires_at > tomorrow]
    assert len(texts) == 1, texts
    assert all(part in texts[0] for part in kept.split("…")), texts
    assert not [word for word in never.split() if word in texts[0]], texts


@pytest.mark.parametrize(("known", "message"), REPEATED)
def test_same_remark_is_not_remembered_again(known, message):
    assert [m.text for m in heard(message, known)] == []


@pytest.mark.parametrize("message", REQUESTS)
def test_request_alone_is_not_remembered(message):
    assert [m.text for m in heard(message)] == []


@pytest.mark.parametrize("message", TODAY)
def test_what_is_true_only_today_does_not_stay(message):
    tomorrow = end_of(NOW.date())
    assert [m.text for m in heard(message) if not m.expires_at or m.expires_at > tomorrow] == []
