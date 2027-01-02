"""호출별 실행 추적. 대화와 도구 결과는 LangGraph 상태에만 둔다."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from inspect import iscoroutine
from time import monotonic, time
from typing import Any, Protocol, TypeVar, overload
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, ToolMessage

from app.contracts import (
    AgentEvent,
    AgentEventType,
    Approval,
    Clarification,
    Task,
    ToolOutcome,
    ToolResult,
)
from app.contracts.interfaces import StepDriver
from app.core.logging import MOBILE_FAILURE_CODES, RunLog
from app.core.throttling import failure_code
from app.core.usage import UsageTracker
from app.core.worker import active_turn

from .state import GoalStep, RunProgress, StepState

logger = logging.getLogger(__name__)
EventHandler = Callable[[AgentEvent], None]
Result = TypeVar("Result")
COUNTERS = (
    "sequence",
    "model_calls",
    "tool_calls",
    "input_tokens",
    "output_tokens",
    "measured_calls",
    "throttle_wait",
)


class ProgressHandler(Protocol):
    def show_plan(self, plan: list[GoalStep]) -> None: ...

    def capture_progress(self) -> RunProgress: ...

    def restore_progress(self, progress: RunProgress) -> None: ...


@dataclass
class StepSession:
    """그래프 한 실행에서만 유효하다. snapshot에는 넣지 않는다."""

    name: str
    call_id: str
    index: int
    started: float
    args: dict[str, Any] | None = None
    driver: StepDriver | None = None


class RunTrace:
    """한 실행에서만 공유한다. 같은 이벤트 루프에서 순번을 붙여 즉시 전달한다.

    승인을 기다렸다 재개해도 같은 순번과 합계를 이어 간다. saved는 재시작 전의 snapshot이다.
    """

    def __init__(
        self,
        task: Task,
        on_event: EventHandler | None,
        *,
        run_id: UUID | None = None,
        saved: dict[str, Any] | None = None,
        key_id: UUID | None = None,
        progress: ProgressHandler | None = None,
        mock: bool = False,
    ):
        self.task = task
        self.progress = progress
        self.run_id = run_id or uuid4()
        self.log = RunLog(
            self.run_id,
            task.task_id,
            key_id=key_id,
            sequence=(saved or {}).get("log_sequence", 0),
            mock=mock,
        )
        # 재시작 전에 승인된 도구를 실행하던 중이었다면 다시 실행하지 않고 결과만 확인한다.
        self.recovering = False
        # 복원한 결정을 처음 소비하는 경우에만 새 승인으로 확인한다.
        self.restoring_decision = False
        self.restored_turn: Approval | Clarification | None = None
        # 취소를 전달받아도 응답을 마저 저장해야 하는 외부 도구가 발송 직전에 검사한다.
        self.stop_requested = asyncio.Event()
        # 서버 종료로 멈춘 실행은 끝난 것이 아니므로 종료 이벤트를 보내지 않는다.
        self.suspended = False
        self.session: StepSession | None = None
        # 취소 이벤트만으로 해당 도구가 자원을 반환했는지 확인할 수 없다.
        self.step_cleanup_failed = False
        # 계획 도중 정상 종료하면 마지막 체크포인트 이후 요청한 모델 호출도 보존한다.
        self.step_model_calls = saved.get("step_model_calls", 0) if saved else 0
        self.on_event = on_event
        self.sequence = 0
        self.model_calls = 0
        self.tool_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.measured_calls = 0
        # 이전 버전이 저장한 승인 대기 실행은 앞선 Bedrock 요청 수를 복구할 수 없다.
        self.usage = UsageTracker(log=self.log) if saved is None else None
        self.throttle_wait = 0.0
        self.model_failure_code: str | None = None
        self.termination: tuple[str, str] | None = None
        self.started_at = datetime.now(UTC)
        self.started = monotonic()
        if saved is None:
            self.emit(AgentEventType.TASK_STARTED)
        else:
            try:
                self._restore(saved)
            except (KeyError, TypeError, AttributeError, OverflowError) as exc:
                raise ValueError("실행 추적 기록을 복원할 수 없습니다.") from exc

    def _restore(self, saved: dict[str, Any]) -> None:
        # 이전 버전에는 로그 순번과 단계별 호출 수가 없다. 잘못된 값은 작업을
        # 재개한 후 첫 집계에서 실패하지 않도록 복원 시 검사한다.
        for name in (*COUNTERS, "log_sequence", "step_model_calls"):
            count = saved.get(name, 0)
            if name == "throttle_wait":
                if type(count) not in (int, float) or not 0 <= count < float("inf"):
                    raise ValueError("잘못된 대기 시간")
            elif type(count) is not int or count < 0:
                raise ValueError("잘못된 실행 집계")
        for name in COUNTERS:
            setattr(self, name, saved[name])
        if saved.get("bedrock") is not None:
            if not isinstance(saved["bedrock"], dict):
                raise ValueError("잘못된 모델 사용량")
            self.usage = UsageTracker(saved["bedrock"], log=self.log)
        now = self.started_at
        self.started_at = datetime.fromisoformat(saved["started_at"])
        self.started -= (now - self.started_at).total_seconds()

    @overload
    def with_progress(self, update: dict) -> dict: ...

    @overload
    def with_progress(self, update: list) -> list: ...

    def with_progress(self, update: dict | list) -> dict | list:
        """노드 결과와 같은 체크포인트에 저장한다. ToolNode의 Command 목록도 유지한다."""
        # 단계형 도구의 중간 동작은 step에 저장한다. 결과가 나온 뒤에만 집계를 덧붙인다.
        if self.progress is None or (isinstance(update, dict) and update.get("step")):
            return update
        if isinstance(update, dict) and update.get("plan"):
            self.progress.show_plan(update["plan"])
        extra = {"progress": self.progress.capture_progress()}
        if isinstance(update, list):
            return [*update, extra]
        return {**update, **extra}

    def restore_progress(self, progress: RunProgress | None) -> None:
        if self.progress is None or progress is None:
            return
        saved = progress["trace"]
        # 정상 종료나 승인 대기 때 저장한 더 최신 기록을 덮어쓰지 않는다.
        if saved["sequence"] <= self.sequence:
            return
        self.progress.restore_progress(progress)
        for name in COUNTERS:
            setattr(self, name, saved[name])
        self.step_model_calls = saved["step_model_calls"]
        self.log.sequence = max(self.log.sequence, saved["log_sequence"])
        if self.usage is not None and saved["bedrock"] is not None:
            self.usage.restore_totals(saved["bedrock"])

    def raise_if_stopped(self) -> None:
        """입출력이 취소 신호를 처리하고 정상 반환해도 다음 작업은 시작하지 않는다."""
        if self.stop_requested.is_set():
            raise asyncio.CancelledError

    def snapshot(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in COUNTERS} | {
            "started_at": self.started_at.isoformat(),
            "bedrock": self.usage.snapshot() if self.usage else None,
            "step_model_calls": self.step_model_calls,
            "log_sequence": self.log.sequence,
        }

    def keep(self, kind: str, **data) -> None:
        """로그와 이벤트에 넣지 않는 원문은 동의를 확인하는 저장소에만 넘긴다."""
        if self.usage and self.usage.record:
            self.usage.record(kind, **data)

    def emit(self, event_type: AgentEventType, *, started: float | None = None, **fields) -> None:
        elapsed = round((monotonic() - started) * 1000, 3) if started is not None else None
        stage, status = event_type.value.split("_", 1)
        index = fields.get("call_index")
        # 공개 AgentEvent의 failure_code는 그대로 두고 최종 실패 로그에만 종료 사유를 쓴다.
        error_code = fields.get("failure_code")
        if event_type == AgentEventType.TASK_FAILED and self.termination:
            error_code = MOBILE_FAILURE_CODES.get(self.termination, error_code)
        self.log.event(
            stage,
            status,
            call_id=self.log.call_id(stage, index) if index else None,
            call_index=index,
            duration_ms=elapsed,
            tool_name=fields.get("tool_name"),
            tool_outcome=fields.get("tool_outcome"),
            error_code=error_code,
        )
        if self.on_event is None:
            return
        self.sequence += 1
        try:
            event = AgentEvent(
                task_id=self.task.task_id,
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
        if self.suspended:
            return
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
            bedrock=self.usage.summary() if self.usage else None,
            bedrock_timing=self.usage.timing_summary() if self.usage else None,
            budget_alerts=self.usage.budget_alerts if self.usage else (),
            failure=failure,
            failure_code=self.model_failure_code if failure else None,
        )

    async def _invoke(self, call: Awaitable[Result]) -> Result:
        lease = active_turn.get()
        if lease is None:
            return await call
        try:
            await lease.check()
            self.raise_if_stopped()
        except BaseException:
            if iscoroutine(call):
                call.close()
            raise
        try:
            result = await call
        finally:
            if not asyncio.current_task().cancelling():
                await lease.check()
        self.raise_if_stopped()
        return result

    async def invoke_model(self, call: Awaitable[Result]) -> Result:
        self.model_calls += 1
        index = self.model_calls
        started = monotonic()
        self.emit(AgentEventType.MODEL_STARTED, call_index=index)
        try:
            with self.log.call("model", index):
                reply = await self._invoke(call)
        except asyncio.CancelledError:
            self.emit(AgentEventType.MODEL_CANCELLED, started=started, call_index=index)
            raise
        except Exception as exc:
            self.model_failure_code = failure_code(exc)
            self.emit(
                AgentEventType.MODEL_FAILED,
                started=started,
                call_index=index,
                failure_code=self.model_failure_code,
            )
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

    def open_step(
        self, name: str, step: StepState, args: dict[str, Any] | None = None
    ) -> StepSession:
        # 정상 중단 후 복원한 경우 기존 시작 이벤트와 순번을 그대로 사용한다.
        index = step["call_index"]
        if self.tool_calls < index:
            self.step_model_calls = 0
            self.tool_calls = index
            self.emit(AgentEventType.TOOL_STARTED, call_index=index, tool_name=name)
        started = monotonic() - max(0, time() - step["started_at"])
        self.session = StepSession(name, step["call_id"], index, started, args)
        return self.session

    async def close_step(
        self,
        event_type: AgentEventType,
        *,
        tool_outcome: ToolOutcome = ToolOutcome.UNKNOWN,
        result: str | None = None,
    ) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        try:
            if session.driver is not None:
                self.step_model_calls = session.driver.model_calls if self.suspended else 0
                with self.log.call("tool", session.index):
                    await session.driver.close()
        except asyncio.CancelledError:
            self.step_cleanup_failed = True
            raise
        except Exception as exc:
            self.step_cleanup_failed = True
            # 정리 중 발생한 예외가 원래 취소 신호나 실패 원인을 가리지 않게 한다.
            logger.warning("단계 도구 세션 정리 실패 (%s)", type(exc).__name__)
        finally:
            if not self.suspended:
                self.emit(
                    event_type,
                    started=session.started,
                    call_index=session.index,
                    tool_name=session.name,
                    tool_outcome=tool_outcome,
                )
                self.keep(
                    "tool",
                    name=session.name,
                    call_id=self.log.call_id("tool", session.index),
                    duration_ms=round(1000 * (monotonic() - session.started)),
                    status=event_type.value,
                    outcome=tool_outcome.value,
                    args=session.args,
                    result=result,
                )

    async def invoke_tool(
        self, name: str, call: Awaitable[Result], args: dict[str, Any] | None = None
    ) -> Result:
        """정상 반환과 업무 성공을 따로 기록한다. 본문에서 결과를 추측하지 않는다."""
        self.tool_calls += 1
        fields = {"call_index": self.tool_calls, "tool_name": name}
        started = monotonic()
        self.emit(AgentEventType.TOOL_STARTED, **fields)
        event_type = AgentEventType.TOOL_FAILED
        outcome = ToolOutcome.UNKNOWN
        kept: Any = None
        try:
            with self.log.call("tool", fields["call_index"]):
                result = kept = await self._invoke(call)
            if isinstance(result, ToolMessage) and result.status == "error":
                # ToolNode가 실행 예외를 오류 메시지로 변환한 경우다.
                return result
            event_type = AgentEventType.TOOL_COMPLETED
            if isinstance(result, ToolResult):
                outcome = result.outcome
            elif isinstance(result, ToolMessage) and isinstance(result.artifact, ToolOutcome):
                outcome = result.artifact
            return result
        except asyncio.CancelledError:
            event_type = AgentEventType.TOOL_CANCELLED
            raise
        except Exception as exc:
            kept = {"error": type(exc).__name__}
            raise
        finally:
            self.emit(event_type, started=started, tool_outcome=outcome, **fields)
            self.keep(
                "tool",
                name=name,
                call_id=self.log.call_id("tool", fields["call_index"]),
                duration_ms=round(1000 * (monotonic() - started)),
                status=event_type.value,
                outcome=outcome.value,
                args=args,
                result=kept,
            )
