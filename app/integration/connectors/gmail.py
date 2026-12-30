"""Gmail 서비스 연동."""

import base64
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Protocol, TextIO
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import JsonValue

from app.contracts import Scope

from ..collect import Change, collect

API = "https://gmail.googleapis.com/gmail/v1/users/me"


class Mailbox(Protocol):
    """Gmail 메일함의 변경 이력. 테스트는 mocks.integration.FakeMailbox, 실제는 GmailApi."""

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


class GmailError(Exception):
    """Gmail 응답 본문을 담지 않는 오류. 본문에는 메일 정보가 섞일 수 있다."""


class HistoryExpired(GmailError):
    """cursor가 너무 오래되어 Gmail이 이력을 지웠다. 지금부터 다시 수집해야 한다."""


class _PageText(HTMLParser):
    """HTML 메일에서 화면에 보이는 글만 모은다."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        self._hidden += tag in ("style", "script")

    def handle_endtag(self, tag):
        if tag in ("style", "script") and self._hidden:
            self._hidden -= 1

    def handle_data(self, data):
        if not self._hidden and (text := data.strip()):
            self.parts.append(text)


def _texts(part: dict, mime: str) -> list[str]:
    """첨부 파일을 뺀 본문 조각. 답장이나 첨부가 있으면 조각이 여러 겹으로 들어 있다."""
    if part.get("filename") or any(
        header.get("name", "").lower() == "content-disposition"
        and header.get("value", "").lower().startswith("attachment")
        for header in part.get("headers", ())
    ):
        return []
    found = []
    data = part.get("body", {}).get("data")
    if data and part.get("mimeType") == mime:
        found.append(base64.urlsafe_b64decode(data + "==").decode(errors="replace"))
    for inner in part.get("parts", []):
        found += _texts(inner, mime)
    return found


class GmailApi:
    """실제 Gmail 메일함. FakeMailbox와 같은 모양의 기록을 돌려준다.

    받은편지함(INBOX)의 변경 이력에서는 머리글만 읽고, 본문은 따로 요청할 때만 읽는다.
    """

    def __init__(self, access_token: Callable[[], str], http: httpx.Client | None = None):
        self._access_token = access_token
        self._http = http or httpx.Client(timeout=30)

    def _get(self, path: str, params: dict | list | None = None) -> dict:
        return self._send("GET", path, params=params).json()

    def _send(self, method: str, path: str, **content) -> httpx.Response:
        try:
            response = self._http.request(
                method,
                f"{API}/{path}",
                **content,
                headers={"Authorization": f"Bearer {self._access_token()}"},
            )
        except httpx.HTTPError:
            raise GmailError("Gmail에 연결하지 못했습니다.") from None
        if response.status_code == 404:
            raise LookupError(path)
        if not response.is_success:
            raise GmailError(f"Gmail 요청이 실패했습니다 (HTTP {response.status_code}).")
        return response

    def profile(self) -> tuple[str, int]:
        """연결한 메일 주소와 현재 이력 번호."""
        data = self._get("profile")
        return data["emailAddress"], int(data["historyId"])

    def watch(self, topic: str) -> None:
        """받은편지함이 바뀌면 topic으로 신호를 보내게 한다. 7일 안에 다시 불러야 이어진다."""
        self._send(
            "POST",
            "watch",
            json={
                "topicName": topic,
                "labelIds": ["INBOX"],
                "labelFilterBehavior": "INCLUDE",
            },
        )

    def stop(self) -> None:
        self._send("POST", "stop")

    def latest_history_id(self) -> int:
        return int(self._get("profile")["historyId"])

    def history(self, start_history_id: int) -> list[dict[str, JsonValue]]:
        records: list[dict[str, JsonValue]] = []
        params = {
            "startHistoryId": str(start_history_id),
            "historyTypes": "messageAdded",
            "labelId": "INBOX",
        }
        seen = start_history_id
        while True:
            try:
                page = self._get("history", params)
            except LookupError:
                # Gmail은 오래된 이력을 지운다. 이때 startHistoryId를 404로 거절한다.
                raise HistoryExpired("수집 위치가 너무 오래되었습니다.") from None
            seen = max(seen, int(page.get("historyId", seen)))
            for record in page.get("history", []):
                seen = max(seen, int(record["id"]))
                for added in record.get("messagesAdded", []):
                    message = self._message(added["message"]["id"])
                    if message is not None:
                        records.append(
                            {"id": int(record["id"]), "type": "message_added", "message": message}
                        )
            if "nextPageToken" not in page:
                break
            params["pageToken"] = page["nextPageToken"]
        # 걸러 낸 기록(보낸 메일, 라벨 변경, 이미 지워진 메일)도 지나간 것으로 보고
        # cursor를 앞으로 옮긴다. 그러지 않으면 같은 기록을 계속 다시 읽고,
        # 새 메일이 없는 동안 cursor가 낡아 Gmail이 이력을 지울 수 있다.
        records.append({"id": seen, "type": "checkpoint"})
        return records

    def body(self, message_id: str) -> str:
        """메일 본문의 글. gmail.readonly 권한이 필요하다. 지워진 메일이면 LookupError를 낸다."""
        payload = self._get(f"messages/{message_id}", {"format": "full"}).get("payload", {})
        if plain := "\n".join(_texts(payload, "text/plain")).strip():
            return plain
        page = _PageText()
        page.feed("\n".join(_texts(payload, "text/html")))
        page.close()
        return "\n".join(page.parts)

    def _message(self, message_id: str) -> dict[str, JsonValue] | None:
        try:
            data = self._get(
                f"messages/{message_id}",
                [
                    ("format", "metadata"),
                    ("metadataHeaders", "Subject"),
                    ("metadataHeaders", "From"),
                ],
            )
        except LookupError:
            # 수집하기 전에 지운 메일이다.
            return None
        headers = {
            header["name"].lower(): header["value"]
            for header in data.get("payload", {}).get("headers", [])
        }
        return {
            "id": data["id"],
            "subject": headers.get("subject", ""),
            "from": headers.get("from", ""),
            "internal_date": data["internalDate"],
        }


def run_local(mailbox: Mailbox, cursor_file: Path, out: TextIO = sys.stdout) -> None:
    """개발자 컴퓨터에서 테스트 계정으로 실제 수집을 확인한다. 서버에서는 쓰지 않는다.

    새 Event를 모두 출력한 뒤에 수집 위치를 저장한다. 출력하다 실패하면 위치를 그대로 두어
    다음 실행에서 같은 메일을 다시 본다.
    """
    scope = Scope(
        user_id=uuid5(NAMESPACE_URL, "hearts:dev:user"),
        assistant_id=uuid5(NAMESPACE_URL, "hearts:dev:assistant"),
    )
    cursor = cursor_file.read_text().strip() if cursor_file.exists() else None
    try:
        events, next_cursor = collect(GmailChanges(mailbox), scope, cursor)
    except HistoryExpired:
        raise HistoryExpired(
            f"수집 위치가 너무 오래되어 Gmail이 이력을 지웠습니다. {cursor_file}을 지우고 다시"
            " 실행하면 지금부터 수집합니다. 그 사이에 온 메일은 수집되지 않습니다."
        ) from None
    for event in events:
        print(json.dumps(event.model_dump(mode="json"), ensure_ascii=False, indent=2), file=out)
    if not events:
        print(f"새 메일 없음. 수집 위치 {next_cursor}를 저장합니다.", file=out)
    cursor_file.write_text(next_cursor)


if __name__ == "__main__":
    #   uv run --locked python -m app.integration.connectors.gmail
    from ..oauth import SECRETS, GoogleToken, OAuthError

    try:
        run_local(GmailApi(GoogleToken.load()), SECRETS / "gmail_cursor.txt")
    except (OAuthError, GmailError) as error:
        sys.exit(str(error))
