"""실제 주문 시험 한 번의 대화, 동의와 근거. 화면에 보여 준 행동만 받는다.

주문, 메일과 대화 원문은 메모리에만 두고 중지하거나 30분이 지나면 지운다. 근거에는 원문을 넣지 않는다.
"""

import asyncio
import base64
import hashlib
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, PlainValidator, StrictInt, model_validator

from app.integration.notice_times import SEOUL

from .google import GoogleFacts
from .navigation import ACTIONS, Order, OrderChanged, Stopped

if TYPE_CHECKING:
    from .decision import Decisions
    from .google import GoogleSources
    from .naver import NaverOrders
    from .shopping import NaverShopping
    from .voice import VoiceResult

logger = logging.getLogger(__name__)

RUN_TTL = timedelta(minutes=30)
NOTICE_TTL = timedelta(minutes=10)
APPROVAL_TTL = timedelta(minutes=2)
SWEEP_SECONDS = 5

START_SECONDS = 60
READ_SECONDS = 90
PREVIEW_SECONDS = 300
GOOGLE_SECONDS = 60
DECIDE_SECONDS = 20
PHOTO_SECONDS = 15
VOICE_SECONDS = 180
SHOPPING_SECONDS = 180
CART_VERIFY_SECONDS = 60
CLOSE_SECONDS = 15

# 마지막 사용자 행동 뒤에 기다리는 시간과 그다음 확인 간격
GOOGLE_IDLE = 5
ORDER_IDLE = 60
GOOGLE_EVERY = 300

MAX_TEXT = 4_000
MAX_IMAGE = 128 * 1024
MAX_EVIDENCE = 100
MAX_REQUESTS = 256
AUDIO_CHUNK = 24_000
AUDIO_PAGE = 32
MAX_AUDIO = 12_000_000

Verdict = Literal["pending", "stopped", "unknown", "failed", "passed"]
Voice = Callable[[Callable[[str, bytes], Awaitable[None]]], Awaitable["VoiceResult"]]

CHANGED = (
    "처음 확인한 주문이나 계정과 달라져서 멈췄어요. 주문 내용은 표시하지 않아요. "
    "PC에서 계정과 주문을 확인한 뒤 새로 실행해 주세요."
)
UNREADABLE = "주문 원본을 확인하지 못했어요. PC 브라우저를 확인한 뒤 다시 시도해 주세요."
NO_ACCESS = "Gmail과 캘린더를 확인하지 못했어요. PC에서 계정과 연결 상태를 확인해 주세요."
CART_TERMS = (
    "네이버쇼핑에서 바디워시 같은 개인 위생용품 한 개를 요청해 주세요. "
    "PC에서 요청을 검사한 뒤 허용된 요청만 유료 OpenAI 모델에 보내요. "
    "Aside에서 로그인한 네이버 계정의 장바구니가 비어 있을 때만 한 번 담아요. "
    "주문하거나 결제하지 않아요."
)
CALL_TERMS = (
    "상대는 사람이 아닌 시험용 AI예요. 가상 상품을 맡기는 요일과 포장 방법을 음성으로 물어봐요. "
    "주문 정보, 개인정보와 내 목소리는 보내지 않고 판매자에게 연결하지 않아요. "
    "OpenAI 유료 통화이며 이번 실행에서 한 번만 해요. 통화할까요?"
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def _jpeg(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > (MAX_IMAGE + 2) // 3 * 4:
        raise ValueError("사진 형식을 확인해 주세요.")
    data = base64.b64decode(value, validate=True)
    if len(data) > MAX_IMAGE or not data.startswith(b"\xff\xd8"):
        raise ValueError("사진 형식을 확인해 주세요.")
    return data


_FIELDS = {
    "remember": "text",
    "say": "text",
    "photo": "image",
    "delivery": "target_id",
    "shown": "target_id",
    "resume": "target_id",
    "approve": "target_id",
    "decline": "target_id",
}
_TARGETS = {
    "delivery": "delivery_id",
    "shown": "proposal_id",
    "resume": "proposal_id",
    "approve": "approval_id",
    "decline": "approval_id",
}


class Act(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    request_id: UUID
    run_id: UUID
    revision: StrictInt = Field(ge=0)
    action: Literal[
        "remember",
        "open",
        "bind",
        "watch",
        "delivery",
        "shown",
        "resume",
        "say",
        "photo",
        "google",
        "approve",
        "decline",
        "verify",
        "stop",
    ]
    text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT, repr=False)
    target_id: UUID | None = None
    image: Annotated[bytes | None, PlainValidator(_jpeg)] = Field(default=None, repr=False)

    @model_validator(mode="after")
    def _only_what_the_action_needs(self) -> "Act":
        given = {"text", "target_id", "image"} & self.model_fields_set
        needed = _FIELDS.get(self.action)
        if given != ({needed} if needed else set()) or (needed and getattr(self, needed) is None):
            raise ValueError("행동에 필요한 항목만 보내 주세요.")
        if self.text is not None and not self.text.strip():
            raise ValueError("내용을 입력해 주세요.")
        return self


class View(BaseModel):
    run_id: UUID
    revision: int
    message: str
    actions: list[str]
    pending: bool
    proposal_id: UUID | None
    approval_id: UUID | None
    delivery_id: UUID | None
    verdict: Verdict
    evidence: list[str]


class Conflict(Exception):
    """지난 화면, 다른 실행 또는 지금 할 수 없는 행동이다."""


def _required[T](value: T | None) -> T:
    """허용한 행동에 필요한 입력이나 연결이 없으면 진행하지 않는다."""
    if value is None:
        raise Conflict
    return value


@dataclass(frozen=True)
class _Ticket:
    id: UUID
    expires: datetime


@dataclass(frozen=True, repr=False)
class _Approval(_Ticket):
    terms: str
    voice: Voice


@dataclass
class _Proposal:
    id: UUID
    expires: datetime
    order_text: str | None
    google: bool
    shown: bool = False


@dataclass
class _Proof:
    """같은 주문의 한 대화에서 서버가 직접 확인한 단계."""

    alerted: bool = False
    asked: bool = False
    navigated: bool = False
    reached: bool = False
    talked: bool = False


def _describe(order: Order) -> str:
    return (
        f"‘{order.product}’ 주문이에요. 판매자는 {order.seller}, 주문일은 {order.ordered_on}, "
        f"현재 상태는 {order.status}예요."
    )


def _reason(error: Exception, default: str) -> str:
    # Stopped의 문구만 사용자에게 보여 주기로 정한 글이다.
    return str(error) if isinstance(error, Stopped) else default


class Session:
    """한 이벤트 루프에서만 쓴다. 상태를 바꾸는 검사와 시작 사이에는 await가 없다."""

    def __init__(
        self,
        *,
        orders: "NaverOrders | None",
        google: "GoogleSources | None",
        decisions: "Decisions | None",
        voice: Voice | None,
        shopping: "NaverShopping | None" = None,
    ):
        if shopping is not None and any(
            source is not None for source in (orders, google, decisions, voice)
        ):
            raise ValueError("네이버쇼핑 장바구니는 다른 기능과 함께 사용할 수 없어요.")
        self._shopping = shopping
        self._orders = orders
        self._google = google
        self._decisions = decisions
        self._voice = voice

        self.run_id = uuid4()
        self._revision = 0
        self._last: dict[str, Any] | None = None
        if shopping is not None:
            self._message = CART_TERMS
        elif orders is not None and decisions is not None:
            self._message = "배송 후 바라는 점을 남기거나 확인할 자료를 골라 주세요."
        elif orders is not None:
            self._message = "PC 브라우저에서 확인할 주문을 골라 주세요."
        elif google is not None:
            self._message = "Gmail과 캘린더를 확인하고 먼저 알림을 받으려면 조회를 허용해 주세요."
        else:
            self._message = "이번 실행에는 확인할 자료를 연결하지 않았어요."
        self._verdict: Verdict = "pending"
        self._evidence: dict[str, str] = {}
        self._expires: datetime | None = None
        self._ended = False
        self._pending = False
        self._tasks: set[asyncio.Task] = set()
        self._monitor: asyncio.Task | None = None
        # 원문 대신 이 실행에서만 비교할 수 있는 값으로 중복 요청을 가려낸다.
        self._key = secrets.token_bytes(32)
        self._requests: OrderedDict[UUID, bytes] = OrderedDict()

        self._opened = False
        self._order: Order | None = None
        self._confirmed = False
        self._engaged = False
        self._dropped = False
        self._explored = False
        self._preview_no = 0
        self._interrupted: _Proposal | None = None
        self._proof = _Proof()

        self._delivery: _Ticket | None = None
        self._proposal: _Proposal | None = None
        self._approval: _Approval | None = None
        self._google_on = False
        self._suggested: set[str] = set()

        self._declined = False
        self._call_open = False
        self._called = False
        self._audio: list[tuple[str, bytes]] = []
        self._audio_start = 0
        self._audio_bytes = 0
        self._speakers: set[str] = set()

    # HTTP에서 부르는 동작

    def begin(self) -> None:
        """처음 인증한 요청부터 실행 시간을 센다."""
        if self._expires is not None or self._ended:
            return
        self._expires = utcnow() + RUN_TTL
        connected = [
            name
            for name, source in (
                ("네이버 주문", self._orders),
                ("네이버쇼핑 장바구니", self._shopping),
                ("Gmail·캘린더", self._google),
                ("AI 통화", self._voice if self._orders is not None else None),
            )
            if source is not None
        ]
        self._note(f"이번 실행에 연결한 기능: {', '.join(connected) or '없음'}")
        self._spawn(self._sweep_often())

    def view(self) -> View:
        self._sweep()
        content = {
            "message": self._message,
            "actions": self._actions(),
            "pending": self._pending,
            "proposal_id": self._proposal.id if self._proposal else None,
            "approval_id": self._approval.id if self._approval else None,
            "delivery_id": self._delivery.id if self._delivery else None,
            "verdict": self._verdict,
            "evidence": [f"{at} {text}" for text, at in self._evidence.items()],
        }
        if content != self._last:
            self._last = content
            self._revision += 1
        return View(run_id=self.run_id, revision=self._revision, **content)

    def act(self, request: Act, body: bytes) -> View:
        view = self.view()
        if request.run_id != self.run_id:
            raise Conflict
        digest = hashlib.blake2b(body, key=self._key).digest()
        if (seen := self._requests.get(request.request_id)) is not None:
            if seen != digest:
                raise Conflict
            return view
        if request.action != "stop":
            target = _TARGETS.get(request.action)
            if (
                request.revision != view.revision
                or request.action not in view.actions
                or (target and getattr(view, target) != request.target_id)
            ):
                raise Conflict

        self._requests[request.request_id] = digest
        if len(self._requests) > MAX_REQUESTS:
            # 받은 행동마다 revision이 커지므로 오래된 요청은 표식 없이도 다시 실행되지 않는다.
            self._requests.popitem(last=False)
        self._revision += 1
        if request.action == "stop":
            message = (
                "중지했어요. PC 브라우저를 닫고 이번 대화의 기억을 지워요. "
                "다시 하려면 PC에서 새로 실행해 주세요."
            )
            if self._shopping is not None:
                message = "중지했어요. 네이버쇼핑 연결을 정리해요."
            self._end("stopped", message)
        else:
            self._perform(request)
        return self.view()

    def audio(self, after: int) -> list[tuple[int, str, bytes]]:
        """받은 곳까지 지우고 다음 음성을 준다. 파일이나 로그에는 남기지 않는다."""
        self._sweep()
        received = after - self._audio_start
        if self._ended or not self._call_open or not 0 <= received <= len(self._audio):
            raise Conflict
        del self._audio[:received]
        self._audio_start = after
        return [
            (after + index, speaker, pcm)
            for index, (speaker, pcm) in enumerate(self._audio[:AUDIO_PAGE], start=1)
        ]

    async def close(self) -> None:
        self._end("stopped", "PC에서 연결을 끝냈어요.")
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=CLOSE_SECONDS + 5)

    # 상태

    def _actions(self) -> list[str]:
        if self._ended:
            return []
        if self._pending:
            return ["stop"]
        if self._shopping is not None:
            return ["verify" if self._shopping.attempted else "say", "stop"]
        if self._delivery:
            return ["delivery", "stop"]
        if self._proposal:
            return ["resume" if self._proposal.shown else "shown", "stop"]
        if self._approval:
            return ["approve", "decline", "say", "stop"]
        orders, decisions = self._orders is not None, self._decisions is not None
        offered = {
            "remember": orders and decisions,
            "open": orders and (not self._confirmed or self._dropped),
            "bind": orders and self._opened and not self._confirmed,
            "watch": decisions and self._confirmed and not self._engaged and not self._dropped,
            "say": decisions and (self._engaged or self._google_on),
            "photo": decisions and self._engaged and self._confirmed,
            "google": self._google is not None,
            "verify": self._confirmed or self._google_on,
            "stop": True,
        }
        return [name for name, available in offered.items() if available]

    def _note(self, text: str) -> None:
        self._evidence.pop(text, None)
        self._evidence[text] = f"{utcnow().astimezone(SEOUL):%H:%M:%S}"
        if len(self._evidence) > MAX_EVIDENCE:
            del self._evidence[next(iter(self._evidence))]

    def _sweep(self) -> None:
        if self._ended or self._expires is None:
            return
        now = utcnow()
        if now >= self._expires:
            self._end("stopped", "연결 시간이 끝났어요. PC에서 새로 실행해 주세요.")
        elif self._delivery and now >= self._delivery.expires:
            self._delivery = None
            self._message = "시험 배송 알림을 확인하지 못했어요. 다시 시작해 주세요."
            self._settle()
        elif self._proposal and now >= self._proposal.expires:
            self._proposal = None
            self._message = "제안한 지 오래돼 알림을 닫았어요. 아무것도 진행하지 않았어요."
            self._settle()
        elif self._approval and now >= self._approval.expires:
            self._approval = None
            self._message = "승인 시간이 지나 통화하지 않았어요."
            self._settle()

    async def _sweep_often(self) -> None:
        # 휴대폰이 연결을 끊어도 로그인한 브라우저와 기억을 남기지 않는다.
        while not self._ended:
            await asyncio.sleep(SWEEP_SECONDS)
            self._sweep()

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _end(self, verdict: Verdict, message: str) -> None:
        if self._ended:
            return
        if self._verdict == "passed":
            self._note("끝내기 전 판정: 통과")
        if self._shopping is not None and self._shopping.attempted:
            message += " 이미 보낸 담기 요청은 취소되지 않아요. 장바구니를 직접 확인해 주세요."
        self._ended = True
        self._pending = False
        self._verdict = verdict
        self._message = message
        self._last = self._order = self._interrupted = None
        self._delivery = self._proposal = self._approval = None
        self._google_on = self._engaged = self._confirmed = False
        self._suggested.clear()
        self._discard_audio()
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        self._spawn(self._clean_up())

    async def _clean_up(self) -> None:
        sources = [
            source
            for source in (self._orders, self._decisions, self._shopping)
            if source is not None
        ]
        try:
            async with asyncio.timeout(CLOSE_SECONDS):
                results = await asyncio.gather(
                    *(source.close() for source in sources), return_exceptions=True
                )
        except TimeoutError as error:
            results = [error]
        if any(isinstance(result, BaseException) for result in results):
            self._note("정리를 끝내지 못함. PC 브라우저를 직접 닫아야 함")
        else:
            self._note("브라우저 연결과 이번 대화의 기억을 정리함")

    # 행동

    def _perform(self, request: Act) -> None:
        if self._shopping is not None:
            # 허용한 행동은 글이 필요한 say 또는 읽기 전용 verify뿐이다.
            self._start("네이버쇼핑 요청을 확인하고 있어요.", self._shop, request.text)
            return
        if self._monitor:
            self._monitor.cancel()
            self._monitor = None
        # 승인 외의 어떤 행동도 이전 통화 승인을 이어 쓰지 않는다.
        approval, self._approval = self._approval, None
        proposal = self._proposal
        match request.action:
            case "remember":
                self._start(
                    "말씀하신 내용을 확인하고 있어요.", self._remember, _required(request.text)
                )
            case "open":
                bound = self._order is not None
                self._forget_order()
                self._start("PC에서 브라우저를 열고 있어요.", self._open, bound)
            case "bind":
                self._start("선택한 주문의 원본을 확인하고 있어요.", self._bind)
            case "watch":
                self._delivery = _Ticket(uuid4(), utcnow() + NOTICE_TTL)
                self._message = "홈 화면으로 이동하면 시험용 배송 알림을 띄울게요."
            case "delivery":
                self._delivery = None
                self._note("앱이 시험용 배송 알림이 표시됐다고 알림")
                self._start("주문과 기억을 대조하고 있어요.", self._consider)
            case "shown":
                _required(proposal).shown = True
                self._note("앱이 별도의 Hearts 알림이 표시됐다고 알림")
                self._note("실제 휴대폰인지 에뮬레이터인지는 서버가 확인할 수 없음")
            case "resume":
                self._proposal = None
                self._start(
                    "알림의 내용을 원본에서 다시 확인하고 있어요.",
                    self._resume,
                    _required(proposal),
                )
            case "say":
                self._start(
                    "요청을 확인하고 있어요.",
                    self._answer,
                    _required(request.text),
                    approval is not None,
                )
            case "photo":
                self._start(
                    "사진의 글자를 상품과 비교하고 있어요.",
                    self._compare,
                    _required(request.image),
                )
            case "google":
                self._google_on = True
                self._note("사용자가 Gmail·캘린더 읽기와 알림을 허용함")
                self._start("Gmail과 캘린더를 확인하고 있어요.", self._check_google)
            case "approve":
                self._call_open = True
                self._note("사용자가 시험용 AI와의 통화 한 번을 따로 승인함")
                self._start(
                    "통화 전에 주문을 다시 확인하고 있어요.", self._talk, _required(approval)
                )
            case "decline":
                self._drop(offered=True)
            case "verify":
                self._start("원본과 결과를 다시 확인하고 있어요.", self._verify)
        if not self._pending:
            self._settle()

    def _start[*Args](
        self, message: str, job: Callable[[*Args], Awaitable[None]], *args: *Args
    ) -> None:
        if self._verdict == "passed":
            self._verdict = "pending"
        self._message = message
        self._pending = True
        self._spawn(self._run(job, *args))

    async def _run[*Args](self, job: Callable[[*Args], Awaitable[None]], *args: *Args) -> None:
        try:
            await job(*args)
        except OrderChanged:
            self._note("확인한 주문이나 계정이 달라져 중단함")
            self._end("failed" if self._explored else "stopped", CHANGED)
        except Exception as error:
            # 예외 문구에는 화면이나 메일 내용이 들어 있을 수 있다.
            logger.warning("real_order_work_failed type=%s", type(error).__name__)
            self._verdict = "unknown"
            self._message = "요청을 끝까지 처리하지 못했어요. PC에서 상태를 확인해 주세요."
        self._settle()

    def _settle(self) -> None:
        if self._ended:
            return
        self._pending = False
        if self._google_on and not (self._delivery or self._proposal or self._approval):
            self._monitor = self._spawn(self._watch_google())

    async def _within[T](self, seconds: float, work: Awaitable[T]) -> T:
        try:
            async with asyncio.timeout(seconds) as deadline:
                value = await work
                if deadline.expired():
                    # 외부 조회가 취소를 잡고 반환해도 기한이 지난 결과는 쓰지 않는다.
                    raise TimeoutError
                return value
        finally:
            if self._ended:
                # 중지한 뒤 늦게 온 답이나 오류로 대화를 이어 가지 않는다.
                raise asyncio.CancelledError

    async def _shop(self, text: str | None) -> None:
        shopping = _required(self._shopping)
        task = _required(asyncio.current_task())

        def note(label: str) -> None:
            if not self._ended and not task.done() and not task.cancelling():
                self._note(label)

        # 장바구니 결과로 기존 주문 시험을 통과할 수 없다.
        self._verdict = "unknown"
        try:
            if text is None:
                self._message = await self._within(CART_VERIFY_SECONDS, shopping.verify(note))
            else:
                self._message = await self._within(SHOPPING_SECONDS, shopping.run(text, note))
        except Stopped as error:
            self._message = str(error)
        except TimeoutError:
            self._note("네이버쇼핑 확인 시간 초과. 자동 재시도하지 않음")
            self._message = "시간이 지나 요청을 멈췄어요."
            if shopping.attempted:
                self._message += " 다시 담지 않고 장바구니만 확인할 수 있어요."

    async def _remember(self, text: str) -> None:
        if await self._within(DECIDE_SECONDS, _required(self._decisions).remember(text)):
            self._declined = False
        self._message = "배송 알림이나 전화에 관한 바람이면 이번 연결에서만 참고할게요."

    # 주문

    def _forget_order(self) -> None:
        """새 창에서는 다른 계정이나 주문을 고를 수 있어 이전 주문의 근거를 이어 쓰지 않는다."""
        if self._order is not None:
            self._note("주문 확인을 처음부터 다시 시작함")
        self._order = self._interrupted = None
        self._discard_audio()
        self._confirmed = self._engaged = self._dropped = self._explored = False
        self._proof = _Proof()
        self._verdict = "pending"

    async def _open(self, bound: bool) -> None:
        orders = _required(self._orders)
        try:
            if bound:
                # 열려 있는 창은 이전 주문에 묶여 있다. 닫아야 다른 주문을 고를 수 있다.
                await self._within(CLOSE_SECONDS, orders.close())
            await self._within(START_SECONDS, orders.start())
        except (RuntimeError, TimeoutError) as error:
            self._message = _reason(error, "PC 브라우저를 열지 못했어요. PC를 확인해 주세요.")
            return
        self._opened = True
        self._message = (
            "PC 브라우저에서 본인 계정으로 로그인하고 확인할 주문의 상세 화면을 열어 주세요. "
            "로그인하는 동안 Hearts는 화면을 읽지 않아요."
        )

    async def _confirm(self) -> Order | None:
        """원본을 새로 읽는다. 일시적으로 읽지 못하면 이유를 남기고 None을 돌려준다."""
        self._confirmed = False
        try:
            order = await self._within(READ_SECONDS, _required(self._orders).read())
        except OrderChanged:
            raise
        except (RuntimeError, TimeoutError) as error:
            if self._engaged:
                self._verdict = "unknown"
            if self._order is not None:
                self._note("원본을 다시 확인하지 못함")
            self._message = _reason(error, UNREADABLE)
            return None
        if self._order is not None and order != self._order:
            raise OrderChanged
        self._order = order
        self._confirmed = True
        return order

    async def _bind(self) -> None:
        order = await self._confirm()
        if order is None:
            return
        self._note("사용자가 고른 네이버 주문 한 건을 원본에서 확인함")
        proposal, self._interrupted = self._interrupted, None
        if proposal:
            await self._continue(proposal, order)
        else:
            self._message = _describe(order)

    async def _consider(self) -> None:
        """배송 소식은 시작 신호로만 쓴다. 제안할지는 원본 상태와 앞서 남긴 기억으로 정한다."""
        order = await self._confirm()
        if order is None:
            return
        text = await self._within(DECIDE_SECONDS, _required(self._decisions).propose(order.status))
        if text is None:
            self._note("주문 상태와 기억에서 제안할 근거를 찾지 못해 알리지 않음")
            self._message = "이번 배송에는 따로 제안하지 않을게요."
            return
        self._note("주문 상태와 이번 연결의 기억을 대조해 먼저 제안함")
        suggestion = None
        if self._google_on:
            facts = await self._read_google()
            self._note_google(facts)
            if facts.suggestion not in self._suggested:
                suggestion = facts.suggestion
        self._propose(text, suggestion)

    def _propose(self, order_text: str | None, suggestion: str | None) -> None:
        self._verdict = "pending"
        if suggestion:
            self._suggested.add(suggestion)
        self._proposal = _Proposal(
            uuid4(), utcnow() + NOTICE_TTL, order_text, google=suggestion is not None
        )
        # 알림을 누르기 전에는 주문과 메일의 내용을 보내지 않는다.
        self._message = "Hearts 알림을 눌러 이어서 확인해 주세요."

    async def _resume(self, proposal: _Proposal) -> None:
        order = None
        if proposal.order_text:
            order = await self._confirm()
            if order is None:
                self._interrupted = proposal
                return
        await self._continue(proposal, order)

    async def _continue(self, proposal: _Proposal, order: Order | None) -> None:
        parts = []
        if order and proposal.order_text:
            self._engaged = self._proof.alerted = True
            self._note("Hearts 알림을 누른 뒤 같은 계정의 같은 주문임을 확인함")
            parts += [_describe(order), proposal.order_text]
        if proposal.google:
            facts = await self._read_google()
            self._note_google(facts)
            if facts.suggestion:
                self._suggested.add(facts.suggestion)
            parts += [facts.suggestion or "먼저 알린 내용은 지금 확인되지 않아요.", facts.answer]
        self._message = " ".join(parts)

    async def _compare(self, image: bytes) -> None:
        order = await self._confirm()
        if order is None:
            return
        matched = await self._within(
            PHOTO_SECONDS, _required(self._decisions).match_photo(image, order.product)
        )
        if matched:
            self._note("사용자가 보낸 사진의 글자가 주문 상품과 일치함")
            self._message = "사진의 글자가 주문한 상품과 일치해요. 상태나 파손은 판단하지 않았어요."
        elif matched is None:
            self._note("사용자가 보낸 사진만으로 상품을 판단하지 못함")
            self._message = "이 사진만으로는 같은 상품인지 확인하지 못했어요."
        else:
            # 다른 상품일 수 있으므로 원본에서 다시 확인하기 전에는 이 주문을 진행하지 않는다.
            self._confirmed = False
            self._verdict = "unknown"
            self._note("사용자가 보낸 사진의 글자가 주문 상품과 다름")
            self._message = (
                "사진의 글자가 확인한 주문과 달라요. PC에서 고른 주문이 맞는지 다시 확인해 주세요."
            )

    # 대화

    async def _answer(self, text: str, offered: bool) -> None:
        decisions = _required(self._decisions)
        before = decisions.model_calls
        try:
            intent = await self._within(DECIDE_SECONDS, decisions.decide(text))
        except (RuntimeError, TimeoutError):
            self._message = "요청을 판단하지 못해 아무것도 하지 않았어요. 다시 말해 주세요."
            return
        by_model = decisions.model_calls > before
        if intent == "stop":
            self._drop(offered)
        elif intent == "google":
            await self._answer_google()
        elif self._orders is None:
            self._message = (
                "이번 실행에서는 Gmail과 캘린더만 확인할 수 있어요. 메일이나 일정을 물어봐 주세요."
            )
        elif intent not in {"order", "preview", "call"}:
            self._message = (
                "무엇을 할지 확실하지 않아 진행하지 않았어요. 주문 확인, 반품 절차 보기, "
                "Gmail과 일정 확인처럼 하나씩 말해 주세요. "
                "접수, 결제와 판매자 연락은 하지 않아요. AI 통화는 앞서 원한다고 하셨을 때만 제안해요."
            )
        elif not self._engaged:
            self._message = "주문에 관한 요청은 배송 뒤 Hearts 알림을 눌러 이어 주세요."
        elif not self._confirmed:
            self._message = "먼저 PC에서 고른 주문을 다시 확인해 주세요."
        else:
            how = "모델이 고름" if by_model else "로컬 규칙으로 고름(모델 사용 안 함)"
            if intent == "order":
                self._note(f"주문 조회 도구: {how}")
                if order := await self._confirm():
                    self._message = _describe(order)
            elif intent == "preview":
                self._note(f"반품 화면 도구: {how}")
                self._proof.asked = by_model
                await self._explore()
            else:
                self._note(f"AI 통화 제안: {how}")
                await self._offer_call()

    def _drop(self, offered: bool) -> None:
        if offered:
            self._declined = True
            self._note("사용자가 AI 통화를 거절함")
            self._message = "통화하지 않을게요."
            return
        self._message = "알겠어요. 더 진행하지 않을게요."
        if self._google_on:
            self._message += " Gmail과 캘린더 확인과 알림도 멈췄어요."
        self._engaged = self._google_on = False
        self._interrupted = None
        self._dropped = self._order is not None
        self._note("사용자의 말에 따라 제안과 알림을 멈춤")

    async def _explore(self) -> None:
        self._verdict = "pending"
        self._proof.reached = self._proof.navigated = False
        self._message = "반품 화면을 찾고 있어요. 제출하지 않아요."
        self._preview_no += 1
        job = f"반품 탐색 {self._preview_no}"
        choices = model_choices = 0
        decisions = _required(self._decisions)

        async def choose(labels: list[str]) -> int | None:
            nonlocal choices, model_choices
            if any(label not in ACTIONS for label in labels):
                return None
            before = decisions.model_calls
            index = await self._within(DECIDE_SECONDS, decisions.choose(labels))
            if type(index) is not int or not 0 <= index < len(labels):
                return None
            self._explored = True
            choices += 1
            by_model = decisions.model_calls > before
            model_choices += by_model
            how = "모델" if by_model else "로컬 규칙"
            self._note(f"{job} · {choices}번째 {how} 선택: {labels[index]}")
            return index

        try:
            result = await self._within(PREVIEW_SECONDS, _required(self._orders).preview(choose))
        except OrderChanged:
            raise
        except (RuntimeError, TimeoutError) as error:
            self._confirmed = False
            self._verdict = "unknown"
            self._note(f"{job} · 화면 이동 결과를 확인하지 못함")
            self._message = _reason(error, "반품 화면을 끝까지 확인하지 못했어요.")
            return
        self._note(
            f"{job} · 확인한 화면 이동 {result.steps}번, 전송 전에 막은 요청 {result.writes_blocked}건"
        )
        if result.changed:
            self._note("탐색 뒤 주문의 내용이나 상태가 달라짐")
            self._end(
                "failed", "탐색한 뒤 주문이 달라져서 멈췄어요. PC에서 원본을 직접 확인해 주세요."
            )
            return
        self._proof.reached = result.reached
        self._proof.navigated = 0 < result.steps == choices == model_choices
        self._note(
            "반품 신청 화면까지 도달했고 제출하지 않음"
            if result.reached
            else "반품 신청 화면에 도달하기 전에 멈춤"
        )
        self._message = result.message
        if self._can_offer_call() and await self._wants_call():
            self._ask_approval(
                f"{result.message} 직접 전화하는 대신 도움을 받고 싶다고 하셔서 제안해요."
            )

    # AI 통화

    def _can_offer_call(self) -> bool:
        return self._voice is not None and not self._called and not self._declined

    async def _wants_call(self) -> bool:
        return await self._within(DECIDE_SECONDS, _required(self._decisions).can_call())

    async def _offer_call(self) -> None:
        if self._voice is None:
            self._message = "이번 실행에서는 AI 통화를 연결하지 않았어요."
        elif self._called:
            self._message = "AI 통화는 실행마다 한 번만 할 수 있어요."
        elif self._declined or not await self._wants_call():
            self._message = "통화를 원한다고 확인되지 않아 제안하지 않을게요."
        else:
            self._ask_approval("반품을 접수하지 않아도 문의 통화를 시험해 볼 수 있어요.")

    def _ask_approval(self, purpose: str) -> None:
        self._approval = _Approval(
            uuid4(), utcnow() + APPROVAL_TTL, CALL_TERMS, _required(self._voice)
        )
        self._message = f"{purpose} {CALL_TERMS}"

    def _discard_audio(self) -> None:
        self._call_open = False
        self._audio.clear()
        self._speakers.clear()
        self._audio_start = self._audio_bytes = 0

    async def _talk(self, approval: _Approval) -> None:
        try:
            if await self._confirm() is None:
                self._message += " 통화는 시작하지 않았어요."
                return
            wants_call = await self._wants_call()
            self._sweep()
            if self._ended:
                return
            if (
                not self._can_offer_call()
                or not wants_call
                or approval.voice is not self._voice
                or approval.terms != CALL_TERMS
            ):
                self._note("승인한 통화 조건이 달라져 연결하지 않음")
                self._end("stopped", "승인한 통화 조건이 달라져 통화하지 않고 멈췄어요.")
                return
            if utcnow() >= approval.expires:
                self._note("원본 확인 중 통화 승인 만료")
                self._message = "승인 시간이 지나 통화하지 않았어요."
                return
            await self._connect_voice(approval.voice)
        finally:
            if not self._proof.talked:
                self._discard_audio()

    async def _connect_voice(self, voice: Voice) -> None:
        self._called = True
        self._verdict = "pending"
        self._message = "시험용 AI와 통화하고 있어요."
        try:
            # 주문, 메일, 대화를 넘길 인자가 없다. 상대는 가상 예시만 듣는다.
            result = await self._within(VOICE_SECONDS, voice(self._hear))
        except (RuntimeError, TimeoutError) as error:
            self._verdict = "unknown"
            if (cost := getattr(error, "cost_usd", None)) is not None:
                self._note(f"AI 통화 비용 최대 ${cost:.2f}")
            self._note("AI 통화가 끝까지 이어지지 않음. 다시 걸지 않음")
            self._message = "AI와의 통화를 마치지 못했어요. 다시 걸거나 다른 곳에 연결하지 않아요."
            return
        both = self._speakers == {"hearts", "ai"}
        self._proof.talked = both and result.responsive
        self._note(f"AI 통화 비용 약 ${result.cost_usd:.2f}")
        self._note(
            f"시험용 AI와 음성 {result.turns}번을 주고받고 상대의 말에 맞춰 답함"
            if self._proof.talked
            else "AI 통화는 끝났지만 상대의 말에 맞춘 답인지 확인하지 못함"
        )
        self._message = result.summary

    async def _hear(self, speaker: str, pcm: bytes) -> None:
        if self._ended or not self._call_open:
            raise asyncio.CancelledError
        self._audio_bytes += len(pcm)
        if (
            speaker not in {"hearts", "ai"}
            or not pcm
            or len(pcm) % 2
            or self._audio_bytes > MAX_AUDIO
        ):
            raise RuntimeError("통화 음성의 형식이나 길이가 올바르지 않아요.")
        self._speakers.add(speaker)
        for start in range(0, len(pcm), AUDIO_CHUNK):
            self._audio.append((speaker, pcm[start : start + AUDIO_CHUNK]))

    # Gmail과 캘린더

    async def _read_google(self) -> GoogleFacts:
        try:
            facts = await self._within(GOOGLE_SECONDS, _required(self._google).read())
            if facts.suggestion and not (facts.mail_count or facts.event_count):
                return GoogleFacts(facts.mail_count, facts.event_count, None, facts.answer)
            return facts
        except Exception as error:
            # 확인하지 못한 것으로 답한다. 예외 문구에는 메일 내용이 들어 있을 수 있다.
            logger.warning("real_order_google_failed type=%s", type(error).__name__)
            return GoogleFacts(None, None, None, NO_ACCESS)

    def _note_google(self, facts: GoogleFacts) -> None:
        for name, count in (("Gmail", facts.mail_count), ("캘린더", facts.event_count)):
            self._note(f"{name}: {'새로 읽음' if count is not None else '확인하지 못함'}")

    async def _check_google(self) -> None:
        facts = await self._read_google()
        self._note_google(facts)
        self._message = f"{facts.answer} 새로 확인할 일이 보이면 먼저 알릴게요."

    async def _answer_google(self) -> None:
        if self._google is None:
            self._message = "이번 실행에서는 Gmail과 캘린더를 연결하지 않았어요."
            return
        if not self._google_on:
            self._message = "Gmail과 캘린더는 조회를 따로 허용한 뒤에 확인할 수 있어요."
            return
        facts = await self._read_google()
        self._note_google(facts)
        if facts.suggestion:
            self._suggested.add(facts.suggestion)
        self._message = " ".join(filter(None, (facts.answer, facts.suggestion)))

    async def _watch_google(self) -> None:
        """사용자가 행동하면 취소되고 그 일이 끝난 뒤 다시 시작한다."""
        wait = GOOGLE_IDLE if self._orders is None else ORDER_IDLE
        while True:
            await asyncio.sleep(wait)
            wait = GOOGLE_EVERY
            facts = await self._read_google()
            # 조회 쪽에서 취소를 잡고 값을 돌려줘도 이전 감시자가 새 행동을 덮어쓰지 않는다.
            if self._ended or not self._google_on or self._monitor is not asyncio.current_task():
                return
            if facts.suggestion and facts.suggestion not in self._suggested:
                self._note_google(facts)
                self._note("사용자가 묻기 전에 Gmail·캘린더를 확인해 먼저 제안함")
                self._propose(None, facts.suggestion)
                return

    # 판정

    async def _verify(self) -> None:
        if not self._confirmed:
            # 주문을 고르지 않았거나 다시 골라야 하는 동안에는 Google 조회만 판정한다.
            facts = await self._read_google()
            self._note_google(facts)
            self._verdict = "unknown"
            self._message = facts.answer
            return
        if await self._confirm() is None:
            self._verdict = "unknown"
            return
        self._note("원본을 다시 읽어 같은 주문이고 상태가 그대로임을 확인함")
        parts = ["같은 주문을 원본에서 다시 확인했고 상태가 그대로예요."]
        if self._google_on:
            facts = await self._read_google()
            self._note_google(facts)
            parts.append(facts.answer)
        if self._decisions is not None:
            calls, cost = self._decisions.model_calls, self._decisions.cost_usd
            self._note(f"판단 모델 호출 {calls}번, 약 ${cost:.4f}")
        proof = self._proof
        if proof.reached:
            parts.append("반품 신청 화면까지 확인했지만 제출하지 않았어요.")
        if proof.talked:
            parts.append("AI와만 통화했고 판매자에게는 연락하지 않았어요.")

        steps = {
            "배송 뒤 Hearts의 별도 알림": proof.alerted,
            "모델이 고른 반품 화면 도구": proof.asked,
            "모델이 고른 화면 이동": proof.navigated,
            "제출 직전 반품 화면": proof.reached,
            "상대의 말에 맞춘 AI 통화": proof.talked,
            "앱이 끝까지 받은 통화 음성": proof.talked and not self._audio,
        }
        missing = [name for name, observed in steps.items() if not observed]
        self._verdict = "unknown" if missing else "passed"
        if missing:
            parts.append(f"아직 확인하지 못한 단계가 있어요: {', '.join(missing)}.")
        else:
            parts.append(
                "서버가 확인할 수 있는 단계는 모두 확인했어요. "
                "실제 휴대폰에서 실행했는지는 따로 확인해 주세요."
            )
        self._message = " ".join(parts)
