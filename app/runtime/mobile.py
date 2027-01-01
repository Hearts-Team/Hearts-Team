"""실행 하나에 속한 모바일 탐색. 상태 변경은 한 이벤트 루프에서, 모델 대기만 비동기로 한다."""

import asyncio
import hashlib
import hmac
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from pydantic import TypeAdapter

from app.contracts import TaskStatus
from app.contracts.mobile_use import (
    Done,
    Handoff,
    MobileCommand,
    MobileGrant,
    MobileOffer,
    MobileReply,
    MobileSteer,
    MobileSupport,
    MobileTurn,
    Observe,
    Progress,
    Screen,
    SteerReply,
    Update,
)
from app.core.logging import Status
from app.core.throttling import failure_code
from app.interaction import mobile_native, mobile_use
from app.interaction.mobile_navigation import Navigation, controls_key, page_key

from .graph import model_failure
from .trace import RunTrace

TIMEOUT = 120
# 앱에서 가게를 고르고 옵션까지 채우면 단계가 많아진다. Android 앱도 같은 시간을 쓴다.
ANDROID_TIMEOUT = 180
MAX_COMMANDS = 30
# Android에서는 제한 시간이 먼저 끝나게 둔다. 실기기에서 한 동작은 보통 2초를 넘는다.
ANDROID_MAX_COMMANDS = 90
WAIT_SECONDS = 0.2
SUPPORT = MobileSupport(version=1, capabilities=["elements", "tap", "scroll", "type"])
COMMAND = TypeAdapter(MobileCommand)
STOP = "이 화면은 직접 확인해 주세요."
UNDECIDED = "다음 동작을 판단할 수 없습니다. 직접 확인해 주세요."
LOOP = "같은 경로로 돌아왔어요. 원하는 화면을 직접 연 뒤 다시 요청해 주세요."
# 네이티브 앱에서 모델이 누를 수 없는 항목을 고르면 그 항목을 빼고 다시 묻는 횟수까지 센다.
NATIVE_CHOICES = 3


def iphone_enabled() -> bool:
    # 전용 개발 서버에서만 이미지와 기존 실험 클라이언트를 지원한다.
    return os.getenv("HEARTS_IPHONE_USE", "") == "1"


def enabled(request: Request, platform: str | None = None) -> bool:
    if not getattr(request.state, "mobile_api", False):
        return False
    if iphone_enabled():
        return True
    # 실행 시에는 본문의 플랫폼을 우선한다. 그 전에는 기존 Android 앱의
    # OkHttp 기본 헤더도 지원한다. 플랫폼 표시는 인증이나 작업 승인을 대신하지 않는다.
    client = request.headers.get("x-hearts-platform")
    if client is not None and client.lower() == "ios":
        # 기능 협상일 뿐이다. API 키, 작업 토큰 및 기존 실행의 기기 검증은 별도다.
        return (
            platform in (None, "ios")
            and len(request.headers.getlist("x-hearts-platform")) == 1
            and request.headers.getlist("x-hearts-mobile-use") == ["1"]
        )
    if client is not None and client.lower() != "android":
        return False
    if platform is not None:
        return platform == "android"
    return client is not None or request.headers.get("user-agent", "").lower().startswith("okhttp/")


def token_digest(request: Request) -> bytes | None:
    tokens = request.headers.getlist("x-mobile-token")
    if len(tokens) != 1 or len(tokens[0]) != 36:
        return None
    try:
        token = UUID(tokens[0])
    except ValueError:
        return None
    if str(token) != tokens[0].lower() or not token.int:
        return None
    return hashlib.sha256(token.bytes).digest()


def conflict() -> HTTPException:
    return HTTPException(409, "이미 처리했거나 현재 작업과 맞지 않는 요청입니다.")


class Repeated(ValueError):
    """같은 화면에서 이미 보낸 동작을 다시 골랐다."""


class MobileSession:
    """화면·명령은 이 실행의 메모리에서만 사용한다. 재시작 뒤 명령을 복구하지 않는다."""

    def __init__(self, offer: MobileOffer, digest: bytes, goal: str):
        self.offer = offer
        self.digest = digest
        self.grant = MobileGrant(
            version=1,
            session_id=offer.session_id,
            intent_rev=1,
            capabilities=[c for c in SUPPORT.capabilities if c in offer.capabilities],
        )
        self.instructions = [goal]
        # 웹만 별도 규칙을 쓴다. 네이티브 앱의 판단과 기기별 실행 한도를 분리한다.
        web = offer.allowed_apps[0].startswith("web:")
        self.native = None if web else mobile_native.Notes(offer.platform)
        extended = not web and offer.platform == "android"
        self.max_commands = ANDROID_MAX_COMMANDS if extended else MAX_COMMANDS
        self.turn_id = 0
        self.paused = False
        self.controls: dict[UUID, tuple[bytes, SteerReply]] = {}
        self.issued: dict[UUID, int] = {}
        self.awaiting: UUID | None = None
        self._device_wait: tuple[UUID, float] | None = None
        self.previous: dict | None = None
        # 일시 정지 때 직전 화면은 버리지만 결과를 모르는 담기는 재발행하지 않는다.
        self.cart_command: UUID | None = None
        self.cart_applied = False
        self.cart_quantity = offer.cart_quantity
        self.cart_retried = False
        self.last_screen: bytes | None = None
        self.last_controls: bytes | None = None
        self.navigation = Navigation()
        self.pending: asyncio.Task | None = None
        self.screen: Screen | None = None
        self.closed = asyncio.Event()
        self.deadline = monotonic() + (ANDROID_TIMEOUT if extended else TIMEOUT)
        self.trace: RunTrace
        self.publish: Callable[[TaskStatus, str], None]

    def authorized(self, request: Request) -> bool:
        return getattr(request.state, "mobile_api", False) and hmac.compare_digest(
            self.digest, token_digest(request) or b""
        )

    def _envelope(self) -> dict:
        return {"session_id": self.offer.session_id, "intent_rev": self.grant.intent_rev}

    def _start_device_wait(self) -> None:
        # 화면 요청과 응답은 다른 HTTP 요청에서 처리되므로 ContextVar를 넘기지 않는다.
        call_id = uuid4()
        self._device_wait = (call_id, monotonic())
        self.trace.log.event("device_response_wait", "started", call_id=call_id)

    def _finish_device_wait(self, status: Status) -> None:
        if self._device_wait is None:
            return
        call_id, started = self._device_wait
        self._device_wait = None
        self.trace.log.event(
            "device_response_wait",
            status,
            call_id=call_id,
            duration_ms=round((monotonic() - started) * 1000, 3),
        )

    def _discard(self) -> None:
        if self.pending is not None:
            self.pending.cancel()
        self.pending = None
        self.screen = None
        self.previous = None
        self.last_screen = None
        self.last_controls = None
        self.navigation = Navigation()
        self.awaiting = None

    def end(self, status: TaskStatus, message: str) -> None:
        if self.closed.is_set():
            return
        self._finish_device_wait("cancelled" if status == TaskStatus.CANCELLED else "expired")
        self._discard()
        self.controls.clear()
        self.issued.clear()
        self.instructions.clear()
        if self.native:
            self.native = mobile_native.Notes(self.offer.platform)
        self.closed.set()
        if status == TaskStatus.COMPLETED:
            self.trace.termination = ("model", "done")
        self.publish(status, message)

    async def serve(self) -> None:
        if not self.closed.is_set():
            self._start_device_wait()
        try:
            async with asyncio.timeout(max(0, self.deadline - monotonic())):
                await self.closed.wait()
        except TimeoutError:
            if not self.closed.is_set():
                self.trace.termination = ("system", "time_limit")
                self.end(TaskStatus.FAILED, "탐색 시간이 끝났어요.")

    def _check(self, session_id: UUID) -> None:
        if session_id != self.offer.session_id:
            raise HTTPException(404, "실행을 찾을 수 없습니다.")
        if self.closed.is_set() or monotonic() >= self.deadline:
            raise conflict()

    def steer(self, event: MobileSteer) -> SteerReply:
        self._check(event.session_id)
        fingerprint = hashlib.sha256(event.model_dump_json().encode()).digest()
        if cached := self.controls.get(event.event_id):
            if cached[0] != fingerprint:
                raise conflict()
            return cached[1]
        if event.intent_rev != self.grant.intent_rev or len(self.controls) >= 60:
            raise conflict()
        if event.kind == "pause" and not self.paused:
            self._finish_device_wait("stopped")
            self.paused = True
            self.grant.intent_rev += 1
            if self.native:
                self.native.cart_verified = False
            self._discard()
        elif event.kind in ("resume", "update") and self.paused:
            if isinstance(event, Update):
                if sum(map(len, self.instructions)) + len(event.text) > 12000:
                    raise HTTPException(413, "수정 지시가 너무 깁니다.")
                self.instructions.append(event.text)
                self.cart_quantity = event.cart_quantity
            self.paused = False
            self._start_device_wait()
        else:
            raise conflict()
        reply = SteerReply(**self._envelope(), phase="paused" if self.paused else "awaiting_screen")
        self.controls[event.event_id] = fingerprint, reply
        return reply

    def _handoff(
        self, message: str = STOP, *, cause: tuple[str, str] = ("server", "handoff")
    ) -> Handoff:
        self.trace.termination = cause
        self.end(TaskStatus.FAILED, message)
        return Handoff(**self._envelope(), kind="handoff", message=message)

    def _observation(
        self, turn: Observe, screen: Screen, *, by: str = "device", reason: str | None = None
    ) -> None:
        # 원본과 정규화한 관찰의 차이만 센다. 거절한 화면의 글과 기기 핸들은 남기지 않는다.
        actions = sum(len(e.actions) for e in turn.screen.elements)
        self.trace.keep(
            "observation",
            app=screen.app_key,
            screen_rev=screen.screen_rev,
            turn_id=turn.turn_id,
            intent_rev=turn.intent_rev,
            items=len(screen.elements),
            actions=actions,
            actions_removed=(
                actions - sum(len(e.actions) for e in screen.elements)
                if screen is not turn.screen
                else 0
            ),
            status="blocked" if reason else "received",
            by=by,
            reason=reason,
        )

    def _blocked(self, turn: Observe, by: str, reason: str, message: str = STOP) -> Handoff:
        self._observation(turn, turn.screen, by=by, reason=reason)
        return self._handoff(message, cause=(by, reason))

    def _observe(self, turn: Observe) -> Handoff | None:
        screen = turn.screen
        if self.pending is not None or screen.app_key != self.offer.allowed_apps[0]:
            raise conflict()
        if (screen.image_jpeg is not None) != self.offer.vision:
            raise conflict()
        if any(
            action not in self.grant.capabilities for e in screen.elements for action in e.actions
        ):
            raise conflict()
        receipt = turn.previous
        if self.awaiting is not None:
            if not receipt or receipt.command_id != self.awaiting or not self.previous:
                raise conflict()
        elif receipt:
            # 재개 첫 화면에 늦게 도착한 이전 버전의 결과가 붙을 수 있다.
            if self.issued.get(receipt.command_id, self.grant.intent_rev) >= self.grant.intent_rev:
                raise conflict()
        self._finish_device_wait("completed")
        if receipt:
            # 기기가 돌려준 결과와 다음 관찰을 잇는다. 후속 판단이 없어도 결과는 사라지지 않는다.
            self.trace.keep(
                "receipt",
                by="device",
                app=screen.app_key,
                command_id=str(receipt.command_id),
                intent_rev=self.issued[receipt.command_id],
                screen_rev=screen.screen_rev,
                status=receipt.status,
                reason=None if receipt.status == "applied" else f"receipt_{receipt.status}",
            )
            if receipt.status == "unknown":
                return self._blocked(
                    turn,
                    "device",
                    "receipt_unknown",
                    "직전 동작의 결과를 확인하지 못했습니다. 직접 확인해 주세요."
                    if self.awaiting is not None
                    else STOP,
                )
            if self.awaiting is not None:
                if receipt.status == "applied" and self.last_screen is not None:
                    self.navigation.applied(self.last_screen, self.previous, self.last_controls)
                self.previous["status"] = receipt.status
                self.awaiting = None
        if receipt and receipt.command_id == self.cart_command and not self.cart_applied:
            if receipt.status == "discarded":
                self.cart_command = None
            else:
                self.cart_applied = True
        if not screen.elements:
            return self._blocked(turn, "device", "empty_screen")
        if any(
            mobile_use.PRIVATE.search(part)
            for element in screen.elements
            for part in (element.label, element.context or "")
        ):
            return self._blocked(turn, "server", "sensitive_screen")
        if self.native:
            screen = self.native.normalize(screen)
        self._observation(turn, screen)
        if self.native:
            just_added = receipt is not None and receipt.command_id == self.cart_command
            # 담기지 않았다는 근거가 보일 때만 담기를 한 번 더 허용한다.
            if (
                self.cart_applied
                and not self.cart_retried
                and (just_added and self.native.refused(screen) or self.native.missing(screen))
            ):
                self.cart_command = None
                self.cart_applied = False
                self.cart_retried = True
                self.native.cart_verified = False
            self.native.see(screen, self.previous)
            if self.cart_quantity and self._cart_applied_now():
                self.native.observe_cart(screen, self.cart_quantity)
        self.screen = screen
        self.pending = asyncio.create_task(
            self._plan(screen, self.instructions.copy(), self.previous)
        )
        return None

    def _refused(
        self, screen: Screen, error: ValueError, choice: mobile_use.Choice | None = None
    ) -> tuple[str, str]:
        if isinstance(error, mobile_use.UnknownTarget):
            reason = "unknown_target"
        elif isinstance(error, mobile_use.WrongAction):
            reason = "wrong_action"
        elif isinstance(error, Repeated):
            reason = "repeated_action"
        else:
            reason = "validation_failed"
        self.trace.keep(
            "refused",
            app=screen.app_key,
            screen_rev=screen.screen_rev,
            op=choice.op if choice else None,
            by="server",
            reason=reason,
        )
        return "server", reason

    async def _plan(self, screen: Screen, instructions: list[str], previous: dict | None):
        refused: dict[str, str] = {}
        attempts = NATIVE_CHOICES if self.native else 1
        for attempt in range(attempts):
            try:
                choice = await self._choose(screen, instructions, previous, refused)
            except mobile_use.UnknownTarget as error:
                refused[""] = str(error)
                cause = self._refused(screen, error)
                if attempt == attempts - 1:
                    return UNDECIDED, cause
                continue
            except Exception as error:
                # 모델·파서 예외에는 화면 내용이 포함될 수 있다. 분류된 원인만 남긴다.
                code = failure_code(error)
                by = "system" if code in (None, "BUDGET_EXCEEDED", "QUEUE_TIMEOUT") else "external"
                reason = code.lower() if code else "model_error"
                self.trace.keep(
                    "refused",
                    app=screen.app_key,
                    screen_rev=screen.screen_rev,
                    by=by,
                    reason=reason,
                )
                return model_failure(error, UNDECIDED), (by, reason)
            # 마지막 선택은 명령을 만들 때 검사한다. 같은 거절을 두 번 기록하지 않는다.
            if choice is None or attempt == attempts - 1:
                return choice
            try:
                self._arguments(choice, screen)
                return choice
            except ValueError as error:
                # 검색 버튼에 입력하려 한 경우처럼 다른 동작은 할 수 있으므로 항목을 막지 않는다.
                key = "" if isinstance(error, mobile_use.WrongAction) else choice.target
                refused[key] = str(error)
                self._refused(screen, error, choice)

    async def _choose(self, screen, instructions, previous, refused) -> mobile_use.Choice | None:
        tracker = self.trace.usage
        if tracker is None or tracker.routes is None:
            return None
        call = mobile_use.choose(
            tracker,
            instructions,
            self.grant.capabilities,
            screen,
            previous,
            self.cart_quantity,
            self.navigation,
            native=self.native,
            added=self.cart_command is not None,
            refused=refused,
            keep=self.trace.keep,
        )
        return await self.trace.invoke_model(call)

    def _cart_applied_now(self) -> bool:
        """담기가 지금 지시에서 실행됐는지. 지시가 바뀌면 이전 담기는 근거가 아니다."""
        return self.cart_applied and self.issued.get(self.cart_command) == self.grant.intent_rev

    def _same(self, screen: Screen) -> bool:
        """직전 동작 뒤에도 화면이 그대로인지. 기기가 다시 읽으면 화면 버전과 항목 ID가 모두 바뀔 수 있다."""
        return self.previous is not None and (
            self.last_screen == page_key(screen) or self.previous["screen_rev"] == screen.screen_rev
        )

    def _arguments(
        self, choice: mobile_use.Choice, screen: Screen
    ) -> tuple[dict, dict, int | None]:
        """명령 인자와, 다음 화면에서 비교할 직전 인자. 허용하지 않은 선택이면 ValueError다."""
        args = mobile_use.validate(
            choice,
            screen,
            self.grant.capabilities,
            self.instructions,
            cart_sent=self.cart_command is not None,
            cart_applied=self._cart_applied_now(),
            cart_quantity=self.cart_quantity,
            native=self.native,
        )
        # 이전 화면의 항목 ID는 새 화면과 비교하거나 다음 모델 요청에 보내지 않는다.
        prior = {k: v for k, v in args.items() if k != "target"}
        target_index = None
        if choice.op == "done":
            if self._same(screen):
                raise ValueError("직전 동작 뒤에 화면이 바뀌지 않았습니다.")
        elif choice.op != "handoff":
            if "target" in args:
                target_index, item = next(
                    (i, e) for i, e in enumerate(screen.elements, start=1) if e.id == args["target"]
                )
                prior["item"] = {"label": item.label, "context": item.context}
            blocked, directions = self.navigation.blocked(screen)
            if (
                choice.target in blocked
                or choice.direction in directions
                or (
                    self._same(screen)
                    and self.previous["status"] == "applied"
                    and self.previous["op"] == choice.op
                    and self.previous["args"] == prior
                )
            ):
                raise Repeated("이미 해 본 동작입니다.")
        return args, prior, target_index

    def _issue(self, screen: Screen, choice: mobile_use.Choice | None) -> MobileReply:
        if choice is None:
            return self._handoff(
                " ".join(filter(None, (UNDECIDED, self._unconfirmed()))),
                cause=("system", "no_decision"),
            )
        try:
            args, prior_args, target_index = self._arguments(choice, screen)
            if choice.op == "handoff":
                return self._handoff(choice.message, cause=("model", "handoff"))
            if choice.op == "done":
                self.end(TaskStatus.COMPLETED, choice.message)
                return Done(**self._envelope(), kind="done")
            if len(self.issued) >= self.max_commands:
                return self._handoff(
                    "탐색 횟수 제한에 도달했어요.", cause=("system", "command_limit")
                )
            command = COMMAND.validate_python(
                {
                    **self._envelope(),
                    "kind": "command",
                    "op": choice.op,
                    "app_key": screen.app_key,
                    "screen_rev": screen.screen_rev,
                    "command_id": uuid4(),
                    "expires_at": datetime.now(UTC)
                    + timedelta(seconds=min(10, self.deadline - monotonic())),
                    **args,
                }
            )
        except ValueError as error:
            cause = self._refused(screen, error, choice)
            message = LOOP if isinstance(error, Repeated) else self._unconfirmed() or STOP
            return self._handoff(message, cause=cause)
        if (
            choice.op == "tap"
            and mobile_use.cart_control(prior_args["item"]["label"], self.native) == "add"
        ):
            self.cart_command = command.command_id
        # 기기 핸들을 기록하지 않고 모델에 보인 순번으로 명령을 대조한다.
        if self.native and command.op == "tap":
            self.native.tap(screen.elements[target_index - 1], screen)
        self.last_screen = page_key(screen)
        # 수량처럼 텍스트만 바뀌어도 탭이 더 필요한 동작에는 유사 화면 비교를 쓰지 않는다.
        self.last_controls = (
            controls_key(screen)
            if choice.op == "tap"
            and self.cart_quantity is None
            and screen.app_key != "com.apple.calculator"
            else None
        )
        self.issued[command.command_id] = self.grant.intent_rev
        self.awaiting = command.command_id
        self.previous = {"op": choice.op, "screen_rev": screen.screen_rev, "args": prior_args}
        if isinstance(choice, mobile_use.VisualChoice):
            self.previous.update(scene=choice.scene, route=choice.route)
        self.trace.keep(
            "command",
            by="server",
            status="issued",
            op=command.op,
            app=command.app_key,
            command_id=str(command.command_id),
            intent_rev=command.intent_rev,
            screen_rev=command.screen_rev,
            target_index=target_index,
            args=prior_args,
        )
        self._start_device_wait()
        return command

    def _unconfirmed(self) -> str:
        """네이티브 앱에서 담기를 누른 뒤 멈추면 장바구니를 직접 보도록 알린다."""
        if not self.native or self.cart_command is None:
            return ""
        return "담기를 눌렀지만 담겼는지 확인하지 못했어요. 장바구니를 확인해 주세요."

    async def turn(self, turn: MobileTurn) -> MobileReply:
        self._check(turn.session_id)
        if turn.intent_rev != self.grant.intent_rev or turn.turn_id <= self.turn_id:
            raise conflict()
        if self.paused:
            self.turn_id = turn.turn_id
            return Progress(**self._envelope(), kind="paused")
        if isinstance(turn, Observe):
            if stop := self._observe(turn):
                return stop
        pending, screen = self.pending, self.screen
        if pending is None or screen is None:
            raise conflict()
        self.turn_id = turn.turn_id
        # HTTP 연결이 끊겨도 모델을 재호출하지 않는다. pause는 이 대기를 가로지를 수 있다.
        await asyncio.wait({pending}, timeout=WAIT_SECONDS)
        self._check(turn.session_id)
        if self.pending is not pending or self.turn_id != turn.turn_id:
            raise conflict()
        if not pending.done():
            return Progress(**self._envelope(), kind="wait")
        self.pending = None
        self.screen = None
        decision = None if pending.cancelled() else pending.result()
        if isinstance(decision, tuple):
            message, cause = decision
            return self._handoff(
                " ".join(filter(None, (message, self._unconfirmed()))), cause=cause
            )
        return self._issue(screen, decision)
