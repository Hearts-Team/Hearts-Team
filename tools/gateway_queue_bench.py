"""Offline wall-clock comparison of the actual single-loop Gateway scheduler.

Run python -m tools.gateway_queue_bench. No API clients or billing database.
"""

import asyncio
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import ceil
from statistics import median
from uuid import UUID

from app.core.bedrock_limiter import BedrockLimiter, BedrockQueueTimeout
from app.core.model_queue import Allocation, Lane, Policy, Work
from app.core.quota import QuotaSubject

CAPACITY = 8
ROUNDS = 3


@dataclass(frozen=True)
class Arrival:
    at_ms: int
    lane: Lane
    user: int
    service_ms: int


def workloads():
    mail = [Arrival(0, Lane.BACKGROUND, 100 + i % 16, 70) for i in range(56)]
    questions = [Arrival(20 + i * 35, Lane.SHORT, 1 + i % 8, 12) for i in range(9)]
    direct = [Arrival(5 + (i // 4) * 25, Lane.DIRECT, 30 + i % 12, 48) for i in range(24)]
    return {
        "background": mail,
        "conversation": [Arrival(i * 4, Lane.SHORT, 1 + i % 12, 12) for i in range(96)],
        "sustained": mail[:16]
        + [Arrival(i * 18, Lane.BACKGROUND, 100 + i % 16, 70) for i in range(88)]
        + [Arrival(i * 20 + 5, Lane.DIRECT, 30 + i % 12, 48) for i in range(80)]
        + [Arrival(i * 16 + 8, Lane.SHORT, 1 + i % 8, 12) for i in range(100)],
        "burst": mail[:48] + questions,
        "mixed": mail[:32] + direct + questions,
        "shift": [Arrival(0, Lane.SHORT, 1, 12)]
        + [Arrival(20, Lane.BACKGROUND, item.user, 70) for item in mail[:48]]
        + [Arrival(60, Lane.SHORT, 2, 12), Arrival(265, Lane.SHORT, 3, 12)],
        "skew": [Arrival(0, Lane.DIRECT, 1, 60)] * 16
        + [Arrival(5, Lane.DIRECT, i, 24) for i in range(2, 14)]
        + mail[:16]
        + [Arrival(10, Lane.SHORT, i, 12) for i in range(14, 18)],
    }


def latency(values):
    ordered = sorted(values)
    return {
        "n": len(values),
        "p50_ms": round(median(values), 2),
        "p95_ms": round(ordered[ceil(0.95 * len(values)) - 1], 2),
        "max_ms": round(ordered[-1], 2),
    }


async def measure(mode: Allocation, trace: list[Arrival]):
    policy = Policy(mode)
    limiter = BedrockLimiter(capacity=CAPACITY, policy=policy, timeout=2.0)
    clock = asyncio.get_running_loop().time
    active = Counter()
    peak = owner_peak = 0
    busy = 0.0
    waits = defaultdict(list)
    completion = defaultdict(list)
    failures = Counter()
    lag = []
    origin = clock() + 0.015

    async def one(item):
        nonlocal peak, owner_peak, busy
        work = Work(item.lane, QuotaSubject.user(UUID(int=item.user)))
        target = origin + item.at_ms / 1000
        await asyncio.sleep(max(0, target - clock()))
        entered = clock()
        lag.append((entered - target) * 1000)
        try:
            async with limiter.request("offline", work=work) as wait:
                start = clock()
                active[item.user] += 1
                peak = max(peak, limiter._active)
                owner_peak = max(owner_peak, active[item.user])
                waits[item.lane].append((start - entered) * 1000)
                if item.lane is Lane.DIRECT and item.user != 1:
                    waits["other_direct"].append((start - entered) * 1000)
                await wait(asyncio.sleep(item.service_ms / 1000))
                end = clock()
                completion[item.lane].append((end - entered) * 1000)
                busy += end - start
                active[item.user] -= 1
        except BedrockQueueTimeout:
            failures[item.lane] += 1

    await asyncio.gather(*(one(item) for item in trace))
    elapsed = clock() - origin
    complete = len(trace) - failures.total()
    assert complete == sum(len(waits.get(lane, ())) for lane in Lane)
    assert not limiter._pending and not limiter._active and not limiter.queue.outstanding.total()
    assert (
        not limiter.queue.running
        and not limiter.queue.by_owner
        and not any(limiter.queue.turns.values())
    )
    assert peak <= CAPACITY and owner_peak <= policy.max_per_owner
    return dict(
        submitted=len(trace),
        completed=complete,
        expired=dict(failures),
        peak=peak,
        user_peak=owner_peak,
        max_start_lag_ms=round(max(lag), 2),
        requests_per_second=round(complete / elapsed, 2),
        elapsed_ms=round(elapsed * 1000, 2),
        utilization=round(busy / elapsed / CAPACITY, 4),
        completion={lane: latency(values) for lane, values in completion.items()},
        wait={lane: latency(values) for lane, values in waits.items()},
    )


async def main():
    modes = list(Allocation)
    result = {}
    for label, trace in workloads().items():
        rows = result[label] = {mode: [] for mode in modes}
        for turn in range(ROUNDS):
            for mode in modes[turn:] + modes[:turn]:
                rows[mode].append(await measure(mode, trace))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
