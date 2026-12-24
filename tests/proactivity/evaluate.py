"""지어낸 소식을 시간 순서대로 넣어 Event Detection이 얼마나 놓치고 잘못 찾는지 잰다.

실제 모델을 부르므로 요금이 든다. pytest는 이 파일을 실행하지 않는다.

    python -m tests.proactivity.evaluate tests/proactivity/scenarios_dev.json --limit 0.10

scenarios_dev.json은 고치면서 보는 사례, scenarios_test.json은 고칠 때 보지 않는 사례다. 시험용의 결과를
보고 코드나 지침을 고쳤다면 그 사례는 개발용이 된 것이므로 새 사례로 다시 재야 한다.
"""

import argparse
import asyncio
import json
import math
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import combinations
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa

from app.contracts import Event, Scope
from app.proactivity.detection import track_usage
from app.proactivity.inbox import Inbox, metadata, notices
from app.proactivity.watch import Verdict, Watcher, detect

PERSON = (UUID(int=1), UUID(int=2))
# 요청 제한으로 남은 소식을 다시 처리하기 전에 기다리는 시간(초)과 횟수.
WAIT, TRIES = 20, 8


@dataclass
class Score:
    """맞게 찾은 것, 잘못 찾은 것, 놓친 것의 수."""

    hit: int = 0
    wrong: int = 0
    missed: int = 0
    unsure: int = 0
    mistakes: list[str] = field(default_factory=list)

    def add(self, expected: Iterable, found: Iterable, label: str) -> None:
        expected, found = set(expected), set(found)
        self.hit += len(expected & found)
        self.wrong += len(found - expected)
        self.missed += len(expected - found)
        self.mistakes += [
            f"{label}: 잘못 찾음 {_text(x)}" for x in sorted(found - expected, key=str)
        ]
        self.mistakes += [f"{label}: 놓침 {_text(x)}" for x in sorted(expected - found, key=str)]

    def report(self) -> str:
        found, real = self.hit + self.wrong, self.hit + self.missed
        text = f"정밀도 {rate(self.hit, found)}, 재현율 {rate(self.hit, real)}"
        return text + (f", 모르겠음 {self.unsure}" if self.unsure else "")


def _text(item) -> str:
    return " + ".join(sorted(map(str, item))) if isinstance(item, (frozenset, tuple)) else str(item)


def interval(hit: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """비율의 95% 신뢰 구간(Wilson). 사례가 적거나 모두 맞혔을 때도 쓸 수 있다."""
    if total == 0:
        return 0.0, 1.0
    p = hit / total
    center = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return max(0.0, (center - spread) / scale), min(1.0, (center + spread) / scale)


def rate(hit: int, total: int) -> str:
    if total == 0:
        return "없음(0개)"
    low, high = interval(hit, total)
    return f"{hit}/{total} = {hit / total:.0%} (95% 구간 {low:.0%}~{high:.0%})"


class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


def make_event(scenario: str, notice: dict) -> Event:
    account = uuid5(NAMESPACE_URL, notice.get("account", notice["source"]))
    return Event(
        event_id=uuid5(NAMESPACE_URL, f"{scenario}/{notice['id']}"),
        scope=Scope(user_id=PERSON[0], assistant_id=PERSON[1], account_id=account),
        source=notice["source"],
        event_type=notice.get("type", "message_received"),
        resource_id=notice.get("resource", notice["id"]),
        revision=notice["id"],
        occurred_at=notice["at"],
        payload=notice["payload"],
    )


async def run(scenario: dict, model) -> dict:
    """한 사람에게 일어난 일을 처음부터 끝까지 흘려 보낸다. 사례마다 DB를 새로 만든다."""
    engine = sa.create_engine(
        "sqlite://", poolclass=sa.StaticPool, connect_args={"check_same_thread": False}
    )
    metadata.create_all(engine)
    clock = Clock()
    inbox, watcher = Inbox(engine, clock), Watcher(engine, clock)
    steps = [(n["at"], n, None) for n in scenario["notices"]]
    steps += [(c["at"], None, c) for c in scenario["checks"]]
    name = scenario["name"]
    label = {make_event(name, n).event_id: n["id"] for n in scenario["notices"]}
    checks = []
    for at, notice, check in sorted(steps, key=lambda step: datetime.fromisoformat(step[0])):
        clock.now = datetime.fromisoformat(at)
        if notice:
            inbox.receive([make_event(name, notice)])
        for _ in range(TRIES):
            await detect(inbox, watcher, model, lambda user, assistant: clock.now)
            if not watcher.unfinished(PERSON):
                break
            # 요청 제한 때문에 남은 것을 판단이 틀린 것으로 세지 않는다.
            await asyncio.sleep(WAIT)
        else:
            raise SystemExit(f"{name}: 요청 제한이 풀리지 않아 재지 못함")
        if check:
            found = [
                {
                    "kind": str(s.kind),
                    "notices": [label[r.event_id] for r in (s.record, s.other) if r],
                    "verdict": str(s.verdict),
                    "reason": s.reason,
                }
                for s in watcher.open(*PERSON)
            ]
            checks.append({"at": at, "expected": check["signals"], "found": found})
    with engine.connect() as conn:
        rows = {label[r["event_id"]]: r for r in conn.execute(sa.select(notices)).mappings()}
    engine.dispose()
    skip = {"payload", "user_id", "assistant_id", "account_id", "event_id"}
    saved = {
        key: {k: str(v) if v is not None else None for k, v in row.items() if k not in skip}
        for key, row in rows.items()
    }
    return {"name": name, "notices": saved, "checks": checks}


def grade(scenarios: list[dict], results: list[dict]) -> dict[str, Score]:
    scores = {name: Score() for name in ("알아야 하는 소식", "사건으로 묶기", "찾은 문제")}
    for scenario, result in zip(scenarios, results, strict=True):
        name, saved = scenario["name"], result["notices"]
        real = {n["id"]: n for n in scenario["notices"]}

        # 정답을 정하기 애매한 소식(needed가 null)은 세지 않는다.
        judged = [i for i, n in real.items() if n["needed"] is not None]
        unknown = [i for i in judged if saved[i]["outcome"] == "unknown"]
        needed = scores["알아야 하는 소식"]
        needed.unsure += len(unknown)
        needed.add(
            [i for i in judged if real[i]["needed"] and i not in unknown],
            [i for i in judged if saved[i]["outcome"] == "needed"],
            name,
        )

        pairs = [frozenset(p) for p in combinations(real, 2)]
        same = {p for p in pairs if len({real[i].get("case") or i for i in p}) == 1}
        found = {p for p in pairs if len({saved[i]["case_id"] or i for i in p}) == 1}
        scores["사건으로 묶기"].add(same, found, name)

        for check in result["checks"]:
            # 어느 소식에서 찾았든 어떤 일들의 문제인지만 맞으면 맞은 것으로 본다.
            expected = {(kind, frozenset(cases)) for kind, *cases in check["expected"]}
            raised = {
                (s["kind"], frozenset(real[i].get("case") or i for i in s["notices"]))
                for s in check["found"]
            }
            unsure = [s for s in check["found"] if s["verdict"] == Verdict.UNSURE]
            scores["찾은 문제"].unsure += len(unsure)
            flat = [
                {(kind, *sorted(cases)) for kind, cases in group} for group in (expected, raised)
            ]
            scores["찾은 문제"].add(*flat, f"{name} {check['at'][5:16]}")
    return scores


def spent(usage) -> float:
    """지금까지 쓴 달러. 요청 제한 등으로 사용량을 받지 못한 요청은 뺀 최솟값이다."""
    costs = [replace(row, missing=0, cached=False).cost() for row in usage.models.values()]
    if None in costs:
        raise SystemExit("이 모델의 가격을 몰라 비용을 셀 수 없음")
    return sum(costs) / 1_000_000_000


async def main() -> None:
    from app.core.llm import create_bedrock_model

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenarios", type=Path)
    parser.add_argument("--limit", type=float, required=True, help="이 금액(달러)을 넘으면 멈춘다")
    parser.add_argument("--only", nargs="*", help="이름이 같은 사례만 실행한다")
    parser.add_argument("--out", type=Path, help="결과를 저장할 JSON")
    args = parser.parse_args()
    scenarios = json.loads(args.scenarios.read_text(encoding="utf-8"))
    scenarios = [s for s in scenarios if not args.only or s["name"] in args.only]

    model = create_bedrock_model()
    model.max_tokens = 8192  # 기본값 1,024에서는 답이 끊긴다
    results, started = [], time.perf_counter()
    with track_usage() as usage:
        for scenario in scenarios:
            if spent(usage) > args.limit:
                print(f"비용 한도에서 멈춤: ${spent(usage):.4f}")
                break
            results.append(await run(scenario, model))
    done = scenarios[: len(results)]
    if args.out:
        args.out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    kinds = Counter(kind for s in done for c in s["checks"] for kind, *_ in c["signals"])
    print(f"사례 {len(done)}개, 소식 {sum(len(s['notices']) for s in done)}개, 문제 {dict(kinds)}")
    for name, score in grade(done, results).items():
        print(f"[{name}] {score.report()}")
        for mistake in score.mistakes:
            print("   ", mistake)
    sent = sum(row.requests for row in usage.models.values())
    print(
        f"{time.perf_counter() - started:.0f}초, 판단 {usage.agent_calls}번, 전송 {sent}번, "
        f"비용 ${spent(usage):.4f}"
    )


if __name__ == "__main__":
    asyncio.run(main())
