"""모델 호출의 비용 한도와 정산. 인증된 호출자가 예산을 적용할 대상을 지정한다."""

import asyncio
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID, uuid5

from app.contracts.agent_event import BudgetAlert

from .budget import (
    NANO,
    BudgetExceeded,
    DailyBudget,
    DailyLimit,
    Reservation,
    VerifiedCharge,
    read_daily_budgets,
    reconcile_charge,
)
from .key_usage import KeyUsage, usage_id


def _amount(name: str, value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,8}(\.[0-9]{1,9})?", value):
        raise ValueError(f"{name}에는 0 이상 USD 금액을 소수점 9자리까지 지정하세요.")
    return int(Decimal(value) * NANO)


def _limit(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    return _amount(name, value) if value else None


def _key_overrides() -> dict[UUID, int]:
    name = "HEARTS_LLM_KEY_DAILY_OVERRIDES"
    raw = os.getenv(name, "").strip()
    if not raw:
        return {}

    def parse(pairs):
        result = {}
        for key, value in pairs:
            subject = usage_id(UUID(key))
            if subject in result:
                raise ValueError
            result[subject] = _amount(name, value)
        return result

    try:
        limits = json.loads(raw, object_pairs_hook=parse, parse_int=str, parse_float=str)
        if not isinstance(limits, dict):
            raise ValueError
        return limits
    except ValueError:
        raise ValueError(
            f"{name}에는 중복 없이 키 발급 UUID와 USD 금액을 JSON 객체로 지정하세요."
        ) from None


@dataclass(frozen=True)
class QuotaSettings:
    path: Path
    run: int | None
    daily: int | None
    background: int | None
    key_daily: int | None = None
    overrides: dict[UUID, int] = field(default_factory=dict, repr=False)

    def for_key(self, subject: UUID) -> int | None:
        return self.overrides.get(subject, self.key_daily)

    @classmethod
    def load(cls, *, require_path: bool = False) -> "QuotaSettings | None":
        run = _limit("HEARTS_LLM_RUN_USD")
        daily = _limit("HEARTS_LLM_DAILY_USD")
        background = _limit("HEARTS_LLM_BACKGROUND_USD")
        key_daily = _limit("HEARTS_LLM_KEY_DAILY_USD")
        overrides = _key_overrides()
        if (
            not require_path
            and all(v is None for v in (run, daily, background, key_daily))
            and not overrides
        ):
            return None
        if daily is not None:
            # 대화용 잔액을 보장한다. 일 한도만 설정했다면 별도 배정 전까지 메일을 보류한다.
            background = background or 0
            if background and background >= daily:
                raise ValueError("백그라운드 한도는 일 한도보다 작아야 합니다.")
        path = Path(os.getenv("HEARTS_LLM_BUDGET_PATH", ""))
        if not path.is_absolute():
            raise ValueError("HEARTS_LLM_BUDGET_PATH에 영속 저장소의 절대 경로를 지정하세요.")
        return cls(path, run, daily, background, key_daily, overrides)


@dataclass(frozen=True)
class QuotaSubject:
    """인증 계층에서 정한 개인 한도 대상. None은 개인 한도가 없는 실행이다."""

    kind: Literal["key", "user"]
    id: UUID = field(repr=False)

    def __post_init__(self):
        if self.kind not in ("key", "user") or not isinstance(self.id, UUID):
            raise ValueError("예산 대상의 종류와 UUID를 확인하세요.")

    @classmethod
    def key(cls, usage_key_id: UUID) -> "QuotaSubject":
        """발급 ID에서 usage_id로 만든 기존 집계 가명."""
        return cls("key", usage_key_id)

    @classmethod
    def user(cls, user_id: UUID) -> "QuotaSubject":
        """접속 경로에 상관없이 유지되는 인증 계정 ID."""
        return cls("user", user_id)


# None은 기존 서버 합계다. 백그라운드는 개인 식별자가 없는 서버 예산의 일부다.
BudgetTarget = QuotaSubject | None | Literal["background"]


class PlanProvider(Protocol):
    def daily_limit_nano(self, user_id: UUID) -> int:
        """현재 요금제의 일 한도를 정수 나노달러로 반환한다. 조회 실패 시 예외를 낸다."""
        ...

    def current_generation(self, user_id: UUID) -> int:
        """SDK 인계용으로 요금제가 바뀔 때마다 증가하는 값을 대기 없이 반환한다."""
        ...


@dataclass(frozen=True)
class QuotaManager:
    """조회·예약은 같은 한도를 사용하고 정산은 예약 시점의 대상과 한도를 따른다."""

    plans: PlanProvider | None = field(default=None, repr=False)
    # 키 DB가 없는 환경에서만 키별로 계산한다. 조회기가 소유자를 찾지 못하면 보류한다.
    person_of: Callable[[UUID], UUID | None] | None = field(default=None, repr=False)
    # 배포별로 인증한 원 시도 증빙의 최신 상태를 제공한다. 현재는 등록한 업체가 없다.
    charge_lookup: Callable[[UUID], VerifiedCharge | None] | None = field(default=None, repr=False)
    # 혼합 실행은 첫 일반 호출부터 같은 원장에 기록한다. 기능별로 새 잔액을 만들지 않는다.
    plan_path: Path | None = field(default=None, repr=False)

    def _settings(self, *, for_user: bool) -> QuotaSettings | None:
        try:
            settings = QuotaSettings.load(require_path=for_user or self.plan_path is not None)
            if self.plan_path is not None and (settings is None or settings.path != self.plan_path):
                raise BudgetExceeded("policy_unavailable")
            return settings
        except ValueError:
            raise BudgetExceeded("policy_unavailable") from None

    def _daily_limit(self, settings: QuotaSettings, subject: BudgetTarget) -> DailyLimit | None:
        if subject is None:
            return DailyLimit("server", settings.daily) if settings.daily is not None else None
        if subject == "background":
            limit = settings.background
            return DailyLimit("background", limit) if limit is not None else None
        if subject.kind == "key":
            limit = settings.for_key(subject.id)
            if limit is None:
                return None
            # 키를 새로 받아도 한도가 새로 생기지 않도록 같은 사람의 키는 한 잔액을 쓴다.
            if person := self._person(subject.id):
                return DailyLimit("user", limit, person)
            return DailyLimit("key", limit, subject.id)

        # 요금제는 한도만 정한다. 같은 요금제의 사용자끼리 잔액을 공유하지 않는다.
        if self.plans is None:
            raise BudgetExceeded("policy_unavailable")
        try:
            limit = self.plans.daily_limit_nano(subject.id)
        except Exception:
            raise BudgetExceeded("policy_unavailable") from None
        if type(limit) is not int or not 0 <= limit <= 2**63 - 1:
            raise BudgetExceeded("policy_unavailable")
        return DailyLimit("user", limit, uuid5(subject.id, "hearts.quota.user.v1"))

    def _person(self, key: UUID) -> UUID | None:
        if self.person_of is None:
            return None
        try:
            person = self.person_of(key)
        except Exception:
            raise BudgetExceeded("policy_unavailable") from None
        if not isinstance(person, UUID):
            raise BudgetExceeded("policy_unavailable")
        return person

    async def queue_owner(self, subject: QuotaSubject) -> QuotaSubject:
        """Use the same verified owner across keys without blocking the event loop."""
        if subject.kind == "key" and self.person_of is not None:
            person = await asyncio.to_thread(self._person, subject.id)
            if person is None:
                raise BudgetExceeded("policy_unavailable")
            return QuotaSubject.user(person)
        return subject

    def daily_budgets(self, subjects: Iterable[BudgetTarget]) -> dict[BudgetTarget, DailyBudget]:
        """동기 조회. 서버 합계(None)와 백그라운드는 관리자만 함께 조회한다."""
        unique = dict.fromkeys(subjects)
        settings = self._settings(
            for_user=any(isinstance(s, QuotaSubject) and s.kind == "user" for s in unique)
        )
        if settings is None:
            return {}
        caps = {s: cap for s in unique if (cap := self._daily_limit(settings, s)) is not None}
        if not caps:
            return {}
        rows = read_daily_budgets(settings.path, caps.values())
        return {subject: rows[cap] for subject, cap in caps.items()}

    def settings_for(self, subject: QuotaSubject | None) -> QuotaSettings | None:
        return self._settings(for_user=subject is not None and subject.kind == "user")

    def _caps(
        self, settings: QuotaSettings, subject: QuotaSubject | None, background: bool
    ) -> list[DailyLimit]:
        # 요금제는 이벤트 루프와 원장 쓰기 잠금 밖에서 조회한다.
        targets: list[BudgetTarget] = [None]
        if subject is not None:
            targets.append(subject)
        if background:
            targets.append("background")
        return [cap for target in targets if (cap := self._daily_limit(settings, target))]

    async def reserve(
        self,
        subject: QuotaSubject | None,
        *,
        run_id: UUID,
        amount: int | Callable[[], int],
        background: bool = False,
    ) -> Reservation | None:
        """준비 단계의 비용만 확보한다. 이 예약으로 바로 송신하지 않는다."""
        return await self._book(self.settings_for(subject), subject, run_id, amount, background)

    async def start(
        self,
        previous: Reservation | None,
        subject: QuotaSubject | None,
        *,
        run_id: UUID,
        amount: Callable[[], int],
        background: bool,
    ) -> tuple[Reservation | None, QuotaSettings | None]:
        """준비 뒤 바뀐 정책·금액·기간을 원 시도에서 한 번만 확정한다."""
        settings = self.settings_for(subject)
        if previous and (settings is None or settings.path != previous.path):
            raise BudgetExceeded("policy_unavailable")
        hold = await self._book(
            settings, subject, run_id, amount, background, previous=previous, starting=True
        )
        return hold, settings

    async def _book(
        self,
        settings: QuotaSettings | None,
        subject: QuotaSubject | None,
        run_id: UUID,
        amount: int | Callable[[], int],
        background: bool,
        *,
        previous: Reservation | None = None,
        starting: bool = False,
    ) -> Reservation | None:
        if settings is None:
            return None

        def book():
            daily = self._caps(settings, subject, background)
            if not daily and settings.run is None and self.plan_path is None:
                if previous:
                    raise BudgetExceeded("policy_unavailable")
                return None
            return Reservation.reserve(
                settings.path,
                run_id,
                amount() if callable(amount) else amount,
                run_limit=settings.run,
                background=background,
                daily=daily,
                previous=previous,
                starting=starting,
            )

        task = asyncio.create_task(asyncio.to_thread(book))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # 스레드는 취소되지 않는다. 두 번째 취소도 이동된 예약의 회수를 끊지 못하게 한다.
            async def refund():
                try:
                    if reservation := await task:
                        await self.settle(reservation, 0)
                except BudgetExceeded:
                    pass

            cleanup = asyncio.create_task(refund())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
            raise

    def plan_generation(self, subject: QuotaSubject | None) -> int | None:
        """실제 계정 전송에는 조회와 변경자가 공유하는 비차단 세대 확인이 필요하다."""
        if subject is None or subject.kind != "user":
            return None
        if self.plans is None:
            raise BudgetExceeded("policy_unavailable")
        try:
            current = self.plans.current_generation(subject.id)
        except Exception:
            raise BudgetExceeded("policy_unavailable") from None
        if type(current) is not int or current < 0:
            raise BudgetExceeded("policy_unavailable")
        return current

    def check_dispatch(
        self,
        hold: Reservation | None,
        subject: QuotaSubject | None,
        background: bool,
    ) -> tuple[Reservation | None, QuotaSettings | None]:
        """SDK의 마지막 전송 검사. 기능 서버에서 별도 원장으로 대체하지 않는다."""
        settings = self.settings_for(subject)
        if settings is None:
            if hold is not None:
                raise BudgetExceeded("policy_unavailable")
            return None, None
        daily = self._caps(settings, subject, background)
        if hold is None:
            if daily or settings.run is not None or self.plan_path is not None:
                raise BudgetExceeded("policy_unavailable")
        else:
            if settings.path != hold.path:
                raise BudgetExceeded("policy_unavailable")
            hold = hold.check_dispatch(settings.run, daily)
        return hold, settings

    async def settle(
        self, reservation: Reservation, actual: int | None, *, usage: KeyUsage | None = None
    ) -> list[BudgetAlert]:
        """금액을 알 수 없으면 예약을 유지하고 확인된 사용량만 집계한다."""
        if actual is not None and (type(actual) is not int or actual < 0):
            raise BudgetExceeded("invalid_estimate")
        return await asyncio.to_thread(reservation.settle, actual, usage)

    async def reconcile(self, attempt_id: UUID) -> bool:
        """기능 서버는 원 시도만 지정한다. 비용과 귀속은 공통 원장 담당이 대조한다."""
        if self.charge_lookup is None:
            return False
        settings = self._settings(for_user=True)
        if settings is None:
            return False
        return await asyncio.to_thread(
            reconcile_charge, settings.path, attempt_id, self.charge_lookup
        )
