"""한 실행에 속한 모델 전송 시도와 응답 사용량만 집계한다."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from time import monotonic
from uuid import UUID, uuid4

from app.contracts.agent_event import BedrockTiming, BedrockUsage, ModelUsage, RoleUsage

from .bedrock_limiter import BedrockQueueTimeout, RequestTiming, is_throttled, shared_limiter
from .budget import NANO, BudgetExceeded, Limits, estimate, reserve
from .config import LUNA_MODEL_ID, MAIL_ROLES, OPENAI_MODEL_ID, ModelRole, ModelRoutes
from .logging import RunLog, Stage

# 표준 추론의 토큰당 나노달러 (입력, 출력). 출처와 기준일은 docs/interfaces.md.
_PRICES = {
    ("openai", LUNA_MODEL_ID): (100, 500),
    ("openai", OPENAI_MODEL_ID): (1000, 5000),
    ("ap-northeast-2", "global.amazon.ergo-1.0"): (1000, 3000),
    ("ap-northeast-2", "global.amazon.nova-2-lite-v1:0"): (360, 2960),
    ("ap-northeast-2", "apac.amazon.nova-lite-v1:0"): (71, 284),
}


@dataclass
class _Model:
    region: str
    model_id: str
    requests: int = 0
    missing: int = 0
    inputs: int = 0
    outputs: int = 0
    cached: bool = False

    def record(self, usage: dict | None) -> None:
        if not usage or usage.get("input_tokens") is None or usage.get("output_tokens") is None:
            return
        self.inputs += usage["input_tokens"]
        self.outputs += usage["output_tokens"]
        self.cached |= any((usage.get("input_token_details") or {}).values())
        self.missing -= 1

    def cost(self, *, before_cache_discount: bool = False) -> int | None:
        rates = _PRICES.get((self.region, self.model_id))
        if self.missing or not rates:
            return None
        # OpenAI의 입력 합계에는 캐시를 읽은 토큰도 포함된다. 할인 전 금액은 표시만 한다.
        if self.cached and not (before_cache_discount and self.region == "openai"):
            return None
        return self.inputs * rates[0] + self.outputs * rates[1]

    def summary(self) -> ModelUsage:
        cost = self.cost()
        return ModelUsage(
            region=self.region,
            model_id=self.model_id,
            requests=self.requests,
            input_tokens=None if self.missing else self.inputs,
            output_tokens=None if self.missing else self.outputs,
            estimated_cost_usd=None if cost is None else cost / NANO,
        )


@dataclass
class _Role(_Model):
    role: str = ""
    retries: int = 0

    def summary(self) -> RoleUsage:
        return RoleUsage(**super().summary().model_dump(), role=self.role, retries=self.retries)


class UsageTracker:
    """한 요청 또는 한 배치의 공통 호출 문맥. 재시도·하위 작업도 같은 ID를 사용한다."""

    def __init__(
        self,
        saved: dict | None = None,
        *,
        run_id: UUID | None = None,
        task_id: UUID | None = None,
        routes: ModelRoutes | None = None,
        background: bool = False,
        log: RunLog | None = None,
    ):
        self.run_id = log.run_id if log else run_id or uuid4()
        self.task_id = log.task_id if log else task_id or self.run_id
        self.log = log or RunLog(self.run_id, self.task_id)
        self.routes = routes
        # SDK 객체는 요청 안에서만 재사용하고 체크포인트에는 저장하지 않는다.
        self.clients = {}
        self.background = background
        # 시간 집계 도입 전의 실행을 복원할 때는 일부 단계만 합산하지 않는다.
        self.timing = RequestTiming() if saved is None else None
        if saved and saved.get("timing") is not None:
            self.timing = RequestTiming(**saved["timing"])
        saved = saved or {}
        self.agent_calls = saved.get("agent_calls", 0)
        self.browser_calls = saved.get("browser_calls", 0)
        self.memory_calls = saved.get("memory_calls", 0)
        self.retries = saved.get("retries", 0)
        # 예전 체크포인트의 역할을 추정해서 불완전한 역할 합계를 노출하지 않는다.
        self.roles = {} if not saved or saved.get("roles") is not None else None
        if self.roles is not None:
            for row in saved.get("roles", []):
                self.roles[row["role"], row["region"], row["model_id"]] = _Role(**row)
        self.models = {
            (row["region"], row["model_id"]): _Model(**row) for row in saved.get("models", [])
        }

    def snapshot(self) -> dict:
        return {
            "agent_calls": self.agent_calls,
            "browser_calls": self.browser_calls,
            "memory_calls": self.memory_calls,
            "retries": self.retries,
            "roles": [asdict(r) for r in self.roles.values()] if self.roles is not None else None,
            "models": [asdict(model) for model in self.models.values()],
            "timing": asdict(self.timing) if self.timing else None,
        }

    def timing_summary(self) -> BedrockTiming | None:
        t = self.timing
        if t is None or not t.observed:
            return None
        return BedrockTiming(
            shared_wait_ms=round(t.shared_wait * 1000, 3),
            retry_wait_ms=round(t.retry_wait * 1000, 3),
            queue_wait_ms=round(t.queue_wait * 1000, 3),
            sdk_response_ms=round(t.sdk_response * 1000, 3),
        )

    def summary(self) -> BedrockUsage | None:
        if not self.models:
            return None
        rows = list(self.models.values())
        missing = any(row.missing for row in rows)

        cached = any(row.cached for row in rows)
        costs = [row.cost(before_cache_discount=True) for row in rows]
        total = None if None in costs else sum(costs) / NANO
        return BedrockUsage(
            agent_calls=self.agent_calls,
            browser_calls=self.browser_calls,
            memory_calls=self.memory_calls,
            retries=self.retries,
            total_requests=sum(row.requests for row in rows),
            input_tokens=None if missing else sum(row.inputs for row in rows),
            output_tokens=None if missing else sum(row.outputs for row in rows),
            estimated_cost_usd=None if cached else total,
            standard_cost_usd=total if cached else None,
            models=tuple(row.summary() for row in rows),
            roles=tuple(r.summary() for r in self.roles.values())
            if self.roles is not None
            else None,
        )


@dataclass
class _Step:
    role: ModelRole
    call_id: UUID = field(default_factory=uuid4)
    attempts: int = 0


active_usage: ContextVar[UsageTracker | None] = ContextVar("active_usage", default=None)
_step: ContextVar[_Step | None] = ContextVar("model_step", default=None)


@contextmanager
def model_step(*, role: ModelRole = ModelRole.AGENT, browser: bool = False):
    """같은 판단 단계의 두 번째 전송부터 재시도다. 병렬 브라우저 판단은 각각 새 단계다."""
    token = _step.set(_Step(ModelRole.BROWSER_PLAN if browser else role))
    try:
        yield
    finally:
        _step.reset(token)


@dataclass
class _Response:
    received: bool = False
    usage: dict | None = None

    def observe(self, message) -> None:
        self.received = True
        if metadata := getattr(message, "usage_metadata", None):
            self.usage = metadata


@contextmanager
def track_request(
    region: str,
    model_id: str,
    *,
    step: _Step | None = None,
    tracker: UsageTracker | None = None,
):
    """제한기를 통과한 뒤에만 호출한다. 스트림은 마지막 사용량을 한 번만 반영한다."""
    tracker = tracker or active_usage.get() or UsageTracker()
    step = step or _step.get() or _Step(ModelRole.AGENT)
    response = _Response()
    if step.attempts:
        tracker.retries += 1
    elif step.role == ModelRole.BROWSER_PLAN:
        tracker.browser_calls += 1
    elif step.role in (ModelRole.MEMORY_SELECT, ModelRole.MEMORY_EXTRACT):
        tracker.memory_calls += 1
    else:
        tracker.agent_calls += 1
    rows = [tracker.models.setdefault((region, model_id), _Model(region, model_id))]
    if tracker.roles is not None:
        role = tracker.roles.setdefault(
            (step.role, region, model_id), _Role(region, model_id, role=step.role)
        )
        role.retries += int(step.attempts > 0)
        rows.append(role)
    step.attempts += 1
    for row in rows:
        row.requests += 1
        row.missing += 1
    try:
        yield response
    except Exception as exc:
        # 출력 전 거절만 사용량 없이 확정한다. 일부 출력 후 실패한 스트림은 미확인이다.
        if not response.received and is_throttled(exc):
            response.usage = {"input_tokens": 0, "output_tokens": 0}
        raise
    finally:
        for row in rows:
            row.record(response.usage)


@contextmanager
def using(context: UsageTracker | None):
    token = active_usage.set(context)
    try:
        yield
    finally:
        active_usage.reset(token)


@contextmanager
def log_phase(stage: Stage, *, background: bool = False):
    """현재 실행을 이어받고, 독립 작업이면 이 블록에만 쓸 집계와 로그를 만든다."""
    tracker = active_usage.get() or UsageTracker(background=background)
    with using(tracker), tracker.log.phase(stage) as call_id, tracker.log.parent(call_id):
        yield tracker


@asynccontextmanager
async def transmission(model, messages, options):
    """실제 SDK 전송에만 한 번 적용한다. 스트림 종료·예외·취소에서도 정산한다."""

    tracker = active_usage.get() or UsageTracker()
    step = _step.get() or _Step(ModelRole.AGENT)
    region, model_id = model.region_name, model.model_id
    reservation = response = None
    attempt_number = 0
    timing = RequestTiming()
    status = "interrupted"
    error_code = None
    started = monotonic()
    try:
        async with shared_limiter().request(model_id, timing=timing) as wait:
            limits = Limits.load()
            background = tracker.background or step.role in MAIL_ROLES
            if limits and (background or limits.run is not None or limits.daily is not None):
                rates = _PRICES.get((region, model_id))
                maximum = (
                    options.get("max_tokens")
                    or options.get("max_completion_tokens")
                    or model.max_tokens
                )
                if not rates or not maximum:
                    raise BudgetExceeded("unknown_price_or_limit")
                reservation = await reserve(
                    limits,
                    tracker.run_id,
                    background,
                    estimate(messages, options, maximum, rates),
                )
            with track_request(region, model_id, step=step, tracker=tracker) as response:
                # 하위 요청이 겹쳐도 시작 시점의 전송 순번으로 정산한다.
                attempt_number = step.attempts
                yield wait, response
            status = "completed"
    except BudgetExceeded as exc:
        status = "deferred"
        error_code = str(exc)
        raise
    except BedrockQueueTimeout:
        status = "queue_timeout"
        error_code = "QUEUE_TIMEOUT"
        raise
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as exc:
        status = "throttled" if is_throttled(exc) else "failed"
        raise
    finally:
        if tracker.timing is not None:
            tracker.timing.observed |= timing.observed
            tracker.timing.shared_wait += timing.shared_wait
            tracker.timing.retry_wait += timing.retry_wait
            tracker.timing.queue_wait += timing.queue_wait
            tracker.timing.sdk_response += timing.sdk_response
        attempt = _Model(region, model_id, missing=1)
        if response is not None:
            attempt.record(response.usage)
        cost = attempt.cost()
        tracker.log.event(
            "llm",
            status,
            call_id=step.call_id,
            attempt=attempt_number,
            role=step.role,
            model_id=model_id,
            error_code=error_code,
            input_tokens=None if attempt.missing else attempt.inputs,
            output_tokens=None if attempt.missing else attempt.outputs,
            cost_nano_usd=cost,
            wait_ms=round(1000 * (timing.shared_wait + timing.queue_wait + timing.retry_wait), 3),
            sdk_ms=round(1000 * timing.sdk_response, 3),
            duration_ms=round(1000 * (monotonic() - started), 3),
        )
        if reservation and cost is not None:
            try:
                await asyncio.to_thread(reservation.settle, cost)
            except BudgetExceeded as exc:
                # 이미 받은 답변을 실패로 바꾸면 호출이 중복될 수 있다. 예약은 그대로 둔다.
                tracker.log.event(
                    "settlement",
                    "deferred",
                    call_id=step.call_id,
                    attempt=attempt_number,
                    error_code=str(exc),
                )
