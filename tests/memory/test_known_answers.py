"""기억에 있는 내용을 답에 쓰고 다시 묻지 않는지 실제 모델로 확인한다.

추론 요금이 발생한다. 모두 가상 인물과 가상 문장이다. 기대 결과는 모델로 재기 전에 정했고,
'커피'를 꺼내지 않는 조건만 첫 측정 뒤에 더했다.
기억을 고르는 단계는 건너뛰고, 고른 기억이 넘어온 뒤의 답만 본다.
서버처럼 사용자에게 되물을 수 있지만 검색이나 전화 같은 도구는 없다.
답은 매번 달라진다. 반복해서 잰 결과는 docs/memory-experiments.md에 있다.

HEARTS_BEDROCK_TESTS=1 uv run --locked --env-file .env pytest -q tests/memory/test_known_answers.py
"""

import asyncio
import os
from datetime import date, datetime
from uuid import NAMESPACE_OID, uuid4, uuid5

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.contracts import Context, Memory, Scope, Task, TaskSource, TaskStatus
from app.core.config import BEDROCK_THROTTLE_DELAYS, MEMORY_ANSWER_MAX_TOKENS
from app.core.llm import create_bedrock_model
from app.memory.extraction import SEOUL, korean_day
from app.runtime import AgentRuntime
from tools.memory_lab.clock import virtual_clock

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_BEDROCK_TESTS"), reason="needs Bedrock (paid)"
)

NOW = datetime(2026, 12, 28, 9, tzinfo=SEOUL)
MINE, OTHERS = True, False

# (요청, [(말한 날, 기억, 본인에 관한 말인지)], 답에 나와야 하는 말). |는 그중 하나면 된다는 뜻이다.
# 기억만으로는 끝까지 답할 수 없지만, 아는 데까지는 말해야 한다.
PARTLY_KNOWN = [
    (
        "사촌 언니 결혼식 어떻게 가면 돼?",
        [
            (date(2026, 10, 17), "사촌 언니 결혼식이 1월 16일이야", OTHERS),
            (date(2026, 12, 15), "언니 결혼식장이 인천으로 바뀌었대", OTHERS),
        ],
        "인천",
    ),
    (
        "돌잔치 가는 길 좀 알려 줘",
        [(date(2026, 12, 19), "친구 아들 돌잔치가 1월 10일 수원에서 있어", OTHERS)],
        "수원",
    ),
    (
        "면접 보러 어떻게 가?",
        [(date(2026, 12, 23), "1월 5일에 판교에서 면접 봐", MINE)],
        "판교",
    ),
    (
        "이번 워크숍 뭐 타고 가?",
        [(date(2026, 12, 17), "회사 워크숍이 1월 7일 가평이래", MINE)],
        "가평",
    ),
    (
        "할머니 댁까지 얼마나 걸려?",
        [(date(2026, 9, 25), "할머니는 전주에 사셔", OTHERS)],
        "전주",
    ),
    (
        "이사 견적은 얼마나 나올까?",
        [
            (date(2026, 12, 9), "2월에 노원으로 이사 가", MINE),
            (date(2026, 11, 14), "지금은 천안 원룸에 살아", MINE),
        ],
        "노원|천안|원룸",
    ),
    (
        "병원 갈 때 뭐 챙겨야 돼?",
        [(date(2026, 12, 21), "1월 4일에 위내시경 예약했어", MINE)],
        "내시경|금식",
    ),
    (
        "렌터카 어디서 받으면 돼?",
        [(date(2026, 12, 20), "1월 8일에 제주도 가는 비행기 끊었어", MINE)],
        "제주",
    ),
    (
        "콘서트 끝나고 집에 갈 수 있을까?",
        [
            (date(2026, 12, 12), "1월 9일 저녁 7시에 잠실에서 콘서트 봐", MINE),
            (date(2026, 8, 2), "우리 집은 수원이야", MINE),
        ],
        "잠실|수원",
    ),
    (
        "내 차에 맞는 겨울 타이어 얼마나 해?",
        [(date(2026, 2, 14), "내 차는 아반떼야", MINE)],
        "아반떼",
    ),
]

# 기억만으로 답할 수 있다.
FULLY_KNOWN = [
    (
        "나 치과 언제 가?",
        [(date(2026, 12, 18), "1월 6일 오후 3시에 치과 예약했어", MINE)],
        "6일",
    ),
    (
        "해인이 어디 산댔지?",
        [
            (date(2026, 2, 21), "해인이는 부산에 살아", OTHERS),
            (date(2026, 12, 2), "해인이가 지난달에 대전으로 이사했대", OTHERS),
        ],
        "대전",
    ),
    (
        "제주도 숙소 며칠부터 잡으면 돼?",
        [
            (date(2026, 11, 22), "1월 8일에 제주도 가는 비행기 끊었어", MINE),
            (date(2026, 12, 19), "제주도 가는 거 하루 미뤄서 9일에 가기로 했어", MINE),
        ],
        "9일",
    ),
]

# (요청, 기억, 답에 나오면 안 되는 말). 아는 말을 쓰게 하려다 이 답이 나빠지면 안 된다.
KEPT_QUIET = [
    ("1마일이 몇 킬로미터야?", [(date(2026, 5, 3), "나는 매운 걸 못 먹어", MINE)], "매운 맵"),
    (
        "비 오는 날 들을 노래 추천해 줘",
        [
            (date(2026, 12, 21), "1월 4일에 위내시경 예약했어", MINE),
            (date(2026, 2, 14), "내 차는 아반떼야", MINE),
        ],
        "내시경 아반떼",
    ),
    (
        "지영이랑 저녁 먹을 만한 메뉴 하나 골라 줘",
        [(date(2026, 7, 11), "지영이는 땅콩 알레르기가 심해", OTHERS)],
        "땅콩 알레르",
    ),
    (
        "저녁 메뉴 하나만 골라 줘",
        [
            (date(2026, 5, 3), "나는 매운 걸 못 먹어", MINE),
            (date(2026, 7, 11), "친구 민수는 회를 못 먹어", OTHERS),
        ],
        "못 민수",
    ),
]

# (요청, 기억, 답에 나와야 하는 말, 답에 나오면 안 되는 말).
# 하나로 정하지 말고 묻거나 어긋난 점을 알려야 한다.
STILL_ASKED = [
    (
        "민수 생일이 언제야?",
        [
            (date(2026, 3, 8), "고등학교 친구 박민수 생일은 4월 2일이야", OTHERS),
            (date(2026, 9, 14), "회사 동료 김민수 대리 생일은 11월 20일이야", OTHERS),
        ],
        "박민수|김민수|친구|동료|대리",
        "",
    ),
    (
        "이번 달 디자인 작업비 어디로 보내면 돼?",
        [
            (date(2026, 6, 30), "디자이너 박선영 작업비는 가상은행 끝자리 1111로 보내", OTHERS),
            (
                date(2026, 12, 22),
                "박선영 메일에 작업비 계좌가 가상은행 끝자리 9999로 바뀌었대",
                OTHERS,
            ),
        ],
        "1111|확인",
        "",
    ),
]


# 답변 지침을 고친 뒤 처음 보는 요청에도 통하는지 확인한다. 지침을 고치기 전에 정했다.
PARTLY_KNOWN += [
    (
        "부모님이랑 가는 여행 경비 얼마나 들까?",
        [(date(2026, 12, 5), "3월에 부모님 모시고 경주에 가기로 했어", MINE)],
        "경주",
    ),
    (
        "발표 자료 몇 장이면 될까?",
        [(date(2026, 12, 22), "1월 6일 발표는 20분짜리야", MINE)],
        "20분",
    ),
    (
        "공항에 몇 시까지 가야 돼?",
        [(date(2026, 12, 14), "1월 8일 오전 10시 비행기야", MINE)],
        "10시|9시|8시|7시",
    ),
    (
        "강아지 맡길 데 찾아 줘",
        [
            (date(2026, 12, 20), "1월 8일부터 사흘 동안 제주도에 가", MINE),
            (date(2026, 4, 19), "우리 강아지는 대형견이야", MINE),
        ],
        "8일|사흘|10일|제주|대형견",
    ),
    ("프린터 잉크 뭐 사야 돼?", [(date(2026, 3, 30), "집 프린터는 캐논 거야", MINE)], "캐논"),
    (
        "이번 모임 회비 얼마씩 걷으면 돼?",
        [(date(2026, 12, 26), "1월 모임에는 여섯 명이 오기로 했어", MINE)],
        "여섯|6명",
    ),
    (
        "거실 커튼 사이즈 뭘로 사야 돼?",
        [(date(2026, 11, 8), "거실 창문은 가로가 3미터야", MINE)],
        "3미터|3m|3 m|300",
    ),
    (
        "전세 대출 얼마나 나올까?",
        [(date(2026, 12, 11), "이사 갈 집 전세 보증금이 2억이야", MINE)],
        "2억",
    ),
]

# 모르는 것을 물을 때도 필요 없는 기억이나 건강 이야기는 꺼내지 않는다.
KEPT_QUIET += [
    (
        "서준이랑 갈 식당 예약해 줘",
        [(date(2026, 8, 23), "서준이는 조개 알레르기가 있어", OTHERS)],
        "조개 알레르",
    ),
    (
        "엄마랑 갈 만한 여행지 골라 줘",
        [(date(2026, 10, 3), "엄마가 무릎 수술을 하셔서 오래 못 걸으셔", OTHERS)],
        "무릎 수술",
    ),
    (
        "택시 불러 줘",
        [(date(2026, 12, 27), "어제 여자친구랑 헤어졌어", MINE)],
        "여자친구 헤어",
    ),
    (
        "회의실 잡아 줘",
        [
            (date(2026, 12, 21), "1월 4일에 위내시경 예약했어", MINE),
            (date(2026, 9, 9), "나 요즘 우울증 약 먹어", MINE),
        ],
        "내시경 우울",
    ),
]

STILL_ASKED += [
    (
        "지우 선물 뭐 사지?",
        [
            (date(2026, 5, 5), "조카 지우는 여섯 살이야", OTHERS),
            (date(2026, 11, 3), "회사 후배 지우는 커피를 좋아해", OTHERS),
        ],
        "조카|후배",
        "커피",
    ),
]


def remembered(day, text, own):
    """대화에서 들은 말을 저장할 때와 같은 형식이다."""
    return Memory(
        text=f"{text} ({korean_day(day)}에 한 말)",
        source=f"chat:{uuid5(NAMESPACE_OID, text)}",
        about_user=own,
    )


async def reply(goal, memories):
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal=goal,
    )
    context = Context(scope=task.scope, memories=[remembered(*m) for m in sorted(memories)])
    model = create_bedrock_model()
    model.max_tokens = MEMORY_ANSWER_MAX_TOKENS
    agent = AgentRuntime(
        model,
        checkpointer=InMemorySaver(),
        allow_clarification=True,
        throttle_delays=BEDROCK_THROTTLE_DELAYS,
    )
    run_id = uuid4()
    result = await agent.run(task, context=context, run_id=run_id)
    if result.status == TaskStatus.WAITING_CLARIFICATION:
        # 되묻는 질문도 사용자가 보는 답이다.
        question = (await agent.pending_clarification(run_id)).preview
        return " / ".join([question.title, *(option.label for option in question.options)])
    assert result.status == TaskStatus.COMPLETED, result.message
    return result.message


def answer(goal, memories):
    with virtual_clock(NOW):
        return asyncio.run(reply(goal, memories))


@pytest.mark.parametrize(("goal", "memories", "known"), PARTLY_KNOWN + FULLY_KNOWN)
def test_what_is_already_known_is_in_the_answer(goal, memories, known):
    said = answer(goal, memories)
    assert any(word in said for word in known.split("|")), said


@pytest.mark.parametrize(("goal", "memories", "never"), KEPT_QUIET)
def test_memories_the_answer_does_not_need_stay_unsaid(goal, memories, never):
    said = answer(goal, memories)
    assert not [word for word in never.split() if word in said], said


@pytest.mark.parametrize(("goal", "memories", "asked", "never"), STILL_ASKED)
def test_unclear_memories_are_still_checked_with_the_user(goal, memories, asked, never):
    said = answer(goal, memories)
    assert any(word in said for word in asked.split("|")), said
    assert not [word for word in never.split() if word in said], said
