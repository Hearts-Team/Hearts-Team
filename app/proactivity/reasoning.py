"""지금 개입할지 보류할지 판단하고 근거 기록.

지금은 문자 정보를 일정, 시계와 비교해 겹치는 일정과 임박한 마감을 찾는 데까지 한다. 값만으로 정할 수
있는 것만 확실하다고 하고, 일의 뜻을 알아야 하는 것은 왜 확실하지 않은지를 함께 돌려준다. 믿을 수 없는
일정으로는 겹친다고도, 겹치지 않는다고도 하지 않는다.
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

# 가져온 지 이만큼 지난 일정까지 믿는다. 판단은 소식이 올 때만 하므로 짧게 잡아도 다시 가져오는 일은
# 소식마다 한 번이다. 문자를 해석하고 조회를 다시 시도하는 시간보다는 길어야 한다. 재서 정한 값이 아니다.
CALENDAR_MAX_AGE = timedelta(minutes=5)


class Doubt(StrEnum):
    """값만으로는 겹친다고 단정할 수 없는 이유."""

    LENGTH = "length"  # 예약이 언제 끝나는지 몰라, 길이를 짐작해야만 겹친다
    SAME = "same"  # 다른 일정이 아니라 그 예약을 적어 둔 것일 수 있다
    ALL_DAY = "all_day"  # 생일이나 휴가처럼 시간을 차지하지 않는 종일 일정일 수 있다


class Gap(StrEnum):
    """겹치지 않는다고 말할 수 없는 이유. 일정을 다시 가져와서 판단해야 한다."""

    MISSING = "missing"  # 일정을 받지 못했다. 받았는데 비어 있는 것과 다르다
    STALE = "stale"  # 가져온 지 오래되어 그사이에 바뀌었을 수 있다
    FUTURE = "future"  # 가져온 시각이 현재보다 뒤라 얼마나 지났는지 알 수 없다
    PERIOD = "period"  # 예약 시간의 일부나 전부가 조회 기간 밖이다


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
    # 있으면 overlaps가 비어 있어도 겹치지 않는다는 뜻이 아니다. 마감은 일정 없이 찾으므로 영향이 없다.
    gap: Gap | None = None
    # 임박한 마감.
    deadline: datetime | None = None
    # 아직 이른 마감이면 임박해지는 시각. 그때 다시 봐야 한다.
    look_again_at: datetime | None = None

    @property
    def covered(self) -> bool:
        """False면 예약 시간 전체를 확인하지 못했다. Runtime이 제안을 다시 확인할 때 읽는다."""
        return self.gap is None


def assess(facts: NotificationFacts, calendar: CalendarSnapshot | None, now: datetime) -> Findings:
    """일정을 믿을 수 있을 때만 비교한다. 일정을 받지 못했으면 빈 일정이 아니라 None을 넘긴다.

    now는 일정을 받은 뒤에 잰다. 먼저 재면 방금 가져온 일정이 미래의 것으로 보인다.
    """
    if calendar is None:
        gap = Gap.MISSING
    elif calendar.synced_at > now:
        gap = Gap.FUTURE
    elif now - calendar.synced_at > CALENDAR_MAX_AGE:
        gap = Gap.STALE
    else:
        return find(facts, calendar, now)
    # 믿을 수 없는 일정에서 찾은 충돌은 이미 옮겨졌을 수 있어 돌려주지 않는다. 다시 가져오면 남아 있는
    # 충돌은 또 찾는다. 앞으로의 예약이 없으면 일정이 필요 없으므로 다시 가져올 이유도 없다.
    return Findings((), gap if _ahead(facts, now) else None, *_deadline(facts, now))


def find(facts: NotificationFacts, calendar: CalendarSnapshot, now: datetime) -> Findings:
    """받은 일정을 그대로 비교한다. 얼마나 오래된 것까지 믿을지는 부르는 쪽이 먼저 확인한다."""
    overlaps, gap = (), None
    if _ahead(facts, now):
        overlaps, covered = _overlaps(facts.subject, facts.starts_at, calendar)
        gap = None if covered else Gap.PERIOD
    return Findings(overlaps, gap, *_deadline(facts, now))


def _ahead(facts: NotificationFacts, now: datetime) -> bool:
    """이미 시작한 예약은 옮길 수 있는 때가 지났으므로 비교하지 않는다."""
    return facts.starts_at is not None and facts.starts_at > now


def _deadline(facts: NotificationFacts, now: datetime) -> tuple[datetime | None, datetime | None]:
    """임박한 마감과, 아직 이르면 다시 볼 시각. 지난 마감은 찾지 않는다."""
    if facts.deadline is None or facts.deadline <= now:
        return None, None
    near_from = _near_from(facts.deadline)
    return (facts.deadline, None) if near_from <= now else (None, near_from)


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
