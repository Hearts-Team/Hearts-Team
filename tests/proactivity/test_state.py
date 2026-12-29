"""한 가지 일에 관한 소식이 여럿일 때 무엇이 남는지 확인한다.

각 줄은 한 시간 간격으로 온 소식이다. 두 번째부터는 모두 같은 사건에 묶인다고 본다.
첫 소식의 판정이 None이면 모델을 부르지 않는다.
"""

import pytest

from app.proactivity.state import read_case
from app.proactivity.watch import Kind, find

from .conftest import NOW
from .test_grouping import NEW, add, answer
from .test_inbox import SCOPE
from .test_watch import DAY, HOUR, TOMORROW, clock, found, inbox, watcher  # noqa: F401


def wait(thing, days=None):
    return {"awaiting": thing} | ({"awaited_by": NOW + days * DAY} if days else {})


def due(days):
    return {"deadline": NOW + days * DAY}


def at(days, hours=0):
    return {"starts": TOMORROW + days * DAY + hours * HOUR}


ARRIVED, DONE, CHANGED, CANCELLED = (
    {"arrived": True},
    {"done": True},
    {"changed": True},
    {"cancelled": True},
)
REFUND = CANCELLED | CHANGED | wait("환불", 7)
NIGHT = {"deadline": (NOW + 3 * DAY).replace(hour=14, minute=59)}  # 한국 시각 23:59
SIX = {"deadline": (NOW + 3 * DAY).replace(hour=9)}  # 같은 날 18:00

LEFT = {
    "도착 소식이 두 번 와도 다른 물건은 남는다": (
        [
            ("의자 발송", None, wait("의자 배송", 3)),
            ("책상 발송", {}, wait("책상 배송", 20)),
            ("의자 배송 완료", ARRIVED, {}),
            ("[택배] 의자 배송 완료", ARRIVED, {}),
        ],
        20,
        {(Kind.MISSING, "책상 발송")},
    ),
    "납부 소식이 두 번 와도 다른 기한은 남는다": (
        [
            ("계약금 납부 안내", {}, due(3)),
            ("잔금 납부 안내", {}, due(20)),
            ("계약금 납부 확인", DONE, {}),
            ("[은행] 계약금 이체 완료", DONE, {}),
        ],
        20,
        {(Kind.DUE, "잔금 납부 안내")},
    ),
    "마치며 함께 적은 다음 기한은 남는다": (
        [
            ("계약금 납부 안내", {}, due(3)),
            ("잔금 납부 안내", {}, due(20)),
            ("계약금 확인, 잔금은 28일까지", DONE, due(20)),
        ],
        20,
        {(Kind.DUE, "계약금 확인, 잔금은 28일까지")},
    ),
    "일정을 옮기며 적은 기한은 앞의 기한을 지우지 않는다": (
        [
            ("여행 잔금", {}, due(20)),
            ("출발 시각 변경, 여권 사본 제출", {}, CHANGED | at(30) | due(7)),
        ],
        20,
        {(Kind.DUE, "여행 잔금")},
    ),
    "하나를 취소하고 환불받아도 다른 물건은 남는다": (
        [
            ("의자 발송", None, wait("의자", 3)),
            ("책상 발송", {}, wait("책상", 5)),
            ("의자 취소, 환불 예정", {}, REFUND),
        ],
        7,
        {(Kind.MISSING, "책상 발송"), (Kind.MISSING, "의자 취소, 환불 예정")},
    ),
    "날짜 없이 기다리는 것도 지켜본다": (
        [
            ("교환 접수", None, wait("교환할 신발", 10)),
            ("차액을 돌려준다고 함", {}, wait("차액 환불")),
        ],
        4,
        {(Kind.MISSING, "차액을 돌려준다고 함")},
    ),
    "날짜를 약속받으면 그 날짜까지 기다린다": (
        [
            ("견적 부탁", None, wait("견적 답장")),
            ("열흘 뒤에 보내겠다는 답", {}, wait("견적서", 10)),
        ],
        5,
        set(),
    ),
    "같은 날을 덜 정확하게 말한 기한은 하나다": (
        [
            ("11일까지 제출", {}, NIGHT),
            ("11일 18시까지 제출", {}, SIX),
            ("제출 확인", DONE, {}),
        ],
        3.5,
        set(),
    ),
    "끝난 뒤의 영수증이 기한을 되살리지 않는다": (
        [
            ("관리비 청구", {}, due(3)),
            ("관리비 납부 완료", {"ended": True}, {}),
            ("관리비 영수증 발급 예정", {}, due(3)),
        ],
        3,
        set(),
    ),
    "뒤의 기한을 먼저 마쳐도 함께 적은 앞의 기한은 남는다": (
        [
            ("중도금 납부 안내", {}, due(3)),
            ("잔금 납부 안내", {}, due(20)),
            ("잔금 확인, 중도금은 11일까지", DONE, due(3)),
        ],
        3,
        {(Kind.DUE, "잔금 확인, 중도금은 11일까지")},
    ),
}


@pytest.mark.parametrize("name", LEFT)
def test_what_is_left(inbox, watcher, clock, name):  # noqa: F811
    notices, days, expected = LEFT[name]
    put(inbox, notices)
    clock.now = NOW + days * DAY
    watcher.check_time(lambda user, assistant: clock.now)
    assert {(kind, what) for kind, _, what, _ in found(watcher)} == expected


def put(inbox, notices):  # noqa: F811
    for hour, (what, said, facts) in enumerate(notices):
        facts = dict(facts)
        if hour:
            results = (answer("same", 1, **said),)
        else:
            results = () if said is None else (NEW,)
        deadline = facts.pop("deadline", None)
        add(inbox, what, *results, at=NOW + hour * HOUR, deadline=deadline, facts=facts)


DIFFERENT = {"mismatch": "장소가 다름"}
PLANS = {
    "시각이 같아도 장소가 다르면 알린다": (
        [("강남에서 만남", None, at(0)), ("판교에서 만남", DIFFERENT, at(0))],
        {"강남에서 만남"},
        1,
    ),
    "앞 소식에 시각이 없어도 다른 점을 알린다": (
        [("내일 강남에서 만남", {}, {}), ("12시 판교에서 만남", DIFFERENT, at(0))],
        {"12시 판교에서 만남"},
        1,
    ),
    "같은 회차를 두 번 취소해도 다음 회차는 남는다": (
        [
            ("9일 수업", None, at(0)),
            ("16일 수업", {}, at(7)),
            ("9일 휴강", {}, CANCELLED | at(0)),
            ("[문자] 9일 휴강", {}, CANCELLED | at(0)),
        ],
        {"16일 수업"},
        0,
    ),
    "모르던 회차의 취소는 아는 일정을 지우지 않는다": (
        [("9일 수업", None, at(0)), ("23일 휴강", {}, CANCELLED | at(14))],
        {"9일 수업"},
        0,
    ),
    "옮긴 뒤에 옛 시각을 취소해도 새 시각은 남는다": (
        [
            ("12시 예약", None, at(0)),
            ("16시로 옮김", {}, CHANGED | at(0, 4)),
            ("기존 12시 예약 취소", {}, CANCELLED | at(0)),
        ],
        {"16시로 옮김"},
        0,
    ),
    "새로 잡은 뒤에 옛 시각을 취소하면 새 시각이 일정이다": (
        [
            ("12시 예약", None, at(0)),
            ("16시 예약", {}, at(0, 4)),
            ("12시 예약 취소", {}, CANCELLED | at(0)),
        ],
        {"16시 예약"},
        0,
    ),
}


@pytest.mark.parametrize("name", PLANS)
def test_which_plans_are_left(inbox, watcher, name):  # noqa: F811
    notices, expected, mismatches = PLANS[name]
    put(inbox, notices)
    [case] = inbox.cases(SCOPE.user_id, SCOPE.assistant_id)
    state = read_case(case)
    assert {plan.what for plan in state.plans} == expected
    assert len(state.mismatches) == mismatches


def test_waits_share_a_notice_only_for_the_same_time(inbox, watcher, clock):  # noqa: F811
    put(
        inbox,
        [
            ("의자 발송", None, wait("의자", 3)),
            ("책상 발송", {}, wait("책상", 2)),
            ("조명 발송", {}, wait("조명", 3)),
            ("잔금 안내", {}, due(3)),
        ],
    )
    clock.now = NOW + 3 * DAY
    cases = inbox.cases(SCOPE.user_id, SCOPE.assistant_id)
    names = [p.record.what for p in find(cases, clock.now)]
    assert names == ["잔금 안내", "책상 발송", "조명 발송"]

    watcher.check_time(lambda user, assistant: None)
    assert [what for _, _, what, _ in found(watcher)] == ["잔금 안내"]
    watcher.check_time(lambda user, assistant: NOW + 2 * DAY)
    assert {what for _, _, what, _ in found(watcher)} == {"잔금 안내", "책상 발송"}
    watcher.check_time(lambda user, assistant: clock.now)
    watcher.check_time(lambda user, assistant: pytest.fail("이미 알린 일의 수집 상태를 물음"))
    signals = watcher.open(SCOPE.user_id, SCOPE.assistant_id)
    [later] = [s for s in signals if s.record.what == "조명 발송"]
    assert later.reason.endswith(": 의자, 조명")


def test_reply_processed_last_is_still_a_reply(inbox, watcher, clock):  # noqa: F811
    """계정마다 가져오는 때가 달라, 답장보다 뒤에 일어난 소식을 먼저 처리할 수 있다."""
    add(inbox, "견적 부탁", at=NOW, facts=wait("견적", 2))
    add(inbox, "다른 이야기", answer("same", 1), at=NOW + 5 * HOUR)
    add(inbox, "견적서", answer("same", 1, arrived=True), at=NOW + 3 * HOUR)
    clock.now = NOW + 2 * DAY
    watcher.check_time(lambda user, assistant: clock.now)
    assert found(watcher) == []
