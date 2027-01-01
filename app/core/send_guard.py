"""앱에서 시작한 한 시도만 SDK의 HTTP 전송부로 넘긴다."""

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock, get_ident
from typing import TYPE_CHECKING

from . import budget
from .bedrock_limiter import check_before_send, verify_evidence
from .budget import BudgetExceeded, Reservation
from .pricing import PRICES
from .quota import QuotaManager, QuotaSettings, QuotaSubject
from .worker import active_turn

if TYPE_CHECKING:
    from .plan_transport import PlanTransfer


async def check_input() -> None:
    await verify_evidence(before_send=True)
    check_before_send()


class SendGuard:
    """스트림의 첫 전송에만 적용한다. 닫힌 시도의 늦은 SDK 작업은 통과할 수 없다."""

    def __init__(
        self,
        manager: QuotaManager,
        hold: Reservation | None,
        subject: QuotaSubject | None,
        background: bool,
        route: tuple[str, str],
        check_model: Callable[[], None],
        *,
        plan: "PlanTransfer | None" = None,
    ):
        self.manager = manager
        self.hold = hold
        self.subject = subject
        self.background = background
        self.route = route
        self.price = PRICES.get(route)
        self.check_model = check_model
        self.plan = plan
        self.loop_thread = get_ident()
        self.day = hold.day if hold else budget._now().date()
        self.loop = asyncio.get_running_loop()
        self.owner = asyncio.current_task()
        self.lock = Lock()
        self.checking = self.sent = self.closed = False

    def check_snapshot(self, settings: QuotaSettings | None) -> None:
        if self.manager.settings_for(self.subject) != settings:
            raise BudgetExceeded("policy_unavailable")
        self.check_model()
        if PRICES.get(self.route) != self.price:
            raise BudgetExceeded("unknown_price_or_limit")
        if self.day != budget._now().date():
            raise BudgetExceeded("period_changed")
        if self.owner and self.owner.cancelling():
            raise asyncio.CancelledError

    @contextmanager
    def bind(self):
        # SDK 하위 태스크에만 물려준다. 스트림 소비자나 다음 판단에 남기지 않는다.
        token = _guard.set(self)
        try:
            yield
        finally:
            _guard.reset(token)

    def begin(self) -> None:
        with self.lock:
            if self.closed or self.checking:
                raise BudgetExceeded("reservation_mismatch")
            self.checking = True

    def allow(
        self,
        hold: Reservation | None,
        settings: QuotaSettings | None,
        generation: int | None,
        *,
        body: bytes | None = None,
    ) -> None:
        check_before_send()
        if generation != self.manager.plan_generation(self.subject):
            raise BudgetExceeded("policy_unavailable")
        if self.plan is not None:
            if body is None:
                raise BudgetExceeded("invalid_plan_input")
            self.plan.check_body(body)
            self.plan.confirm(hold)
        with self.lock:
            if self.closed:
                raise BudgetExceeded("reservation_mismatch")
            self.check_snapshot(settings)
            self.hold = hold
            self.sent = True
            if self.plan is not None:
                self.plan.sent = True

    def close(self, *, sdk_cancelled: bool) -> bool:
        """HTTP 인계 전 차단을 확인한 경우에만 미사용으로 처리한다."""
        with self.lock:
            self.closed = True
            return (self.checking or sdk_cancelled) and not self.sent


_guard: ContextVar[SendGuard | None] = ContextVar("model_send_guard", default=None)


async def check_openai_send(request) -> None:
    guard = _guard.get()
    if guard is None:
        return
    guard.begin()
    # 입력을 대조하는 동안 요금제나 타 시도의 확정액이 달라질 수 있다.
    await check_input()
    generation = guard.manager.plan_generation(guard.subject)
    if guard.plan is not None:
        settings = guard.manager.settings_for(guard.subject)
        hold = await guard.plan.dispatch(guard.hold, request.content)
    elif guard.hold is None and guard.manager.settings_for(guard.subject) is None:
        guard.allow(None, None, generation)
        return
    else:
        hold, settings = await asyncio.to_thread(
            guard.manager.check_dispatch, guard.hold, guard.subject, guard.background
        )
    # 요금제와 원장을 기다리는 동안 바뀐 입력을 확인한다. 이때 SQLite 잠금을 잡지 않는다.
    await check_input()
    if hold:
        await asyncio.to_thread(hold.confirm_balance)
        if lease := active_turn.get():
            await lease.check()
    guard.allow(hold, settings, generation, body=request.content if guard.plan else None)


def check_bedrock_send(**kwargs) -> None:
    guard = _guard.get()
    if guard is None:
        return
    guard.begin()
    # Converse와 ConverseStream은 SDK 스레드에서 실행한다. 비동기 입력 확인은 원래 이벤트 루프에서만 한다.
    if get_ident() == guard.loop_thread or not guard.loop.is_running():
        raise BudgetExceeded("policy_unavailable")

    def verify():
        # 실행기 고갈이나 루프 종료로 검사가 진행되지 않아도 SDK 스레드를 무한 대기시키지 않는다.
        check = asyncio.run_coroutine_threadsafe(check_input(), guard.loop)
        try:
            check.result(timeout=60)
        except TimeoutError:
            check.cancel()
            raise BudgetExceeded("policy_unavailable") from None

    verify()
    generation = guard.manager.plan_generation(guard.subject)
    hold, settings = guard.manager.check_dispatch(guard.hold, guard.subject, guard.background)
    if hold:
        verify()
        hold.confirm_balance()
    if active_turn.get():
        verify()
    guard.allow(hold, settings, generation)
