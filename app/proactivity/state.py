"""한 사건의 소식을 발생한 순서대로 읽어 지금 남아 있는 일정, 기한, 기다리는 것을 계산한다.

결과를 저장하지 않고 볼 때마다 처음부터 다시 읽는다. 옛 소식이 늦게 오거나 계정 연결을 끊어 소식이
사라져도, 남은 소식만으로 바른 상태가 나온다.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime

from .detection import USER_TIMEZONE
from .inbox import Case, Outcome, Record


@dataclass
class Due:
    """사용자가 마쳐야 하는 일의 기한."""

    deadline: datetime
    since: datetime
    record: Record
    needed: bool


@dataclass(frozen=True)
class Mismatch:
    """앞의 소식과 맞지 않는 소식. times는 서로 다른 두 시각이고, 시각이 아닌 것이면 None이다."""

    record: Record
    other: Record | None
    detail: str
    sure: bool
    times: tuple[datetime, datetime] | None = None


@dataclass
class State:
    plans: list[Record] = field(default_factory=list)
    dues: list[Due] = field(default_factory=list)
    waits: list[Record] = field(default_factory=list)
    mismatches: list[Mismatch] = field(default_factory=list)


def local(at: datetime) -> str:
    return at.astimezone(USER_TIMEZONE).strftime("%Y-%m-%d %H:%M")


def _day(at: datetime):
    return at.astimezone(USER_TIMEZONE).date()


def _words(text: str) -> set[str]:
    return set(text.lower().split())


def _mentions(text: str, word: str) -> bool:
    """글에 그 말이 나오는가. "책이"처럼 조사가 붙어도 찾고, "공책"의 "책"은 찾지 않는다."""
    return any(token.startswith(word) for token in text.lower().split())


def _same_thing(a: str, b: str) -> bool:
    """기다리는 것의 이름이 같은 것을 가리키는가. '소파'와 '소파 배송'은 같다고 본다."""
    short, long = sorted(("".join(a.lower().split()), "".join(b.lower().split())), key=len)
    return short in long or len(_words(a) & _words(b)) * 2 >= len(_words(a) | _words(b))


def _moved(record: Record, before: Record | None) -> Record:
    """시각만 옮긴 소식에는 장소와 끝이 없을 때가 많다. 장소와 걸리는 시간은 그대로라고 본다."""
    if before is None:
        return record
    length = before.ends and before.ends - before.starts
    ends = record.ends or (length and record.starts + length)
    return replace(record, place=record.place or before.place, ends=ends)


class _Reader:
    def __init__(self):
        self.plans: list[Record] = []  # 마지막에 말한 일정이 맨 뒤에 있다
        self.moved: dict[datetime, Record] = {}  # 바뀌기 전의 시각과, 그것을 대신한 일정
        self.cancelled: dict[datetime, Record] = {}  # 취소된 시각과, 취소를 알린 소식
        self.times: list[Mismatch] = []
        self.others: list[Mismatch] = []
        self.dues: list[Due] = []
        self.closed: set[datetime] = set()  # 마쳤거나 다른 기한으로 바뀐 기한. 다시 알려도 무시한다
        self.waits: list[Record] = []

    def read(self, record: Record) -> None:
        if record.cancelled:
            self._cancel(record)
        elif record.changed:
            self._change(record)
        else:
            self._plan(record)
        # 이미 해결된 뒤에 늦게 처리한 소식의 기한과 기다리는 것은 남은 일이 아니다.
        if not record.settled:
            self._deadline(record)
            self._wait(record)

    def _target(self, record: Record) -> Record | None:
        """바뀌거나 취소된 일정. 여러 회차 가운데 어느 것인지 말하지 않으면 가장 가까운 것으로 본다."""
        left = [p for p in self.plans if p.starts > record.occurred_at] or self.plans
        near = record.starts or record.occurred_at
        return min(left, key=lambda plan: abs(plan.starts - near), default=None)

    def _cancel(self, record: Record) -> None:
        named = self._named(record)
        if named and len(named) < len(self.waits):
            # 여러 물건 가운데 하나만 취소됐다. 나머지는 계속 기다린다.
            self.waits = [w for w in self.waits if w not in named]
            return
        before = self._target(record)
        gone = [at for at, new in self.moved.items() if new is before]
        for at in [*gone, *([before.starts] if before else []), record.starts]:
            if at:
                self.moved.pop(at, None)
                self.cancelled[at] = record
        self.plans = [p for p in self.plans if p is not before]
        self.times.clear()
        if not self.plans:
            # 일 자체가 없어졌다. 환불처럼 새로 기다리는 것은 이 소식에서 다시 읽는다.
            self.others.clear()
            self.dues.clear()
            self.waits.clear()

    def _change(self, record: Record) -> None:
        before = self._target(record)
        if record.starts is None:
            # 시각이 아닌 것이 바뀌었다. 서로 달랐던 시각은 그대로 남는다.
            self.others.clear()
            if before and (record.place or record.ends):
                place, ends = record.place or before.place, record.ends or before.ends
                self._swap(before, replace(before, place=place, ends=ends))
            return
        self.times.clear()
        new = _moved(record, before)
        if before is None:
            self.plans.append(new)
        else:
            self._swap(before, new)
            if before.starts != new.starts:
                self.moved[before.starts] = new
        self.moved.pop(new.starts, None)
        self.cancelled.pop(new.starts, None)

    def _swap(self, before: Record, new: Record) -> None:
        self.plans = [*(p for p in self.plans if p is not before), new]
        self.moved = {at: new if plan is before else plan for at, plan in self.moved.items()}

    def _plan(self, record: Record) -> None:
        """바뀌었다고 말하지 않는 소식. 늦게 왔다는 것만으로 새 시각을 믿지 않는다."""
        if record.starts is None:
            if record.mismatch:
                other = self.plans[-1] if self.plans else None
                self.others.append(Mismatch(record, other, record.mismatch, True))
            return
        if known := next((p for p in self.plans if p.starts == record.starts), None):
            # 한 소식에는 장소만, 다른 소식에는 끝나는 시각만 있을 수 있다.
            place, ends = known.place or record.place, known.ends or record.ends
            self._swap(known, replace(known, place=place, ends=ends))
            return
        if cancel := self.cancelled.get(record.starts):
            detail = record.mismatch or f"취소된 {local(record.starts)} 일정을 다시 알림"
            self.times.append(
                Mismatch(record, cancel, detail, bool(record.mismatch), (record.starts,) * 2)
            )
            return
        # 바뀌기 전의 시각을 다시 말하는 소식은 바뀐 것을 모르는 곳에서 온 것이다.
        stale = self.moved.get(record.starts)
        day = _day(record.starts)
        other = stale or next((p for p in self.plans if _day(p.starts) == day), None)
        if other is None and record.mismatch and self.plans:
            other = self.plans[-1]
        if other is None:
            # 날짜가 다르고 LLM도 맞지 않는다고 하지 않았으면 매주 하는 모임의 다음 회차처럼
            # 한 가지 일의 다른 일정으로 본다.
            self.plans.append(record)
            return
        detail = f"일정이 {local(other.starts)}과 {local(record.starts)}로 서로 다름"
        # 하루에 두 번 하는 일일 수도 있으므로 LLM이 말하지 않은 것은 확실하다고 하지 않는다.
        sure = bool(record.mismatch or stale)
        self.times.append(
            Mismatch(record, other, record.mismatch or detail, sure, (other.starts, record.starts))
        )

    def _deadline(self, record: Record) -> None:
        if record.done and self.dues:
            # 무엇을 마쳤는지 모르면 먼저 닥친 것부터 마쳤다고 본다. 나머지는 계속 지켜본다.
            told = [due for due in self.dues if due.deadline == record.deadline]
            finished = told[0] if told else min(self.dues, key=lambda due: due.deadline)
            self.dues.remove(finished)
            self.closed.add(finished.deadline)
        if record.deadline is None or record.deadline in self.closed:
            return
        needed = record.outcome is Outcome.NEEDED
        if due := next((d for d in self.dues if d.deadline == record.deadline), None):
            # 이미 아는 기한을 다시 알린 소식은 "필요 없음"일 수 있다. 하나라도 필요했으면 지켜본다.
            due.record, due.needed = record, due.needed or needed
        elif record.changed and self.dues:
            before = min(self.dues, key=lambda due: abs(due.deadline - record.deadline))
            self.dues.remove(before)
            self.closed.add(before.deadline)
            needed = needed or before.needed
            self.dues.append(Due(record.deadline, record.occurred_at, record, needed))
        elif record.deadline > record.occurred_at:
            self.dues.append(Due(record.deadline, record.occurred_at, record, needed))

    def _wait(self, record: Record) -> None:
        if record.arrived and self.waits:
            self._arrive(record)
        if not record.awaiting:
            return
        if record.wait_guessed and self.waits:
            # 언제 오는지 말하지 않은 소식이 이미 아는 날짜를 덮어쓰지 않게 한다.
            return
        same = [w for w in self.waits if _same_thing(w.awaiting, record.awaiting)]
        if not same and record.changed and self.waits:
            same = [min(self.waits, key=lambda wait: abs(wait.wait_until - record.wait_until))]
        self.waits = [*(w for w in self.waits if w not in same), record]

    def _named(self, record: Record) -> list[Record]:
        """소식에 이름이 나온, 기다리는 것들. '택배'처럼 여러 이름에 함께 든 말로는 가리지 않는다."""
        found = []
        for wait in self.waits:
            common = set().union(*(_words(w.awaiting) for w in self.waits if w is not wait))
            own = _words(wait.awaiting) - common
            if any(_mentions(record.what, word) for word in own):
                found.append(wait)
        return found

    def _arrive(self, record: Record) -> None:
        came = self._named(record)
        if len(self.waits) == 1 or not came:
            # 무엇이 왔는지 이름으로 알 수 없으면 먼저 와야 하는 것이 왔다고 본다.
            came = [min(self.waits, key=lambda wait: wait.wait_until)]
        self.waits = [w for w in self.waits if w not in came]


def read_case(case: Case) -> State:
    if case.ended:
        return State()
    reader = _Reader()
    for record in case.records:
        # 보관 기간이 지나 글을 지운 소식은 읽을 내용이 없다.
        if record.what is not None:
            reader.read(record)
    mismatches = [*reader.times, *reader.others]
    return State(reader.plans, reader.dues, reader.waits, mismatches)
