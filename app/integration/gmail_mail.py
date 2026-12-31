"""연결한 Gmail에 새 메일이 오면 Google의 신호를 받아 제목과 보낸 사람을 읽는다.

    연결 직후와 하루 한 번: Gmail에 신호를 신청(watch)
    새 메일 → Google Pub/Sub → POST /gmail/push (메일 주소와 이력 번호만 온다)
      → 저장한 위치 다음부터 Gmail에서 읽기 → 최근 메일을 메모리에 두고 위치 저장

신호는 누락되거나 두 번 올 수 있다. 그래서 신호 내용이 아니라 저장한 위치를 기준으로 읽는다.
제목과 보낸 사람은 DB와 로그에 남기지 않는다. 서버를 다시 시작하면 목록이 비워진다.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Literal
from uuid import UUID

import httpx
import jwt
import sqlalchemy as sa
from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, JsonValue, PrivateAttr

from app.contracts import AgentEventType, ClarificationPreview, Event, Scope, ToolOutcome

from .collect import collect
from .connections import GMAIL, Connection, TokenUnavailable
from .connectors.gmail import GmailApi, GmailChanges, GmailError, HistoryExpired
from .gmail_connection import GmailConnections, ReconnectRequired
from .google_login import ISSUERS, SigningKey
from .oauth import OAuthError

logger = logging.getLogger(__name__)

PUSH_PATH = "/gmail/push"
SETTINGS = ("HEARTS_GMAIL_PUSH_TOPIC", "HEARTS_GMAIL_PUSH_ACCOUNT")
TRIAL_SETTINGS = ("HEARTS_MAIL_TRIAL_OWNER", "HEARTS_MAIL_TRIAL_MARK")
MAX_BODY = 16 * 1024
RECENT = 20
# Google은 신청을 7일 뒤에 끝낸다. 하루 한 번 다시 신청하고, 실패하면 다음 확인 때 또 시도한다.
RENEW_AFTER = 24 * 3600
CHECK_EVERY = 3600

# 잠시 뒤 다시 하면 될 수 있는 실패
TEMPORARY = (OAuthError, TokenUnavailable, GmailError, sa.exc.SQLAlchemyError)


class PushRejected(Exception):
    """Google이 우리 구독으로 보낸 신호가 아니다."""


class MailMessage(BaseModel):
    type: str
    text: str


class ModelInput(BaseModel):
    stage: Literal["model_input"] = "model_input"
    total: int
    added: list[MailMessage]


class MailCall(BaseModel):
    tool: str
    args: dict[str, JsonValue]


class ModelChoice(BaseModel):
    stage: Literal["model_choice"] = "model_choice"
    calls: list[MailCall]
    text: str


class ModelError(BaseModel):
    stage: Literal["model_error"] = "model_error"
    kind: str


class MailToolStep(BaseModel):
    stage: Literal["tool"] = "tool"
    event: AgentEventType
    name: str
    outcome: ToolOutcome | None
    ms: float | None


class MailResult(BaseModel):
    stage: Literal["result"] = "result"
    run_id: UUID
    status: Literal["notify", "quiet", "question", "failed"]
    message: str
    question: ClarificationPreview | None = None


type MailStep = ModelInput | ModelChoice | ModelError | MailToolStep | MailResult


class MailJudgment(BaseModel):
    status: Literal["running", "notify", "quiet", "question", "failed"] = "running"
    message: str = ""
    steps: list[MailStep] = []
    # 사용자에게 알리기로 했을 때만 있다. 앱은 푸시로 받은 이 번호로 문구를 조회한다.
    notice_id: UUID | None = None
    # 이 알림이 대신하는 이전 알림. 앱은 새 알림을 띄우고 휴대폰에 남은 이 알림들을 지운다.
    replaces: list[UUID] = []


class RecentMail(BaseModel):
    subject: str
    sender: str
    received_at: datetime
    judgment: MailJudgment | None = None
    _removed: bool = PrivateAttr(default=False)
    _task: asyncio.Task | None = PrivateAttr(default=None)

    def track(self, task: asyncio.Task) -> None:
        # 신호를 받은 스레드에서 넘기는 사이에 연결을 끊었다면 실행하지 않는다.
        self._task = task
        task.add_done_callback(self._finished)
        if self._removed:
            task.cancel()

    def _finished(self, task: asyncio.Task) -> None:
        self._task = None

    def forget(self) -> None:
        self._removed = True
        if task := self._task:
            task.get_loop().call_soon_threadsafe(task.cancel)
        self.judgment = None


def standing(mails: Iterable[RecentMail]) -> list[RecentMail]:
    """알리기로 한 메일 중 뒤에 온 메일이 대신하지 않은 것."""
    told = [mail for mail in mails if mail.judgment and mail.judgment.notice_id]
    replaced = {notice for mail in told for notice in mail.judgment.replaces}
    return [mail for mail in told if mail.judgment.notice_id not in replaced]


class MailNotice(BaseModel):
    message: str
    replaces: list[UUID] = Field(
        default=[],
        description="이 알림이 대신하는 이전 알림의 notice_id. 화면에 남아 있으면 지웁니다.",
    )


class RecentMails(BaseModel):
    status: Literal["unavailable", "not_connected", "waiting", "watching"]
    mails: list[RecentMail] = []


def settings() -> tuple[str, str] | None:
    topic, account = (os.getenv(name, "").strip() for name in SETTINGS)
    if not topic and not account:
        return None
    if not re.fullmatch(r"projects/[^/\s]+/topics/[^/\s]+", topic) or not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.iam\.gserviceaccount\.com", account
    ):
        raise RuntimeError("새 메일 신호에는 " + ", ".join(SETTINGS) + "가 모두 필요합니다.")
    return topic, account


def trial_settings() -> tuple[str, str] | None:
    owner, mark = (os.getenv(name, "").strip() for name in TRIAL_SETTINGS)
    if not owner and not mark:
        return None
    if not owner or len(mark) < 6:
        raise RuntimeError(
            "메일 판단 시험에는 HEARTS_MAIL_TRIAL_OWNER와 6자 이상의 HEARTS_MAIL_TRIAL_MARK가 모두 필요합니다."
        )
    return owner, mark


def _owner(scope: Scope):
    return scope.user_id, scope.assistant_id


class GmailMail:
    def __init__(
        self,
        gmail: GmailConnections,
        topic: str,
        account: str,
        audience: str,
        signing_key: SigningKey,
        http: httpx.Client,
        now: Callable[[], float] = time.monotonic,
    ):
        self._gmail = gmail
        self._store = gmail.store
        self._topic = topic
        self._account = account
        self._audience = audience
        self._signing_key = signing_key
        self._http = http
        self._now = now
        self._closing = threading.Event()
        self.on_mail: Callable[[Event, RecentMail], None] | None = None
        # 아래 값을 바꿀 때 쓴다. 위치 저장과 목록 추가도 함께 묶어, 끊은 뒤 제목이 남지 않게 한다.
        self._lock = threading.Lock()
        self._recent: dict[tuple, deque[RecentMail]] = {}
        self._reading: set[tuple] = set()
        self._again: set[tuple] = set()
        self._watched: dict[tuple, tuple[bytes, float]] = {}

    def close(self) -> None:
        self._closing.set()
        self._http.close()

    # 신호 신청

    def _account_key(self, email: str) -> str:
        # 신호에는 메일 주소만 오므로 연결을 찾을 값이 필요하다. 주소 대신 되돌릴 수 없는 값을 저장한다.
        return hmac.new(
            self._gmail.hash_key, email.strip().lower().encode(), hashlib.sha256
        ).hexdigest()

    def _api(self, scope: Scope) -> GmailApi:
        def token() -> str:
            value = self._gmail.access_token(scope)
            if value is None:
                raise ReconnectRequired
            return value

        return GmailApi(token, self._http)

    def body(self, scope: Scope, message_id: str) -> str:
        return self._api(scope).body(message_id)

    def start(self, scope: Scope) -> bool:
        """신호를 신청하고 그동안 놓친 메일을 읽는다. 실패하면 renew가 나중에 다시 한다."""
        try:
            connection = self._store.load(scope, GMAIL)
            if connection is None:
                return False
            api = self._api(scope)
            email, latest = api.profile()
            # 신청하면 신호가 바로 오므로 연결을 찾을 값을 먼저 저장한다.
            if not self._store.set_account(
                scope, GMAIL, connection, self._account_key(email), str(latest)
            ):
                return False
            api.watch(self._topic)
            self.read(scope)
        except ReconnectRequired:
            return False
        except TEMPORARY as error:
            logger.warning("gmail_watch_failed reason=%s", type(error).__name__)
            return False
        with self._lock:
            self._watched[_owner(scope)] = (connection.encrypted_token, self._now())
        return True

    def renew(self) -> None:
        """신청한 지 하루가 지났거나 아직 신청하지 못한 연결을 모두 신청한다."""
        with self._lock:
            connected = self._store.connected(GMAIL)
            # 회원 탈퇴는 연결 행만 지운다. 그 사람의 메일도 메모리에서 비운다.
            owners = {_owner(scope) for scope, _ in connected}
            for owner in (self._recent.keys() | self._watched.keys()) - owners:
                self._forget(owner)
        for scope, connection in connected:
            if self._closing.is_set():
                return
            token, at = self._watched.get(_owner(scope), (b"", 0.0))
            if token != connection.encrypted_token or self._now() - at >= RENEW_AFTER:
                self.start(scope)

    async def keep_watching(self) -> None:
        while True:
            try:
                await run_in_threadpool(self.renew)
            except Exception as error:
                # 한 번의 실패로 갱신이 멈추면 7일 뒤 모든 신호가 끊긴다.
                logger.warning("gmail_renew_failed reason=%s", type(error).__name__)
            await asyncio.sleep(CHECK_EVERY)

    def stop(self, scope: Scope) -> None:
        """끊기 전에 신호를 멈춘다. 실패해도 연결이 없는 신호는 버리고 7일 안에 저절로 끝난다."""
        try:
            self._api(scope).stop()
        except (ReconnectRequired, *TEMPORARY):
            pass

    def forget(self, scope: Scope) -> None:
        """연결을 지우거나 바꾼 뒤에 부른다."""
        with self._lock:
            self._forget(_owner(scope))

    def _forget(self, owner: tuple) -> None:
        self._watched.pop(owner, None)
        for mail in self._recent.pop(owner, ()):
            mail.forget()

    # 신호 받기

    def check(self, authorization: str) -> None:
        """Google이 서명했고, 우리 구독의 서비스 계정이, 이 주소로 보낸 신호인지 확인한다."""
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise PushRejected
        try:
            claims = jwt.decode(
                token,
                self._signing_key(token),
                algorithms=["RS256"],
                audience=self._audience,
                options={"require": ["exp", "iat", "iss", "aud"]},
                leeway=30,
            )
        except jwt.PyJWKClientConnectionError:
            raise
        except jwt.PyJWTError:
            raise PushRejected from None
        if (
            claims["iss"] not in ISSUERS
            or claims.get("email") != self._account
            or claims.get("email_verified") not in (True, "true")
        ):
            raise PushRejected

    def receive(self, email: str, history_id: int) -> None:
        for scope, connection in self._store.find(GMAIL, self._account_key(email)):
            # 두 번 오거나 늦게 온 신호는 이미 읽은 위치보다 앞선다.
            if connection.cursor is not None and history_id <= int(connection.cursor):
                continue
            try:
                self.read(scope)
            except ReconnectRequired:
                # 다시 보내도 읽을 수 없다. 앱의 연결 상태가 다시 연결하라고 알린다.
                continue

    def read(self, scope: Scope) -> None:
        """저장한 위치 다음부터 읽는다. 이미 읽는 중이면 그쪽이 끝난 뒤 한 번 더 읽게 한다."""
        owner = _owner(scope)
        with self._lock:
            if owner in self._reading:
                self._again.add(owner)
                return
            self._reading.add(owner)
        try:
            while True:
                self._read(scope)
                with self._lock:
                    if owner not in self._again:
                        self._reading.discard(owner)
                        return
                    self._again.discard(owner)
        except BaseException:
            with self._lock:
                self._reading.discard(owner)
                self._again.discard(owner)
            raise

    def _read(self, scope: Scope) -> None:
        connection = self._store.load(scope, GMAIL)
        if connection is None:
            return
        source = GmailChanges(self._api(scope))
        try:
            events, cursor = collect(source, scope, connection.cursor)
        except HistoryExpired:
            logger.warning("gmail_history_expired")
            events, cursor = collect(source, scope, None)
        self._keep(scope, connection, events, cursor)

    def _keep(self, scope: Scope, connection: Connection, events: list[Event], cursor: str) -> None:
        mails = [
            RecentMail(
                subject=str(event.payload["subject"])[:300],
                sender=str(event.payload["from"])[:300],
                received_at=event.occurred_at,
            )
            for event in events
        ]
        with self._lock:
            # 읽는 동안 끊었거나 다른 계정으로 바꿨으면 저장되지 않는다. 읽은 메일도 버린다.
            if not self._store.move_cursor(scope, GMAIL, connection, cursor) or not mails:
                return
            recent = self._recent.setdefault(_owner(scope), deque())
            recent.extend(mails)
            while len(recent) > RECENT:
                recent.popleft().forget()
        logger.info("gmail_read count=%d", len(mails))
        if hook := self.on_mail:
            for event, mail in zip(events, mails, strict=True):
                try:
                    hook(event, mail)
                except Exception as error:
                    # 위치를 이미 옮겼다. 판단 실패로 Google에 재전송을 요청하지 않는다.
                    logger.warning("gmail_hook_failed reason=%s", type(error).__name__)

    def standing(self, scope: Scope) -> list[RecentMail]:
        with self._lock:
            return standing(self._recent.get(_owner(scope), ()))

    def notice(self, scope: Scope, notice_id: UUID) -> MailNotice | None:
        """알릴 내용. 연결을 끊었거나 메일이 목록에서 밀려났거나 새 알림이 대신하면 없다."""
        for mail in self.standing(scope):
            judgment = mail.judgment
            if judgment and judgment.notice_id == notice_id:
                return MailNotice(message=judgment.message, replaces=judgment.replaces)
        return None

    def recent(self, scope: Scope) -> RecentMails:
        connection = self._store.load(scope, GMAIL)
        if connection is None:
            return RecentMails(status="not_connected")
        with self._lock:
            token, _ = self._watched.get(_owner(scope), (b"", 0.0))
            mails = list(self._recent.get(_owner(scope), ()))
        return RecentMails(
            status="watching" if token == connection.encrypted_token else "waiting",
            mails=mails[::-1],
        )


def from_env(gmail: GmailConnections | None, signing_key: SigningKey) -> GmailMail | None:
    values = settings()
    if values is None:
        return None
    if gmail is None:
        raise RuntimeError("새 메일 신호를 받으려면 Gmail 연결 설정이 먼저 필요합니다.")
    return GmailMail(
        gmail,
        *values,
        audience=f"https://{os.getenv('PLAYGROUND_HOST', '')}{PUSH_PATH}",
        signing_key=signing_key,
        http=httpx.Client(timeout=10, trust_env=False),
    )


def _notice(body: bytes) -> tuple[str, int] | None:
    try:
        data = json.loads(base64.urlsafe_b64decode(json.loads(body)["message"]["data"]))
        return str(data["emailAddress"]), int(data["historyId"])
    except (KeyError, TypeError, ValueError):
        return None


async def push(request: Request) -> Response:
    """Google Pub/Sub 전용. 2xx가 아니면 Google이 나중에 다시 보낸다."""
    mail: GmailMail = request.app.state.gmail_mail
    try:
        await run_in_threadpool(mail.check, request.headers.get("authorization", ""))
    except PushRejected:
        return Response(status_code=401)
    except jwt.PyJWKClientConnectionError:
        return Response(status_code=503)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return Response(status_code=413)
    notice = _notice(body)
    if notice is None:
        # 다시 보내도 같은 내용이므로 받은 것으로 하고 버린다.
        logger.warning("gmail_push_malformed")
        return Response(status_code=204)
    try:
        await run_in_threadpool(mail.receive, *notice)
    except TEMPORARY as error:
        logger.warning("gmail_push_failed reason=%s", type(error).__name__)
        return Response(status_code=503)
    return Response(status_code=204)


router = APIRouter(prefix="/runs/mail-notices", tags=["외부 계정 연결"])


@router.get(
    "/{notice_id}",
    summary="새 메일 알림의 문구 조회",
    responses={404: {"description": "내 알림이 아니거나 더 이상 유효하지 않습니다."}},
)
def notice(request: Request, notice_id: UUID) -> MailNotice:
    mail: GmailMail | None = request.app.state.gmail_mail
    found = mail.notice(request.state.scope, notice_id) if mail else None
    if found is None:
        raise HTTPException(404, "알림을 찾을 수 없습니다.")
    return found


def install_recent(app: FastAPI) -> None:
    # 웹 세션 전용이다. /api와 공유하는 실행 라우터에 등록하지 않는다.
    @app.get("/runs/gmail", include_in_schema=False)
    def recent(request: Request) -> RecentMails:
        scope = request.state.app_scope
        if scope is None:
            raise HTTPException(403, "개인 API 키로 로그인해 주세요.")
        mail: GmailMail | None = request.app.state.gmail_mail
        return mail.recent(scope) if mail else RecentMails(status="unavailable")
