"""한 실행에 속한 모델 전송 시도와 응답 사용량만 집계한다."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import date
from functools import cached_property
from time import monotonic
from typing import TYPE_CHECKING, Protocol
from uuid import UUID, uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.utils.aiter import aclosing

from app.contracts.agent_event import (
    BedrockTiming,
    BedrockUsage,
    BudgetAlert,
    ModelUsage,
    RoleUsage,
)

from .bedrock_limiter import (
    BedrockQueueTimeout,
    EvidenceChanged,
    RequestTiming,
    is_throttled,
    shared_limiter,
)
from .budget import NANO, BudgetExceeded, estimate
from .config import MAIL_ROLES, ModelRole, ModelRoutes
from .key_usage import Counts, KeyUsage, UsageLedger, today
from .llm_recovery import needs_charge_evidence
from .logging import RunLog, Stage
from .model_queue import Lane, Work
from .pricing import PRICES, Price
from .quota import QuotaManager, QuotaSubject
from .send_guard import SendGuard, check_input
from .throttling import failure_code

if TYPE_CHECKING:
    from .plan_transport import PlanTransfer


def _count(value) -> bool:
    return type(value) is int and value >= 0


def _cache_counts(usage: dict, model_id: str) -> tuple[int, int] | None:
    # LangChain은 OpenAI와 Converse 모두 읽기·쓰기를 입력 합계에 포함한다.
    details = usage.get("input_token_details") or {}
    if not isinstance(details, dict):
        return None
    reads = details.get("cache_read", 0)
    writes = details.get("cache_creation", 0)
    # Converse의 5분 쓰기 상세가 있으면 LangChain은 cache_creation을 0으로 바꾼다.
    if model_id in ("global.amazon.nova-2-lite-v1:0", "apac.amazon.nova-lite-v1:0") and not writes:
        details = details.copy()
        writes = details.pop("ephemeral_5m_input_tokens", writes)
    if not _count(reads) or not _count(writes) or reads + writes > usage["input_tokens"]:
        return None
    # 별도 단가를 확인하지 않은 서비스 등급·보관 시간 등을 기본 요금으로 합치지 않는다.
    if any(v for k, v in details.items() if k not in ("cache_read", "cache_creation")):
        return None
    return reads, writes


@dataclass
class _Model:
    region: str
    model_id: str
    requests: int = 0
    missing: int = 0
    inputs: int = 0
    outputs: int = 0
    reads: int = 0
    writes: int = 0
    standard_nano: int = 0
    savings_nano: int | None = 0
    # 수량 없이 캐시 유무만 남은 체크포인트나 잘못된 상세 사용량은 추정하지 않는다.
    unknown_cache: bool = False

    @classmethod
    def restore(cls, data: dict):
        data = data.copy()
        if "cached" in data:
            data["unknown_cache"] = data.pop("cached")
        row = cls(**data)
        price = PRICES.get((row.region, row.model_id))
        if "standard_nano" not in data and price:
            # 이전 버전은 호출별 입력 길이를 저장하지 않았다. 기존 일반 단가를 유지한다.
            row.standard_nano = row.inputs * price.input + row.outputs * price.output
        elif not price and not row.standard_nano:
            row.savings_nano = None
        return row

    def record(self, usage: dict | None, price: Price | None) -> None:
        if (
            not usage
            or not _count(usage.get("input_tokens"))
            or not _count(usage.get("output_tokens"))
        ):
            return
        inputs, outputs = usage["input_tokens"], usage["output_tokens"]
        self.inputs += inputs
        self.outputs += outputs
        self.missing -= 1
        if price:
            self.standard_nano += price.standard(inputs, outputs)
        else:
            self.savings_nano = None
        counts = _cache_counts(usage, self.model_id)
        if counts is None:
            self.unknown_cache = True
            return
        reads, writes = counts
        self.reads += reads
        self.writes += writes
        if price and self.savings_nano is not None:
            savings = price.savings(inputs, reads, writes)
            self.savings_nano = None if savings is None else self.savings_nano + savings

    def settle(self, attempt: "_Model") -> None:
        """전송 시작 때 requests와 missing을 올린 행에 끝난 전송 한 건의 증분을 더한다."""
        self.missing += attempt.missing - 1
        self.inputs += attempt.inputs
        self.outputs += attempt.outputs
        self.reads += attempt.reads
        self.writes += attempt.writes
        self.standard_nano += attempt.standard_nano
        self.unknown_cache |= attempt.unknown_cache
        # 한 번이라도 확인하지 못한 차액은 이후 호출로 복구하지 않는다.
        if self.savings_nano is None or attempt.savings_nano is None:
            self.savings_nano = None
        else:
            self.savings_nano += attempt.savings_nano

    def cost(self) -> int | None:
        if self.missing:
            return None
        if self.unknown_cache or self.savings_nano is None:
            return None
        return self.standard_nano - self.savings_nano

    def summary(self) -> ModelUsage:
        return ModelUsage(
            region=self.region,
            model_id=self.model_id,
            requests=self.requests,
            **_totals([self]),
        )


def _totals(rows: list[_Model]) -> dict:
    if any(row.missing for row in rows):
        return dict(input_tokens=None, output_tokens=None, estimated_cost_usd=None)
    result = dict(
        input_tokens=sum(row.inputs for row in rows),
        output_tokens=sum(row.outputs for row in rows),
        estimated_cost_usd=None,
    )
    if not any(row.unknown_cache for row in rows):
        result.update(
            cache_read_tokens=sum(row.reads for row in rows),
            cache_write_tokens=sum(row.writes for row in rows),
        )
    if any(row.savings_nano is None and not row.standard_nano for row in rows):
        return result
    baseline = sum(row.standard_nano for row in rows)
    if any(row.unknown_cache or row.reads or row.writes for row in rows):
        result["standard_cost_usd"] = baseline / NANO
    costs = [row.cost() for row in rows]
    if None not in costs:
        total = sum(costs)
        result.update(estimated_cost_usd=total / NANO, cache_savings_usd=(baseline - total) / NANO)
    return result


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
        quotas: QuotaManager | None = None,
        quota_subject: QuotaSubject | None = None,
    ):
        self.run_id = log.run_id if log else run_id or uuid4()
        self.task_id = log.task_id if log else task_id or self.run_id
        self.log = log or RunLog(self.run_id, self.task_id)
        # 예산 대상과 키별 통계는 독립적이다. Run이 재개할 때마다 다시 연결한다.
        self.quotas = quotas or QuotaManager()
        self.quota_subject = quota_subject
        self.meter: tuple[UsageLedger, UUID] | None = None
        # 동의한 사용자의 원문 저장. 로그와 달리 입력과 답을 받으므로 저장소가 동의를 확인한다.
        self.record: Callable[..., None] | None = None
        self.routes = routes
        # SDK 객체와 초기화 작업은 같은 요청·이벤트 루프 안에서만 공유하고 저장하지 않는다.
        self.clients = {}
        self.client_builds = {}
        self.background = background
        # Server-only hint reattached by Run. No priority field in a client command.
        self.direct_request: bool | None = None
        self.short_candidate = False
        self.default_chat_tools: frozenset[str] = frozenset()
        self._first_answer_open = True
        self.restore_totals(saved)

    @cached_property
    def structured_outputs(self) -> dict:
        """SDK의 응답 형식만 실행 안에서 재사용한다. 입력과 답은 보관하지 않는다."""
        return {}

    def restore_totals(self, saved: dict | None) -> None:
        """진행 시점의 합계만 복원한다. 실행 중인 원장, 한도, 모델 설정은 그대로 둔다."""
        if saved is not None:
            self._first_answer_open = False
        # 시간 집계 도입 전의 실행을 복원할 때는 일부 단계만 합산하지 않는다.
        self.timing = RequestTiming() if saved is None else None
        if saved and saved.get("timing") is not None:
            self.timing = RequestTiming(**saved["timing"])
        saved = saved or {}
        self._alert_day = saved.get("budget_day")
        self._alerts = [BudgetAlert.model_validate(a) for a in saved.get("budget_alerts", [])]
        self.agent_calls = saved.get("agent_calls", 0)
        self.browser_calls = saved.get("browser_calls", 0)
        self.memory_calls = saved.get("memory_calls", 0)
        self.retries = saved.get("retries", 0)
        # 예전 체크포인트의 역할을 추정해서 불완전한 역할 합계를 노출하지 않는다.
        self.roles = {} if not saved or saved.get("roles") is not None else None
        if self.roles is not None:
            for row in saved.get("roles", []):
                self.roles[row["role"], row["region"], row["model_id"]] = _Role.restore(row)
        self.models = {
            (row["region"], row["model_id"]): _Model.restore(row) for row in saved.get("models", [])
        }

    def add_alert(self, alert: BudgetAlert, day: date) -> None:
        if day != today():
            return
        if self._alert_day != day.isoformat():
            self._alerts.clear()
            self._alert_day = day.isoformat()
        if alert not in self._alerts:
            self._alerts.append(alert)

    @property
    def budget_alerts(self) -> tuple[BudgetAlert, ...]:
        # 승인 대기 중 자정이 지나면 전날 경고를 오늘 한도처럼 보여주지 않는다.
        return tuple(self._alerts) if self._alert_day == today().isoformat() else ()

    def snapshot(self) -> dict:
        return {
            "budget_day": self._alert_day,
            "budget_alerts": [a.model_dump() for a in self.budget_alerts],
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
        return BedrockUsage(
            agent_calls=self.agent_calls,
            browser_calls=self.browser_calls,
            memory_calls=self.memory_calls,
            retries=self.retries,
            total_requests=sum(row.requests for row in rows),
            **_totals(rows),
            models=tuple(row.summary() for row in rows),
            roles=tuple(r.summary() for r in self.roles.values())
            if self.roles is not None
            else None,
        )


@dataclass
class _Step:
    role: ModelRole
    answer: str | None = None
    call_id: UUID = field(default_factory=uuid4)
    attempts: int = 0
    stream: AsyncGenerator | None = None
    plan: "PlanTransfer | None" = None


active_usage: ContextVar[UsageTracker | None] = ContextVar("active_usage", default=None)
_step: ContextVar[_Step | None] = ContextVar("model_step", default=None)
_guidance: ContextVar[tuple[str | None, str | None]] = ContextVar("guidance", default=(None, None))


def keep_event(kind: str, **data) -> None:
    """동의한 실행의 부가 정보만 남긴다. 호출 바깥에서는 아무것도 쓰지 않는다."""
    tracker = active_usage.get()
    if tracker and tracker.record:
        tracker.record(kind, parent_call_id=tracker.log.parent_call_id, **data)


@contextmanager
def guided_by(skill: dict[str, str] | None, guide: dict[str, str] | None):
    """이 판단의 입력에 실제로 넣은 업무별 Skill과 플레이북의 ID를 원문 기록에 붙인다."""
    token = _guidance.set((skill and skill["id"], guide and guide["id"]))
    try:
        yield
    finally:
        _guidance.reset(token)


def _tool_names(options: dict) -> list[str]:
    tools = [tool for tool in options.get("tools") or () if isinstance(tool, dict)]
    return [(tool.get("function") or tool).get("name", "") for tool in tools]


@contextmanager
def model_step(
    *,
    role: ModelRole = ModelRole.AGENT,
    browser: bool = False,
    answer: str | None = None,
    plan: "PlanTransfer | None" = None,
):
    """같은 판단 단계의 두 번째 전송부터 재시도다. 병렬 브라우저 판단은 각각 새 단계다."""
    token = _step.set(_Step(ModelRole.BROWSER_PLAN if browser else role, answer, plan=plan))
    try:
        yield
    finally:
        _step.reset(token)


def current_step_attempted() -> bool:
    """현재 판단만 확인한다. SDK 인계 전 차단을 확인한 전송은 제외된다."""
    step = _step.get()
    return step is not None and step.attempts > 0


def register_stream(stream: AsyncGenerator) -> AsyncGenerator:
    # LangChain의 바깥 반복기를 닫아도 안쪽 반복기에 aclose가 전달되지 않는다.
    if step := _step.get():
        step.stream = stream
    return stream


@asynccontextmanager
async def stream_attempt(stream):
    step = _step.get()
    try:
        async with aclosing(stream):
            yield stream
    finally:
        if step and step.stream is not None:
            inner, step.stream = step.stream, None
            await inner.aclose()


@dataclass
class _Response:
    # 이 전송만의 증분이다. track_request가 끝날 때 한 번 계산하고 정산에서도 그대로 쓴다.
    attempt: _Model
    usage: dict | None = None
    unsent: bool = False
    check_model: bool = False
    # 원문을 남기는 실행에서만 답을 모은다.
    replies: list | None = None

    def observe(self, message) -> None:
        if self.replies is not None:
            self.replies.append(message)
        # 혼합 계획은 원 시도에 귀속되는 모델이 확인돼야 그 단가로 정산할 수 있다.
        if (
            self.check_model
            and getattr(message, "response_metadata", {}).get("model") != self.attempt.model_id
        ):
            self.usage = None
            return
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
    response = _Response(
        _Model(region, model_id, missing=1),
        check_model=step.plan is not None,
        replies=[] if tracker.record else None,
    )
    price = PRICES.get((region, model_id))
    if step.attempts:
        counter = "retries"
    elif step.role == ModelRole.BROWSER_PLAN:
        counter = "browser_calls"
    elif step.role in (ModelRole.MEMORY_SELECT, ModelRole.MEMORY_EXTRACT):
        counter = "memory_calls"
    else:
        counter = "agent_calls"
    setattr(tracker, counter, getattr(tracker, counter) + 1)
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
        # 429와 결제 한도 오류에는 최종 청구 근거가 없다. 앞선 조각의 임시 사용량도 확정하지 않는다.
        if needs_charge_evidence(exc):
            response.usage = None
        raise
    finally:
        if response.unsent:
            # SDK가 인계 전에 차단한 요청은 전송·재시도·사용량 통계에 남기지 않는다.
            step.attempts -= 1
            setattr(tracker, counter, getattr(tracker, counter) - 1)
            for row in rows:
                row.requests -= 1
                row.missing -= 1
            if not rows[0].requests:
                del tracker.models[region, model_id]
            if tracker.roles is not None:
                role.retries -= int(counter == "retries")
                if not role.requests:
                    del tracker.roles[step.role, region, model_id]
        else:
            response.attempt.record(response.usage, price)
            for row in rows:
                row.settle(response.attempt)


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
    with using(tracker), tracker.log.phase(stage):
        yield tracker


def _output_limit(model, options):
    return options.get(
        "max_tokens", options.get("max_completion_tokens", getattr(model, "max_tokens", None))
    )


def _estimated_cost(model, messages, options) -> int:
    rates = PRICES.get((model.region_name, model.model_id))
    maximum = _output_limit(model, options)
    if not rates or type(maximum) is not int or maximum <= 0:
        raise BudgetExceeded("unknown_price_or_limit")
    return estimate(messages, options, maximum, rates)


def _only_default_tools(tracker: UsageTracker, options: dict) -> bool:
    if options.get("tool_choice") not in (None, "auto") or options.get("toolConfig"):
        return False
    tools = options.get("tools")
    if not tools:
        return True
    if not isinstance(tools, (list, tuple)) or len(tools) != len(tracker.default_chat_tools):
        return False
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            return False
        definition = tool.get("function", tool)
        if not isinstance(definition, dict) or not isinstance(definition.get("name"), str):
            return False
        names.add(definition["name"])
    return names == tracker.default_chat_tools


def _work(tracker: UsageTracker, step: _Step, messages, maximum, options) -> Work:
    """Classify the original work, not the feature executing a nested call."""
    subject = tracker.quota_subject
    if (
        tracker.background
        or tracker.direct_request is False
        or tracker.direct_request is None
        and (step.role in MAIL_ROLES or step.role == ModelRole.PROPOSE)
    ):
        return Work(Lane.BACKGROUND, subject)
    # Only the first registered short-answer position can compete for priority.
    # A new call, cancellation or re-preparation cannot reset this opportunity.
    if (
        tracker.direct_request is True
        and tracker._first_answer_open
        and tracker.log.parent_call_id == tracker.log.call_id("model", 1)
        and step.role in (ModelRole.AGENT, ModelRole.CHAT)
    ):
        tracker._first_answer_open = False
        if (
            tracker.short_candidate
            and subject is not None
            and step.role == ModelRole.CHAT
            and not step.attempts
            and not step.answer
            and not tracker.agent_calls
            and _only_default_tools(tracker, options)
            and not options.get("response_format")
            and type(maximum) is int
            and 0 < maximum <= 1024
            and len(messages) == 2
            and isinstance(messages[0], SystemMessage)
            and isinstance(messages[0].content, str)
            and len(messages[0].content) <= 4096
            and isinstance(messages[1], HumanMessage)
            and isinstance(messages[1].content, str)
            and 0 < len(messages[1].content) <= 256
        ):
            return Work(Lane.SHORT, subject)
    return Work(Lane.DIRECT, subject)


class _Wait(Protocol):
    async def __call__[T](self, call: Awaitable[T], *, stream=None, closing: bool = False) -> T: ...


@asynccontextmanager
async def transmission(
    model, messages, options, *, guarded_sdk: bool = False
) -> AsyncGenerator[tuple[_Wait, _Response], None]:
    """실제 SDK 전송에만 한 번 적용한다. 스트림 종료·예외·취소에서도 정산한다."""

    tracker = active_usage.get() or UsageTracker()
    step = _step.get() or _Step(ModelRole.AGENT)
    region, model_id = model.region_name, model.model_id
    plan = step.plan
    if plan is not None:
        plan.claim(tracker, step.role, region, model_id, guarded_sdk)
    reservation = response = None
    attempt_number = 0
    timing = RequestTiming()
    status = "interrupted"
    error_code = None
    started = monotonic()
    try:
        manager, subject, run_id = tracker.quotas, tracker.quota_subject, tracker.run_id
        work = _work(tracker, step, messages, _output_limit(model, options), options)
        async with shared_limiter().request(
            model_id,
            timing=timing,
            cancellable=region == "openai",
            work=work,
            identify=(lambda: manager.queue_owner(subject)) if subject is not None else None,
        ) as wait:
            background = tracker.background or step.role in MAIL_ROLES

            def amount():
                return _estimated_cost(model, messages, options)

            if plan is None:
                reservation = await manager.reserve(
                    subject,
                    run_id=run_id,
                    background=background,
                    amount=amount,
                )
            else:
                await check_input()
                reservation = await plan.prepare(messages)
            await check_input()
            price = PRICES.get((region, model_id))
            maximum = _output_limit(model, options)

            def check_model():
                if (model.region_name, model.model_id) != (
                    region,
                    model_id,
                ) or maximum != _output_limit(model, options):
                    raise BudgetExceeded("unknown_price_or_limit")

            if plan is None:
                reservation, settings = await manager.start(
                    reservation,
                    subject,
                    run_id=run_id,
                    background=background,
                    amount=amount,
                )
            else:
                reservation = await plan.start(reservation, maximum)
                # 실제 도구 정의와 옵션까지 합친 상한이 원 시도의 예약을 넘으면 인계하지 않는다.
                if amount() > reservation.amount:
                    raise BudgetExceeded("invalid_estimate")
                settings = manager.settings_for(subject)
            guard = SendGuard(
                manager,
                reservation,
                subject,
                background,
                (region, model_id),
                check_model,
                plan=plan,
            )
            if guard.price != price:
                raise BudgetExceeded("unknown_price_or_limit")
            if reservation:
                await check_input()
            guard.check_snapshot(settings)

            async def guarded_wait(call, *, stream=None, closing=False):
                with guard.bind():
                    return await wait(call, stream=stream, closing=closing)

            with track_request(region, model_id, step=step, tracker=tracker) as response:
                sent_on = guard.day
                attempt_number = step.attempts
                sdk_cancelled = False
                try:
                    yield guarded_wait, response
                except asyncio.CancelledError:
                    # 두 SDK는 닫힌 훅을 지나서 전송할 수 없다. 직접 호출의 접수 여부는 추측하지 않는다.
                    sdk_cancelled = guarded_sdk
                    raise
                finally:
                    if guard.close(sdk_cancelled=sdk_cancelled) or (plan and not guard.sent):
                        response.unsent = True
                        attempt_number = 0
                    reservation = guard.hold
            status = "completed"
    except BudgetExceeded as exc:
        status = "deferred"
        error_code = str(exc)
        if exc.alert:
            tracker.add_alert(exc.alert, exc.day or today())
        raise
    except BedrockQueueTimeout:
        status = "queue_timeout"
        error_code = "QUEUE_TIMEOUT"
        raise
    except EvidenceChanged:
        # 보내기 전에 그만두었다. Gateway가 남은 근거로 새 요청을 만든다.
        status = "cancelled"
        raise
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as exc:
        status = "throttled" if is_throttled(exc) else "failed"
        error_code = failure_code(exc)
        raise
    finally:
        if tracker.timing is not None:
            tracker.timing.observed |= timing.observed
            tracker.timing.shared_wait += timing.shared_wait
            tracker.timing.retry_wait += timing.retry_wait
            tracker.timing.queue_wait += timing.queue_wait
            tracker.timing.sdk_response += timing.sdk_response
        attempt = response.attempt if response else _Model(region, model_id, missing=1)
        # SDK 진입 전이거나 HTTP 인계 전에 시작권을 닫은 경우에만 미사용분을 돌려준다.
        cost = 0 if reservation is not None and not attempt_number else attempt.cost()
        tracker.log.event(
            "llm",
            status,
            call_id=step.call_id,
            attempt=attempt_number,
            role=step.role,
            answer=step.answer,
            model_id=model_id,
            error_code=error_code,
            input_tokens=None if attempt.missing else attempt.inputs,
            output_tokens=None if attempt.missing else attempt.outputs,
            cost_nano_usd=cost,
            wait_ms=round(1000 * (timing.shared_wait + timing.queue_wait + timing.retry_wait), 3),
            sdk_ms=round(1000 * timing.sdk_response, 3),
            duration_ms=round(1000 * (monotonic() - started), 3),
        )
        if tracker.record:
            skill, guide = _guidance.get()
            tracker.record(
                "model",
                role=step.role.value,
                skill=skill,
                guide=guide,
                call_id=str(step.call_id),
                parent_call_id=tracker.log.parent_call_id,
                attempt=attempt_number,
                model=model_id,
                status=status,
                error_code=error_code,
                duration_ms=round(1000 * (monotonic() - started)),
                answer=step.answer,
                tools=_tool_names(options),
                messages=messages,
                reply=response.replies if response else [],
            )
        usage = None
        if attempt_number and tracker.meter is not None:
            ledger, key = tracker.meter
            # 누적 실행 요약을 다시 더하지 않는다. 재개·결과 재조회와 무관하게 전송당 한 번.
            delta = Counts(
                requests=1,
                retries=int(attempt_number > 1),
                inputs=attempt.inputs,
                outputs=attempt.outputs,
                reads=attempt.reads,
                writes=attempt.writes,
                cost_nano=cost or 0,
                savings_nano=attempt.savings_nano or 0,
                missing=attempt.missing,
                unknown_cache=int(attempt.unknown_cache),
                unpriced=int(cost is None),
            )
            usage = KeyUsage(key, region, model_id, delta)
        try:
            if plan is not None and not attempt_number:
                # 직접 확보한 건만 회수한다. 중복 인계 패자는 원 예약을 정산하지 않는다.
                await plan.release_unsent()
            elif reservation is not None:
                # 예약이 있으면 같은 트랜잭션에서만 집계한다. 커밋 결과가 불명확해도 재기록하지 않는다.
                alerts = await manager.settle(reservation, cost, usage=usage)
                for alert in alerts:
                    tracker.add_alert(alert, reservation.day)
                    tracker.log.event(
                        "budget",
                        alert.status,
                        call_id=step.call_id,
                        error_code="daily" if alert.scope == "server" else f"{alert.scope}_daily",
                    )
                if usage is not None and ledger.needs_cleanup():
                    await asyncio.to_thread(ledger.cleanup)
            elif usage is not None:
                await asyncio.to_thread(ledger.record, key, sent_on, region, model_id, delta)
        except BudgetExceeded as exc:
            # 이미 받은 답변을 실패로 바꾸면 호출이 중복될 수 있다. 예약은 그대로 둔다.
            tracker.log.event(
                "settlement",
                "deferred",
                call_id=step.call_id,
                attempt=attempt_number,
                error_code=str(exc),
            )
        except (OSError, sqlite3.Error, OverflowError):
            # 예약 호출은 여기까지 오기 전에 정산과 집계를 함께 커밋했다.
            tracker.log.event(
                "cleanup" if reservation is not None else "settlement",
                "failed",
                call_id=step.call_id,
                attempt=attempt_number,
                error_code="CLEANUP_FAILED" if reservation is not None else "ledger_unavailable",
            )
