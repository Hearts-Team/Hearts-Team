"""외부 서비스 연동, 원본 재조회와 결과 검증에 사용할 테스트 대역."""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from pydantic import JsonValue

from app.contracts import (
    Action,
    CalendarEvent,
    CalendarSnapshot,
    Scope,
    TimeWindow,
    ToolOutcome,
    ToolResult,
    Verdict,
    Verification,
)
from app.contracts.booking import (
    AccountChoice,
    CalendarDispatch,
    DialDestination,
    TargetCandidate,
    TargetInspection,
    TargetQuery,
)
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import BlockReason, RecheckPolicy, ResourceReadError, same_action
from app.integration.verification import verify


class FakeCalendar:
    """메모리 안의 일정표. 실제 계정과 네트워크를 쓰지 않는다.

    실제 캘린더처럼 같은 변경 요청을 두 번 받으면 두 번 적용한다.
    중복 실행을 막는 책임은 호출하는 쪽에 있다.
    """

    def __init__(self, events: dict[str, dict[str, JsonValue]]):
        self._events = {event_id: dict(fields) for event_id, fields in events.items()}
        self._revisions = {event_id: 1 for event_id in events}
        self.update_calls = 0
        self.offline = False
        self._lose_next: str | None = None

    def revision(self, event_id: str) -> str:
        return f"r{self._revisions[event_id]}"

    def get(self, event_id: str) -> dict[str, JsonValue]:
        """원본 일정을 읽는다. 없는 일정은 KeyError, 연결 끊김은 ConnectionError."""
        if self.offline:
            raise ConnectionError("캘린더에 연결할 수 없음")
        return deepcopy(self._events[event_id]) | {"revision": self.revision(event_id)}

    def lose_next_response(self, *, applied: bool) -> None:
        """다음 변경 요청의 응답을 잃는다. applied면 변경은 실제로 적용된다."""
        self._lose_next = "after" if applied else "before"

    def edit(self, event_id: str, **changes: JsonValue) -> None:
        """사용자가 다른 기기에서 일정을 직접 바꾼 상황을 재현한다."""
        self._events[event_id] |= changes
        self._revisions[event_id] += 1

    def update(self, action: Action) -> ToolResult:
        """action.arguments의 event_id 일정에 changes를 적용한다."""
        self.update_calls += 1
        lose, self._lose_next = self._lose_next, None
        lost = ToolResult(
            operation_id=action.operation_id, outcome=ToolOutcome.UNKNOWN, error="응답 유실"
        )
        if lose == "before":
            return lost

        event_id = str(action.arguments["event_id"])
        changes = action.arguments["changes"]
        assert isinstance(changes, dict)
        self.edit(event_id, **changes)
        if lose == "after":
            return lost
        return ToolResult(
            operation_id=action.operation_id,
            outcome=ToolOutcome.SUCCEEDED,
            data=self.get(event_id),
        )


class FakeCalendarIntegration:
    """계정 확인과 버전 조건부 변경을 흉내 낸다. 실제 서비스는 원격 쓰기 자체에 조건을 건다."""

    def __init__(self, scope: Scope, calendar: FakeCalendar):
        self.scope = scope
        self.calendar = calendar
        self.can_write = True

    async def update(self, action: Action) -> ToolResult:
        event_id = str(action.arguments["event_id"])
        if (
            not self.can_write
            or self.scope.account_id is None
            or self.scope != action.scope
            or action.expected_revision != self.calendar.revision(event_id)
        ):
            return ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.FAILED)
        return self.calendar.update(action)

    async def verify(self, action: Action) -> Verification:
        if self.scope.account_id is None or self.scope != action.scope:
            raise PermissionError("일정을 조회할 수 없습니다.")
        return verify(self.calendar.get, action)


@dataclass
class _CalendarChange:
    """전송 응답을 잃어도 최초 요청과 그때의 조회 한도를 유지한다."""

    action: Action
    target_ref: str
    policy: RecheckPolicy
    attempts: int = 0
    last_read: datetime | None = None

    def start_read(self, now: datetime) -> None:
        if (
            now >= self.policy.available_until
            or self.attempts >= self.policy.max_attempts
            or (
                self.last_read is not None
                and (now - self.last_read).total_seconds() < self.policy.min_interval_seconds
            )
        ):
            raise ResourceReadError("unavailable")
        self.attempts += 1
        self.last_read = now


class FakeBookingResources:
    """한 소유자의 가상 원본. 대상 조회, 일정 목록, 변경과 대조에 같은 events를 쓴다.

    targets는 원인 resource_id별 후보이며 None은 근거 부족이다. 승인된 전화에 한해
    calls[P]에 (scope, 가상 수신처)를 넣는다. 실행권 선점·재전송 방지는 호출자가 맡는다.
    """

    def __init__(
        self,
        scope: Scope,
        *,
        accounts: list[AccountChoice],
        targets: dict[str, tuple[TargetCandidate, ...] | None],
        now: Callable[[], datetime],
        valid_until: datetime,
    ):
        self.scope = scope
        self.accounts = {a.account_id: a for a in accounts}
        self.targets = targets
        self.now = now
        self.valid_until = valid_until
        self.synced_at = now()
        self.events: dict[tuple[UUID, str], CalendarEvent] = {
            (c.refs.account_id, c.event.event_id): c.event
            for group in targets.values()
            for c in group or ()
            if c.event and c.refs.account_id
        }
        self.calls: dict[UUID, tuple[Scope, DialDestination]] = {}
        self._changes: dict[UUID, _CalendarChange] = {}
        # 전송 기록과 달리 원본의 비공개 작업 표식은 쓰기에 성공한 버전에만 남는다.
        self._event_markers: dict[tuple[UUID, str, str], UUID] = {}
        self.revoked: set[UUID] = set()
        self.offline = False
        self.incomplete = False
        self.before_send: Callable[[], Awaitable[None]] | None = None
        self.lose_response = False
        self.update_calls = 0
        self.verify_calls = 0

    def _check_access(self, scope: Scope) -> None:
        if (
            scope.user_id != self.scope.user_id
            or scope.assistant_id != self.scope.assistant_id
            or self.scope.account_id not in (None, scope.account_id)
        ):
            raise ResourceReadError("not_found")
        if scope.account_id in self.revoked:
            raise ResourceReadError("revoked")
        if scope.account_id is not None and scope.account_id not in self.accounts:
            raise ResourceReadError("not_found")

    def _check(self, scope: Scope) -> None:
        self._check_access(scope)
        if self.offline:
            raise ResourceReadError("unavailable")

    async def list_accounts(self, scope: Scope) -> list[AccountChoice]:
        self._check(scope)
        return [
            a
            for key, a in self.accounts.items()
            if key not in self.revoked and scope.account_id in (None, key)
        ]

    async def list_events(self, scope: Scope, period: TimeWindow) -> CalendarSnapshot:
        self._check(scope)
        if scope.account_id is None or self.incomplete:
            raise ResourceReadError("incomplete")
        return CalendarSnapshot(
            account_id=scope.account_id,
            synced_at=self.synced_at,
            period=period,
            events=tuple(
                event
                for (account, _), event in self.events.items()
                if account == scope.account_id
                and event.window.start < period.end
                and period.start < event.window.end
            ),
        )

    async def inspect_target(self, scope: Scope, query: TargetQuery) -> TargetInspection:
        self._check(scope)
        checked_at = self.now()
        if checked_at >= self.valid_until:
            raise ResourceReadError("unavailable")
        previous = query.previous
        if previous and previous.account_id not in (None, scope.account_id):
            raise ResourceReadError("not_found")
        group = self.targets.get(query.resource_id, ())
        candidates = []
        for candidate in group or ():
            refs = candidate.refs
            if refs.account_id not in (None, scope.account_id):
                continue
            if query.candidate_event_id and refs.event_id != query.candidate_event_id:
                continue
            event = self.events.get((refs.account_id, refs.event_id)) if refs.event_id else None
            if refs.event_id and (not event or event.event_id != refs.event_id or self.incomplete):
                raise ResourceReadError("incomplete")
            if previous is None:
                relation = "first"
            elif not previous.target_ref or not refs.target_ref:
                relation = "unknown"
            else:
                relation = "same" if refs.target_ref == previous.target_ref else "different"
            candidates.append(candidate.model_copy(update={"event": event, "relation": relation}))
        status = "unverified" if group is None else "missing"
        if candidates:
            status = "unique" if len(candidates) == 1 else "multiple"
        return TargetInspection(
            status=status,
            candidates=tuple(candidates),
            checked_at=checked_at,
            valid_until=self.valid_until,
        )

    async def resolve_contact(
        self, scope: Scope, branch_ref: str, contact_ref: str, operation_id: UUID
    ) -> DialDestination:
        self._check(scope)
        approved = self.calls.get(operation_id)
        if not approved or approved[0] != scope or self.now() >= self.valid_until:
            raise ResourceReadError("not_found")
        destination = approved[1]
        if (destination.branch_ref, destination.contact_ref) != (branch_ref, contact_ref):
            raise ResourceReadError("not_found")
        if self.incomplete:
            raise ResourceReadError("incomplete")
        # 지난 알림이 여전히 v1을 가리켜도 v2와 함께 보이면 어느 쪽도 발신하지 않는다.
        refs = [
            c.refs
            for group in self.targets.values()
            for c in group or ()
            if c.refs.branch_ref == branch_ref
            and (scope.account_id is None or c.refs.account_id in (None, scope.account_id))
        ]
        if {ref.contact_ref for ref in refs} != {contact_ref}:
            raise ResourceReadError("not_found")
        for ref in refs:
            if ref.account_id is not None and (
                ref.account_id in self.revoked or ref.account_id not in self.accounts
            ):
                raise ResourceReadError("not_found")
        return destination

    @staticmethod
    def _change(action: Action) -> tuple[str, TimeWindow]:
        event = action.arguments.get("event_id")
        changes = action.arguments.get("changes")
        if (
            not action.scope.account_id
            or not action.expected_revision
            or set(action.arguments) != {"event_id", "changes"}
            or not isinstance(event, str)
            or not event.strip()
            or not isinstance(changes, dict)
            or not all(isinstance(value, str) for value in changes.values())
        ):
            raise ValueError("계정, 기존 일정, 원본 버전과 변경 구간이 필요합니다.")
        return event, TimeWindow.model_validate(changes)

    def _candidates(self, account: UUID, event_id: str) -> list[TargetCandidate]:
        return [
            c
            for group in self.targets.values()
            for c in group or ()
            if c.refs.account_id == account and c.refs.event_id == event_id
        ]

    async def update_guarded(
        self, action: Action, *, expected_target_ref: str, gate: DispatchGate
    ) -> CalendarDispatch:
        def reject_replay() -> None:
            if action.operation_id in self._changes:
                raise ActionConflict("이미 전송한 일정 변경은 원본 대조만 허용합니다.")

        def blocked(reason: BlockReason) -> CalendarDispatch:
            return CalendarDispatch(
                dispatch="not_sent",
                reason=reason,
                result=ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.FAILED),
            )

        # 이미 전송한 C를 현재 권한이나 대상만 보고 미전송으로 판정하지 않는다.
        reject_replay()
        event_id, window = self._change(action)
        account = action.scope.account_id
        try:
            self._check_access(action.scope)
        except ResourceReadError:
            return blocked("denied")
        original = action.model_copy(deep=True)
        initial = self._candidates(account, event_id)
        if not expected_target_ref or {c.refs.target_ref for c in initial} != {expected_target_ref}:
            return blocked("target_changed")
        if self.before_send:
            await self.before_send()
            reject_replay()
        try:
            self._check(action.scope)
        except ResourceReadError:
            return blocked("denied")
        key = account, event_id
        event = self.events.get(key)
        candidates = self._candidates(account, event_id)
        if (
            not same_action(original, action)
            or not event
            or event.event_id != event_id
            or {c.refs.target_ref for c in candidates} != {expected_target_ref}
        ):
            return blocked("target_changed")
        now = self.now()
        if now >= self.valid_until or now >= gate.send_before:
            return blocked("expired")
        fields = set(self.accounts[account].writable_fields)
        policies = []
        for c in initial + candidates:
            if not {"start", "end"} <= fields.intersection(c.writable_fields):
                return blocked("denied")
            if self.incomplete or not c.calendar_support or not c.calendar_support.can_update(now):
                return blocked("unsupported")
            policies.append(c.calendar_support.recheck)
        # 같은 예약의 여러 조회 경로 또는 권한 갱신으로 원래 한도가 늘어나지 않는다.
        policy = RecheckPolicy(
            available_until=min(p.available_until for p in policies),
            min_interval_seconds=max(p.min_interval_seconds for p in policies),
            max_attempts=min(p.max_attempts for p in policies),
        )
        if not gate.allows(now):
            return blocked("stopped")
        self._changes[action.operation_id] = _CalendarChange(original, expected_target_ref, policy)
        self.update_calls += 1
        outcome = ToolOutcome.FAILED
        if event.revision == action.expected_revision:
            revision = f"{event.revision}+"
            self.events[key] = event.model_copy(update={"window": window, "revision": revision})
            self._event_markers[account, event_id, revision] = action.operation_id
            self.synced_at = now
            outcome = ToolOutcome.SUCCEEDED
        return CalendarDispatch(
            dispatch="sent",
            result=ToolResult(
                operation_id=action.operation_id,
                outcome=ToolOutcome.UNKNOWN if self.lose_response else outcome,
            ),
        )

    async def verify(self, action: Action) -> Verification:
        self._check_access(action.scope)
        change = self._changes.get(action.operation_id)
        if change is None:
            # 미등록은 미전송 증거가 아니다. 임의의 신규 요청으로 조회 예산을 열지 않는다.
            raise ResourceReadError("not_found")
        if not same_action(change.action, action):
            raise ActionConflict("원래 일정 변경과 일치하지 않습니다.")
        event_id, window = self._change(action)
        account = action.scope.account_id
        if {c.refs.target_ref for c in self._candidates(account, event_id)} != {change.target_ref}:
            raise ResourceReadError("not_found")
        now = self.now()
        change.start_read(now)
        self.verify_calls += 1
        event = None if self.offline else self.events.get((account, event_id))
        evidence = {}
        verdict = Verdict.UNKNOWN
        if event and event.event_id == event_id:
            start = event.window.start.astimezone(UTC)
            evidence = {"revision": event.revision, "start": start.isoformat()}
            if not self.incomplete:
                end = event.window.end.astimezone(UTC)
                evidence["end"] = end.isoformat()
                marker = self._event_markers.get((account, event_id, event.revision))
                evidence["marked"] = marker == action.operation_id
                if evidence["marked"] and event.window == window:
                    verdict = Verdict.APPLIED
                elif not evidence["marked"] and event.revision == action.expected_revision:
                    verdict = Verdict.NOT_APPLIED
        return Verification(
            operation_id=action.operation_id,
            verdict=verdict,
            checked_at=now,
            evidence=evidence,
        )


class FakeMailbox:
    """Gmail 메일함의 변경 이력 대역. 실제 메일과 계정을 쓰지 않는다.

    Gmail처럼 이력 번호는 커지기만 하고 1씩 오르지 않는다. 메일을 읽어도 이력이 남는다.
    """

    def __init__(self, start_history_id: int = 1000):
        self._history_id = start_history_id
        self._records: list[dict[str, JsonValue]] = []

    def _record(self, kind: str, body: dict[str, JsonValue]) -> None:
        self._history_id += 7  # 일부러 건너뛴다. 다음 번호를 계산하는 코드를 잡아내기 위해서다.
        self._records.append({"id": self._history_id, "type": kind} | body)

    def deliver(self, message_id: str, subject: str, sender: str, internal_date: int) -> None:
        """새 메일 도착. internal_date는 받은 시각(UTC 밀리초)이다."""
        message = {
            "id": message_id,
            "subject": subject,
            "from": sender,
            "internal_date": str(internal_date),
        }
        self._record("message_added", {"message": message})

    def mark_read(self, message_id: str) -> None:
        """메일을 열어 '안 읽음' 라벨이 빠진 상황."""
        self._record("labels_removed", {"message_id": message_id, "labels": ["UNREAD"]})

    def latest_history_id(self) -> int:
        return self._history_id

    def history(self, start_history_id: int) -> list[dict[str, JsonValue]]:
        return deepcopy([r for r in self._records if int(r["id"]) > start_history_id])
