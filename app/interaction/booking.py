"""알림을 인증한 소유자의 Hearts 일정에 연결하고 승인된 문의와 확정만 전화 서비스에 넘긴다.

문의처를 등록한 일정이 알림에 있으면 그 일정으로 제안한다. 없으면 알림의 글에서 업무명과 시각을 뽑아
알릴지 판단하고, 사용자가 문의처를 확인해 주면 일정으로 등록해 문의로 잇는다.
"""

import asyncio
import hashlib
import logging
import os
import re
import unicodedata
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import permutations
from typing import Annotated
from uuid import UUID, uuid4, uuid5
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from psycopg import Error as PsycopgError
from pydantic import BaseModel, Field

from app.contracts import (
    Action,
    CalendarSnapshot,
    DeviceRegistration,
    Event,
    IncomingNotification,
    NotificationFacts,
    Proposal,
    Scope,
    TimeWindow,
)
from app.contracts.agenda import AgendaEntry, AgendaWrite, InquiryNeeded, ProposalInquiry
from app.contracts.booking import TargetRefs
from app.contracts.notification import DeviceSequence
from app.contracts.operations import ResourceReadError
from app.core.config import (
    BedrockConfig,
    BedrockConfigError,
    OpenAIConfigError,
    bedrock_preset,
    default_mode,
    openai_api_key,
)
from app.core.database import booking_database
from app.core.logging import RunLog
from app.core.quota import QuotaSubject
from app.core.structured_gateway import observe_submission
from app.core.usage import UsageTracker, using
from app.integration.agenda import Agenda, AgendaConflict, account_id
from app.integration.google_login import GoogleLogin
from app.integration.notice_text import (
    asks_rebooking,
    may_book,
    may_drop_booking,
    moves_booking,
    moves_deadline,
    names_a_plan,
    says_booked,
    says_moved,
)
from app.integration.notice_times import may_mean, names_another, states_day
from app.integration.notices import UnconfirmedRead, Unread, read_notice
from app.memory.conversation import enabled as memory_enabled
from app.memory.idempotency import PersistentOperationStore
from app.memory.personalization import appointment_hour
from app.memory.store import MemoryStore
from app.proactivity.booking_store import BookingStore, Periods, Receipt
from app.proactivity.reasoning import Proposals, Unanswered, _last_moment
from app.proactivity.state import _same_deadline, same_name
from app.proactivity.store import OutdatedRequest
from app.runtime.check_delivery import DeliveryProviders
from app.runtime.check_execution import ExecutionProviders
from app.runtime.check_registry import ProposalRegistry
from app.runtime.check_requests import CheckInputs, CheckProviders
from app.runtime.checkpoint import RuntimeStore, Storage
from app.runtime.checks import CheckContext, ProposalNotRegistered, overlaps

from .apns import APNs
from .booking_outbox import BookingOutbox
from .booking_phone import KatBookingPhone, allowed_destination
from .fcm import FCM
from .inquiry import InquiryResources, checkup_only, checkup_reservation, unique_checkup
from .phone import PhoneService

logger = logging.getLogger(__name__)
_REVIEW_ERRORS = (
    ResourceReadError,
    sa.exc.SQLAlchemyError,
    PsycopgError,
    ValueError,
    TimeoutError,
    ConnectionError,
)
# 알림을 읽고 판단하는 동안 앱이 응답을 기다린다. 넘으면 저장한 내용으로 뒤에서 판단한다.
_JUDGE_TIMEOUT = 25
_CHANGED = "제안이 만료되었거나 원본이 변경되었습니다."
_DEMO_SOURCE = "hearts-android-v1.demo"


def demo_owner() -> str | None:
    """시연 준비와 알림 수신 모두 발표자의 Google 로그인에 연결된 계정만 허용한다."""
    owner = os.getenv("HEARTS_DEMO_OWNER", "").strip()
    if not owner:
        return None
    try:
        login = GoogleLogin.from_env()
    except RuntimeError:
        return None
    return owner if login and owner in login.allow.values() else None


def demo_round(scope: Scope) -> str | None:
    """가상 검진센터가 켜진 계정의 회차를 돌려준다."""
    owner = demo_owner()
    name = os.getenv("HEARTS_DEMO_ROUND", "").strip()
    if not owner or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", name):
        return None
    from app.playground import scope_for  # playground도 이 모듈을 가져온다.

    return name if scope == scope_for("api", owner) else None


def now() -> datetime:
    return datetime.now(UTC)


class ProposalView(Proposal):
    # 승인 여부가 아니다. 제안함의 확인 버튼을 열 수 있는 서버 설정인지에만 쓴다.
    checkup_eligible: bool | None = Field(default=None, exclude=True)
    inquiry_needed: InquiryNeeded | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="있으면 확인을 요청하기 전에 PUT으로 문의처와 희망 시간을 보내야 합니다.",
    )


class Received(BaseModel):
    event_id: UUID
    proposal_ids: list[UUID]


def _text(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


async def _match(
    agenda: Agenda, body: IncomingNotification
) -> tuple[list[AgendaEntry], list[AgendaEntry]]:
    """알림에 이름이 있는 일정과, 그 가운데 적힌 시각이 달라 글을 읽어 봐야 하는 일정."""
    if body.calendar_event_id:
        item = await agenda.get(body.calendar_event_id)
        if body.calendar_revision and body.calendar_revision != item.revision:
            raise HTTPException(409, "일정 버전이 바뀌었습니다. 최신 원본을 확인하세요.")
        return [item], []
    # 발췌에서 일정의 시간·번호를 만들어 내지 않는다. 항목 전체 이름이 분명할 때만 연결한다.
    excerpt, moved = _text(body.excerpt), says_moved(body.excerpt)
    matches, unsure = [], []
    for item in await agenda.entries(after=now()):
        if not item.inquiry:
            continue
        title = _text(item.title)
        # 0시 마감은 전날의 끝이다. "31일 자정까지"로 적어 둔 일을 "31일까지"라는 글에서도 찾는다.
        at = item.window.start if item.window else _last_moment(item.deadline)
        # 이름이 같아도 알림에 적힌 날이 다르면 다른 예약이다.
        if title and title in excerpt and may_mean(at, body.excerpt, body.occurred_at, hour=False):
            # 마감만 적어 둔 일이어도 다른 시각이 적혀 있으면 예약한 시각을 알리는 글일 수 있다.
            sure = may_mean(at, body.excerpt, body.occurred_at, hour=True)
            # "31일 15시에서 3일 10시로 변경"에는 옮기기 전의 때도 적혀 있다. 새 때는 글을 읽어야 안다.
            if moved and names_another(at, body.excerpt, body.occurred_at):
                sure = False
            (matches if sure else unsure).append(item)
    return matches, unsure


def _tells(item: AgendaEntry, facts: NotificationFacts, *, moved: bool) -> bool:
    """이름과 날로 찾은 일정(item)의 지금 소식인가. 글에서 읽은 때(facts)가 그 일정을 옮긴 때이면 아니다."""
    if facts.starts_at:
        return item.window is not None and item.window.start == facts.starts_at
    return not moved or bool(
        item.deadline and _same_deadline(_last_moment(item.deadline), _last_moment(facts.deadline))
    )


def _device_facts(notice: IncomingNotification) -> NotificationFacts | None:
    """Only canonical, local Seoul times. A malformed private excerpt must never reach a model."""
    if not notice.source.startswith(("hearts-ios-v1.", "hearts-android-v1.")):
        return None
    found = re.fullmatch(
        r"(치과 예약|건강검진 마감|건강검진 예약) ([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})",
        notice.excerpt,
    )
    if (
        not found
        or notice.calendar_event_id
        or (
            found[1] == "건강검진 예약"
            and notice.source not in ("hearts-android-v1.messages", _DEMO_SOURCE)
        )
        or (notice.source == _DEMO_SOURCE and found[1] != "건강검진 예약")
        or not re.fullmatch(
            r"hearts-android-v1\.(messages|demo)|hearts-ios-v1\.(messages|kakaotalk|naver|naver_map|catchtable|gmail|mail|coupang|baemin|toss|korail|kakao_t)",
            notice.source,
        )
    ):
        raise HTTPException(422, "예약 알림 형식을 확인하세요.")
    try:
        at = datetime.strptime(found[2] + "+0900", "%Y-%m-%d %H:%M%z")
    except ValueError as exc:
        raise HTTPException(422, "예약 날짜와 시각을 확인하세요.") from exc
    if not notice.occurred_at < at <= notice.occurred_at + timedelta(days=367):
        raise HTTPException(422, "수신 시각 이후의 일정을 확인하세요.")
    if found[1] in ("치과 예약", "건강검진 예약"):
        return NotificationFacts(subject=found[1], starts_at=at)
    return NotificationFacts(subject="건강검진", deadline=at)


async def _registered(
    agenda: Agenda, facts: NotificationFacts, *, checkup_sms: bool = False
) -> AgendaEntry | None:
    """알림이 말하는 일을 사용자가 이미 적어 둔 항목. 하나로 정할 수 없으면 None이다."""
    at, day = facts.starts_at or facts.deadline, timedelta(days=1)
    if at <= now():
        return None

    def same(item: AgendaEntry) -> bool:
        if facts.starts_at:
            when = item.window is not None and item.window.start == at
        else:
            when = item.deadline is not None and _same_deadline(
                _last_moment(item.deadline), _last_moment(at)
            )
        # 검진 문자는 부분 일치하는 다른 일정의 문의처로 연결하지 않는다.
        if checkup_sms:
            return when and checkup_reservation(item.title)
        return when and same_name(item.title, facts.subject)

    near = await agenda.entries(TimeWindow(start=at - day, end=at + day))
    found = [item for item in near if same(item)]
    return found[0] if len(found) == 1 else None


async def _plan(agenda: Agenda, receipt: Receipt, facts: NotificationFacts) -> AgendaEntry | None:
    """제안할 때 찾아 둔 본인 일정. 그사이 옮기거나 지웠으면 같은 이름과 시각으로 다시 적은 것을 찾는다.

    일정의 이름(facts)으로 제안했어도, 문자가 부른 이름으로 다시 적었을 수 있어 그 이름으로도 찾는다.
    """
    if receipt.calendar_id != receipt.event_id:
        try:
            item = await agenda.get(receipt.calendar_id)
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
        else:
            if item.window and item.window.start == facts.starts_at:
                return item
    item, read = await _registered(agenda, facts), receipt.periods.facts
    if item or read is None or read.subject == facts.subject:
        return item
    return await _registered(agenda, facts.model_copy(update={"subject": read.subject}))


async def _moved_by_user(agenda: Agenda, receipt: Receipt, facts: NotificationFacts) -> bool:
    """알린 예약(facts)을 적어 둔 본인 일정이 있었는데, 본인이 옮기거나 지워 그 시각에 없는가."""
    linked = receipt.calendar_id != receipt.event_id
    return linked and await _plan(agenda, receipt, facts) is None


def _visits(visit: str, subject: str) -> bool:
    """이 이름의 방문(visit)이 마감이 있는 일(subject)을 하러 가는 것인가.

    '과제'와 '과제 모임'은 다른 일이다. '필라테스 예약'의 마감도 앞으로 잡을 예약의 것이라, 이미 있는
    '필라테스' 수업과 다르다. 비슷한 이름까지 같다고 보면 진짜 마감을 놓친다.
    """
    visit = _text(visit)
    return _text(subject) in (visit, visit.removesuffix("예약"))


async def _visits_planned(agenda: Agenda, subject: str, since: datetime) -> list[datetime]:
    """그 일을 하러 가는 때로 본인이 일정에 적어 둔 것."""
    items = await agenda.entries(after=since)
    return [i.window.start for i in items if i.window and _visits(i.title, subject)]


def _rebooking(notification_id: UUID) -> UUID:
    """다시 예약하라는 글의 접수에 적는 버전. 마감 전날 다시 볼 때 글은 없으므로 남겨 둔다."""
    return uuid5(notification_id, "rebooking")


# 판독이 끝나고 일정에 연결할 때 발생하는 두 가지 확정 오류. 문구는 저장하지 않는다.
_READ_ERRORS = {
    409: "문의할 일정이 바뀌었습니다.",
    422: "일정을 구분할 수 없습니다. calendar_event_id를 지정하세요.",
}


def _failed_read(notification_id: UUID, status: int) -> UUID:
    """아직 일정이 없는 접수에만 쓰는 판독 버전. 일정의 버전이나 실행권으로 쓰지 않는다."""
    return uuid5(notification_id, f"read-failed-{status}")


def _check_reading(receipt: Receipt, digest: str) -> None:
    if receipt.digest != digest:
        raise HTTPException(409, "같은 요청 ID에 다른 알림을 보낼 수 없습니다.")
    if receipt.event_id != receipt.notification_id or receipt.periods.facts is not None:
        return
    if receipt.revision == _failed_read(receipt.notification_id, 503):
        raise UnconfirmedRead
    for status, detail in _READ_ERRORS.items():
        if receipt.revision == _failed_read(receipt.notification_id, status):
            raise HTTPException(status, detail)


def _rebooks(receipt: Receipt) -> bool:
    return receipt.periods.rebook or receipt.revision == _rebooking(receipt.event_id)


def _booking(notification_id: UUID) -> UUID:
    """이미 잡힌 예약을 알리는 글의 접수에 적는 버전. 예약이 없어졌다는 글을 받으면 지운다."""
    return uuid5(notification_id, "booking")


def _books(receipt: Receipt) -> bool:
    facts = receipt.periods.facts
    return bool(facts and facts.starts_at) and receipt.revision == _booking(receipt.event_id)


def _visit_told(known: list[Receipt], receipt: Receipt, facts: NotificationFacts) -> Receipt | None:
    """마감(facts) 전에 가기로 예약했다고 알린 글. 예약을 옮겼을 수 있어 그 일의 마지막 글만 본다."""
    told = [
        one
        for one in known
        if _books(one)
        and _visits(one.periods.facts.subject, facts.subject)
        # 다시 잡으라는 글보다 먼저 온 글이 알린 예약은 없어졌다.
        and not (_rebooks(receipt) and one.occurred_at <= receipt.occurred_at)
    ]
    last = max(told, key=lambda one: one.occurred_at, default=None)
    for one in told:
        starts = one.periods.facts.starts_at
        # 다음 예약을 알리기 전에 이미 다녀온 것이면 그 뒤의 글과 상관없다.
        if one is last or starts <= last.occurred_at:
            if receipt.occurred_at <= starts < facts.deadline:
                return one
    return None


def _tells_again(facts: NotificationFacts, visit: Receipt) -> bool:
    """글에서 읽은 예약(facts)이 앞서 들은, 아직 가지 않은 이 방문의 새 소식인가."""
    if not _books(visit) or visit.periods.facts.starts_at <= now():
        return False
    one, other = (_text(x.subject).removesuffix("예약") for x in (visit.periods.facts, facts))
    return one == other


def _tells_another_day(notice: IncomingNotification, visit: Receipt) -> bool:
    """아직 가지 않은 이 방문의 예약을 다른 날로 알리는 글인가. 시각이 없으면 읽지 못해 날짜로만 안다."""
    if not _books(visit) or not says_booked(notice.excerpt):
        return False
    facts = visit.periods.facts
    name = _text(facts.subject).removesuffix("예약") + "예약"
    return (
        facts.starts_at > now()
        and name in _text(notice.excerpt)
        and not may_mean(facts.starts_at, notice.excerpt, notice.occurred_at, hour=False)
    )


def _calls_off(notice: IncomingNotification, visit: Receipt) -> bool:
    """예약을 옮기거나 취소했다는 글이 이 방문을 말하는가.

    이름이 없으면 날짜로 가린다. 날짜도 없으면 이 예약일 수 있다고 보고, 옮겼다는 글의 날짜는 새 날짜일 수
    있다. 다른 예약의 글이었으면 한 번 더 알릴 뿐이지만, 지나치면 진짜 마감을 놓친다.
    """
    if not _books(visit):
        return False
    facts, text, received = visit.periods.facts, notice.excerpt, notice.occurred_at
    name = _text(facts.subject).removesuffix("예약")
    if name in _text(text) or states_day(facts.starts_at, text, received):
        return True
    if may_mean(facts.starts_at, text, received, hour=False):
        return bool(re.search("예약|진료|방문", text))
    return says_moved(text) and may_book(facts.subject, text)


def _reading(
    notification_id: UUID,
    digest: str,
    occurred: datetime,
    facts: NotificationFacts | None,
    *,
    rebook: bool = False,
    booked: bool = False,
) -> Receipt:
    """알림의 글만 읽은 접수. 지킬 시각이 없어도 남겨, 다시 받은 같은 요청을 또 읽지 않는다."""
    at = now()
    last = max((t for t in (facts.starts_at, facts.deadline) if t), default=at) if facts else at
    if last <= at:
        facts, last = None, at
    revision = _booking(notification_id) if booked else notification_id
    return Receipt(
        event_id=notification_id,
        notification_id=notification_id,
        digest=digest,
        occurred_at=min(at, occurred),
        # 아직 연결한 일정이 없다.
        calendar_id=notification_id,
        revision=_rebooking(notification_id) if rebook else revision,
        periods=Periods(original=None, windows=(), facts=facts),
        review_at=at if facts else None,
        expires_at=last.astimezone(UTC) + timedelta(days=1, hours=2),
    )


def _told(row, receipt: Receipt) -> NotificationFacts | None:
    """제안에서 알린 일. 예약과 마감을 함께 읽었어도 하나만 알렸다. 문의처가 있으면 None이다."""
    if receipt.periods.windows or (facts := receipt.periods.facts) is None:
        return None
    other = "deadline" if row.conflict_event_id else "starts_at"
    # 문자가 부른 이름이 일정과 다르면 일정의 이름으로 제안했다.
    subject = row.proposal_source["facts"]["subject"]
    return facts.model_copy(update={other: None, "subject": subject})


def _same_visit(offered: Receipt, deadline: datetime | None, about: Receipt) -> bool:
    """문의처가 있는 제안과 같은 예약이나 마감을 말하는 접수인가. 글만 읽은 접수에는 일정이 없어 시각으로 본다."""
    if about.periods.windows:
        return offered.calendar_id == about.calendar_id
    facts, original = about.periods.facts, offered.periods.original
    if original:
        return facts.starts_at == original.start
    return bool(deadline and facts.deadline and _same_deadline(deadline, facts.deadline))


def available_windows(windows, events, at):
    return tuple(
        slot
        for slot in windows
        if at < slot.start and not any(overlaps(slot, event.window) for event in events)
    )


async def _receipt(
    agenda: Agenda,
    item: AgendaEntry,
    notification_id: UUID,
    digest: str,
    occurred: datetime,
    *,
    checkup: NotificationFacts | None = None,
    rebook: bool = False,
) -> Receipt:
    """checkup은 Android 검진 예약 알림에서 읽은 사실이다. 이 값을 남긴 접수만 문의 전용으로 다룬다."""
    if not item.inquiry:
        raise HTTPException(422, "원본 일정에 문의처와 희망 시간을 등록하세요.")
    current, events = await agenda.context(item.event_id, item.inquiry.windows)
    if current.revision != item.revision:
        raise HTTPException(409, _READ_ERRORS[409])
    at = now()
    end = item.window.start if item.window else item.deadline
    if end <= at:
        raise HTTPException(422, "이미 시작했거나 마감된 항목입니다.")
    if not available_windows(item.inquiry.windows, events, at):
        raise HTTPException(422, "일정과 겹치지 않는 미래의 희망 시간을 등록하세요.")
    return Receipt(
        event_id=uuid5(notification_id, str(item.event_id)),
        notification_id=notification_id,
        digest=digest,
        occurred_at=min(at, occurred),
        calendar_id=item.event_id,
        revision=item.revision,
        periods=Periods(
            original=item.window,
            windows=item.inquiry.windows,
            # 제목이 같아도 다른 출처의 접수에는 적지 않는다. 재시작 후에도 이 값으로 구별한다.
            facts=checkup,
            rebook=rebook,
        ),
        review_at=at,
        # 제안의 마지막 참조일과 늦게 들어오는 통화 결과 재조회 기간을 모두 포함한다.
        expires_at=end.astimezone(UTC) + timedelta(days=1, hours=2),
    )


async def _latest(agenda: Agenda, receipt: Receipt, item: AgendaEntry) -> Receipt | None:
    """접수한 뒤 등록하거나 고친 항목의 지금 내용으로 바꾼 접수. 이어서 볼 일이 아니면 None이다."""
    before, start = receipt.periods, item.window and item.window.start
    rebook = _rebooks(receipt)
    if checkup_only(receipt):
        return None  # 원본이 바뀐 검진 문자를 다른 문의처에 다시 연결하지 않는다.
    if before.windows and start != (before.original and before.original.start):
        return None  # 옮긴 예약이거나 이미 시간을 정한 마감이다. 알림이 말한 일이 아니다.
    try:
        found = await _receipt(
            agenda,
            item,
            receipt.notification_id,
            receipt.digest,
            receipt.occurred_at,
            rebook=rebook,
        )
    except HTTPException as exc:
        if exc.status_code != 422:
            raise ResourceReadError("unavailable") from None
        if not before.windows:
            return None
        # 문의처를 지웠거나 희망 시간이 남지 않았다. 적어 둔 시각으로 알리고 다시 묻는다.
        facts = NotificationFacts(subject=item.title, starts_at=start, deadline=item.deadline)
        found = _reading(
            receipt.event_id, receipt.digest, receipt.occurred_at, facts, rebook=rebook
        )
        if found.periods.facts is None:
            return None
    same = {name: getattr(receipt, name) for name in ("event_id", "notification_id", "review_at")}
    return found.model_copy(update=same)


class Booking:
    def __init__(
        self,
        storage: Storage,
        store: BookingStore,
        outbox: BookingOutbox,
        phone: PhoneService | None,
        operations: PersistentOperationStore | None,
    ):
        self.storage, self.store, self.outbox = storage, store, outbox
        self.operations = operations
        self.phone = phone
        self.proposals = Proposals(self.store, now=now)
        self.registry = ProposalRegistry()
        self._phones: WeakValueDictionary[tuple[Scope, str], KatBookingPhone] = (
            WeakValueDictionary()
        )
        self._locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
        self._reading_locks: WeakValueDictionary[tuple[Scope, UUID], asyncio.Lock] = (
            WeakValueDictionary()
        )
        # 전송한 판단의 종료 기록만 쓰지 못한 경우에 한한다. 발췌나 모델 답은 담지 않는다.
        self._unsaved_reads: dict[UUID, tuple[str, int, datetime]] = {}
        self._unsaved_reviews: dict[tuple[UUID, UUID, datetime | None], datetime] = {}
        # 일정을 고쳤거나 예약의 새 소식을 받은 사용자. 기다리던 접수를 언제 다시 볼지 새로 정한다.
        self._edited: set[Scope] = set()
        self.providers = CheckProviders(
            inputs=self.registry.lookup,
            load=self._load,
            register=self._register,
            now=now,
            model_mode=default_mode(),
            execution=ExecutionProviders(
                store=operations, bind=self._bind, ready=self._ready, wait_report=self._wait_report
            ),
            delivery=DeliveryProviders.with_store(handoff=outbox, store=store),
        )

    def _ready(self, owner: Scope, proposal_id: UUID) -> bool:
        return self.inquiry_ready

    @property
    def inquiry_ready(self) -> bool:
        if not os.getenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "unrestricted").strip(" ,"):
            return False
        settings = self.phone and self.phone.client.settings
        if not (settings and settings.result_url and settings.result_secret):
            return False
        # 잘못된 모델 설정으로 접수한 뒤 제안을 보류하지 않도록 생성 시점과 같은 검사를 한다.
        try:
            if self.providers.model_mode == "bedrock":
                BedrockConfig.from_env(preset=bedrock_preset())
            else:
                openai_api_key()
        except (BedrockConfigError, OpenAIConfigError):
            return False
        return True

    def _bind(self, action, view, decision, *, resource_id, target, **kwargs):
        phone = self._phones.get((action.scope, target.refs.contact_ref))
        return bool(
            phone
            and phone.bind(action, view, decision, resource_id=resource_id, target=target, **kwargs)
            and phone.resources.authorize(action, resource_id, target)
        )

    async def _wait_report(self, action: Action) -> None:
        if self.phone:
            await self.phone.wait_report(action.operation_id)

    async def _row(self, owner: Scope, proposal_id: UUID):
        try:
            rows = await asyncio.to_thread(self.store.sources, owner, proposal_id=proposal_id)
        except sa.exc.SQLAlchemyError:
            raise ResourceReadError("unavailable") from None
        if not rows:
            raise ProposalNotRegistered
        (row,) = rows
        return row, Receipt.read(row)

    def _resources(self, owner: Scope, row, receipt: Receipt) -> InquiryResources:
        return InquiryResources(
            Agenda(self.storage.store, owner),
            owner,
            receipt,
            row.proposal_expires,
            row.conflict_event_id,
            row.conflict_revision,
            now,
            lambda: self.storage.evidence_changed(owner),
        )

    async def _source(self, owner: Scope, proposal_id: UUID) -> InquiryResources:
        row, receipt = await self._row(owner, proposal_id)
        if not receipt.periods.windows:
            raise HTTPException(409, "문의처와 희망 시간을 먼저 등록하세요.")
        return self._resources(owner, row, receipt)

    async def _load(self, owner: Scope, proposal_id: UUID) -> CheckInputs:
        resources = await self._source(owner, proposal_id)
        # 원본이 없어도 이미 발신한 통화는 작업 ID로 결과를 재조회할 수 있다.
        receipt = resources.receipt
        numbers = frozenset()
        all_windows = False
        try:
            item = await resources.agenda.get(receipt.calendar_id)
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
        else:
            if item.revision == receipt.revision and item.inquiry:
                numbers = frozenset({item.inquiry.phone_number})
                if (
                    not checkup_only(receipt)
                    and self.phone
                    and numbers <= self.phone.client.settings.confirm_numbers
                ):
                    resources.allow_confirm()
                    if self.operations:
                        resources.allow_calendar()
                # 한 번의 문의에 등록한 구간 전부를 그대로 담을 수 있어야 한다.
                all_windows = item.inquiry.windows == resources.limits.windows
        phone = KatBookingPhone(
            self.phone,
            owner,
            resources,
            inquiry_numbers=numbers,
            checkup_only=checkup_only(receipt),
            now=now,
        )

        def inquiry_target(ctx: CheckContext) -> TargetRefs | None:
            # 등록한 원본과 같은 문의 전용 발신부에만 적용한다. 연락처 값은 보관하지 않는다.
            source = ctx.basis.source
            if (
                ctx.owner == owner
                and ctx.account == resources.account
                and ctx.limits == resources.limits
                and ctx.basis.proposal.proposal_id == proposal_id
                and source
                and source.source == "notification"
                and source.event_id == receipt.event_id
                and source.resource_id == resources.resource_id
                and source.revision == str(receipt.revision)
                and ctx.basis.problem_started_at == source.occurred_at == receipt.occurred_at
                and self._phones.get((owner, resources.refs.contact_ref)) is phone
            ):
                return resources.refs
            return None

        return CheckInputs(
            proposals=self.proposals,
            resources=resources,
            calendar=resources,
            phone=phone,
            permissions=tuple,
            limits=resources.limits,
            current=resources.current,
            inquiry_target=inquiry_target
            if self.phone and (all_windows or resources.confirm)
            else None,
            offer_both=resources.confirm,
        )

    def _register(
        self, owner: Scope, proposal_id: UUID, inputs: CheckInputs, restoring: bool
    ) -> None:
        # 복원한 입력은 기존 실행에만 쓴다. 대기·재조회가 끝나면 다음 복구에 자리를 돌려준다.
        self.registry.register(owner, proposal_id, inputs, expires_at=now() if restoring else None)
        inputs.phone.restored = restoring
        self._phones[owner, inputs.resources.refs.contact_ref] = inputs.phone

    async def current(self, owner: Scope, proposal_id: UUID) -> bool:
        # 목록·상세·푸시는 조회 전용이다. 실행 등록 공간이 가득 차도 판단할 수 있다.
        try:
            row, receipt = await self._row(owner, proposal_id)
            agenda = Agenda(self.storage.store, owner)
            if receipt.periods.windows:
                if not await self._resources(owner, row, receipt).current():
                    return False
                if not await self._still_clashing(owner, row):
                    return False
            elif not await self._still_clashing(owner, row):
                return False
            elif await _moved_by_user(agenda, receipt, _told(row, receipt)):
                return False
            evidence = await self.proposals.inspect(owner, proposal_id)
            return evidence.state == "active" and evidence.hold_state == "clear"
        except ResourceReadError as exc:
            if exc.code in ("not_found", "revoked"):
                return False
            raise

    async def _still_clashing(self, owner: Scope, row) -> bool:
        """제안에 적은 겹친 일정을 그사이 고치거나 지우지 않았는가. 마감이면 그 전에 갈 날을 잡지 않았는가."""
        if not row.conflict_event_id:
            facts = NotificationFacts.model_validate(row.proposal_source["facts"])
            return not await self._going(owner, Receipt.read(row), facts)
        try:
            item = await Agenda(self.storage.store, owner).get(UUID(row.conflict_event_id))
        except ResourceReadError as exc:
            if exc.code == "not_found":
                return False
            raise
        return str(item.revision) == row.conflict_revision

    async def _going(self, owner: Scope, receipt: Receipt, facts: NotificationFacts) -> bool:
        """마감(facts) 전에 갈 날을 이미 잡아 두었는가. 그러면 재촉할 일이 아니다.

        글에서 들은 예약을 본인이 일정에서 마감 뒤로 옮겼으면 일정을 따른다. 취소됐으니 다시 잡으라는 글을
        받았으면, 일정에 남아 있는 방문은 갈 날이 아니다. 같은 항목에 이은 다음 안내에서도 그렇다. 그 글로 한
        제안이 답 없이 끝났을 수 있다.
        """
        agenda = Agenda(self.storage.store, owner)
        known = await asyncio.to_thread(self.store.known, owner)
        planned = await _visits_planned(agenda, facts.subject, receipt.occurred_at)
        if planned and min(planned) >= facts.deadline:
            return False
        if _visit_told(known, receipt, facts):
            return True
        if _rebooks(receipt) or not planned:
            return False
        return not any(one.calendar_id == receipt.calendar_id and _rebooks(one) for one in known)

    async def _deadlines(
        self, owner: Scope, known: list[Receipt]
    ) -> list[tuple[Receipt, NotificationFacts]]:
        """받은 글로 아는 앞으로의 마감. 문의처를 등록한 항목에 이은 접수면 그 항목의 이름과 마감이다."""
        agenda, found = Agenda(self.storage.store, owner), []
        for receipt in known:
            facts = receipt.periods.facts
            if receipt.periods.windows and not receipt.periods.original:
                try:
                    item = await agenda.get(receipt.calendar_id)
                except ResourceReadError as exc:
                    if exc.code != "not_found":
                        raise
                    continue
                facts = NotificationFacts(subject=item.title, deadline=item.deadline)
            if facts and facts.deadline and facts.deadline > now():
                found.append((receipt, facts))
        return found

    async def _keep_visits(self, owner: Scope) -> None:
        """예약을 알린 글을 그 뒤의 마감까지 남긴다. 다녀온 뒤 마감 전날에 다시 볼 때도 알아야 한다."""
        known = await asyncio.to_thread(self.store.known, owner)
        if any(map(_books, known)):
            for receipt, facts in await self._deadlines(owner, known):
                if visit := _visit_told(known, receipt, facts):
                    await asyncio.to_thread(self.store.keep, owner, visit, receipt.expires_at)

    async def _reopened(
        self, owner: Scope, notice: IncomingNotification
    ) -> NotificationFacts | None:
        """예약이 없어졌거나 마감 뒤로 옮겼다는 글이면 앞서 들은 그 일의 마감을 이어서 본다."""
        known = await asyncio.to_thread(self.store.known, owner)
        visits = [one.periods.facts.subject for one in known if _calls_off(notice, one)]
        found = [
            facts
            for _, facts in await self._deadlines(owner, known)
            if _text(facts.subject) in _text(notice.excerpt)
            or any(_visits(visit, facts.subject) for visit in visits)
        ]
        first = min(found, key=lambda facts: facts.deadline, default=None)
        return first and first.model_copy(update={"starts_at": None})

    async def _left_over(
        self, owner: Scope, notice: IncomingNotification, moved: Receipt
    ) -> tuple[Receipt, ...]:
        """예약을 마감 뒤로 옮겼으면(moved) 그 마감은 남은 일이다. 앞의 제안은 예약을 들었을 때 닫았을 수 있다."""
        due, visit = await self._reopened(owner, notice), moved.periods.facts
        if due is None or visit is None or visit.starts_at < due.deadline:
            return ()
        if not _rebooks(moved) and not _visits(visit.subject, due.subject):
            return ()
        number = uuid5(moved.event_id, "deadline")
        left = _reading(number, moved.digest, notice.occurred_at, due, rebook=True)
        return (left.model_copy(update={"notification_id": moved.notification_id}),)

    async def _close_stale(self, owner: Scope, about: Receipt) -> None:
        """일정이 바뀌어 숨은 제안을 닫는다. 남겨 두면 답할 수 없으면서 같은 일의 다음 문자까지 막는다.

        희망 시간이 차서 숨은 제안은 그 시간이 다시 비면 되돌아온다. 그래서 지금 판단하는 접수(about)가 같은
        일을 말할 때만 닫고 남은 시간으로 다시 돕는다. 확인이나 전화를 맡긴 제안은 보류 중이므로 닫지 않는다.
        """
        agenda = Agenda(self.storage.store, owner)
        told = about.periods.facts and about.periods.facts.starts_at
        for record in await asyncio.to_thread(self.store.unresolved, owner):
            number = record.proposal.proposal_id
            try:
                _, receipt = await self._row(owner, number)
            except ProposalNotRegistered:
                continue
            if receipt.periods.windows and not _same_visit(receipt, record.deadline, about):
                continue
            if await self.current(owner, number):
                continue
            basis = await self.proposals.inspect(owner, number)
            if basis.hold_state != "clear":
                continue
            close = self.store.expire_proposal
            # 본인이 예약을 옮기거나 지운 뒤 같은 시각의 안내가 늦게 오면 해결한 일로 닫는다. 다른 알림이 왔을
            # 때는 만료만 시킨다. 잠깐 옮긴 것이면 되돌린 뒤의 안내에서 다시 도와야 한다. 안내한 예약이 그
            # 시각에 적혀 있을 때도 이름만 바꿔 다시 적은 것일 수 있어 만료만 시킨다. 문의처를 더해 이어진
            # 제안이 있으면 전화로 옮긴 것일 수 있어, 해결됐는지는 그 제안에서 정한다.
            facts = basis.source.facts
            if told and facts.starts_at == told and basis.state != "superseded":
                moved = await _moved_by_user(agenda, receipt, facts)
                if moved and await _registered(agenda, about.periods.facts) is None:
                    close = self.store.resolve_proposal
            await asyncio.to_thread(close, owner, number)

    async def _judge(self, owner: Scope, receipt: Receipt) -> None:
        """알림에서 뽑은 일을 본인 일정과 비교한다. 문의처를 몰라도 겹치거나 급하면 먼저 알린다."""
        facts = told = receipt.periods.facts
        agenda, calendar, later = Agenda(self.storage.store, owner), None, None
        if facts.deadline and await self._going(owner, receipt, facts):
            told = facts.model_copy(update={"deadline": None})
        if facts.starts_at and facts.starts_at > now():
            start = facts.starts_at
            end = start + timedelta(days=1)
            calendar = await agenda.snapshot(TimeWindow(start=start, end=end))
            # 여행처럼 하루보다 긴 예약이 이미 일정에 있으면 끝까지 읽어야 겹치는지 알 수 있다.
            last = max(
                (e.window.end for e in calendar.events if e.window.start == start), default=end
            )
            if last > end:
                calendar = await agenda.snapshot(TimeWindow(start=start, end=last))
        event = Event(
            scope=owner,
            event_id=receipt.event_id,
            resource_id=str(receipt.calendar_id),
            revision=str(receipt.revision),
            occurred_at=receipt.occurred_at,
            source="notification",
            event_type="notification",
            payload=told.model_dump(mode="json"),
        )
        if proposal := await self.proposals.evaluate(event, calendar):
            if proposal.kind == "schedule_conflict":
                # 모델이 같은 예약이라고 답한 일정이 있으면 제안의 근거에 그 이름이 적혀 있다.
                basis = await self.proposals.inspect(owner, proposal.proposal_id)
                if plan := await _registered(agenda, basis.source.facts):
                    link = self.store.link, owner, receipt, plan.event_id, plan.revision
                    await asyncio.to_thread(*link)
            self.outbox.changed.set()
        elif facts.deadline:
            later = self.proposals.review_at(facts, facts.deadline)
            # 갈 날이 있어 조용할 뿐이면 마감까지 남겨 둔다. 그 일정을 옮기거나 지우면 다시 본다.
            if later is None and told.deadline is None and facts.deadline > now():
                later = facts.deadline
        await asyncio.to_thread(self.store.reviewed, owner, receipt, later)

    async def _suggest_time(self, owner: Scope, deadline: datetime) -> TimeWindow | None:
        hour = await appointment_hour(MemoryStore(self.storage.store, owner))
        if hour is None:
            return None
        at = now().astimezone(ZoneInfo("Asia/Seoul"))
        start = (at + timedelta(days=1)).replace(hour=hour, minute=30, second=0, microsecond=0)
        if start + timedelta(minutes=30) > deadline:
            return None
        candidates = []
        for offset in range(7):
            proposed = start + timedelta(days=offset)
            end = proposed + timedelta(minutes=30)
            if end > deadline:
                break
            candidates.append(TimeWindow(start=proposed, end=end))
        agenda = Agenda(self.storage.store, owner)
        entries = await agenda.entries(TimeWindow(start=start, end=candidates[-1].end))
        available = available_windows(candidates, [e for e in entries if e.window], at)
        return available[0] if available else None

    async def view(self, owner: Scope, proposal: Proposal) -> ProposalView:
        row, receipt = await self._row(owner, proposal.proposal_id)
        facts = _told(row, receipt)
        if not facts and not checkup_only(receipt):
            return ProposalView(**proposal.model_dump())
        agenda = Agenda(self.storage.store, owner)
        if facts:
            item = await _plan(agenda, receipt, facts)
            deadline = facts.deadline
            if item and item.deadline:
                deadline = min(deadline, item.deadline)
            preferred = None
            if memory_enabled() and deadline and facts.subject == "건강검진":
                preferred = await self._suggest_time(owner, deadline)
            needed = InquiryNeeded(
                preferred_window=preferred,
                subject=facts.subject,
                starts_at=facts.starts_at,
                deadline=deadline,
                ends_at=facts.starts_at is not None and item is None,
            )
            return ProposalView(**proposal.model_dump(), inquiry_needed=needed)
        entry = await agenda.get(receipt.calendar_id)
        available = bool(
            entry.revision == receipt.revision
            and entry.inquiry
            and allowed_destination(entry.inquiry.phone_number, required=True)
        )
        return ProposalView(**proposal.model_dump(), checkup_eligible=available)

    async def complete(
        self,
        owner: Scope,
        proposal_id: UUID,
        body: ProposalInquiry,
        *,
        usage_key_id: UUID | None = None,
        log_key_id: UUID | None = None,
    ) -> Proposal:
        """사용자가 확인한 문의처로 본인 일정을 등록하고, 문의할 수 있는 새 제안으로 바꾼다.

        새 제안은 앞의 제안과 같은 일로 이어진다. 유효하거나 맡긴 동안에는 다른 문자가 알려도 또 제안하지
        않는다. 답하지 않은 채 첫 희망 시간이 지났으면 남은 시간이나 고친 내용으로 다시 등록할 수 있다.
        """
        row, receipt = await self._row(owner, proposal_id)
        facts = _told(row, receipt)
        if facts is None:
            raise HTTPException(409, "이미 문의처가 있는 제안입니다.")
        digest = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        async with self._locks.setdefault(owner, asyncio.Lock()):
            source, saved = await self._registration(owner, proposal_id)
            if not saved:
                row, receipt = await self._row(owner, source)
                if receipt.periods.windows:
                    # 답 없이 끝난 제안에서 이어 간다. 기한 대신 겹친 일정을 보고, 예약은 등록할 때 확인한다.
                    valid = await self._still_clashing(owner, row)
                else:
                    valid = await self.current(owner, source)
                if not valid:
                    raise HTTPException(409, _CHANGED)
                async with Agenda.edit(self.storage.store, owner) as agenda:
                    new = await self._enroll(agenda, source, receipt, facts, body, digest)
                    await self._check_held(agenda, owner, row, new, body.inquiry.phone_number)
                self.storage.evidence_changed(owner)
                saved = await asyncio.to_thread(self.store.receive, owner, source, (new,))
            (saved,) = saved
            if saved.digest != digest:
                raise HTTPException(409, "이미 다른 문의처를 등록했습니다.")
            if saved.review_at:
                with using(self._usage(owner, usage_key_id, log_key_id)):
                    await self._review_once(owner, saved, announce=False)
            rows = await asyncio.to_thread(self.store.sources, owner, (saved.event_id,))
            if not rows:
                # 끝나는 시각을 알고 보니 겹치지 않는다. 나중에 정말 겹치면 다시 알린다.
                raise HTTPException(409, "겹치지 않아 더 도울 일이 없습니다.")
            if await self.proposals.missed(owner, rows[0].proposal_id):
                # 그 뒤에 나온 제안이 있어 이어 가지 않았다. 확인할 수 없는 옛 번호를 돌려주지 않는다.
                raise HTTPException(409, _CHANGED)
        return await self.proposals.get_proposal(owner, rows[0].proposal_id)

    async def _check_held(
        self, agenda: Agenda, owner: Scope, row, receipt: Receipt, number: str
    ) -> None:
        """확정도 맡길 수 있는 번호면 앞선 전화가 잡았을 수 있는 시간은 저장하기 전에 다시 고르게 한다.

        그대로 저장하면 시간만 물을 수 있는데, 물은 뒤에는 이 예약으로 다시 전화하지 않아 일을 끝낼 수 없다.
        이미 일정에 있어 제안에서 빠질 시간은 보지 않는다. 남은 시간으로는 확정까지 맡길 수 있다.
        """
        windows = receipt.periods.windows
        _, events = await agenda.context(receipt.calendar_id, windows)
        slots = available_windows(windows, events, now())
        resources = self._resources(owner, row, receipt)
        phone = KatBookingPhone(
            self.phone, owner, resources, inquiry_numbers=frozenset({number}), now=now
        )
        if phone.held_by(resources.refs, slots) == "other":
            raise HTTPException(
                422,
                "앞서 맡긴 전화로 잡았거나 잡을 수 있는 시간과 겹쳐요. 겹치지 않는 희망 시간을 골라 주세요.",
            )

    async def _registration(self, owner: Scope, source: UUID) -> tuple[UUID, list[Receipt]]:
        """이 제안에 문의처를 더한 마지막 접수. 그것으로 만든 제안도 답 없이 끝났으면 거기에 새로 더한다."""
        saved = await asyncio.to_thread(self.store.receive, owner, source)
        while saved:
            rows = await asyncio.to_thread(self.store.sources, owner, (saved[0].event_id,))
            if not rows:
                break
            made = rows[0].proposal_id
            following = await asyncio.to_thread(self.store.receive, owner, made)
            if not following and not await self.proposals.lapsed(owner, made):
                break
            source, saved = made, following
        return source, saved

    @staticmethod
    async def _enroll(
        agenda: Agenda,
        proposal_id: UUID,
        receipt: Receipt,
        facts: NotificationFacts,
        body: ProposalInquiry,
        digest: str,
    ) -> Receipt:
        # 일정에 날짜만 적혀 있어도 알림에 명시한 시각 이후로는 문의하지 않는다.
        if facts.deadline and body.inquiry.windows[-1].end > facts.deadline:
            raise HTTPException(422, "마감 전의 희망 시간을 등록하세요.")
        if receipt.periods.windows:
            item = await _registered(agenda, facts)
            changed = item is None or item.event_id != receipt.calendar_id
        else:
            item = await _plan(agenda, receipt, facts)
            changed = item is None and receipt.calendar_id != receipt.event_id
        # 알린 예약을 사용자가 옮기거나 지웠으면 옛 시각으로 되살리지 않는다.
        if changed:
            raise HTTPException(409, _CHANGED)
        event_id = item.event_id if item else uuid5(proposal_id, "agenda")
        window, start = item.window if item else None, facts.starts_at
        if start and window is None:
            if body.ends_at is None or not start < body.ends_at <= start + timedelta(days=1):
                raise HTTPException(422, "예약이 끝나는 시각을 확인하세요.")
            window = TimeWindow(start=start, end=body.ends_at)
        try:
            # 저장하고 나면 번호를 고칠 화면이 없고, 확인이 끝난 일은 다시 제안하지 않는다.
            if not allowed_destination(body.inquiry.phone_number):
                raise HTTPException(
                    422,
                    "지금은 이 번호로 전화할 수 없어요. 번호를 확인하거나 예약처에 직접 문의해 주세요.",
                )
            draft = AgendaWrite(
                title=item.title if item else facts.subject,
                window=window,
                deadline=item.deadline if item else facts.deadline,
                inquiry=body.inquiry,
                expected_revision=item.revision if item else None,
            )
            item = await agenda.put(event_id, draft)
        except AgendaConflict:
            raise HTTPException(409, "일정이 바뀌었습니다. 다시 확인하세요.") from None
        except ValueError:
            raise HTTPException(422, "문의할 번호와 마감 전의 희망 시간을 확인하세요.") from None
        # 같은 트랜잭션에서 방금 쓴 일정 자체와 겹치는 구간 및 저장 중 지난 시각을 제외한다.
        return await _receipt(
            agenda, item, proposal_id, digest, receipt.occurred_at, rebook=_rebooks(receipt)
        )

    async def _evaluate(
        self, owner: Scope, receipt: Receipt, *, announce: bool = True
    ) -> Receipt | None:
        """판단 전에 일정이 갱신되면 같은 검토 차례에서 이어 볼 최신 접수를 돌려준다."""
        await self._close_stale(owner, receipt)
        agenda = Agenda(self.storage.store, owner)
        if not receipt.periods.windows:
            # 알림을 받은 뒤 사용자가 문의처를 등록해 두었으면 다시 묻지 않는다.
            item = await _registered(agenda, receipt.periods.facts)
            if latest := item and await _latest(agenda, receipt, item):
                # 아직 이르면 다시 볼 시각만 정한다. 글에서 읽은 업무명과 마감을 지금 덮어쓰면, 기다리는 사이
                # 그 일정을 지우고 새로 등록했을 때 이 알림이 말한 일을 다시 찾지 못한다.
                if later := await self._too_early(agenda, latest, item):
                    return await asyncio.to_thread(self.store.reviewed, owner, receipt, later)
                if await asyncio.to_thread(self.store.renew, owner, receipt, latest):
                    return latest
            return await self._judge(owner, receipt)
        # 사용자가 문의처를 더한 접수의 번호는 앞 제안의 번호다. 앞 제안을 닫아야 새 제안이 같은 일로
        # 이어진다. 해결된 것은 아니어서, 문의를 끝내지 않고 희망 시간이 지나면 다시 도울 수 있다.
        # 여기서 닫으면 저장하다 중단돼도 뒤에서 이어 간다. 알림의 접수에는 맞는 제안이 없다.
        await asyncio.to_thread(self.store.expire_proposal, owner, receipt.notification_id)
        before = await asyncio.to_thread(self.store.get_proposal, owner, receipt.notification_id)
        original = receipt.periods.original
        try:
            item, events = await agenda.context(
                receipt.calendar_id, receipt.periods.windows + ((original,) if original else ())
            )
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
            return await asyncio.to_thread(self.store.reviewed, owner, receipt, None)
        next_time = None
        if item.revision != receipt.revision:
            # 버전은 제안한 뒤에만 고정한다. 그 전에 고친 일정은 지금 내용으로 이어서 본다.
            latest = await _latest(agenda, receipt, item)
            if latest and await asyncio.to_thread(self.store.renew, owner, receipt, latest):
                return latest
        else:
            if checkup_only(receipt) and not unique_checkup(item, events):
                return await asyncio.to_thread(self.store.reviewed, owner, receipt, None)
            # 재기동 사이 지나간 구간이나 다른 일정이 차지한 구간은 제시하지 않는다.
            at = now()
            slots = available_windows(receipt.periods.windows, events, at)
            if not slots:
                last = receipt.periods.windows[-1].start
                retry = min(last, at + timedelta(minutes=5)) if at < last else None
                await asyncio.to_thread(self.store.reviewed, owner, receipt, retry)
                return
            facts = NotificationFacts(
                subject=item.title,
                starts_at=original.start if original else None,
                deadline=item.deadline,
            )
            event = Event(
                scope=owner,
                event_id=receipt.event_id,
                resource_id=str(item.event_id),
                revision=str(item.revision),
                occurred_at=receipt.occurred_at,
                source="notification",
                event_type="notification",
                payload=facts.model_dump(mode="json"),
            )
            calendar = (
                CalendarSnapshot(
                    account_id=agenda.account, period=original, synced_at=now(), events=events
                )
                if original
                else None
            )
            next_time = self.proposals.review_at(facts, slots[0].start)
            if next_time is None and facts.deadline and await self._going(owner, receipt, facts):
                next_time = facts.deadline  # 그 방문을 옮기거나 지우면 다시 본다.
            elif next_time is None:
                periods = receipt.periods.model_copy(update={"windows": slots})
                if await asyncio.to_thread(self.store.prepare_offer, owner, receipt, periods):
                    await self.proposals.evaluate_calendar(
                        event,
                        calendar,
                        until=slots[0].start,
                        announce=announce,
                        answered=before and before.conflict,
                    )
                    self.outbox.changed.set()
        await asyncio.to_thread(self.store.reviewed, owner, receipt, next_time)

    async def _too_early(
        self, agenda: Agenda, receipt: Receipt, item: AgendaEntry
    ) -> datetime | None:
        """등록한 마감과 남은 희망 시간으로 보아 아직 알리기 이르면 다시 볼 시각."""
        _, events = await agenda.context(item.event_id, receipt.periods.windows)
        slots = available_windows(receipt.periods.windows, events, now())
        facts = NotificationFacts(subject=item.title, deadline=item.deadline)
        return self.proposals.review_at(facts, slots[0].start) if slots else None

    async def _accept(
        self, owner: Scope, notice: IncomingNotification, nid: UUID, digest: str
    ) -> tuple[Receipt, ...]:
        if notice.occurred_at > now() + timedelta(minutes=1):
            raise HTTPException(422, "알림이 도착한 시각을 확인하세요.")
        agenda = Agenda(self.storage.store, owner)
        rebook = asks_rebooking(notice.excerpt)
        # 예약을 옮기거나 취소했다는 글일 수 있다. 새 때를 읽지 못하면 앞서 안 방문을 갈 날로 믿지 않는다.
        lost = may_drop_booking(notice.excerpt)

        async def link(
            items: list[AgendaEntry], checkup: NotificationFacts | None = None
        ) -> tuple[Receipt, ...]:
            # 적힌 시각으로도 가려지지 않은 '치과 예약'과 '아이 치과 예약'은 어느 쪽인지 짐작하지 않는다.
            titles = [_text(item.title) for item in items]
            if any(one in other for one, other in permutations(titles, 2)):
                raise HTTPException(422, _READ_ERRORS[422])
            linked = []
            for item in items:
                try:
                    linked.append(
                        await _receipt(
                            agenda,
                            item,
                            nid,
                            digest,
                            notice.occurred_at,
                            checkup=checkup,
                            rebook=rebook or (lost and not item.window),
                        )
                    )
                except HTTPException as exc:
                    # 지난 일정이거나 희망 시간이 남지 않았다. 글을 읽어 시간을 다시 묻는다.
                    if notice.calendar_event_id or exc.status_code != 422:
                        raise
            return tuple(linked)

        if facts := _device_facts(notice):
            # 시연용 알림도 같은 원본과 대조한다. 알림 자체는 충돌이나 발신의 근거가 아니다.
            checkup = facts if checkup_reservation(facts.subject) else None
            item = await _registered(agenda, facts, checkup_sms=checkup is not None)
            if item and item.inquiry and (linked := await link([item], checkup)):
                return linked
            read = _reading(nid, digest, notice.occurred_at, facts, booked=bool(facts.starts_at))
            # 검진 예약의 원본·문의처·빈 시간이 불분명하면 새 일정을 만들거나 번호를 묻지 않는다. 그 전에 가기로
            # 했다는 것만 남겨 검진 마감을 재촉하지 않는다.
            if checkup:
                read = read.model_copy(update={"review_at": None})
            known = await asyncio.to_thread(self.store.known, owner)
            if facts.starts_at and any(_tells_again(facts, one) for one in known):
                return read, *await self._left_over(owner, notice, read)
            return (read,)

        items, unsure = [], []
        # 광고나 취소를 알리는 글에 이름이 있다고 그 일정이 겹친다고 알리지 않는다. 취소하면서 새 시각을
        # 함께 알렸는지는 글에서 읽는다.
        if notice.calendar_event_id or names_a_plan(notice.excerpt):
            items, unsure = await _match(agenda, notice)
        if linked := await link(items):
            return linked
        read = await read_notice(notice.excerpt, notice.occurred_at)
        facts = None if isinstance(read, Unread) else read
        if read is Unread.NO_TIME and not items:
            # 적힌 시각이 예약 시각이 아니라 진료 시간이었다. 이름과 날짜로 잇는다.
            if linked := await link(unsure):
                return linked
            items = unsure
        if items and read not in (Unread.IGNORED, Unread.CANCELLED):
            # 이름과 날이 맞지만 희망 시간이 남지 않은 일정이다. 새 시각을 알리는 글이 아니면 적어 둔 이름과
            # 시각으로 판단한다. 모델이 취소로 읽었거나 해석하지 못한 글은 그 일정을 알리는 글로 보지 않는다.
            plan = min(items, key=lambda i: i.window.start if i.window else i.deadline)
            start = plan.window and plan.window.start
            # 마감만 적어 둔 일이어도 예약한 시각을 알려 왔으면 그 시각의 충돌을 본다.
            told = facts and (facts.starts_at or (None if start else facts.deadline))
            if told in (None, start or plan.deadline):
                facts = NotificationFacts(
                    subject=plan.title, starts_at=start, deadline=plan.deadline
                )
                rebook = rebook or (lost and not start)
                return (_reading(nid, digest, notice.occurred_at, facts, rebook=rebook),)
        item = await _registered(agenda, facts) if facts else None
        if item and item.inquiry and (linked := await link([item])):
            return linked
        moved = says_moved(notice.excerpt)
        told = [item for item in unsure if facts and _tells(item, facts, moved=moved)]
        if linked := await link(told):
            return linked
        starts, shifted = facts and facts.starts_at, moves_booking(notice.excerpt)
        known = await asyncio.to_thread(self.store.known, owner)
        # 같은 이름의 예약을 다시 알렸으면 이제 그때 간다. 옮겼는데 새 때나 이름을 모르면 앞의 예약을 잊는다.
        again = bool(starts) and not rebook and any(_tells_again(facts, one) for one in known)
        called = any(
            _calls_off(notice, one) and may_book(one.periods.facts.subject, notice.excerpt)
            for one in known
        )
        rebook = rebook or read is Unread.CANCELLED
        if facts is None:
            rebook = rebook or lost or any(_tells_another_day(notice, one) for one in known)
            facts = await self._reopened(owner, notice) if rebook else None
        elif shifted and not again:
            rebook = rebook or called or not starts
        booked, occurred = again or says_booked(notice.excerpt), notice.occurred_at
        found = _reading(nid, digest, occurred, facts, rebook=rebook, booked=booked)
        if starts and (rebook or again or shifted):
            return found, *await self._left_over(owner, notice, found)
        return (found,)

    async def receive(
        self,
        owner: Scope,
        notice: IncomingNotification,
        *,
        usage_key_id: UUID | None = None,
        log_key_id: UUID | None = None,
    ) -> Received:
        if notice.source in (_DEMO_SOURCE, "hearts-android-v1.messages"):
            if (notice.source == _DEMO_SOURCE) != (demo_round(owner) is not None):
                raise ResourceReadError("not_found")
        if not await asyncio.to_thread(self.store.registered, owner, notice.device_id):
            raise ResourceReadError("not_found")
        nid = uuid5(account_id(owner), str(notice.request_id))
        digest = hashlib.sha256(notice.model_dump_json().encode()).hexdigest()
        with using(self._usage(owner, usage_key_id, log_key_id)):
            # 같은 접수의 동시 재요청만 기다린다. 다른 알림의 모델 대기는 서로 독립이다.
            async with self._reading_locks.setdefault((owner, nid), asyncio.Lock()):
                receipts = await asyncio.to_thread(self.store.receive, owner, nid)
                pending = self._unsaved_reads.get(nid)
                if pending and not receipts and pending[2] > now():
                    prior_digest, status, expires = pending
                    if prior_digest != digest:
                        raise HTTPException(409, "같은 요청 ID에 다른 알림을 보낼 수 없습니다.")
                    failed = _reading(nid, digest, notice.occurred_at, None).model_copy(
                        update={"revision": _failed_read(nid, status), "expires_at": expires}
                    )
                    receipts = await asyncio.to_thread(self.store.receive, owner, nid, (failed,))
                self._unsaved_reads.pop(nid, None)
                try:
                    with observe_submission() as submitted:
                        new = () if receipts else await self._accept(owner, notice, nid, digest)
                    async with self._locks.setdefault(owner, asyncio.Lock()):
                        receipts = await asyncio.to_thread(self.store.receive, owner, nid, new)
                        for receipt in receipts:
                            _check_reading(receipt, digest)
                        for receipt in receipts if new else ():
                            due = receipt.periods.facts and receipt.periods.facts.deadline
                            if due and moves_deadline(notice.excerpt, due, notice.occurred_at):
                                await asyncio.to_thread(self.store.replace_deadline, owner, receipt)
                        if new:
                            if any(map(_rebooks, receipts)):
                                for one in await asyncio.to_thread(self.store.known, owner):
                                    if one.notification_id != nid and _calls_off(notice, one):
                                        # 잡힌 예약이라는 표시만 지운다.
                                        plain = one.calendar_id, one.event_id
                                        await asyncio.to_thread(self.store.link, owner, one, *plain)
                            await self._keep_visits(owner)
                            if any(_rebooks(one) or _books(one) for one in receipts):
                                self._edited.add(
                                    owner
                                )  # 갈 날이 있어 조용히 넘긴 마감을 다시 본다.
                        for receipt in receipts:
                            if receipt.review_at and receipt.review_at <= now():
                                await self._evaluate_soon(owner, receipt)
                except (*_REVIEW_ERRORS, HTTPException, asyncio.CancelledError) as error:
                    if receipts or not submitted.attempted:
                        raise
                    # 판독 후 일정 조회·연결에 실패해도 같은 발췌를 다시 보내지 않는다.
                    status = (
                        error.status_code
                        if isinstance(error, HTTPException) and error.status_code in _READ_ERRORS
                        else 503
                    )
                    failed = _reading(nid, digest, notice.occurred_at, None)
                    failed = failed.model_copy(update={"revision": _failed_read(nid, status)})
                    self._unsaved_reads[nid] = (digest, status, failed.expires_at)
                    try:
                        await asyncio.to_thread(self.store.receive, owner, nid, (failed,))
                    except _REVIEW_ERRORS:
                        if isinstance(error, asyncio.CancelledError):
                            raise error from None
                        raise UnconfirmedRead from None
                    self._unsaved_reads.pop(nid, None)
                    if isinstance(error, (asyncio.CancelledError, HTTPException)):
                        raise
                    raise UnconfirmedRead from None
            rows = await asyncio.to_thread(
                self.store.sources, owner, tuple(r.event_id for r in receipts)
            )
            return Received(event_id=nid, proposal_ids=[row.proposal_id for row in rows])

    def _usage(
        self, owner: Scope, usage_key_id: UUID | None = None, log_key_id: UUID | None = None
    ):
        """서버와 키의 하루 한도에 이 호출도 센다. 요청 없이 다시 볼 때는 백그라운드 한도를 쓴다."""
        call = uuid4()
        tracker = UsageTracker(
            log=RunLog(call, call, key_id=log_key_id),
            quotas=self.storage.quotas,
            background=usage_key_id is None,
        )
        if self.storage.records:
            tracker.record = self.storage.records.bind(owner, call)
        if usage_key_id is not None:
            tracker.quota_subject = QuotaSubject.key(usage_key_id)
            tracker.meter = self.storage.usage, usage_key_id
        return tracker

    async def _review_once(
        self, owner: Scope, receipt: Receipt, timeout: float | None = None, *, announce: bool = True
    ) -> None:
        # renew가 보존하고 reviewed가 대조하는 같은 검토 차례를 사용한다.
        key = (account_id(owner), receipt.event_id, receipt.review_at)
        if key in self._unsaved_reviews:
            await asyncio.to_thread(self.store.reviewed, owner, receipt, None)
            self._unsaved_reviews.pop(key, None)
            return
        try:
            with observe_submission() as submitted:
                async with asyncio.timeout(timeout):
                    while latest := await self._evaluate(owner, receipt, announce=announce):
                        receipt = latest
        except (*_REVIEW_ERRORS, asyncio.CancelledError) as error:
            # 모델 대기 중 취소나 응답 뒤 저장 실패를 다음 모델 판단으로 넘기지 않는다.
            if not submitted.attempted and not isinstance(error, Unanswered):
                raise
            self._unsaved_reviews[key] = receipt.expires_at
            try:
                await asyncio.to_thread(self.store.reviewed, owner, receipt, None)
            except _REVIEW_ERRORS:
                if isinstance(error, asyncio.CancelledError):
                    raise error from None
                raise
            self._unsaved_reviews.pop(key, None)
            if isinstance(error, asyncio.CancelledError) or not announce:
                raise
            logger.warning("전송한 예약 판단을 확인하지 못해 같은 입력의 재질문을 중단했습니다.")

    async def _evaluate_soon(self, owner: Scope, receipt: Receipt) -> None:
        """접수 후 미시작 판단만 뒤로 미룬다."""
        try:
            await self._review_once(owner, receipt, _JUDGE_TIMEOUT)
        except _REVIEW_ERRORS:
            logger.warning("접수한 알림의 판단을 뒤로 미뤘습니다.")

    async def review_due(self):
        at = now()
        self._unsaved_reads = {k: v for k, v in self._unsaved_reads.items() if v[2] > at}
        self._unsaved_reviews = {k: v for k, v in self._unsaved_reviews.items() if v > at}
        # 조회하는 사이 또 고친 것은 다음 차례에 본다.
        edited, self._edited = self._edited, set()
        try:
            waiting = await asyncio.to_thread(self.store.due, edited)
        except sa.exc.SQLAlchemyError:
            self._edited |= edited
            raise
        for owner, receipt in waiting:
            try:
                async with self._locks.setdefault(owner, asyncio.Lock()):
                    # 기다리는 사이 알림 요청이 이미 판단했으면 같은 것을 또 묻지 않는다.
                    saved = await asyncio.to_thread(
                        self.store.receive, owner, receipt.notification_id
                    )
                    if receipt not in saved:
                        continue
                    with using(self._usage(owner)):
                        await self._review_once(owner, receipt)
            except _REVIEW_ERRORS:
                if (
                    account_id(owner),
                    receipt.event_id,
                    receipt.review_at,
                ) in self._unsaved_reviews:
                    logger.warning("예약 판단의 종료 기록만 다시 시도합니다.")
                    continue
                logger.warning("예약 제안 재확인을 연기했습니다.")
                wait = timedelta(minutes=1 if receipt.periods.windows else 10)
                await asyncio.to_thread(self.store.reviewed, owner, receipt, now() + wait)

    def entry_changed(self, owner: Scope) -> None:
        self._edited.add(owner)

    @asynccontextmanager
    async def delivering(self, checks):
        # 이전 실행 복원이 끝난 뒤부터 전송한다. 종료 시에는 승인 검증보다 워커를 먼저 닫는다.
        self.outbox.pending_views = checks.pending_views
        workers = [asyncio.create_task(self.run()), asyncio.create_task(self.outbox.run())]
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def run(self):
        while True:
            try:
                await self.review_due()
                await asyncio.to_thread(self.store.cleanup)
            except _REVIEW_ERRORS:
                logger.warning("예약 알림 저장소를 확인하지 못했습니다.")
            await asyncio.sleep(30)


@asynccontextmanager
async def running(storage: Storage, phone: PhoneService | None):
    if not isinstance(storage.store, RuntimeStore):
        yield None
        return
    async with AsyncExitStack() as stack:
        engine = booking_database()
        stack.push_async_callback(asyncio.to_thread, engine.dispose)
        store = BookingStore(engine, now)
        try:
            await asyncio.to_thread(store.check_setup)
        except sa.exc.SQLAlchemyError:
            logger.error(
                "예약 DB를 열 수 없습니다. 0005_device_claims 적용과 계정 권한을 확인하세요."
            )
            yield None
            return
        senders = {}
        for platform, sender_type in (("ios", APNs), ("android", FCM)):
            if sender := sender_type.from_env():
                senders[platform] = sender
                stack.push_async_callback(sender.close)
        outbox = BookingOutbox(store, engine, senders)
        # LangGraph 표와 같은 계정이 같은 스키마에 만든다. 실패해도 문의와 확정 전화는 계속한다.
        operations = PersistentOperationStore(storage.store.conn)
        try:
            await operations.setup()
        except (PsycopgError, TimeoutError) as exc:
            logger.error(
                "실행권 저장소를 열 수 없습니다. 예약을 확정해도 일정은 옮기지 않습니다. (%s)",
                type(exc).__name__,
            )
            operations = None
        booking = Booking(storage, store, outbox, phone, operations)
        outbox.current = booking.current
        storage.evidence_listeners.append(booking.entry_changed)
        stack.callback(storage.evidence_listeners.remove, booking.entry_changed)
        yield booking


router = APIRouter(
    tags=["예약 문의"],
    responses={
        404: {"description": "등록된 기기 또는 일정·제안이 없음"},
        409: {"description": "원본 변경 또는 요청 ID 충돌"},
        503: {"description": "예약 데이터 저장소 확인 실패"},
    },
)


async def _service(request: Request):
    if request.state.booking is None:
        raise HTTPException(503, "예약 저장소를 확인할 수 없습니다.")
    try:
        yield request.state.booking
    except ResourceReadError as exc:
        if exc.code in ("not_found", "revoked"):
            raise HTTPException(404, "기기 또는 일정·제안을 확인하세요.") from None
        raise HTTPException(503, "예약 근거를 확인하지 못했습니다.") from None
    except sa.exc.SQLAlchemyError:
        # 앱 전체 처리기까지 올라가면 멀쩡한 API 키 저장소의 장애로 답한다.
        raise HTTPException(503, "예약 저장소를 확인할 수 없습니다.") from None


Service = Annotated[Booking, Depends(_service)]


class OutdatedDevice(BaseModel):
    detail: str
    sequence: int = Field(description="마지막으로 처리한 순번")


_OUTDATED = {409: {"model": OutdatedDevice, "description": "이 기기의 더 최근 요청을 이미 처리함"}}


async def _change_device(change, *args) -> JSONResponse | None:
    """순번이 뒤처진 앱이 이어서 셀 수 있도록 409에 마지막으로 처리한 순번을 담는다."""
    try:
        await asyncio.to_thread(change, *args)
    except OutdatedRequest as exc:
        detail = "이 기기의 더 최근 요청을 이미 처리했습니다."
        body = OutdatedDevice(detail=detail, sequence=exc.sequence)
        return JSONResponse(body.model_dump(), status_code=409)
    return None


@router.put(
    "/devices/{device_id}",
    status_code=204,
    summary="기기 등록 또는 푸시 토큰 교체",
    responses=_OUTDATED,
)
async def register(request: Request, booking: Service, device_id: UUID, body: DeviceRegistration):
    pattern = (
        r"(?:[a-fA-F0-9]{2}){16,2048}" if body.platform == "ios" else r"[A-Za-z0-9_:.=-]{16,4096}"
    )
    if body.push_token is not None and (
        not re.fullmatch(pattern, body.push_token)
        or body.push_token == request.headers.get("x-api-key")
    ):
        raise HTTPException(422, "기기 푸시 토큰을 확인하세요.")
    if body.platform == "ios" and body.push_token:
        body = body.model_copy(update={"push_token": body.push_token.lower()})
    scope = request.state.scope
    outdated = await _change_device(booking.store.register_device, scope, device_id, body)
    if outdated is None:
        booking.outbox.changed.set()
    return outdated


@router.delete(
    "/devices/{device_id}", status_code=204, summary="내 기기 등록 해제", responses=_OUTDATED
)
async def unregister(
    request: Request,
    booking: Service,
    device_id: UUID,
    sequence: Annotated[
        DeviceSequence | None, Query(description="등록할 때 보내는 sequence와 이어지는 순번")
    ] = None,
):
    scope = request.state.scope
    return await _change_device(booking.store.unregister_device, scope, device_id, sequence)


@router.post("/notifications", status_code=202, summary="예약·마감에 관한 알림 접수")
async def receive(request: Request, booking: Service, body: IncomingNotification) -> Received:
    return await booking.receive(
        request.state.scope,
        body,
        usage_key_id=getattr(request.state, "usage_key_id", None),
        log_key_id=getattr(request.state, "log_key_id", None),
    )


@router.get("/proposals", summary="아직 유효한 내 제안 조회")
async def proposals(request: Request, booking: Service) -> list[ProposalView]:
    records = await asyncio.to_thread(booking.store.open_proposals, request.state.scope)
    return [
        await booking.view(request.state.scope, record.proposal)
        for record in records
        if await booking.current(request.state.scope, record.proposal.proposal_id)
    ]


@router.get("/proposals/{proposal_id}", summary="내 제안의 내용과 기한 조회")
async def get(request: Request, booking: Service, proposal_id: UUID) -> ProposalView:
    proposal = await booking.proposals.get_proposal(request.state.scope, proposal_id)
    if proposal.expires_at <= now() or not await booking.current(request.state.scope, proposal_id):
        # 다른 기기에서 확인을 시작한 제안도 여기로 온다. 만료나 변경이라고만 하면 사실이 아니다.
        raise HTTPException(409, "이미 확인을 시작했거나, 만료되었거나, 원본이 변경된 제안입니다.")
    return await booking.view(request.state.scope, proposal)


@router.put(
    "/proposals/{proposal_id}",
    summary="제안에 문의처와 희망 시간 더하기",
    description=(
        "`inquiry_needed`가 있는 제안에 사용자가 확인한 번호와 희망 시간을 보냅니다. 본인 일정에 저장하고 "
        "문의할 수 있는 새 제안을 돌려줍니다. 돌려받은 proposal_id로 확인을 요청하세요. 전화하지 않습니다."
    ),
)
async def complete(
    request: Request, booking: Service, proposal_id: UUID, body: ProposalInquiry
) -> Proposal:
    return await booking.complete(
        request.state.scope,
        proposal_id,
        body,
        usage_key_id=getattr(request.state, "usage_key_id", None),
        log_key_id=getattr(request.state, "log_key_id", None),
    )
