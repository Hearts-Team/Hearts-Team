"""가상 업무로 AgentRuntime을 측정한다. --live를 지정한 경우에만 과금된다."""

import argparse
import asyncio
import json
from itertools import permutations
from math import ceil
from statistics import mean
from time import perf_counter
from uuid import uuid4

from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app.contracts import Scope, Task, TaskStatus
from app.contracts.interfaces import ToolSpec
from app.core.config import BEDROCK_PRESETS, LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRoutes
from app.core.llm import create_bedrock_model, create_openai_model
from app.runtime.graph import AgentRuntime
from app.runtime.trace import RunTrace

from . import checks
from .cases import BLOCKS, CASES, DATA
from .scoring import label, score

MODELS = {"Terra": OPENAI_MODEL_ID, "Luna": LUNA_MODEL_ID, "Nova": BEDROCK_PRESETS["nova"]}


class Scripted:
    """정해진 순서로 답하는 대역. 독립 조회는 순서를 반대로 묶어 실행한다."""

    def __init__(self, cid):
        self.case = CASES[cid]
        self.remaining = list(self.case.calls)
        self.independent = cid.startswith("C")

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        if not self.remaining:
            return AIMessage(content=self.case.answer)
        batch = self.remaining[::-1] if self.independent else self.remaining[:1]
        del self.remaining[: len(batch)]
        calls = []
        for item in batch:
            name, key = item.split(":")
            calls.append({"id": str(uuid4()), "name": name, "args": {"key": key}})
        return AIMessage(content="", tool_calls=calls)


def fixtures(executed: list[str]):
    def lookup(name, key):
        executed.append(label(name, key))
        return DATA[name].get(key, "조회 결과 없음")

    @tool
    async def agenda(key: str) -> str:
        """요일별 가상 일정 조회. key는 월요일, 화요일 등 전체 요일명."""
        return lookup("agenda", key)

    @tool
    async def room(key: str) -> str:
        """회의실 코드로 가상 정원 조회. key는 방 코드."""
        return lookup("room", key)

    @tool
    async def route(key: str) -> str:
        """경로 코드로 가상 이동 시간 조회. key는 경로 코드."""
        return lookup("route", key)

    return [ToolSpec(tool=t, needs_approval=False) for t in (agenda, room, route)]


class ObservedRuntime(AgentRuntime):
    def __init__(self, model):
        self.turns = []
        self.executed = []
        super().__init__(
            model,
            tools=fixtures(self.executed),
            max_model_calls=4,
            max_tool_calls=4,
            throttle_delays=(),
        )

    async def _reply(self, trace, messages, *, state, role, bindings=None, emit=None):
        reply = await super()._reply(
            trace, messages, state=state, role=role, bindings=bindings, emit=emit
        )
        batch = []
        for call in reply.tool_calls:
            args = call["args"]
            batch.append(label(call["name"], args.get("key") if len(args) == 1 else None))
        batch.extend("?" for _ in reply.invalid_tool_calls)
        self.turns.append(batch)
        return reply


def prepare(model, name, cid):
    # 그래프 생성과 모델 초기화 시간은 측정에서 제외한다.
    runtime = ObservedRuntime(model)
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=CASES[cid].goal,
    )

    async def measure():
        trace = RunTrace(task, lambda event: None)
        if name == "mock":
            trace.usage.routes = ModelRoutes.load("mock")
        start = perf_counter()
        try:
            result = await asyncio.wait_for(runtime.run(task, trace=trace), timeout=40)
            completed = result.status == TaskStatus.COMPLETED
            answer = result.message or ""
            error = None if completed else trace.model_failure_code or "failed"
        except TimeoutError:
            completed, answer, error = False, "", "timeout"
        elapsed = perf_counter() - start
        usage = trace.usage.summary()
        if usage and any(m.model_id != MODELS.get(name) for m in usage.models):
            raise RuntimeError("요청한 모델과 사용량에 기록된 모델이 다릅니다.")
        calls = usage.total_requests if usage else 0
        if name != "mock" and trace.model_calls:
            # 재시도는 같은 판단의 추가 전송이므로 다른 판단의 누락을 메울 수 없다.
            if usage is None or usage.total_requests - usage.retries != trace.model_calls:
                calls = usage = None
            if usage is None or usage.estimated_cost_usd is None:
                error = error or "usage_unknown"
        return {
            "case": cid,
            "error": error,
            **score(cid, runtime.turns, runtime.executed, completed, answer),
            "proposed": [turn for turn in runtime.turns if turn],
            "executed": runtime.executed,
            "seconds": elapsed,
            "calls": calls,
            "inputs": usage.input_tokens if usage else None,
            "outputs": usage.output_tokens if usage else None,
            "usd": usage.estimated_cost_usd if usage else None,
        }

    return measure


def summarize(rows, wall):
    def average(field):
        values = [r[field] for r in rows]
        return mean(values) if None not in values else None

    times = sorted(r["seconds"] for r in rows)
    counts = {
        k: sum(r[k] for r in rows) for k in ("selected", "exact", "answer", "value", "success")
    }
    return {
        "tasks": len(rows),
        **counts,
        "success_rate": counts["success"] / len(rows),
        "selection_rate": counts["selected"] / len(rows),
        "exact_rate": counts["exact"] / len(rows),
        "errors": sum(r["error"] is not None for r in rows),
        "per_task": {k: average(k) for k in ("calls", "inputs", "outputs", "usd")},
        "mean_s": mean(times),
        "p95_s": times[ceil(len(rows) * 0.95) - 1],
        "wall_s": wall,
        "tasks_min": len(rows) * 60 / wall,
        "success_min": counts["success"] * 60 / wall,
    }


async def run_block(model, name, block):
    # 같은 이벤트 루프에서 await 전에 하나씩 꺼내 최대 두 업무만 진행한다.
    pending = iter([prepare(model, name, cid) for cid in block])
    rows = []

    async def worker():
        for run in pending:
            rows.append(await run())

    start = perf_counter()
    await asyncio.gather(worker(), worker())
    return rows, perf_counter() - start


async def compare():
    models = {
        "Terra": create_openai_model(model_id=OPENAI_MODEL_ID),
        "Luna": create_openai_model(model_id=LUNA_MODEL_ID),
        "Nova": create_bedrock_model(preset="nova"),
    }
    for name, model in models.items():
        if model.model_id != MODELS[name] or model.max_tokens != 1024:
            raise RuntimeError("비교할 모델 ID와 출력 한도를 확인하세요.")
    if models["Nova"].region_name != "ap-northeast-2":
        raise RuntimeError("Nova 비교에는 서울 리전을 사용하세요.")

    results = {name: [] for name in models}
    elapsed = dict.fromkeys(models, 0.0)
    spent_nano = 0
    # 같은 네 문항을 두 작업씩 처리하고 모델 순서를 여섯 번 바꾼다.
    for block, order in zip(BLOCKS, permutations(models), strict=True):
        for name in order:
            rows, wall = await run_block(models[name], name, block)
            results[name].extend(rows)
            elapsed[name] += wall
            spent_nano += sum(
                checks.cost_nano(row["usd"]) for row in rows if row["usd"] is not None
            )
            if spent_nano >= checks.COST_LIMIT_NANO:
                raise RuntimeError("확인된 예상 비용이 0.12 USD에 도달해 비교를 중단했습니다.")
            if sum(row["error"] not in (None, "usage_unknown") for row in rows) >= 3:
                raise RuntimeError(f"{name} 실행 실패가 반복되어 비교를 중단했습니다.")
            if any(row["usd"] is None for row in rows):
                raise RuntimeError(f"{name} 예상 비용을 확인할 수 없어 비교를 중단했습니다.")
    return {
        name: {"model_id": MODELS[name], "summary": summarize(rows, elapsed[name]), "rows": rows}
        for name, rows in results.items()
    }


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="실제 모델로 가상 업무 실행 (유료)")
    parser.add_argument("--checks", action="store_true", help="제안 확인·승인 판단 평가")
    parser.add_argument("--case", choices=checks.CASES, help="한 가지 확인 사례만 평가")
    parser.add_argument("--model", choices=MODELS, help="--checks --live의 모델 (기본 Luna)")
    args = parser.parse_args(argv)
    if args.case and not args.checks:
        parser.error("--case는 --checks와 함께 사용하세요.")
    if args.model and not (args.live and args.checks):
        parser.error("--model은 --checks --live와 함께 사용하세요.")
    if args.checks:
        name = args.model or "Luna"
        client = None
        if args.live:
            client = (
                create_bedrock_model(preset="nova")
                if name == "Nova"
                else create_openai_model(model_id=MODELS[name])
            )
            if client.model_id != MODELS[name]:
                raise RuntimeError("요청한 모델과 평가 모델이 다릅니다.")
        report = await checks.evaluate([args.case] if args.case else checks.CASES, client)
        report["mode"] = "live" if args.live else "mock"
        report["model_id"] = MODELS[name] if args.live else "local"
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    if args.live:
        print(json.dumps({"mode": "live", "models": await compare()}, ensure_ascii=False, indent=2))
        return
    for cid in CASES:
        row = await prepare(Scripted(cid), "mock", cid)()
        if not row["success"] or row["calls"]:
            raise RuntimeError(f"모의 실행 검증 실패 ({cid})")
    print(f"모의 실행 {len(CASES)}건 통과, 외부 모델 호출 0회")


if __name__ == "__main__":
    asyncio.run(main())
