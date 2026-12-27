"""지금 개입할지 보류할지 판단하고 근거 기록.

지금은 문자 정보를 일정, 시계와 비교해 겹치는 일정과 임박한 마감을 찾는 데까지 한다. 값만으로 정할 수
있는 것만 확실하다고 하고, 일의 뜻을 알아야 하는 것은 왜 확실하지 않은지를 함께 돌려준다.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import StrEnum

from app.contracts import CalendarEvent, CalendarSnapshot, NotificationFacts, TimeWindow
from app.contracts.proactivity import ConflictRef

from .detection import USER_TIMEZONE
from .state import alike, same_name
from .watch import POSSIBLE_LENGTH

# 마감 날짜의 며칠 전부터 임박했다고 보는가. 남은 시간으로 정하면 "내일까지"라는 같은 말도 소식이 온
# 시각에 따라 24시간 안에 들기도 하고 들지 않기도 한다.
DEADLINE_DAYS = 1


class Doubt(StrEnum):
    """값만으로는 겹친다고 단정할 수 없는 이유."""

    LENGTH = "length"  # 예약이 언제 끝나는지 몰라, 길이를 짐작해야만 겹친다
    SAME = "same"  # 다른 일정이 아니라 그 예약을 적어 둔 것일 수 있다
    ALL_DAY = "all_day"  # 생일이나 휴가처럼 시간을 차지하지 않는 종일 일정일 수 있다


@dataclass(frozen=True)
class Overlap:
    """예약과 시간이 겹치는 일정. doubts가 비어 있으면 값만으로 확실하다."""

    conflict: ConflictRef
    title: str
    window: TimeWindow
    doubts: tuple[Doubt, ...] = ()


@dataclass(frozen=True)
class Findings:
    # 확실한 것이 앞에 온다.
    overlaps: tuple[Overlap, ...] = ()
    # False면 예약 시간의 일부나 전부가 조회 기간 밖이다. overlaps가 비어 있어도 겹치지 않는다는 뜻이 아니다.
    covered: bool = True
    # 임박한 마감.
    deadline: datetime | None = None
    # 아직 이른 마감이면 임박해지는 시각. 그때 다시 봐야 한다.
    look_again_at: datetime | None = None


def find(facts: NotificationFacts, calendar: CalendarSnapshot, now: datetime) -> Findings:
    """이미 시작한 예약과 지난 마감은 처리할 수 있는 때가 지났으므로 찾지 않는다."""
    overlaps, covered = (), True
    if facts.starts_at and facts.starts_at > now:
        overlaps, covered = _overlaps(facts.subject, facts.starts_at, calendar)
    deadline = look_again_at = None
    if facts.deadline and facts.deadline > now:
        near_from = _near_from(facts.deadline)
        if near_from <= now:
            deadline = facts.deadline
        else:
            look_again_at = near_from
    return Findings(overlaps, covered, deadline, look_again_at)


def _overlaps(
    subject: str, starts: datetime, calendar: CalendarSnapshot
) -> tuple[tuple[Overlap, ...], bool]:
    # 예약 자신이 이미 캘린더에 있으면 충돌이 아니고, 문자에 없는 끝나는 시각을 알려 준다. 다른 일을
    # 자신으로 보면 충돌을 놓치므로, 이름이 일부만 비슷하면 자신으로 보지 않고 _doubts에 남긴다.
    own = [
        event
        for event in calendar.events
        if event.window.start == starts and same_name(event.title, subject)
    ]
    ends = max((event.window.end for event in own), default=starts + POSSIBLE_LENGTH)
    found = [
        Overlap(
            ConflictRef(
                account_id=calendar.account_id, event_id=event.event_id, revision=event.revision
            ),
            event.title,
            event.window,
            _doubts(event, subject, starts, own_known=bool(own)),
        )
        for event in calendar.events
        # 끝나는 시각은 일정에 넣지 않는다. 15시에 끝나는 일과 15시에 시작하는 일은 겹치지 않는다.
        if event not in own and event.window.start < ends and starts < event.window.end
    ]
    found.sort(key=lambda overlap: (len(overlap.doubts), overlap.window.start))
    return tuple(found), calendar.period.start <= starts and ends <= calendar.period.end


def _doubts(
    event: CalendarEvent, subject: str, starts: datetime, *, own_known: bool
) -> tuple[Doubt, ...]:
    doubts = []
    if not own_known:
        # 예약이 시작할 때 이미 진행 중인 일정은 예약의 길이와 관계없이 겹친다.
        if event.window.start > starts:
            doubts.append(Doubt.LENGTH)
        named_alike = same_name(event.title, subject) or alike(event.title, subject)
        if event.window.start == starts or named_alike:
            doubts.append(Doubt.SAME)
    edges = (event.window.start, event.window.end)
    if all(at.astimezone(USER_TIMEZONE).time() == time() for at in edges):
        doubts.append(Doubt.ALL_DAY)
    return tuple(doubts)


def _near_from(deadline: datetime) -> datetime:
    """마감이 임박했다고 보기 시작하는 시각. 사용자의 시간대에서 하루가 시작하는 때다."""
    # 0시 마감은 그날이 아니라 전날의 끝을 뜻한다.
    last_day = (deadline - timedelta(microseconds=1)).astimezone(USER_TIMEZONE).date()
    return datetime.combine(last_day - timedelta(days=DEADLINE_DAYS), time(), USER_TIMEZONE)
