"""호출별 실행 추적. 대화와 도구 결과는 LangGraph 상태에만 둔다."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from app.contracts import AgentEvent, AgentEventType

logger = logging.getLogger(__name__)
EventHandler = Callable[[AgentEvent], None]


class RunTrace:
    """한 번의 run에서만 공유한다. 같은 이벤트 루프에서 순번을 붙여 즉시 전달한다."""

    def __init__(self, task_id: UUID, on_event: EventHandler | None, *, run_id: UUID | None = None):
        self.task_id = task_id
        self.run_id = run_id or uuid4()
        self.on_event = on_event
        self.sequence = 0
        self.model_calls = 0
        self.tool_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.measured_calls = 0
        self.throttle_wait = 0.0
        self.started = monotonic()
        self.emit(AgentEventType.TASK_STARTED)

    def emit(self, event_type: AgentEventType, *, started: float | None = None, **fields) -> None:
        if self.on_event is None:
            return

        self.sequence += 1
        elapsed = round((monotonic() - started) * 1000, 3) if started is not None else None
        try:
            event = AgentEvent(
                task_id=self.task_id,
                run_id=self.run_id,
                sequence=self.sequence,
                event_type=event_type,
                occurred_at=datetime.now(UTC),
                duration_ms=elapsed,
                **fields,
            )
            self.on_event(event)
        except Exception:
            # 구독자의 오류나 예외 본문이 업무 실행과 로그에 영향을 주지 않게 한다.
            self.on_event = None
            logger.warning("실행 이벤트 전달을 중단했습니다.")

    def finish(self, *, failure: str | None = None, cancelled: bool = False) -> None:
        event_type = AgentEventType.TASK_COMPLETED
        if cancelled:
            event_type = AgentEventType.TASK_CANCELLED
        elif failure:
            event_type = AgentEventType.TASK_FAILED

        # 일부 호출의 사용량이 빠졌다면 합계를 실제보다 작게 표시하지 않는다.
        complete = self.measured_calls == self.model_calls > 0
        self.emit(
            event_type,
            started=self.started,
            model_calls=self.model_calls,
            tool_calls=self.tool_calls,
            input_tokens=self.input_tokens if complete else None,
            output_tokens=self.output_tokens if complete else None,
            failure=failure,
        )

    async def invoke_model(self, call: Awaitable[BaseMessage]) -> BaseMessage:
        if self.on_event is None:
            return await call

        self.model_calls += 1
        index = self.model_calls
        started = monotonic()
        self.emit(AgentEventType.MODEL_STARTED, call_index=index)
        try:
            reply = await call
        except asyncio.CancelledError:
            self.emit(AgentEventType.MODEL_CANCELLED, started=started, call_index=index)
            raise
        except Exception:
            self.emit(AgentEventType.MODEL_FAILED, started=started, call_index=index)
            raise

        usage = reply.usage_metadata if isinstance(reply, AIMessage) else None
        inputs = usage.get("input_tokens") if usage else None
        outputs = usage.get("output_tokens") if usage else None
        if inputs is not None and outputs is not None:
            self.input_tokens += inputs
            self.output_tokens += outputs
            self.measured_calls += 1
        self.emit(
            AgentEventType.MODEL_COMPLETED,
            started=started,
            call_index=index,
            input_tokens=inputs,
            output_tokens=outputs,
        )
        return reply


async def trace_tool(
    request: ToolCallRequest,
    execute: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
) -> ToolMessage | Command:
    """ToolNode가 실행하는 각 호출을 감싼다. 거절된 요청은 호출 수에 포함하지 않는다."""
    trace: RunTrace = request.runtime.context
    if trace.on_event is None or request.tool is None:
        return await execute(request)

    trace.tool_calls += 1
    fields = {"call_index": trace.tool_calls, "tool_name": request.tool.name}
    started = monotonic()
    trace.emit(AgentEventType.TOOL_STARTED, **fields)
    outcome = AgentEventType.TOOL_FAILED
    try:
        result = await execute(request)
        # ToolNode는 처리한 예외를 오류 상태의 ToolMessage로 반환한다.
        if not isinstance(result, ToolMessage) or result.status != "error":
            outcome = AgentEventType.TOOL_COMPLETED
        return result
    except asyncio.CancelledError:
        outcome = AgentEventType.TOOL_CANCELLED
        raise
    finally:
        trace.emit(outcome, started=started, **fields)
