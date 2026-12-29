"""동의한 Google 계정의 읽기 전용 조회. 제목·계정·식별자는 답변에 넣지 않는다."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .aside import run_script

_KST = timezone(timedelta(hours=9))
_SCRIPT = Path(__file__).with_name("google_read.js").read_bytes()
_CATEGORIES = {
    "delivery": "배송",
    "deadline": "마감",
    "meeting": "회의",
    "booking": "예약",
    "schedule": "일정",
}


@dataclass(frozen=True)
class GoogleFacts:
    mail_count: int | None
    event_count: int | None
    suggestion: str | None
    answer: str


class _Highlight(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["delivery", "deadline", "meeting", "booking", "schedule"]
    at: int = Field(ge=0, le=4_102_444_800_000)

    @property
    def time(self) -> datetime:
        return datetime.fromtimestamp(self.at / 1000, _KST)

    @property
    def category(self) -> str:
        return _CATEGORIES[self.kind]


class _Mail(_Highlight):
    unread: bool


class _Event(_Highlight):
    all_day: bool


class _Inbox(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    count: int = Field(ge=0)
    more: bool
    example: _Mail | None


class _Agenda(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    count: int = Field(ge=0)
    example: _Event | None


async def _read[Result: (_Inbox, _Agenda)](
    uid: int, email: str, source: str, model: type[Result]
) -> Result | None:
    frame = await run_script(
        f"Hearts {source} 읽기 전용 확인", _SCRIPT, {"uid": uid, "email": email, "source": source}
    )
    if frame is None:
        return None
    try:
        result = model.model_validate_json(frame)
    except ValidationError:
        return None
    if bool(result.count) != (result.example is not None):
        return None
    if isinstance(result, _Inbox) and result.more and not result.count:
        return None
    return result


def _facts(inbox: _Inbox | None, agenda: _Agenda | None, now: datetime) -> GoogleFacts:
    mail = inbox.example if inbox else None
    event = agenda.example if agenda else None
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if mail and not now - timedelta(days=7) <= mail.time <= now:
        inbox = mail = None
    if event and not (today if event.all_day else now) <= event.time < today + timedelta(days=3):
        agenda = event = None
    if not inbox and not agenda:
        return GoogleFacts(
            None,
            None,
            None,
            "Gmail과 캘린더를 확인하지 못했어요. 계정과 연결 상태를 확인해 주세요.",
        )

    lines = []
    if inbox:
        minimum = "최소 " if inbox.more else ""
        lines.append(
            "Gmail 받은편지함에서 최근 7일간 배송·마감·일정·회의·예약 관련 제목을 "
            f"{minimum}{inbox.count}건 찾았어요."
        )
        if mail:
            status = "아직 읽지 않았어요" if mail.unread else "읽음 상태예요"
            lines.append(f"{mail.time:%m/%d %H:%M}에 받은 {mail.category} 관련 메일은 {status}.")
    else:
        lines.append("Gmail은 확인하지 못했어요.")
    if agenda:
        lines.append(
            f"캘린더 목록에서 지금부터 모레까지 일정 {agenda.count}건을 확인했어요(오늘 종일 일정 포함)."
        )
        if event:
            when = event.time.strftime("%m/%d 종일" if event.all_day else "%m/%d %H:%M")
            topic = "" if event.kind == "schedule" else f"{event.category} 관련 "
            lines.append(f"{when}에 {topic}일정이 있어요.")
    else:
        lines.append("캘린더는 확인하지 못했어요.")

    suggestion = None
    if mail and (not mail.unread or mail.kind == "schedule" or now - mail.time > timedelta(days=1)):
        mail = None
    if event and not event.all_day and event.time - now <= timedelta(hours=24):
        if mail and mail.kind == event.kind:
            suggestion = (
                f"{event.category} 일정이 다가와요. 읽지 않은 {mail.category} 관련 메일도 있으니 "
                "같은 건인지 확인해 보세요."
            )
        else:
            suggestion = f"{event.time:%m/%d %H:%M} 일정 전에 준비할 게 있는지 확인해 보세요."
    elif event and event.all_day and event.kind == "deadline":
        suggestion = (
            f"{event.time:%m/%d}에 종일 마감 일정이 있어요. 마감 시각을 따로 확인해 보세요."
        )
    elif mail:
        suggestion = (
            f"새로 온 {mail.category} 관련 메일을 아직 읽지 않았어요. 확인이 필요한지 살펴보세요."
        )
    return GoogleFacts(
        inbox.count if inbox else None,
        agenda.count if agenda else None,
        suggestion,
        " ".join(lines),
    )


class GoogleSources:
    def __init__(self, uid: int, email: str) -> None:
        if type(uid) is not int or not 0 <= uid < 2**53 or not isinstance(email, str):
            raise ValueError("Google 계정 설정을 확인해 주세요.")
        email = email.strip().lower()
        if not email or email.count("@") != 1 or any(c.isspace() for c in email):
            raise ValueError("Google 이메일 설정을 확인해 주세요.")
        self._uid = uid
        self._email = email

    async def read(self) -> GoogleFacts:
        # Separate sessions keep a timeout, sign-out or DOM change local to its source.
        inbox, agenda = await asyncio.gather(
            _read(self._uid, self._email, "Gmail", _Inbox),
            _read(self._uid, self._email, "Calendar", _Agenda),
        )
        return _facts(inbox, agenda, datetime.now(_KST))
