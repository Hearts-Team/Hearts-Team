"""Gmail 서비스 연동."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

from pydantic import JsonValue

from ..collect import Change


class Mailbox(Protocol):
    """Gmail 메일함의 변경 이력. 지금은 mocks.integration.FakeMailbox, 나중에 Gmail API."""

    def latest_history_id(self) -> int: ...

    def history(self, start_history_id: int) -> list[dict[str, JsonValue]]:
        """start_history_id 이후의 변경 기록. 번호는 커지기만 하고 1씩 오른다는 보장은 없다."""
        ...


class GmailChanges:
    """메일함의 변경 이력 중 새 메일 도착만 Change로 바꾼다.

    메일을 읽거나 라벨을 바꾸는 것도 이력에 남지만 새 메일이 아니므로 거른다.
    """

    name = "gmail"

    def __init__(self, mailbox: Mailbox):
        self._mailbox = mailbox

    def changes_since(self, cursor: str | None) -> tuple[Sequence[Change], str]:
        if cursor is None:
            # 처음 연결할 때는 기존 메일을 가져오지 않고 지금부터 수집한다.
            return [], str(self._mailbox.latest_history_id())

        records = self._mailbox.history(int(cursor))
        changes = [
            Change(
                event_type="message_received",
                resource_id=str(message["id"]),
                revision=str(record["id"]),
                # Gmail은 받은 시각을 UTC 기준 밀리초(internalDate)로 준다.
                occurred_at=datetime.fromtimestamp(int(message["internal_date"]) / 1000, UTC),
                payload={"subject": message["subject"], "from": message["from"]},
            )
            for record in records
            if record["type"] == "message_added"
            for message in [record["message"]]
            if isinstance(message, dict)
        ]
        next_cursor = max([int(cursor), *(int(record["id"]) for record in records)])
        return changes, str(next_cursor)
