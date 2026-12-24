"""외부 서비스 연동, 원본 재조회와 결과 검증에 사용할 테스트 대역."""

from copy import deepcopy

from pydantic import JsonValue

from app.contracts import Action, Scope, ToolOutcome, ToolResult, Verification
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
