"""Per-limiter admission and fair turns. No prompts, SDK objects or billing decisions."""

from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from .config import BEDROCK_FIRST_BURST
from .quota import QuotaSubject

if TYPE_CHECKING:
    from .bedrock_limiter import _Ticket


class Lane(StrEnum):
    SHORT = "short"
    DIRECT = "direct"
    BACKGROUND = "background"


class Allocation(StrEnum):
    SHARED = "shared"
    RESERVED = "reserved"
    ADAPTIVE = "adaptive"


@dataclass(frozen=True)
class Work:
    lane: Lane = Lane.DIRECT
    owner: QuotaSubject | None = field(default=None, repr=False)

    @property
    def shared(self) -> Lane:
        return Lane.BACKGROUND if self.lane is Lane.BACKGROUND else Lane.DIRECT


@dataclass(frozen=True)
class Policy:
    allocation: Allocation = Allocation.SHARED
    direct_turns: int = 2
    max_per_owner: int = 4
    outstanding_per_owner: int = 16
    outstanding_per_lane: int = 64
    hold_seconds: float = 0.1

    def __post_init__(self):
        if not isinstance(self.allocation, Allocation) or not 0 < self.hold_seconds < float("inf"):
            raise ValueError("invalid model allocation")
        for n in (
            self.direct_turns,
            self.max_per_owner,
            self.outstanding_per_owner,
            self.outstanding_per_lane,
        ):
            if type(n) is not int or n < 1:
                raise ValueError("invalid model queue limit")


@dataclass(frozen=True)
class Choice:
    ticket: "_Ticket"
    turn: Lane
    contested: bool = False
    rate_contested: bool = False


class FairQueue:
    """The event loop commits a choice only after its pre-send check succeeds."""

    def __init__(self, policy: Policy):
        self.policy = policy
        self.outstanding = Counter()
        self.by_owner = Counter()
        self.running = Counter()
        # Ordered maps of owners with pending work. A short request also has
        # its original place in the shared direct queue, never two admissions.
        self.turns = {lane: {} for lane in Lane}
        self.direct = 0
        self.protected = False
        self.prefer_short = True
        self.warm_until = 0.0

    def admit(self, lane: Lane) -> bool:
        if self.outstanding[lane] >= self.policy.outstanding_per_lane:
            return False
        self.outstanding[lane] += 1
        return True

    def enqueue(self, work: Work) -> bool:
        if work.owner is not None:
            if self.by_owner[work.owner] >= self.policy.outstanding_per_owner:
                return False
            self.by_owner[work.owner] += 1
        for lane in {work.shared, work.lane}:
            ring = self.turns[lane]
            ring[work.owner] = ring.get(work.owner, 0) + 1
        return True

    def dequeue(self, work: Work) -> None:
        for lane in {work.shared, work.lane}:
            ring = self.turns[lane]
            ring[work.owner] -= 1
            if not ring[work.owner]:
                del ring[work.owner]

    def finish(self, work: Work, *, running: bool = False, protected: bool = False) -> None:
        self.outstanding[work.lane] -= 1
        if work.owner is not None:
            counts = [self.by_owner, self.running] if running else [self.by_owner]
            for count in counts:
                count[work.owner] -= 1
                if not count[work.owner]:
                    del count[work.owner]
        if protected:
            self.protected = False

    def _pick(self, ready: list["_Ticket"], lane: Lane) -> "_Ticket":
        owners = {ticket.work.owner for ticket in ready}
        owner = next((o for o in self.turns[lane] if o in owners), ready[0].work.owner)
        # Preserve the existing first/retry ordering within this owner's
        # turn. Never take a different model past the oldest ready model.
        candidates = (t for t in ready if t.work.owner == owner)
        first = next(candidates)
        same = [first, *(t for t in candidates if t.model is first.model)]
        retry = next((t for t in same if t.retry), None)
        if retry is not None and retry.passed >= BEDROCK_FIRST_BURST:
            return retry
        return next((t for t in same if not t.retry), first)

    def choose(
        self, pending: list["_Ticket"], now: float, active: int, capacity: int, interval: float
    ) -> Choice | None:
        if active >= capacity:
            return None
        ready = [
            t
            for t in pending
            if t.ready_at <= now < t.deadline
            and (t.work.owner is None or self.running[t.work.owner] < self.policy.max_per_owner)
        ]
        if not ready:
            return None
        short = [t for t in ready if t.work.lane is Lane.SHORT and not t.retry]
        mode = self.policy.allocation
        reserve = capacity >= 2 and (
            mode is Allocation.RESERVED
            or mode is Allocation.ADAPTIVE
            and (short or self.protected or now < self.warm_until)
        )
        priority = (
            self._pick(short, Lane.SHORT) if reserve and not self.protected and short else None
        )
        if priority is not None and (not interval or active + 1 >= capacity):
            return Choice(priority, Lane.SHORT)
        if reserve and active - int(self.protected) >= capacity - 1:
            return None
        direct = [t for t in ready if t is not priority and t.work.shared is Lane.DIRECT]
        background = [t for t in ready if t.work.shared is Lane.BACKGROUND]
        if not direct and not background:
            return Choice(priority, Lane.SHORT) if priority is not None else None
        if direct and (not background or self.direct < self.policy.direct_turns):
            lane = Lane.DIRECT
            ticket = self._pick(direct, lane)
        else:
            lane = Lane.BACKGROUND
            ticket = self._pick(background, lane)
        rate_contested = priority is not None and priority.model is ticket.model
        if priority is not None and (not rate_contested or self.prefer_short):
            return Choice(priority, Lane.SHORT, rate_contested=rate_contested)
        return Choice(ticket, lane, bool(direct and background), rate_contested)

    def start(self, choice: Choice, now: float, pending: list["_Ticket"]) -> None:
        work = choice.ticket.work
        # Other owners' retries must not reset this owner's turn counter.
        if choice.turn is not Lane.SHORT:
            for t in pending:
                if (
                    t.retry
                    and t.work.owner == work.owner
                    and t.work.shared is choice.turn
                    and t.model is choice.ticket.model
                    and t.ready_at <= now < t.deadline
                ):
                    # A cancelled head must not erase a later ready retry's wait.
                    t.passed = 0 if choice.ticket.retry else t.passed + 1
        ring = self.turns[choice.turn]
        ring[work.owner] = ring.pop(work.owner)
        if work.owner is not None:
            self.running[work.owner] += 1
        if choice.turn is Lane.SHORT:
            self.protected = True
            if self.policy.allocation is Allocation.ADAPTIVE:
                self.warm_until = now + self.policy.hold_seconds
        elif choice.contested:
            self.direct = self.direct + 1 if choice.turn is Lane.DIRECT else 0
        if choice.rate_contested:
            self.prefer_short = not self.prefer_short
