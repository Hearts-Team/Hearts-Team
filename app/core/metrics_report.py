"""합산한 수치에서 단계별 상태, 달라진 시점, 원인을 확인할 후보 배포를 찾는다."""

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from datetime import date
from itertools import accumulate, islice, pairwise
from statistics import median
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field

from .budget import NANO
from .metrics import BOOT, ENDS, FAILS, HUMAN, STEPS, Cell, Step, midpoint

Metric = Literal[
    "time", "slow", "failed", "unresolved", "cancelled", "rejected", "input_tokens", "calls"
]
Counts = Mapping[int, int]

UNKNOWN = "unknown"
QUALITY = frozenset({"failed", "unresolved", "cancelled", "rejected"})
# 사용자의 선택에 달린 지표와, 외부 서비스가 나빠져도 함께 나빠지는 지표다.
CHOSEN = frozenset({"cancelled", "rejected"})
SERVED = frozenset({"time", "slow", "failed", "unresolved"})
# 분포로 비교하는 지표가 넘어야 하는 최소 배수와 차이. 나머지 지표는 비율이다.
SCALES = {"time": (1.25, 20), "input_tokens": (1.1, 100), "calls": (1.25, 0)}
# 하위 단계를 감싸므로 하위 단계가 나빠지면 함께 나빠진다.
WRAPPERS = frozenset({"task", "model", "scheduler"})
SIGNIFICANCE = 0.05
SIDE = 8  # 변화 앞뒤에 필요한 최소 건수
DROP = 6  # 가장 유력한 지점과 구별되지 않는 지점의 점수 차이


class MetricsStep(BaseModel):
    step: str
    label: str = Field(description="단계의 화면 이름")
    area: str = Field(description="담당 영역")


class MetricsPriority(MetricsStep):
    text: str
    suspects: list[str] = Field(description="원인을 확인할 후보 배포. 유력한 순서")
    outside: bool = Field(description="배포와 무관하게 달라졌을 수도 있으면 true")
    alongside: str | None = Field(description="같은 배포에서 좋아진 점. 없으면 null")


class MetricsSuspect(BaseModel):
    release: str
    previous: str | None = Field(description="바로 앞의 배포. 모르면 null")


class MetricsChange(MetricsStep):
    metric: Metric = Field(
        description="time·input_tokens·calls는 밀리초·토큰·횟수, 나머지는 0~1 사이의 비율"
    )
    worse: bool
    ongoing: bool = Field(description="이 단계의 같은 지표에서 가장 최근에 생긴 변화")
    before: float = Field(description="앞 구간의 값. time은 중앙값, input_tokens·calls는 평균")
    after: float = Field(description="뒤 구간의 값. 계산 방법은 before와 같음")
    before_count: int
    after_count: int
    text: str
    since: date = Field(description="달라진 뒤 첫 기록의 날짜")
    alongside: str | None = Field(
        description="품질이 나빠진 변화와 같은 배포가 후보인 개선점. 없으면 null"
    )
    suspects: list[MetricsSuspect] = Field(
        description="원인을 확인할 후보 배포. 유력한 순서이며 원인으로 확정한 것은 아님"
    )
    outside: bool = Field(
        description="배포와 무관하게(외부 서비스, 사용량, 설정) 달라졌을 수도 있으면 true"
    )


class MetricsUsage(BaseModel):
    sent: int = Field(description="실제로 보낸 요청 수. 재시도 포함")
    retries: int
    held: int = Field(description="보내기 전에 멈춘 요청 수")
    input_tokens: int = Field(description="확인된 입력 토큰의 합")
    output_tokens: int = Field(description="확인된 출력 토큰의 합")
    input_p50: float | None = Field(description="요청당 입력 토큰의 중앙값. 모르면 null")
    known_cost_usd: float = Field(description="확인된 비용의 합")
    missing_usage: int = Field(description="보냈지만 토큰을 모르는 요청 수")
    missing_cost: int = Field(description="보냈지만 비용을 모르는 요청 수")
    wait_ms: float = Field(description="보내기 전 대기 시간의 합")
    sdk_ms: float = Field(description="모델 응답 시간의 합")
    models: dict[str, int] = Field(description="실제로 보낸 요청의 모델별 수. 많은 순서")


class MetricsDay(BaseModel):
    day: date
    calls: int | None = Field(description="끝난 호출 수. 실패만 기록하는 단계는 null")
    failed: int
    p50_ms: float | None


class MetricsStepReport(MetricsStep):
    calls: int | None = Field(description="끝난 호출 수. 실패만 기록하는 단계는 null")
    failed: int
    cancelled: int
    unfinished: int = Field(description="시작했지만 끝을 확인하지 못한 호출 수")
    untimed: int = Field(description="끝났지만 시간을 모르는 호출 수")
    statuses: dict[str, int]
    errors: dict[str, int]
    outcomes: dict[str, int] = Field(description="완료한 도구의 업무 결과별 수")
    p50_ms: float | None = Field(description="완료한 호출의 전체 시간. 모르면 null")
    p95_ms: float | None
    self_p50_ms: float | None = Field(description="하위 호출을 뺀 자체 시간. 모르면 null")
    self_p95_ms: float | None
    self_total_ms: float | None
    share: float | None = Field(
        description="모든 단계의 자체 시간 합에서 차지하는 비중. 사람을 기다리거나 모르면 null"
    )
    usage: MetricsUsage | None = Field(description="모델 호출이 아니면 null")
    daily: list[MetricsDay] = Field(description="기록이 있는 날만")


class MetricsReport(BaseModel):
    start_date: date
    end_date: date
    first_date: date | None = Field(description="이 기간에 기록이 있는 첫날. 없으면 null")
    persistent: bool = Field(description="수치를 파일에 저장하고 있으면 true")
    release: str | None = Field(description="지금 켜진 배포. 모르면 null")
    priorities: list[MetricsPriority] = Field(description="먼저 볼 것. 최대 5개")
    changes: list[MetricsChange] = Field(
        description="이 기간에 달라진 점. 나빠진 것, 이어지는 것, 최근 것 순서"
    )
    steps: list[MetricsStepReport] = Field(description="자체 시간의 합이 큰 순서")


class Slot(NamedTuple):
    day: str
    boot: str
    release: str


class Row(NamedTuple):
    slot: int  # 기록이 있는 칸의 순번
    day: str
    counts: Counts  # 값별 건수


type Rows = list[Row]


class Drift(NamedTuple):
    """건수만으로 알 수 없는 흔들림. 값은 칸 번호(시간과 토큰은 로그 눈금)나 0과 1의 분산이다."""

    noise: float  # 같은 날 안에서 호출마다
    days: float  # 날마다 함께


class Series(NamedTuple):
    step: str
    metric: Metric
    label: str
    rows: Rows


class Split(NamedTuple):
    p: float
    at: int  # 달라진 뒤 첫 행
    up: bool
    near: list[tuple[int, int, float]]  # 구별되지 않는 지점의 앞 칸, 뒤 칸, 점수


class Shift(NamedTuple):
    split: Split
    slot: int
    before: Counts
    after: Counts


class Found(NamedTuple):
    change: MetricsChange
    p: float
    first: int
    last: int


def build(
    cells: list[Cell], *, start: date, end: date, persistent: bool, release: str
) -> MetricsReport:
    """start보다 앞선 칸은 달라진 점을 찾을 때만 쓴다."""
    first, last = start.isoformat(), end.isoformat()
    cells = [cell for cell in cells if cell.day <= last]
    recorded = [cell for cell in cells if cell.day >= first and cell.step != BOOT]
    steps = summarize(recorded)
    changes = [change for change in find_changes(cells) if change.since >= start]
    return MetricsReport(
        start_date=start,
        end_date=end,
        first_date=min((date.fromisoformat(cell.day) for cell in recorded), default=None),
        persistent=persistent,
        release=None if release == UNKNOWN else release,
        priorities=prioritize(steps, changes),
        changes=changes,
        steps=steps,
    )


def describe(step: str) -> Step:
    # 이름을 바꾸거나 없앤 단계도 예전 기록에는 보관 기간 동안 남는다.
    return STEPS.get(step) or Step(step, "Runtime")


def named(data: Mapping[str, int], prefix: str) -> dict[str, int]:
    return {
        name.removeprefix(prefix): count for name, count in data.items() if name.startswith(prefix)
    }


def ranked(data: Mapping[str, int], prefix: str) -> dict[str, int]:
    return dict(sorted(named(data, prefix).items(), key=lambda item: -item[1]))


def spread(data: Mapping[str, int], prefix: str) -> dict[int, int]:
    return {int(index): count for index, count in named(data, prefix).items()}


def merge[T](parts: Iterable[Mapping[T, int]]) -> Counter[T]:
    # 작은 칸을 수만 번 더하므로 호출마다 검사가 붙는 Counter.update를 쓰지 않는다.
    total = {}
    for part in parts:
        for key, count in part.items():
            total[key] = total.get(key, 0) + count
    return Counter(total)


def quantile(counts: Counts, q: float) -> int:
    goal, order = q * sum(counts.values()), sorted(counts)
    totals = accumulate(counts[index] for index in order)
    return next(index for index, seen in zip(order, totals, strict=True) if seen >= goal)


def percentile(counts: Counts, q: float) -> float | None:
    return midpoint(quantile(counts, q)) if counts else None


def summarize(cells: list[Cell]) -> list[MetricsStepReport]:
    parts = defaultdict(lambda: defaultdict(list))
    for cell in cells:
        parts[cell.step][cell.day].append(cell.data)
    days = {
        step: {day: merge(group) for day, group in daily.items()} for step, daily in parts.items()
    }
    totals = {step: merge(daily.values()) for step, daily in days.items()}
    own = {step: data["self_us"] for step, data in totals.items() if "self_us" in data}
    worked = sum(value for step, value in own.items() if step not in HUMAN)
    steps = [
        summarize_step(step, totals[step], daily, own.get(step), worked)
        for step, daily in days.items()
    ]
    steps.sort(key=lambda s: -1 if s.self_total_ms is None else s.self_total_ms, reverse=True)
    return steps


def summarize_step(
    step: str, data: Counter[str], days: dict[str, Counter[str]], own: int | None, worked: int
) -> MetricsStepReport:
    info = describe(step)
    llm = step.startswith("llm.")

    def total(counts: Counter[str], statuses: Iterable[str]) -> int:
        return sum(counts[f"s.{status}"] for status in statuses)

    def finished(counts: Counter[str]) -> int | None:
        return None if info.failures_only else total(counts, ENDS)

    began = data["s.waiting" if step in HUMAN else "s.started"]
    wall, alone = spread(data, "h.wall."), spread(data, "h.self.")
    return MetricsStepReport(
        step=step,
        label=info.label,
        area=info.area,
        calls=finished(data),
        failed=total(data, FAILS),
        cancelled=data["s.cancelled"],
        unfinished=0 if llm or info.failures_only else max(0, began - total(data, ENDS)),
        untimed=data["untimed"],
        statuses=ranked(data, "s."),
        errors=ranked(data, "e."),
        outcomes=ranked(data, "o."),
        p50_ms=percentile(wall, 0.5),
        p95_ms=percentile(wall, 0.95),
        self_p50_ms=percentile(alone, 0.5),
        self_p95_ms=percentile(alone, 0.95),
        self_total_ms=None if own is None else own / 1000,
        share=None if own is None or step in HUMAN or not worked else own / worked,
        usage=summarize_usage(data) if llm else None,
        daily=[
            MetricsDay(
                day=date.fromisoformat(day),
                calls=finished(counts),
                failed=total(counts, FAILS),
                p50_ms=percentile(spread(counts, "h.wall."), 0.5),
            )
            for day, counts in sorted(days.items())
        ],
    )


def summarize_usage(data: Counter[str]) -> MetricsUsage:
    return MetricsUsage(
        sent=data["sent"],
        retries=data["retries"],
        held=data["held"],
        input_tokens=data["input"],
        output_tokens=data["output"],
        input_p50=percentile(spread(data, "h.input."), 0.5),
        known_cost_usd=data["cost_nano"] / NANO,
        missing_usage=data["no_usage"],
        missing_cost=data["no_cost"],
        wait_ms=data["wait_us"] / 1000,
        sdk_ms=data["sdk_us"] / 1000,
        models=ranked(data, "m."),
    )


def find_changes(cells: list[Cell]) -> list[MetricsChange]:
    slots = sorted({Slot(cell.day, cell.boot, cell.release) for cell in cells})
    order = {(slot.day, slot.boot): at for at, slot in enumerate(slots)}
    steps = defaultdict(list)
    for cell in cells:
        if cell.step != BOOT:
            steps[cell.step].append((order[cell.day, cell.boot], cell.data))
    compared = [
        series
        for step, rows in steps.items()
        for series in list_series(step, rows, slots)
        if len(series.rows) >= 2 and sum(sum(r.counts.values()) for r in series.rows) >= 2 * SIDE
    ]
    found = []
    for series in compared:
        # 여러 계열을 함께 보므로 우연히 하나라도 걸릴 확률을 전체에서 5%로 묶는다.
        shifts = find_shifts(series, SIGNIFICANCE / len(compared))
        found += [describe_shift(series, shift, slots, shift is shifts[-1]) for shift in shifts]
    times = defaultdict(list)
    for item in found:
        if item.change.metric == "time":
            times[item.change.step].append(item)
    # 전체가 느려지면 느린 호출의 비율도 늘어난다. 같은 변화를 두 번 알리지 않는다.
    found = [
        item
        for item in found
        if item.change.metric != "slow"
        or not any(overlaps(time, item) for time in times[item.change.step])
    ]
    # 모델 제공자가 느려지면 여러 역할이 함께 느려진다. 배포보다 제공자를 먼저 의심하게 한다.
    models = [item for step, items in times.items() if step.startswith("llm.") for item in items]
    for item in models:
        if any(
            other.change.step != item.change.step
            and other.change.worse == item.change.worse
            and overlaps(other, item)
            for other in models
        ):
            item.change.text += " · 다른 모델 단계도 함께 달라짐"
    better = sorted(
        (f for f in found if not f.change.worse and f.change.metric not in QUALITY),
        key=lambda f: f.p,
    )
    for change, *_ in found:
        if change.worse and change.metric in QUALITY:
            releases = {suspect.release for suspect in change.suspects}
            change.alongside = next(
                (
                    f"{other.label} {other.text}"
                    for other, *_ in better
                    if any(suspect.release in releases for suspect in other.suspects)
                ),
                None,
            )
    changes = [item.change for item in found]
    return sorted(changes, key=lambda c: (c.worse, c.ongoing, c.since), reverse=True)


def overlaps(one: Found, other: Found) -> bool:
    return one.first <= other.last and other.first <= one.last


def list_series(
    step: str, cells: list[tuple[int, dict[str, int]]], slots: list[Slot]
) -> Iterator[Series]:
    # 90일치 칸의 키를 지표마다 다시 읽지 않게 한 번만 나눈다.
    groups = defaultdict(lambda: defaultdict(dict))
    for at, data in cells:
        for key, count in data.items():
            prefix, _, name = key.rpartition(".")
            if count and prefix:
                groups[prefix][at][name] = count

    def spreads(prefix: str) -> Rows:
        return [
            Row(at, slots[at].day, {int(index): count for index, count in counts.items()})
            for at, counts in groups[prefix].items()
        ]

    def rates(prefix: str, hits: frozenset[str], base: frozenset[str] | None = None) -> Rows:
        rows = []
        for at, statuses in groups[prefix].items():
            counts = {}
            for name, count in statuses.items():
                if base is None or name in base:
                    hit = int(name in hits)
                    counts[hit] = counts.get(hit, 0) + count
            if counts:
                rows.append(Row(at, slots[at].day, counts))
        return rows

    if step not in HUMAN:
        times = spreads("h.wall" if step == "task" else "h.self")
        yield Series(step, "time", "걸린 시간", times)
        if times:
            cut = quantile(merge(row.counts for row in times), 0.9)
            slow = []
            for row in times:
                over = sum(count for index, count in row.counts.items() if index > cut)
                slow.append(row._replace(counts={0: sum(row.counts.values()) - over, 1: over}))
            limit = duration(2 ** ((cut + 1) / 8))
            yield Series(step, "slow", f"{limit} 넘게 걸린 비율", slow)
        if not describe(step).failures_only:
            yield Series(step, "failed", "실패율", rates("s", FAILS, FAILS | {"completed"}))
    if step.startswith("tool."):
        hits = frozenset({"failed", "unknown"})
        yield Series(step, "unresolved", "실패했거나 결과를 모르는 비율", rates("o", hits))
    if step.startswith("llm."):
        yield Series(step, "input_tokens", "요청당 입력", spreads("h.input"))
    if step == "task":
        yield Series(step, "cancelled", "취소율", rates("s", frozenset({"cancelled"}), ENDS))
    if step == "approval":
        hits = frozenset({"rejected"})
        yield Series(step, "rejected", "승인 거절 비율", rates("s", hits, hits | {"approved"}))
    yield Series(step, "calls", "실행 한 번에", spreads("h.calls"))


def find_shifts(series: Series, limit: float) -> list[Shift]:
    rows, metric = series.rows, series.metric
    split_rows = split_scale if metric in SCALES else split_rate
    drift = measure_drift(rows)

    def search(low: int, high: int) -> list[int]:
        split = split_rows(rows[low:high], drift)
        if split is None or split.p > limit:
            return []
        at = low + split.at
        return [*search(low, at), at, *search(at, high)]

    # 처음 나눌 때는 다른 변화가 섞여 위치와 크기가 틀릴 수 있어 이웃 구간만으로 다시 확인한다.
    points = search(0, len(rows))
    tried = set()
    while True:
        tried.add(tuple(points))
        shifts, failed = [], []
        for n, point in enumerate(points):
            low = points[n - 1] if n else 0
            high = points[n + 1] if n + 1 < len(points) else len(rows)
            split = split_rows(rows[low:high], drift)
            if split is None:
                failed.append((1.0, point))
                continue
            at = low + split.at
            before = merge(row.counts for row in rows[low:at])
            after = merge(row.counts for row in rows[at:high])
            if split.p > limit or not notable(metric, before, after, split.up):
                failed.append((split.p, point))
                continue
            points[n] = at
            shifts.append(Shift(split, rows[at].slot, before, after))
        if failed:
            # 한 지점을 빼면 이웃 구간이 넓어져 다른 지점이 통과할 수 있으므로 하나씩 뺀다.
            points.remove(max(failed)[1])
        elif tuple(points) in tried:
            return shifts


def by_day(rows: Rows) -> list[tuple[int, float, float]]:
    """날마다의 건수, 합, 제곱합."""
    days: dict[str, tuple[int, float, float]] = {}
    for row in rows:
        n, total, square = days.get(row.day, (0, 0.0, 0.0))
        for index, count in row.counts.items():
            n += count
            total += count * index
            square += count * index * index
        days[row.day] = n, total, square
    return list(days.values())


def measure_drift(rows: Rows) -> Drift:
    """외부 서비스가 느린 날은 그날의 호출이 모두 느리다. 이웃한 날의 차이로 그 정도를 구한다.

    중앙값을 쓰므로 진짜 변화가 며칠에 섞여 있어도 흔들림으로 보지 않는다.
    """
    days = by_day(rows)
    size = sum(n for n, *_ in days)
    noise = sum(square - total * total / n for n, total, square in days) / max(1, size - len(days))
    if len(days) < 3:
        return Drift(noise, 0.0)
    # 자유도 1인 카이제곱의 중앙값이 0.455다.
    gaps = [
        ((b[1] / b[0] - a[1] / a[0]) ** 2 / 0.455 - noise * (1 / a[0] + 1 / b[0])) / 2
        for a, b in pairwise(days)
    ]
    return Drift(noise, max(0.0, median(gaps)))


def steady_z(rows: Rows, at: int, drift: Drift) -> float:
    """앞뒤 평균의 차이를 날마다 흔들리는 정도까지 더한 오차로 나눈 값."""
    means, variance = [], 0.0
    for part in rows[:at], rows[at:]:
        days = by_day(part)
        size = sum(n for n, *_ in days)
        means.append(sum(total for _, total, _ in days) / size)
        variance += drift.noise / size + drift.days * sum(n * n for n, *_ in days) / size**2
    return abs(means[1] - means[0]) / math.sqrt(variance) if variance > 0 else math.inf


def split_scale(rows: Rows, drift: Drift) -> Split | None:
    """시간·토큰·횟수가 가장 크게 갈리는 지점. 극단값에 흔들리지 않게 순위합으로 비교한다."""
    counts = merge(row.counts for row in rows)
    total = sum(counts.values())
    if total < 2 * SIDE or len(counts) < 2:
        return None
    rank, seen, ties = {}, 0, 0
    for index in sorted(counts):
        same = counts[index]
        rank[index] = seen + (same + 1) / 2
        seen += same
        ties += same**3 - same
    variance = (total + 1) - ties / (total * (total - 1))
    n = ranks = 0
    points = []
    for at, (row, following) in enumerate(pairwise(rows), 1):
        n += sum(row.counts.values())
        ranks += sum(count * rank[index] for index, count in row.counts.items())
        z = (ranks - n * (total + 1) / 2) / math.sqrt(n * (total - n) * variance / 12)
        points.append((at, row.slot, following.slot, z, n))
    valid = [point for point in points if SIDE <= point[4] <= total - SIDE]
    if not valid:
        return None
    at, _, _, best, _ = max(valid, key=lambda point: abs(point[3]))
    if best == 0:
        return None
    z = min(abs(best), steady_z(rows, at, drift)) if drift.days else abs(best)
    # 날마다 흔들리면 위치도 그만큼 덜 확실하므로 후보를 넓힌다.
    trust = (z / best) ** 2
    near = [
        (slot, after, other * other)
        for _, slot, after, other, _ in points
        if best * other > 0 and (best * best - other * other) * trust <= DROP
    ]
    return Split(scan_p(z, total), at, best < 0, near)


def scan_p(z: float, total: int) -> float:
    """여러 지점을 훑어 고른 최댓값의 p값 근사 (James, James & Siegmund 1987)."""
    x = abs(z)
    if x < 2:
        return 1.0
    edge = SIDE / total
    width = math.log(((1 - edge) / edge) ** 2)
    tail = width * (1 - 1 / x**2) + 4 / x**2
    return min(1.0, x * math.exp(-x * x / 2) / math.sqrt(2 * math.pi) * tail)


def split_rate(rows: Rows, drift: Drift) -> Split | None:
    """비율이 가장 크게 갈리는 지점. 건수가 적어도 맞도록 p값은 Fisher 검정에 지점 수를 곱한다."""

    def fit(hits: int, n: int) -> float:
        if not 0 < hits < n:
            return 0.0
        return hits * math.log(hits / n) + (n - hits) * math.log((n - hits) / n)

    parts = [(row.slot, row.counts.get(1, 0), sum(row.counts.values())) for row in rows]
    total, hits = sum(part[2] for part in parts), sum(part[1] for part in parts)
    if total < 2 * SIDE or not 0 < hits < total:
        return None
    whole = fit(hits, total)
    k = n = 0
    points = []
    for at, ((slot, some, size), (after, *_)) in enumerate(pairwise(parts), 1):
        k += some
        n += size
        gain = 2 * (fit(k, n) + fit(hits - k, total - n) - whole)
        up = (hits - k) / (total - n) > k / n
        points.append((at, slot, after, gain, k, n, up))
    valid = [point for point in points if SIDE <= point[5] <= total - SIDE]
    if not valid:
        return None
    at, _, _, best, k, n, up = max(valid, key=lambda point: point[3])
    # 앞뒤 비율이 같으면 0이고 반올림 때문에 음수가 되기도 한다.
    if best <= 0:
        return None
    p, trust = min(1.0, len(valid) * fisher_p(k, n, hits - k, total - n)), 1.0
    if drift.days:
        z = steady_z(rows, at, drift)
        p, trust = max(p, scan_p(z, total)), min(1.0, z * z / best)
    near = [
        (slot, after, gain)
        for _, slot, after, gain, _, _, rising in points
        if (best - gain) * trust <= DROP and rising == up
    ]
    return Split(p, at, up, near)


def fisher_p(k1: int, n1: int, k2: int, n2: int) -> float:
    """두 비율이 같을 때 이만큼 치우칠 확률. 초기하분포 한쪽 꼬리의 두 배."""

    def choose(n: int, k: int) -> float:
        return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)

    hits = k1 + k2
    base = choose(n1 + n2, hits)
    if k2 / n2 >= k1 / n1:
        tail = range(k2, min(hits, n2) + 1)
    else:
        tail = range(max(0, hits - n1), k2 + 1)
    return min(1.0, 2 * sum(math.exp(choose(n2, x) + choose(n1, hits - x) - base) for x in tail))


def measure(metric: Metric, counts: Counts) -> float:
    total = sum(counts.values())
    if metric == "time":
        return midpoint(quantile(counts, 0.5))
    if metric == "input_tokens":
        return sum(midpoint(index) * count for index, count in counts.items()) / total
    if metric == "calls":
        return sum(index * count for index, count in counts.items()) / total
    return counts.get(1, 0) / total


def notable(metric: Metric, before: Counts, after: Counts, up: bool) -> bool:
    old, new = measure(metric, before), measure(metric, after)
    if (new > old) != up:
        return False
    low, high = sorted((old, new))
    gap = round(high - low, 9)
    if metric in SCALES:
        ratio, least = SCALES[metric]
        return high >= low * ratio and gap >= least
    return gap >= 0.05 and (high >= low * 1.5 or gap >= 0.1)


def describe_shift(series: Series, shift: Shift, slots: list[Slot], ongoing: bool) -> Found:
    metric, split = series.metric, shift.split
    info = describe(series.step)
    before, after = measure(metric, shift.before), measure(metric, shift.after)
    suspects = {}
    outside = metric in CHOSEN or (metric in SERVED and not info.internal)
    for low, high, _ in sorted(split.near, key=lambda point: -point[2]):
        # 두 기록 사이에 아무도 쓰지 않은 배포가 있으면 그중 어느 것인지 알 수 없다.
        for at in range(high, low, -1):
            old, new = slots[at - 1], slots[at]
            if old.boot == new.boot or old.release == new.release or new.release == UNKNOWN:
                outside = True
            else:
                suspects.setdefault(new.release, None if old.release == UNKNOWN else old.release)
    change = MetricsChange(
        step=series.step,
        label=info.label,
        area=info.area,
        metric=metric,
        worse=split.up,
        ongoing=ongoing,
        before=before,
        after=after,
        before_count=sum(shift.before.values()),
        after_count=sum(shift.after.values()),
        text=f"{series.label} {show(metric, before, after)} → {show(metric, after, before)}",
        since=date.fromisoformat(slots[shift.slot].day),
        alongside=None,
        suspects=[MetricsSuspect(release=r, previous=p) for r, p in suspects.items()],
        outside=outside,
    )
    first, last = min(low for low, *_ in split.near) + 1, max(high for _, high, _ in split.near)
    return Found(change, split.p, first, last)


def show(metric: Metric, value: float, other: float) -> str:
    if metric == "time":
        return duration(value, other)
    if metric == "input_tokens":
        return f"{value:,.0f}토큰"
    if metric == "calls":
        return f"{value:.1f}회"
    return percent(value)


def duration(ms: float, other: float = 0) -> str:
    """나란히 비교하는 값이 1초를 넘으면 0.1초 이상은 초로 맞춘다."""
    if ms >= 60_000:
        return f"{ms / 60_000:.1f}분"
    if max(ms, other) >= 1000 and ms >= 100:
        return f"{ms / 1000:.1f}초"
    return f"{ms:.0f}ms"


def percent(ratio: float) -> str:
    # 드물게 있는 실패를 0%로 적지 않는다.
    return f"{ratio:.1%}" if 0 < ratio < 0.01 else f"{ratio:.0%}"


def prioritize(
    steps: list[MetricsStepReport], changes: list[MetricsChange]
) -> list[MetricsPriority]:
    items = {}
    for item in list_priorities(steps, changes):
        items.setdefault(item.step, item)
    return list(islice(items.values(), 5))


def list_priorities(
    steps: list[MetricsStepReport], changes: list[MetricsChange]
) -> Iterator[MetricsPriority]:
    def point(step: MetricsStep, text: str) -> MetricsPriority:
        return MetricsPriority(
            step=step.step,
            label=step.label,
            area=step.area,
            text=text,
            suspects=[],
            outside=False,
            alongside=None,
        )

    def changed(group: list[MetricsChange]) -> Iterator[MetricsPriority]:
        for change in group:
            yield MetricsPriority(
                step=change.step,
                label=change.label,
                area=change.area,
                text=f"{change.text}, {change.since.month}월 {change.since.day}일부터",
                suspects=[suspect.release for suspect in change.suspects],
                outside=change.outside,
                alongside=change.alongside,
            )

    def innermost(group: list[MetricsChange]) -> list[MetricsChange]:
        # 하위 단계가 나빠져 함께 나빠진 단계보다 원인에 가까운 단계를 보인다.
        days = {change.since for change in group if change.step not in WRAPPERS}
        return [c for c in group if c.step not in WRAPPERS or c.since not in days]

    current = [change for change in changes if change.worse and change.ongoing]
    quality = [change for change in current if change.metric in QUALITY]
    quality.sort(key=lambda c: (c.before - c.after) * c.after_count)
    yield from changed(innermost(quality))

    broken = [step for step in steps if step.calls is None and step.failed]
    for step in sorted(broken, key=lambda s: -s.failed):
        yield point(step, f"실패 {step.failed:,}건")

    # 시간을 많이 쓰는 단계가 느려진 쪽이 더 급하다.
    order = {step.step: at for at, step in enumerate(steps)}
    current.sort(key=lambda change: order[change.step])
    yield from changed(innermost([c for c in current if c.metric in ("time", "slow")]))
    yield from changed([c for c in current if c.metric in ("input_tokens", "calls")])

    latest = {c.step: c for c in changes if c.metric == "failed" and c.ongoing}
    failing = []
    for step in steps:
        calls, failed = step.calls or 0, step.failed
        if change := latest.get(step.step):
            if change.worse:
                continue
            # 이미 고친 실패를 다시 올리지 않게 고친 뒤의 기록만 본다.
            calls, failed = change.after_count, round(change.after * change.after_count)
        if calls >= 5 and failed / calls >= 0.1:
            failing.append((failed, calls, step))
    for failed, calls, step in sorted(failing, key=lambda item: -item[0]):
        yield point(step, f"실패율 {percent(failed / calls)}({calls:,}건 중 {failed:,}건)")

    # 몇 건뿐인 단계의 비중은 병목이 아니라 그동안 무엇을 썼는지를 나타낸다.
    enough = [step for step in steps if (step.calls or 0) >= SIDE]
    longest = max(enough, key=lambda s: s.share or 0, default=None)
    if longest and longest.share and longest.share >= 0.2:
        # 실행 전체의 자체 시간은 어느 단계에도 기록하지 않은 구간이다.
        name = "단계로 나뉘지 않은 시간이 전체" if longest.step == "task" else "전체 작업 시간"
        yield point(longest, f"{name}의 {percent(longest.share)}")
