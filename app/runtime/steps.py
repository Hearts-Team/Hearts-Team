"""ToolSpec에서 실행 방식을 선택한다. 그래프의 노드 한 번에 명령은 최대 한 개다."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from copy import deepcopy
from functools import partial
from time import time
from typing import Protocol
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command
from pydantic import BaseModel, Field, ValidationError, create_model

from app.contracts import AgentEventType, Task, ToolOutcome
from app.contracts.interfaces import Arguments, StepDriver, StepSpec, StepStop, ToolSpec
from app.core.bedrock_limiter import guard_sends
from app.core.usage import active_usage, using
from app.core.worker import active_turn
from app.memory.evidence import MemoryInput

from .state import AgentState, StepState
from .trace import RunTrace

logger = logging.getLogger(__name__)


class ReadObserver(Protocol):
    """현재 실행에서만 결과를 대조한다. 도구나 모델에서 보낸 명령을 받지 않는다."""

    def allowed(self, call_id: str, task: Task, *, admitted: int | None = None) -> bool: ...

    def before_step(self, call_id: str, driver: StepDriver, *, execute: bool) -> None: ...

    def reached(self, call_id: str, driver: StepDriver, *, finished: bool) -> bool: ...

    def completed(self, call_id: str, outcome: ToolOutcome) -> None: ...


def validate_arguments(tool: BaseTool, args: Arguments) -> BaseModel:
    """실행 스키마의 입력 규칙을 적용하되 서버가 나중에 주입하는 값은 요구하지 않는다."""
    schema = tool.get_input_schema()
    injected = schema.model_fields.keys() - tool.tool_call_schema.model_fields.keys()
    if injected:
        # 공개 스키마로는 원본 설정과 검증 함수가 사라진다. 주입 필드만 검사·출력에서 뺀다.
        schema = create_model(
            f"{schema.__name__}Arguments",
            __base__=schema,
            **{
                name: (type(None), Field(default=None, exclude=True, validate_default=False))
                for name in injected
            },
        )
        args = {key: value for key, value in args.items() if key not in injected}
    # 사전 검증 함수가 입력을 수정해도 ToolNode는 원래 요청을 한 번만 변환해야 한다.
    return schema.model_validate(deepcopy(args))


def argument_error(exc: ValidationError) -> str:
    fields = ", ".join(
        "지원하지 않는 항목" if e["type"] == "extra_forbidden" else ".".join(map(str, e["loc"]))
        for e in exc.errors()
    )
    return f"도구 인자를 확인하세요. {fields}".rstrip()


async def _call_tool(
    request: ToolCallRequest,
    execute: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    *,
    specs: dict[str, ToolSpec],
    memory: MemoryInput | None,
    observer: ReadObserver | None = None,
) -> ToolMessage | Command:
    """인자가 틀린 조회는 실행하지 않고 모델이 고쳐 다시 요청하게 한다. 도구 안의 실패와 구분한다."""
    if request.tool is None:
        return await execute(request)
    trace: RunTrace = request.runtime.context
    try:
        validate_arguments(request.tool, request.tool_call["args"])
    except ValidationError as exc:
        trace.keep("refused", name=request.tool.name, reason="invalid_arguments", by="server")
        return ToolMessage(
            argument_error(exc),
            tool_call_id=request.tool_call["id"],
            name=request.tool_call["name"],
        )
    trace.raise_if_stopped()
    # ToolNode의 주입·검증 과정에서 모델 메시지와 체크포인트의 인자가 바뀌지 않게 한다.
    execution = request.override(tool_call=deepcopy(request.tool_call))
    if memory:
        await memory.require_original()
    if observer is not None and not observer.allowed(request.tool_call["id"], trace.task):
        return ToolMessage(
            "조회 조건이 변경됐습니다.",
            status="error",
            tool_call_id=request.tool_call["id"],
            name=request.tool.name,
        )
    result = await trace.invoke_tool(
        request.tool.name, execute(execution), request.tool_call["args"]
    )
    if isinstance(result, ToolMessage) and isinstance(result.artifact, ToolOutcome):
        # 분류는 이벤트에 기록했다. 체크포인트에 사용자 정의 열거형을 저장하지 않는다.
        clean = result.model_copy(
            update={
                "artifact": None,
                "response_metadata": {
                    **result.response_metadata,
                    "read_outcome": result.artifact.value,
                },
            }
        )
        if observer is not None:
            if result.tool_call_id == request.tool_call["id"] and result.name == request.tool.name:
                observer.completed(result.tool_call_id, result.artifact)
            return clean
        formatter = specs[request.tool.name].direct_answer
        state = request.state
        if (
            formatter
            and trace.usage is not None
            and trace.usage.routes is not None
            and trace.usage.routes.automatic
            and result.tool_call_id == request.tool_call["id"]
            and result.name == request.tool.name
            and result.status == "success"
            and result.artifact == ToolOutcome.SUCCEEDED
            and isinstance(state, dict)
            and state.get("model_calls") == state.get("tool_calls") == 1
            and not state.get("requested")
            and not state.get("question_count")
            and not trace.task.constraints
        ):
            try:
                text = formatter(
                    trace.task.model_copy(deep=True),
                    deepcopy(request.tool_call["args"]),
                    result.text,
                )
            except Exception as exc:
                # 결과 표현에 실패해도 조회를 재실행하지 않는다.
                logger.warning("정형 답변 생성 실패 (%s)", type(exc).__name__)
            else:
                if isinstance(text, str) and text.strip():
                    return Command(update={"messages": [clean], "direct_answer": text})
        return clean
    return result


def pending_calls(state: AgentState) -> list[ToolCall]:
    """마지막 모델 응답에 아직 대응하지 않은 호출만 원래 순서로 반환한다."""
    answered = set()
    for message in reversed(state["messages"]):
        if isinstance(message, AIMessage):
            return [c for c in message.tool_calls if c["id"] not in answered]
        if isinstance(message, ToolMessage):
            answered.add(message.tool_call_id)
    return []


def add_leaf(builder: StateGraph, name: str, action: Callable) -> None:
    """하위 그래프가 없는 실행 노드만 등록한다. 중첩 그래프는 add_node로 직접 등록한다."""
    # LangGraph 1.3.5는 하위 그래프를 찾으려고 함수의 바이트코드를 매번 읽는다.
    # partial은 실행별 바인딩과 인자 주입을 유지하면서 이 탐색을 건너뛴다.
    builder.add_node(name, partial(action), input_schema=AgentState)


class ToolDispatcher:
    def __init__(
        self,
        specs: dict[str, ToolSpec],
        *,
        memory: MemoryInput | None = None,
        observer: ReadObserver | None = None,
    ):
        self.specs = specs
        self.memory = memory
        self.observer = observer
        self.plain = ToolNode(
            [s.tool for s in specs.values() if not s.needs_approval and s.stepper is None],
            handle_tool_errors="도구 실행 실패",
            awrap_tool_call=partial(_call_tool, specs=specs, memory=memory, observer=observer),
        )
        longest = max((s.stepper.max_steps for s in specs.values() if s.stepper), default=0)
        # 등록, 행동당 계획·실행, 종료 판단, 복원 시 재관찰 분기.
        self.extra_steps = 2 * longest + 3 if longest else 0

    def register(self, builder: StateGraph, destination: str) -> None:
        # 기존 체크포인트의 next=tools도 같은 경로에서 처리한다.
        add_leaf(builder, "tools", self.dispatch)
        add_leaf(builder, "step_plan", self.plan)
        add_leaf(builder, "step_execute", self.execute)
        for node in ("tools", "step_plan", "step_execute"):
            builder.add_conditional_edges(
                node,
                self.route,
                {
                    "plan": "step_plan",
                    "execute": "step_execute",
                    "more": "tools",
                    "done": destination,
                    "answer": END,
                },
            )

    @staticmethod
    def route(state: AgentState) -> str:
        if state.get("direct_answer"):
            return "answer"
        if step := state.get("step"):
            return "plan" if step["action"] is None else "execute"
        return "more" if pending_calls(state) else "done"

    async def dispatch(self, state: AgentState, config: RunnableConfig, runtime: Runtime[RunTrace]):
        pending = pending_calls(state)
        call = pending[0]
        spec = self.specs.get(call["name"])
        if spec is None or spec.needs_approval:
            return self.error(call)

        if spec.stepper is None:
            # 일반 조회만 있는 턴은 기존 ToolNode의 병렬 처리와 상태 주입을 유지한다.
            if isinstance(state["messages"][-1], AIMessage) and all(
                c["name"] in self.plain.tools_by_name for c in pending
            ):
                if self.memory:
                    state = {
                        k: v
                        for k, v in state.items()
                        if k not in ("memory_evidence", "typed_answer", "recent_messages")
                    }
                result = await self.plain.ainvoke(state, config)
            else:
                # 혼합 요청에서 완료된 도구가 다시 실행되지 않도록 한 건만 넘긴다.
                result = await self.plain.ainvoke([call], config)
            return runtime.context.with_progress(result)

        now = time()
        step = StepState(
            call_id=call["id"],
            call_index=runtime.context.tool_calls + 1,
            started_at=now,
            deadline=now + spec.stepper.timeout,
            action=None,
            steps=0,
            verified=0,
            model_calls=0,
            reopened=False,
        )
        if self.memory:
            await self.memory.require_original()
        result = await self.start(call, step, runtime.context, spec.stepper)
        return runtime.context.with_progress(result)

    async def start(
        self, call: ToolCall, step: StepState, trace: RunTrace, policy: StepSpec, *, reopen=False
    ):
        trace.raise_if_stopped()
        try:
            checked = validate_arguments(self.specs[call["name"]].tool, call["args"])
            args = checked.model_dump(mode="json")
        except ValidationError as exc:
            # 실행 전 인자 오류는 실제 도구 호출로 집계하지 않는다.
            trace.keep("refused", name=call["name"], reason="invalid_arguments", by="server")
            if not reopen:
                message = ToolMessage(
                    argument_error(exc), tool_call_id=call["id"], name=call["name"]
                )
                return {"step": None, "messages": [message]}
            trace.open_step(call["name"], step, call["args"])
            await trace.close_step(AgentEventType.TOOL_FAILED, result=argument_error(exc))
            return self.error(call, exc)

        if self.observer is not None and not self.observer.allowed(call["id"], trace.task):
            return self.error(call)
        session = trace.open_step(call["name"], step, args)
        if reopen:
            # 세션 유실 시 미확인 명령을 다시 보내지 않는다. 허용된 조회만 새로 관찰한다.
            if not policy.allow_reopen or step["reopened"]:
                await trace.close_step(AgentEventType.TOOL_FAILED)
                return self.error(call)
            step = {
                **step,
                "action": None,
                "reopened": True,
                "model_calls": max(step["model_calls"], trace.step_model_calls),
            }
        try:
            session.driver = policy.create(args, step["steps"], step["model_calls"])
        except Exception as exc:
            await trace.close_step(AgentEventType.TOOL_FAILED, result=type(exc).__name__)
            return self.error(call, exc)
        if reopen:
            trace.log.event(
                "tool",
                "reopened",
                tool_name=session.name,
                call_index=session.index,
                call_id=trace.log.call_id("tool", session.index),
            )
        return {"step": step}

    async def plan(self, state: AgentState, runtime: Runtime[RunTrace]):
        result = await self.advance(state, runtime.context, execute=False)
        return runtime.context.with_progress(result)

    async def execute(self, state: AgentState, runtime: Runtime[RunTrace]):
        result = await self.advance(state, runtime.context, execute=True)
        return runtime.context.with_progress(result)

    async def advance(self, state: AgentState, trace: RunTrace, *, execute: bool):
        trace.raise_if_stopped()
        if self.memory:
            await self.memory.require_original()
        call = pending_calls(state)[0]
        step = state["step"]
        spec = self.specs.get(call["name"])
        if spec is None or spec.stepper is None or step["call_id"] != call["id"]:
            return self.error(call)
        session = trace.session
        if session is None:
            return await self.start(call, step, trace, spec.stepper, reopen=True)
        if (
            session.call_id != step["call_id"]
            or session.name != call["name"]
            or session.driver is None
        ):
            raise RuntimeError("도구 실행 세션이 일치하지 않습니다.")

        try:
            with trace.log.call("tool", session.index):
                result = await self.tick(
                    session.driver,
                    step,
                    spec.stepper,
                    trace,
                    execute=execute,
                    observer=self.observer,
                )
        except Exception as exc:
            await trace.close_step(AgentEventType.TOOL_FAILED, result=type(exc).__name__)
            return self.error(call, exc)

        if isinstance(result, dict):
            return {"step": result}

        content, outcome = result
        message = ToolMessage(
            content,
            tool_call_id=call["id"],
            name=call["name"],
            response_metadata={"read_outcome": outcome.value},
        )
        if self.observer is not None:
            self.observer.completed(call["id"], outcome)
        await trace.close_step(AgentEventType.TOOL_COMPLETED, tool_outcome=outcome, result=content)
        return {"step": None, "messages": [message]}

    @staticmethod
    async def tick(
        driver: StepDriver,
        step: StepState,
        policy: StepSpec,
        trace: RunTrace,
        *,
        execute: bool,
        observer: ReadObserver | None = None,
    ) -> StepState | tuple[str, ToolOutcome]:
        """계속할 때만 체크포인트를 갱신한다. 끝나면 상위 모델에 전달할 결과를 반환한다."""
        # 모든 단계가 같은 기한을 쓴다. 로그보다 안쪽에서 기한이 일으킨 취소만
        # TimeoutError로 변환해야 사용자가 요청한 취소와 구별할 수 있다.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (step["deadline"] - time())

        def within_deadline() -> asyncio.Timeout:
            if deadline <= loop.time():
                raise TimeoutError
            return asyncio.timeout_at(deadline)

        def require_current(*, admitted: int | None = None):
            trace.raise_if_stopped()
            if observer is not None and not observer.allowed(
                step["call_id"], trace.task, admitted=admitted
            ):
                # advance가 세션을 닫는다. 폐기한 계획의 행동이나 마무리를 보내지 않는다.
                raise ValueError("단계형 조회의 선행 조건이 바뀌었습니다.")

        def planning_scope():
            if observer is None:
                return nullcontext()
            summary = trace.usage.summary() if trace.usage else None
            admitted = summary.total_requests if summary else 0

            def check():
                if loop.time() >= deadline:
                    raise TimeoutError
                require_current(admitted=admitted)
                observer.before_step(step["call_id"], driver, execute=False)

            return guard_sends(check)

        try:
            require_current()
            lease = active_turn.get()
            if lease:
                await lease.check()
                require_current()
            if observer is not None:
                observer.before_step(step["call_id"], driver, execute=execute)
            if execute:
                with trace.log.phase("action", step=step["steps"]):
                    async with within_deadline():
                        await driver.act_one()
                if lease:
                    await lease.check()
                require_current()
                with trace.log.phase("verify", step=step["steps"]):
                    finished = driver.verify_one()
                    if observer is not None:
                        finished = observer.reached(step["call_id"], driver, finished=finished)
                if not finished:
                    return {**step, "action": None, "verified": step["verified"] + 1}
            else:
                if step["steps"] >= policy.max_steps:
                    raise StepStop("step_limit")
                with trace.log.phase("plan", step=step["steps"] + 1):
                    async with within_deadline():
                        with planning_scope():
                            action = await driver.plan_one()
                if lease:
                    await lease.check()
                require_current()
                if action is not None:
                    # 행동을 보내기 전에 한도를 차감하고 종류만 저장한다.
                    return {
                        **step,
                        "action": action,
                        "steps": step["steps"] + 1,
                        "model_calls": driver.model_calls,
                    }
            async with within_deadline():
                result = await driver.finish(None)
        except (StepStop, TimeoutError) as exc:
            require_current()
            reason = "timeout" if isinstance(exc, TimeoutError) else str(exc)
            result = await driver.finish(reason)

        if isinstance(result, str):
            return result, ToolOutcome.UNKNOWN
        if (
            not isinstance(result, tuple)
            or len(result) != 2
            or not isinstance(result[0], str)
            or not isinstance(result[1], ToolOutcome)
        ):
            raise TypeError("도구 종료 결과 형식이 올바르지 않습니다.")
        return result

    @staticmethod
    def error(call: ToolCall, exc: Exception | None = None):
        if exc is not None:
            logger.warning("단계 도구 실행 실패 (%s)", type(exc).__name__)
        message = ToolMessage(
            "도구 실행 실패", status="error", tool_call_id=call["id"], name=call["name"]
        )
        return {"step": None, "messages": [message]}


async def run_step_tool(spec: ToolSpec, task: Task, arguments: dict) -> str:
    """모델을 통하지 않는 직접 호출에도 같은 단계 노드와 종료 규칙을 적용한다."""
    dispatcher = ToolDispatcher({spec.tool.name: spec})
    builder = StateGraph(AgentState, context_schema=RunTrace)
    dispatcher.register(builder, END)
    builder.add_edge(START, "tools")
    call = ToolCall(name=spec.tool.name, args=arguments, id=str(uuid4()))
    trace = RunTrace(task, None)
    try:
        with using(active_usage.get() or trace.usage):
            state = await builder.compile().ainvoke(
                {
                    "messages": [AIMessage(content="", tool_calls=[call])],
                    "model_calls": 0,
                    "tool_calls": 1,
                },
                config={"recursion_limit": dispatcher.extra_steps + 2},
                context=trace,
            )
        result = state["messages"][-1]
    except asyncio.CancelledError:
        await trace.close_step(AgentEventType.TOOL_CANCELLED)
        trace.finish(cancelled=True)
        raise
    except Exception:
        await trace.close_step(AgentEventType.TOOL_FAILED)
        trace.finish(failure="단계 도구 실행 실패")
        raise
    trace.finish(failure="단계 도구 실행 실패" if result.status == "error" else None)
    return result.text
