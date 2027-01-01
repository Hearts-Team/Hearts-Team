"""Runtime이 명시적으로 등록한 읽기 계획 한 건을 기존 Gateway의 SDK 전송에 연결한다."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_function
from pydantic import BaseModel, ValidationError

from . import budget
from .bedrock_limiter import WaitBudget, check_before_send, verify_evidence, wait_scope
from .budget import BudgetExceeded, Reservation
from .config import ModelRole
from .plan_limits import PlanLedger, Result, Snapshot, Step
from .plan_routing import PlanCall, Registration
from .usage import UsageTracker, model_step, using


class PlanBlocked(RuntimeError):
    """접수·근거·수신 거절을 일반 비용 한도 초과와 구분한다."""

    def __init__(self, reason: str, action: str = "deny"):
        super().__init__(reason)
        self.action = action


@dataclass(frozen=True, repr=False)
class PlanBinding:
    """서버 전용. 첫 입력 검사와 HTTP 최종본 검사, 수신부가 모두 있어야 배정한다."""

    request: dict[str, object]
    registration: Registration
    schema: type[BaseModel]
    read: Callable[[], Snapshot | None]
    allow_input: Callable[[Snapshot, tuple[str, str], bytes | None], bool]
    accept: Callable[[PlanCall, UUID, AIMessage], bool]
    # 이미 준비한 동일 시도를 인계받을 때만 쓴다. 원격 요청에는 싣지 않는다.
    prepared: Reservation | None = None


def _snapshot(binding: PlanBinding) -> Snapshot:
    try:
        return Snapshot.model_validate(binding.read())
    except ValidationError:
        raise PlanBlocked("invalid_snapshot", "hold") from None


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError
        obj[key] = value
    return obj


def _json(value: str | bytes) -> dict:
    try:
        result = json.loads(value, object_pairs_hook=_unique)
        if isinstance(result, dict):
            return result
    except (ValueError, TypeError, RecursionError):
        pass
    raise PlanBlocked("invalid_plan_format")


def _messages(messages) -> tuple[str, str]:
    if (
        not isinstance(messages, (list, tuple))
        or len(messages) != 2
        or type(messages[0]) is not SystemMessage
        or type(messages[1]) is not HumanMessage
        or any(type(m.content) is not str or not m.content.strip() for m in messages)
    ):
        raise PlanBlocked("invalid_plan_input")
    rules, text = (m.content for m in messages)
    data = _json(text)
    if (
        data.keys() != {"request", "constraints", "options"}
        or type(data["request"]) is not str
        or not data["request"].strip()
        or not isinstance(data["constraints"], list)
        or not isinstance(data["options"], list)
        or not data["options"]
        or any(type(x) is not str or not x.strip() for x in data["constraints"] + data["options"])
        or len(set(data["options"])) != len(data["options"])
    ):
        raise PlanBlocked("invalid_plan_input")
    return rules, text


def _candidate(reply: AIMessage, model_id: str, schema: type[BaseModel]) -> AIMessage:
    # LangChain이 해석한 args만 보면 원 JSON의 중복 키를 확인할 수 없다.
    metadata = reply.response_metadata
    if (
        metadata.get("status") != "completed"
        or metadata.get("model") != model_id
        or metadata.get("incomplete_details")
        or reply.invalid_tool_calls
        or len(reply.tool_calls) != 1
        or not isinstance(reply.content, list)
        or any(
            not isinstance(b, dict) or b.get("type") not in ("function_call", "reasoning")
            for b in reply.content
        )
    ):
        raise PlanBlocked("invalid_plan_output")
    calls = [b for b in reply.content if b["type"] == "function_call"]
    if len(calls) != 1:
        raise PlanBlocked("invalid_plan_output")
    raw, parsed = calls[0], reply.tool_calls[0]
    if (
        raw.get("status") != "completed"
        or raw.get("name") != schema.__name__
        or parsed["name"] != schema.__name__
        or not (parsed.get("id") or "").strip()
        or raw.get("call_id") != parsed["id"]
        or type(raw.get("arguments")) is not str
    ):
        raise PlanBlocked("invalid_plan_output")
    args = _json(raw["arguments"])
    try:
        checked = schema.model_validate(args, strict=True)
    except ValidationError:
        raise PlanBlocked("invalid_plan_output") from None
    if args != parsed["args"] or checked.model_dump(mode="json") != args:
        raise PlanBlocked("invalid_plan_output")
    # 원 응답과 내부 추론은 그래프에 전달하지 않는다.
    return AIMessage(content="", tool_calls=[parsed], usage_metadata=reply.usage_metadata)


async def _finish[T](fn: Callable[[], T]) -> T:
    """원장 쓰기는 스레드에서 계속된다. 소유권을 확정한 뒤 취소를 전파한다."""
    task = asyncio.create_task(asyncio.to_thread(fn))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            # 작업의 예외는 아래에서 한 번 회수한다. 먼저 받은 취소를 실패로 덮지 않는다.
            break
    if cancelled:
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()


class PlanTransfer:
    """한 판단에만 묶인 로컬 인계. 시도 선점은 프로세스 메모리가 아닌 원장에서 처리한다."""

    def __init__(
        self,
        binding: PlanBinding,
        tracker: UsageTracker,
        snapshot: Snapshot,
        inputs: tuple[str, str],
    ):
        self.binding = binding
        self.request = binding.request.copy()
        self.tracker = tracker
        self.ledger = PlanLedger(tracker.quotas, tracker.quota_subject, tracker.background)
        self.origin = snapshot
        self.inputs = inputs
        # SDK가 조립하기 전에 고정한다. 메시지 외의 옵션이나 도구 설명에 다른 입력이
        # 섞여도 차단하고, JSON의 숫자·불리언은 서로 다른 값으로 대조한다.
        self.expected_body = json.dumps(
            {
                "model": binding.registration.model_id,
                "input": [
                    {"type": "message", "role": "system", "content": inputs[0]},
                    {"type": "message", "role": "user", "content": inputs[1]},
                ],
                "tools": [
                    {"type": "function", **convert_to_openai_function(binding.schema, strict=False)}
                ],
                "tool_choice": {"type": "function", "name": "ReadPlan"},
                "parallel_tool_calls": False,
                "max_output_tokens": snapshot.output_tokens,
                "reasoning": {"effort": "low"},
                "include": ["reasoning.encrypted_content"],
                "store": False,
                "stream": False,
            },
            sort_keys=True,
        )
        self.latest = snapshot
        self.claimed = False
        self._lock = Lock()
        self.owned: Result | None = None
        self.started: Reservation | None = None
        self.sent = False

    def _read(self) -> Snapshot:
        current = _snapshot(self.binding)
        if (
            current.evidence.call != self.origin.evidence.call
            or current.evidence.execution != self.origin.evidence.execution
            or current.deadlines() != self.origin.deadlines()
            or current.evidence.registration != self.binding.registration
            or current.input_tokens != self.origin.input_tokens
            or current.output_tokens != self.origin.output_tokens
            or current.key_owner != self.origin.key_owner
            or self.tracker.run_id != current.evidence.call.position.run_id
            or self.tracker.quotas is not self.ledger.manager
            or self.tracker.quota_subject != self.ledger.subject
            or self.tracker.background != self.ledger.background
        ):
            raise PlanBlocked("plan_mismatch")
        return current

    async def _advance(self, step: Step, expected: str, previous=None) -> Result:
        def advance():
            def read():
                self.latest = self._read()
                return self.latest

            # HTTP 훅의 작업 스레드가 늦게 끝나도 원장 전이와 회수 대상이 엇갈리지 않는다.
            with self._lock:
                result = self.ledger.advance(step, self.request, read, previous=previous)
                if result.action != expected:
                    if result.action == "deny" and result.reason == "cost":
                        raise BudgetExceeded(result.reason, result.alert, day=result.day)
                    if result.action == "existing":
                        raise PlanBlocked("inspect_original", "hold")
                    raise PlanBlocked(result.reason, result.action)
                if step != "inspect":
                    self.owned = result
                if step == "start":
                    self.started = result.reservation
                return result

        return await _finish(advance)

    async def open(self):
        previous = self.binding.prepared
        if previous is None:
            await self._advance("admit", "queued")
        else:
            info = await self._advance("inspect", "existing")
            if info.reason != "prepared" or info.attempt_id != previous.attempt_id:
                raise PlanBlocked("attempt_mismatch")

    def claim(self, tracker, role, region, model_id, guarded_sdk):
        reg = self.binding.registration
        if (
            self.claimed
            or not guarded_sdk
            or tracker is not self.tracker
            or (role, region, model_id) != (reg.role, "openai", reg.model_id)
        ):
            raise PlanBlocked("plan_mismatch")
        self.claimed = True

    async def prepare(self, messages):
        if _messages(messages) != self.inputs:
            raise PlanBlocked("invalid_plan_input")
        if self.binding.prepared is not None:
            return self.binding.prepared
        result = await self._advance("prepare", "prepared")
        return result.reservation

    async def start(self, hold: Reservation, maximum: int) -> Reservation:
        if type(maximum) is not int or maximum != self.origin.output_tokens:
            raise BudgetExceeded("unknown_price_or_limit")
        result = await self._advance("start", "started", hold)
        return result.reservation

    def check_body(self, body: bytes) -> None:
        # 권한·잔액을 기다리는 동안 같은 수신처에 다른 자료가 추가될 수 있다.
        if (
            len(body) > self.origin.input_tokens
            or json.dumps(_json(body), sort_keys=True) != self.expected_body
            or self.binding.allow_input(self._read(), self.inputs, body) is not True
        ):
            raise PlanBlocked("invalid_plan_input")

    async def dispatch(self, hold: Reservation, body: bytes) -> Reservation:
        if hold != self.started:
            raise PlanBlocked("attempt_mismatch")
        self.check_body(body)
        result = await self._advance("dispatch", "dispatch", hold)
        return result.reservation

    def confirm(self, hold: Reservation | None):
        current = self._read()
        if (
            hold is None
            or not self.started
            or hold.attempt_id != self.started.attempt_id
            or current != self.latest
            or current.deadlines() != self.latest.deadlines()
            or budget._epoch_us(budget._now()) >= min(current.deadlines())
        ):
            raise PlanBlocked("evidence_changed")

    async def release_unsent(self):
        if not self.owned or self.sent:
            return

        def release():
            with self._lock:
                if not self.owned or self.sent:
                    return
                if self.owned.action == "dispatch":
                    # 인계 거래를 이 호출이 마쳤지만 HTTP 훅의 allow 전에 닫혔다.
                    self.owned.reservation.settle(0)
                else:
                    # 키 소유자가 바뀌어 전송을 취소해도 원래 소유자의 미사용 예약은 돌려준다.
                    # 다른 전송이 이미 다음 단계로 옮긴 예약은 상태와 시도 대조에서 제외된다.
                    self.ledger._withdraw(
                        self.origin.evidence.call,
                        self.origin.key_owner,
                        attempt_id=self.owned.attempt_id,
                        expected=self.owned.action,
                    )
                self.owned = None

        await _finish(release)


async def invoke_plan(
    binding: PlanBinding,
    role: ModelRole,
    messages,
    tracker: UsageTracker | None,
    wait: WaitBudget | None,
) -> AIMessage:
    from . import llm

    reg = binding.registration
    snapshot = _snapshot(binding)
    first = snapshot.evidence.purpose == "initial_read"
    fields = {"parts", "review"} if first else {"parts"}
    if (
        tracker is None
        or type(binding.request) is not dict
        or role != reg.role
        or snapshot.evidence.registration != reg
        or binding.schema.__name__ != "ReadPlan"
        or binding.schema.model_fields.keys() != fields
        or not all(field.is_required() for field in binding.schema.model_fields.values())
        or not callable(binding.accept)
        or not callable(binding.allow_input)
    ):
        raise PlanBlocked("unregistered")
    inputs = _messages(messages)
    if binding.allow_input(snapshot, inputs, None) is not True:
        raise PlanBlocked("invalid_plan_input")
    transfer = PlanTransfer(binding, tracker, snapshot, inputs)
    try:
        with (
            using(tracker),
            model_step(role=role, answer="ReadPlan", plan=transfer),
            wait_scope(wait),
        ):
            await verify_evidence(before_send=True)
            check_before_send()
            try:
                await transfer.open()
            except BudgetExceeded as exc:
                # 대기열 진입 전의 거절은 transmission의 기존 경고 처리보다 앞선다.
                if exc.alert and exc.day:
                    tracker.add_alert(exc.alert, exc.day)
                raise
            # 고정·auto·기존 주입 모델과 분리한다. SDK 자체 재시도는 0회다.
            chat = await asyncio.to_thread(llm.create_openai_model, model_id=reg.model_id)
            async with chat.root_async_client:
                chain = chat.bind_tools(
                    [binding.schema], tool_choice="ReadPlan", parallel_tool_calls=False
                )
                reply = await chain.ainvoke(
                    [SystemMessage(inputs[0]), HumanMessage(inputs[1])],
                    max_tokens=snapshot.output_tokens,
                )
            if not transfer.sent or not transfer.started:
                raise PlanBlocked("missing_dispatch")
            await verify_evidence()
            check_before_send()
            result = _candidate(reply, reg.model_id, binding.schema)
            current = await transfer._advance("inspect", "existing")
            transfer.confirm(transfer.started)
            check_before_send()
            if (
                current.reason != "dispatch"
                or current.attempt_id != transfer.started.attempt_id
                or binding.accept(
                    snapshot.evidence.call, current.attempt_id, result.model_copy(deep=True)
                )
                is not True
            ):
                raise PlanBlocked("output_blocked")
            return result
    finally:
        await transfer.release_unsent()
