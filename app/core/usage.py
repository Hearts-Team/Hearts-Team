"""한 실행에 속한 모델 전송 시도와 응답 사용량만 집계한다."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass

from app.contracts.agent_event import BedrockTiming, BedrockUsage, ModelUsage

from .bedrock_limiter import RequestTiming, is_throttled
from .config import OPENAI_MODEL_ID

# 표준 추론의 토큰당 나노달러 (입력, 출력). 출처와 기준일은 docs/interfaces.md.
_PRICES = {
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

    def cost(self) -> int | None:
        rates = _PRICES.get((self.region, self.model_id))
        if self.missing or self.cached or not rates:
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
            estimated_cost_usd=None if cost is None else cost / 1_000_000_000,
        )


class UsageTracker:
    def __init__(self, saved: dict | None = None):
        # 시간 집계 도입 전의 실행을 복원할 때는 일부 단계만 합산하지 않는다.
        self.timing = RequestTiming() if saved is None else None
        if saved and saved.get("timing") is not None:
            self.timing = RequestTiming(**saved["timing"])
        saved = saved or {}
        self.agent_calls = saved.get("agent_calls", 0)
        self.browser_calls = saved.get("browser_calls", 0)
        self.retries = saved.get("retries", 0)
        self.models = {
            (row["region"], row["model_id"]): _Model(**row) for row in saved.get("models", [])
        }

    def snapshot(self) -> dict:
        return {
            "agent_calls": self.agent_calls,
            "browser_calls": self.browser_calls,
            "retries": self.retries,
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
        costs = [row.cost() for row in rows]
        return BedrockUsage(
            agent_calls=self.agent_calls,
            browser_calls=self.browser_calls,
            retries=self.retries,
            total_requests=sum(row.requests for row in rows),
            input_tokens=None if missing else sum(row.inputs for row in rows),
            output_tokens=None if missing else sum(row.outputs for row in rows),
            estimated_cost_usd=None if None in costs else sum(costs) / 1_000_000_000,
            models=tuple(row.summary() for row in rows),
        )


@dataclass
class _Step:
    browser: bool
    sent: bool = False


active_usage: ContextVar[UsageTracker | None] = ContextVar("active_usage", default=None)
_step: ContextVar[_Step | None] = ContextVar("model_step", default=None)


def current_timing() -> RequestTiming | None:
    tracker = active_usage.get()
    return tracker.timing if tracker is not None and _step.get() is not None else None


@contextmanager
def model_step(*, browser: bool = False):
    """같은 판단 단계의 두 번째 전송부터 재시도다. 병렬 브라우저 판단은 각각 새 단계다."""
    token = _step.set(_Step(browser))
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
def track_request(region: str, model_id: str):
    """제한기를 통과한 뒤에만 호출한다. 스트림은 마지막 사용량을 한 번만 반영한다."""
    tracker, step = active_usage.get(), _step.get()
    response = _Response()
    if tracker is None or step is None:
        yield response
        return
    if step.sent:
        tracker.retries += 1
    elif step.browser:
        tracker.browser_calls += 1
    else:
        tracker.agent_calls += 1
    step.sent = True
    model = tracker.models.setdefault((region, model_id), _Model(region, model_id))
    model.requests += 1
    model.missing += 1
    try:
        yield response
    except Exception as exc:
        # 출력 전 거절만 사용량 없이 확정한다. 일부 출력 후 실패한 스트림은 미확인이다.
        if not response.received and is_throttled(exc):
            model.missing -= 1
        raise
    finally:
        model.record(response.usage)
