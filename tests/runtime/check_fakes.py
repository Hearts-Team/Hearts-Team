"""제안 확인용 가상 원본과 시계. 승인 화면과 실행 결과는 입력으로 쓰지 않는다."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock
from uuid import uuid4

from app.contracts import CalendarEvent, Scope, Task, TimeWindow
from app.contracts.booking import (
    AccountChoice,
    ApprovedCall,
    CallSupport,
    DisclosurePermission,
    TargetCandidate,
    TargetRefs,
)
from app.contracts.proactivity import ProposalEvidence
from mocks.integration import FakeBookingResources
from mocks.interaction import FakeBookingPhone
from mocks.proactivity import FakeProposalSupport

EXAMPLES = Path(__file__).parents[2] / "examples" / "notifications" / "booking"


class Pause:
    """저장 전, 커밋 직후 또는 응답 직전에 await pause()로 멈춘다."""

    def __init__(self):
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self):
        self.reached.set()
        await self.release.wait()

    async def __aenter__(self):
        await self.reached.wait()

    async def __aexit__(self, *exc):
        self.release.set()


def _shift(value, delta: timedelta):
    if isinstance(value, dict):
        return {key: _shift(item, delta) for key, item in value.items()}
    if isinstance(value, list):
        return [_shift(item, delta) for item in value]
    if isinstance(value, str) and value[4:5] == "-" and value[10:11] == "T":
        return (datetime.fromisoformat(value) + delta).isoformat()
    return value


def _window(day: str, start: int, end: int, delta: timedelta) -> TimeWindow:
    midnight = datetime.fromisoformat(f"{day}T00:00:00+09:00") + delta
    return TimeWindow(start=midnight + timedelta(hours=start), end=midnight + timedelta(hours=end))


class CheckExample:
    def __init__(
        self,
        name: Literal["dental", "checkup"] = "dental",
        *,
        anchor: datetime | None = None,
        scope: Scope | None = None,
    ):
        raw = json.loads((EXAMPLES / f"{name}-evidence.json").read_text(encoding="utf-8"))
        delta = timedelta()
        if anchor is not None:
            origin = raw["proposal_evidence"]["source"]["occurred_at"]
            delta = anchor - datetime.fromisoformat(origin)
            raw = _shift(raw, delta)
        self.raw = raw
        self.scope = scope or Scope(user_id=uuid4(), assistant_id=uuid4())
        self.task = Task(
            task_id=uuid4(), scope=self.scope, source="proactive", goal="예약 가능 여부를 확인해 줘"
        )
        self.run_id = uuid4()
        self.basis = ProposalEvidence.model_validate(raw["proposal_evidence"])
        source = self.basis.source
        assert source is not None
        self.clock = source.occurred_at
        self.proposals = FakeProposalSupport(now=self.now)
        self.proposals.add(self.scope, self.basis)

        # 시간과 마감은 전화 대역에 등록할 예상 요청과 독립적으로 준비한다.
        self.dial_before = self.clock + timedelta(minutes=31)
        if name == "dental":
            self.account = AccountChoice.model_validate(raw["account"])
            self.target = TargetCandidate.model_validate(raw["candidate"])
            self.windows = (
                _window("2030-04-11", 13, 17, delta),
                _window("2030-04-12", 9, 12, delta),
            )
            self.calendar_before = self.clock + timedelta(minutes=40)
        else:
            self.account = AccountChoice(account_id=uuid4(), label="가상 일정", writable_fields=())
            self.target = TargetCandidate(
                refs=TargetRefs(
                    branch_ref="branch-2", contact_ref="exam-contact-v1", service_ref="checkup-1"
                ),
                destination="가상검진센터 02-000-0000",
                relation="first",
                writable_fields=(),
            )
            self.windows = (_window("2030-12-31", 9, 12, delta),)
            self.calendar_before = None

        self.resources = FakeBookingResources(
            self.scope,
            accounts=[self.account],
            targets={source.resource_id: (self.target,)},
            now=self.now,
            valid_until=self.basis.reference_until,
        )
        if conflict := self.basis.conflict:
            assert self.target.event is not None
            self.resources.events[conflict.account_id, conflict.event_id] = CalendarEvent(
                event_id=conflict.event_id,
                revision=conflict.revision,
                title="가상 팀 회의",
                window=self.target.event.window,
            )

        self.permissions = tuple(
            DisclosurePermission(owner=self.scope, **p) for p in raw["permissions"]
        )
        # 조회 한도에 넣을 참조와 나중에 회수될 수 있는 현재 권한을 분리한다.
        self.disclosures = tuple(p.disclosure for p in self.permissions)
        self.phone = FakeBookingPhone(
            self.scope, now=self.now, authorize=AsyncMock(return_value=False)
        )
        self.confirm = ApprovedCall.model_validate(raw["approved_call"])
        self.phone.register(self.confirm, CallSupport.model_validate(raw["support"]))
        self.inquiry = None
        if "inquiry_call" in raw:
            self.inquiry = ApprovedCall.model_validate(raw["inquiry_call"])
            self.phone.register(self.inquiry, CallSupport.model_validate(raw["inquiry_support"]))

        self._blocked = []
        for provider, methods in (
            (self.phone, ("invoke", "recover", "can_confirm")),
            (self.resources, ("resolve_contact", "update_guarded", "verify")),
        ):
            for method in methods:
                spy = AsyncMock(name=method, side_effect=AssertionError(f"확인 중 {method} 호출"))
                setattr(provider, method, spy)
                self._blocked.append(spy)

    def now(self) -> datetime:
        return self.clock

    def assert_read_only(self):
        for spy in self._blocked:
            spy.assert_not_called()
        assert self.phone.dial_count == self.resources.update_calls == 0
