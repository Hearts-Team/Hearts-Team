"""Google로 로그인하는 기존 계정에 Android 시연 일정을 준비하고 다시 읽는다. 운영자만 직접 실행한다."""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from typing import NamedTuple
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import httpx
from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from app.contracts import Scope, TimeWindow
from app.contracts.agenda import AgendaEntry, AgendaWrite, Inquiry
from app.contracts.operations import ResourceReadError
from app.core.budget import KST
from app.core.config import (
    BedrockConfig,
    ModelRoutes,
    bedrock_preset,
    default_mode,
    openai_api_key,
)
from app.core.http import direct_transport
from app.developer_openapi import Config
from app.integration.agenda import Agenda, AgendaConflict, account_id
from app.integration.connectors.kat import KatSettings, normalize
from app.interaction.booking import demo_owner, demo_round
from app.playground import scope_for
from app.runtime.checkpoint import RuntimeStore
from app.runtime.checks import overlaps

WORK, CHECKUP = "발표", "건강검진 예약"
LABELS = (WORK, CHECKUP)
# 연도나 달을 잘못 적은 기준일로 일정을 남기지 않는다.
MAX_DAYS_AHEAD = 3

HELP = """\
앱에서 Google로 로그인하는 기존 계정 하나에 준비합니다. 기준일 D(한국 시간)에 맞춰 다음을 추가합니다.
  D+1 09:00~12:00  발표
  D+1 10:00~10:30  건강검진 예약. 문의할 시간은 D+5, D+6 각각 10:30~11:00
제안, 통화 결과, 상품이나 장바구니 자료는 만들지 않습니다. 쇼핑 장면에는 준비할 일정이 없습니다.
계정에 이미 있는 일정은 고치거나 지우지 않습니다. 시연 시간과 겹치면 저장하지 않고 멈춥니다.
Google 캘린더는 조회하지 않으므로 그쪽 일정과 겹치는지는 직접 확인하세요.

명령
  check   서버와 같은 환경 변수가 시연 조건에 맞는지 확인합니다. DB에 접속하지 않습니다.
          --remote를 붙이면 실행 중인 서버의 GET /api/config를 읽고, 인증 없는 빈 요청이
          통화 결과 수신 주소에서 거절되는지도 확인합니다. 전화는 걸지 않습니다.
  seed    넣을 내용과 저장된 내용을 비교합니다. --write --consented를 붙일 때만 저장합니다.
  read    저장된 일정을 읽습니다.

환경 변수 (.env를 자동으로 읽지 않으며 값은 출력하지 않습니다)
  HEARTS_DEMO_OWNER, HEARTS_DEMO_ROUND  서버에 설정한 것과 같은 소유자 이름과 회차.
                                        이메일이나 API 키를 적지 않음
  HEARTS_GOOGLE_CLIENT_IDS, HEARTS_GOOGLE_LOGIN_ALLOW
                                        서버의 Google 로그인 설정. 허용 목록에서 이메일에
                                        연결한 소유자 이름만 HEARTS_DEMO_OWNER로 받음
  HEARTS_DEMO_DATABASE_URL              그 서버가 쓰는 Runtime DB 주소. seed와 read에 필요
  HEARTS_BOOKING_INQUIRY_NUMBERS        전화에 동의한 팀원의 번호 하나. 숫자만 적음
  HEARTS_DEMO_SERVER, HEARTS_DEMO_API_KEY  check --remote에 쓰는 https 주소와 같은 소유자의 키

서버 컨테이너의 DB 주소를 화면에 드러내지 않고 넘기는 예
  docker compose exec api sh -c \\
    'HEARTS_DEMO_DATABASE_URL="$RUNTIME_DATABASE_URL" python -m tools.android_demo seed'

같은 회차와 기준일로 다시 실행해도 중복되지 않습니다. 직접 고친 일정은 덮어쓰지 않습니다.
지운 일정은 하루 동안 다시 만들지 않습니다. 그 뒤 같은 회차로 저장하면 다시 생깁니다.
다시 시연할 때는 이전 시연 일정 두 개를 지우고 새 회차를 쓰세요. 다른 일정은 지우지 마세요.
일정에는 만료가 없습니다. 끝나면 앱이나 DELETE /api/calendar/events/{event_id}로 지우세요.
"""


class DemoError(Exception):
    """운영자에게 그대로 보여 줄 오류. 번호, 주소, 키와 계정 이름을 넣지 않는다."""


class Plan(NamedTuple):
    ids: dict[str, UUID]
    events: dict[str, AgendaWrite]

    @property
    def busy(self) -> tuple[TimeWindow, ...]:
        """다른 일정이 있으면 시연 결과가 달라지는 구간."""
        events = tuple(event.window for event in self.events.values() if event.window)
        inquiry = self.events[CHECKUP].inquiry
        return events + (inquiry.windows if inquiry else ())


class State(NamedTuple):
    events: Mapping[str, AgendaEntry | None]

    @property
    def ready(self) -> bool:
        return all(self.events.values())


class Check(NamedTuple):
    label: str
    ok: bool


def account() -> Scope:
    """Google 로그인이 쓰는 계정을 같은 방법으로 찾는다. 다른 계정을 인자로 받지 않는다."""
    owner = demo_owner()
    if owner is None:
        raise DemoError(
            "HEARTS_DEMO_OWNER에는 HEARTS_GOOGLE_LOGIN_ALLOW에서 이메일에 연결한 "
            "소유자 이름을 지정하세요. HEARTS_GOOGLE_CLIENT_IDS도 필요합니다."
        )
    # 로그인이 발급하는 키는 기존 API 키와 같은 계정을 가리킨다.
    scope = scope_for("api", owner)
    if demo_round(scope) is None:
        raise DemoError("HEARTS_DEMO_ROUND를 확인하세요.")
    return scope


def team_number() -> str:
    """허용 목록이 동의한 한 명으로 좁혀져 있을 때만 번호를 쓴다."""
    listed = os.getenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "").split(",")
    numbers = [number.strip() for number in listed if number.strip()]
    try:
        # 발신부는 정규화한 번호를 목록의 글자와 비교하므로 표기까지 같아야 한다.
        if len(numbers) == 1 and normalize(numbers[0]) == numbers[0]:
            return numbers[0]
    except ValueError:
        pass
    raise DemoError(
        "HEARTS_BOOKING_INQUIRY_NUMBERS에 동의한 팀원의 국내 번호 하나를 숫자로만 지정하세요."
    )


def start_day(value: date | None, today: date) -> date:
    day = value or today
    if not today <= day <= today + timedelta(days=MAX_DAYS_AHEAD):
        raise DemoError(f"기준일은 오늘부터 {MAX_DAYS_AHEAD}일 뒤까지만 지정할 수 있습니다.")
    return day


def event_ids(scope: Scope) -> dict[str, UUID]:
    """기준일을 ID에 넣지 않는다. 한 회차를 다른 날짜로 두 번 준비하면 충돌로 드러난다."""
    owner, name = account_id(scope), demo_round(scope)
    return {label: uuid5(owner, f"android-demo:{name}:{label}") for label in LABELS}


def make_plan(scope: Scope, day: date, number: str) -> Plan:
    def window(days: int, start: time, end: time) -> TimeWindow:
        at = day + timedelta(days=days)
        return TimeWindow(
            start=datetime.combine(at, start, KST), end=datetime.combine(at, end, KST)
        )

    inquiry = Inquiry(
        destination="가상 검진센터",
        phone_number=number,
        windows=tuple(window(days, time(10, 30), time(11)) for days in (5, 6)),
    )
    return Plan(
        ids=event_ids(scope),
        events={
            WORK: AgendaWrite(title=WORK, window=window(1, time(9), time(12))),
            CHECKUP: AgendaWrite(
                title=CHECKUP, window=window(1, time(10), time(10, 30)), inquiry=inquiry
            ),
        },
    )


@asynccontextmanager
async def open_store(*, write: bool = False) -> AsyncGenerator[RuntimeStore]:
    """실행 중인 서버의 DB에 붙는다. 표를 만들거나 만료 기록을 정리하는 서버 시작 절차는 거치지 않는다."""
    url = os.getenv("HEARTS_DEMO_DATABASE_URL", "").strip()
    if not url.startswith("postgresql://"):
        raise DemoError("HEARTS_DEMO_DATABASE_URL에 postgresql 형식의 주소가 필요합니다.")
    # 연결 실패 경고에는 호스트와 계정이 들어간다. 처리기가 없으면 표준 오류로 나간다.
    logging.getLogger("psycopg.pool").addHandler(logging.NullHandler())
    # 조회 명령에서 쓰기를 부르면 DB가 거절한다.
    mode = "off" if write else "on"
    try:
        pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
            url,
            min_size=1,
            max_size=2,
            timeout=10,
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
                "connect_timeout": 3,
                "options": "-c search_path=runtime -c statement_timeout=5000 "
                f"-c default_transaction_read_only={mode}",
            },
        )
        async with pool:
            # 상속한 __aenter__의 반환 타입은 상위 저장소이므로 만든 객체를 그대로 넘긴다.
            store = RuntimeStore(pool)
            async with store:
                yield store
    except (DatabaseError, TimeoutError):
        raise DemoError("Runtime DB를 확인하지 못했습니다.") from None


async def _events(agenda: Agenda, ids: dict[str, UUID]) -> dict[str, AgendaEntry | None]:
    found: dict[str, AgendaEntry | None] = {}
    for label, event_id in ids.items():
        try:
            found[label] = await agenda.get(event_id)
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
            found[label] = None
    return found


def _same(saved: AgendaEntry, wanted: AgendaWrite) -> bool:
    return saved.model_dump(exclude={"event_id", "revision"}) == wanted.model_dump(
        exclude={"expected_revision"}
    )


async def _compare(agenda: Agenda, plan: Plan) -> State:
    """저장된 일정이 비어 있거나 계획과 같을 때만 통과한다. 다른 일정의 내용은 출력하지 않는다."""
    state = State(await _events(agenda, plan.ids))
    for label, saved in state.events.items():
        if saved and not _same(saved, plan.events[label]):
            raise DemoError(
                f"이 회차의 {label} 일정이 준비할 내용과 다릅니다. 덮어쓰지 않았습니다. "
                "기준일과 번호를 확인하거나 새 회차를 쓰세요."
            )
    busy = plan.busy
    period = TimeWindow(start=min(w.start for w in busy), end=max(w.end for w in busy))
    own = set(plan.ids.values())
    if any(
        item.event_id not in own and item.window and any(overlaps(item.window, w) for w in busy)
        for item in await agenda.entries(period)
    ):
        raise DemoError(
            "시연 시간과 겹치는 다른 일정이 있습니다. 바꾸지 않았습니다. "
            "--day로 다른 기준일을 고르세요. 이전 시연 일정이면 앱에서 지우세요."
        )
    return state


def _require_demo(scope: Scope) -> None:
    """명령을 거치지 않고 불러도 서버가 지정한 계정이 아니면 DB를 열지 않는다."""
    if demo_round(scope) is None:
        raise ResourceReadError("not_found")


async def seed(scope: Scope, plan: Plan, *, write: bool = False) -> State:
    """write가 아니면 저장된 일정과 비교만 한다. 저장한 뒤에는 원본을 다시 읽은 값을 돌려준다."""
    _require_demo(scope)
    async with open_store(write=write) as store:
        if not write:
            return await _compare(Agenda(store, scope), plan)
        try:
            # 두 일정은 함께 저장하거나 모두 되돌린다. 검사와 저장 사이에 다른 쓰기가 끼어들지 못한다.
            async with Agenda.edit(store, scope) as agenda:
                await _compare(agenda, plan)
                saved = {
                    label: await agenda.put(plan.ids[label], event)
                    for label, event in plan.events.items()
                }
        except AgendaConflict:
            raise DemoError(
                "이 회차에서 직접 지웠거나 방금 바뀐 일정이 있어 저장하지 않았습니다. 새 회차를 쓰세요."
            ) from None
        state = State(await _events(Agenda(store, scope), plan.ids))
        if state != State(saved):
            raise DemoError("저장한 직후 원본이 달라졌습니다. read로 확인하세요.")
        return state


async def read(scope: Scope) -> State:
    _require_demo(scope)
    async with open_store() as store:
        return State(await _events(Agenda(store, scope), event_ids(scope)))


def _passes(check) -> bool:
    try:
        return bool(check())
    except (DemoError, ValueError):
        # 설정 오류 문구에 값이 섞여도 출력하지 않도록 통과 여부만 남긴다.
        return False


def _model_ready() -> bool:
    ModelRoutes.load(default_mode())
    if default_mode() == "bedrock":
        return bool(BedrockConfig.from_env(preset=bedrock_preset()))
    return bool(openai_api_key())


def _callback_ready() -> bool:
    settings = KatSettings.from_env()
    return bool(settings and settings.result_url and settings.result_secret)


def _inquiry_only() -> bool:
    settings = KatSettings.from_env()
    return bool(settings and not settings.confirm_numbers)


def local_checks() -> list[Check]:
    """설정의 형식과 조합만 본다. 모델, 전화, DB에 요청하지 않는다."""
    return [
        Check("Google 로그인에 연결된 계정과 회차", _passes(account)),
        Check("문의를 허용한 팀원 번호 하나", _passes(team_number)),
        Check("KAT 키와 통화 결과 수신 설정", _passes(_callback_ready)),
        Check("예약 확정 전화를 허용한 번호 없음", _passes(_inquiry_only)),
        Check("모델 설정", _passes(_model_ready)),
    ]


def _server() -> tuple[str, str]:
    key = os.getenv("HEARTS_DEMO_API_KEY", "").strip()
    try:
        parts = urlsplit(os.getenv("HEARTS_DEMO_SERVER", "").strip())
        valid = (
            parts.scheme == "https"
            and parts.hostname
            and (parts.port is None or parts.port > 0)
            and parts.path in ("", "/")
            and not (parts.query or parts.fragment or parts.username or parts.password)
        )
        server = f"https://{parts.netloc}" if valid else None
    except ValueError:
        server = None
    if not server or not key or not key.isascii() or not key.isprintable() or " " in key:
        raise DemoError("HEARTS_DEMO_SERVER의 https 주소와 HEARTS_DEMO_API_KEY를 확인하세요.")
    return server, key


async def remote_checks(
    scope: Scope, transport: httpx.AsyncBaseTransport | None = None
) -> list[Check]:
    """키는 지정한 서버의 GET /api/config에만 보낸다. 결과 수신 주소에는 키 없이 빈 요청을 보낸다."""
    server, key = _server()
    try:
        settings = KatSettings.from_env()
    except ValueError:
        settings = None
    async with httpx.AsyncClient(
        timeout=10,
        transport=transport if transport is not None else direct_transport(),
        trust_env=False,
        follow_redirects=False,
    ) as client:
        config = mobile_use = None
        try:
            response = await client.get(f"{server}/api/config", headers={"X-API-Key": key})
            body = response.json() if response.status_code == 200 else None
            if isinstance(body, dict):
                # 모바일 설정이 앱과 맞지 않아도 조회 실패로 뭉뚱그리지 않고 따로 알린다.
                mobile_use = body.get("mobile_use")
                config = Config.model_validate(body | {"mobile_use": None})
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            pass
        if config is None:
            return [Check("서버 설정 조회", False)]
        model = config.openai_model if config.default_mode == "openai" else config.bedrock_model
        checks = [
            Check("서버 설정 조회", True),
            Check("API 키가 준비한 계정의 것", config.user_id == scope.user_id),
            Check("공용 서버이고 시험용 제안함이 아님", config.shared and _live_inbox(config)),
            Check("예약 제안", config.booking.proposals),
            Check("시간 문의 전화", config.booking.inquiry),
            Check("시연용 검진 알림", config.booking.demo_notices),
            Check("쇼핑 요청 분류", _routes_shopping(mobile_use)),
            Check("서버의 모델", bool(model and model.strip())),
        ]
        reached = False
        if settings and settings.result_url:
            # 설정 응답이 준 쿠키도 수신 주소로 보내지 않는다.
            client.cookies.clear()
            try:
                # 수신부는 본문을 읽기 전에 인증부터 거절한다. 프록시의 401과는 문구로 구별한다.
                answer = await client.post(settings.result_url)
                reached = answer.status_code == 401 and answer.json() == {
                    "detail": "결과 인증 실패"
                }
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                pass
        return [*checks, Check("통화 결과 수신 주소 도달", reached)]


def _routes_shopping(info: object) -> bool:
    """Android 앱이 쇼핑 요청을 서버에 물어보는 조건과 같다. 모르는 기능은 앱처럼 무시한다."""
    if not isinstance(info, dict):
        return False
    version, capabilities = info.get("version"), info.get("capabilities")
    return (
        type(version) is int
        and version == 1
        and isinstance(capabilities, list)
        and "elements" in capabilities
        and info.get("routing") is True
    )


def _live_inbox(config: Config) -> bool:
    return config.inbox is not None and not config.inbox.lab


def _span(window: TimeWindow) -> str:
    start, end = window.start.astimezone(KST), window.end.astimezone(KST)
    return f"{start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M}"


def _report(checks: list[Check]) -> None:
    for item in checks:
        print(f"{'확인' if item.ok else '필요'}  {item.label}")


def _show(state: State, plan: Plan | None = None) -> None:
    """이름은 정해 둔 것만 쓴다. 사용자가 고친 제목이나 문의 번호는 출력하지 않는다."""
    for label, item in state.events.items():
        window = item.window if item else plan and plan.events[label].window
        status = "저장됨" if item else "없음"
        print(f"{label}: {status}" + (f" · {_span(window)}" if window else ""))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.android_demo",
        description=__doc__,
        epilog=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="설정만 확인")
    check.add_argument("--remote", action="store_true", help="실행 중인 서버에도 조회 요청을 보냄")
    prepare = commands.add_parser("seed", help="넣을 내용을 비교하고, --write이면 저장")
    prepare.add_argument(
        "--day", type=date.fromisoformat, help="기준일 D(YYYY-MM-DD). 기본값은 한국 시간 오늘"
    )
    prepare.add_argument("--write", action="store_true", help="실제로 저장")
    prepare.add_argument(
        "--consented",
        action="store_true",
        help="허용한 번호의 팀원에게 시연 전화 동의를 받았음",
    )
    commands.add_parser("read", help="저장된 일정 조회")
    return parser


async def _run(args: argparse.Namespace) -> int:
    if args.command == "check":
        checks = local_checks()
        _report(checks)
        if args.remote:
            remote = await remote_checks(account())
            _report(remote)
            checks += remote
        return 0 if all(item.ok for item in checks) else 1
    scope = account()
    if args.command == "read":
        state = await read(scope)
        _show(state)
        return 0 if state.ready else 1
    plan = make_plan(scope, start_day(args.day, datetime.now(KST).date()), team_number())
    if args.write and not args.consented:
        raise DemoError("팀원에게 전화 동의를 받은 뒤 --consented를 함께 지정하세요.")
    state = await seed(scope, plan, write=args.write)
    _show(state, plan)
    print(
        "저장한 원본을 다시 읽었습니다." if args.write else "비교만 했습니다. 저장하지 않았습니다."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except DemoError as exc:
        print(exc, file=sys.stderr)
    except ResourceReadError:
        print("저장된 원본을 확인하지 못했습니다.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
