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

from .budget import NANO, BudgetExceeded, DailyBudget, DailyLimit, Reservation, read_daily_budgets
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


@dataclass(frozen=True)
class QuotaManager:
    """조회·예약은 같은 한도를 사용하고 정산은 예약 시점의 대상과 한도를 따른다."""

    plans: PlanProvider | None = field(default=None, repr=False)
    # 키의 집계 가명을 주인의 가명으로 바꾼다. 없으면 키마다 따로 계산한다.
    person_of: Callable[[UUID], UUID | None] | None = field(default=None, repr=False)

    def _settings(self, *, for_user: bool) -> QuotaSettings | None:
        try:
            return QuotaSettings.load(require_path=for_user)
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
            return self.person_of(key)
        except Exception:
            raise BudgetExceeded("policy_unavailable") from None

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

    async def reserve(
        self,
        subject: QuotaSubject | None,
        *,
        run_id: UUID,
        amount: int | Callable[[], int],
        background: bool = False,
    ) -> Reservation | None:
        """적용할 한도가 있을 때만 예상 비용을 계산하고 모든 범위에서 동시에 예약한다."""
        settings = self._settings(for_user=subject is not None and subject.kind == "user")
        if settings is None:
            return None

        def book():
            # 요금제 DB를 조회하는 동안 이벤트 루프나 원장 쓰기 잠금을 점유하지 않는다.
            daily = []
            server = self._daily_limit(settings, None)
            if server is not None:
                daily.append(server)
            if subject is not None and (personal := self._daily_limit(settings, subject)):
                daily.append(personal)
            if background and (cap := self._daily_limit(settings, "background")):
                daily.append(cap)
            if not daily and settings.run is None:
                return None
            return Reservation.reserve(
                settings.path,
                run_id,
                amount() if callable(amount) else amount,
                run_limit=settings.run,
                background=background,
                daily=daily,
            )

        task = asyncio.create_task(asyncio.to_thread(book))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # 예약 도중 취소되면 전송한 것이 없으므로 예약만 해제한다.
            try:
                if reservation := await task:
                    await self.settle(reservation, 0)
            except BudgetExceeded:
                pass
            raise

    async def settle(
        self, reservation: Reservation, actual: int | None, *, usage: KeyUsage | None = None
    ) -> list[BudgetAlert]:
        """금액을 알 수 없으면 예약을 유지하고 확인된 사용량만 집계한다."""
        if actual is None and usage is None:
            return []
        if actual is not None and (type(actual) is not int or actual < 0):
            raise BudgetExceeded("invalid_estimate")
        return await asyncio.to_thread(reservation.settle, actual, usage)
