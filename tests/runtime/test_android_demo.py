"""시연 준비 명령은 Google 로그인에 연결된 계정에만, 시킨 때만 쓴다. 번호와 계정은 모두 시험용이다."""

import asyncio
import os
from datetime import date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from app.contracts import TimeWindow
from app.contracts.agenda import AgendaWrite
from app.contracts.mobile_use import MobileConfig
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda
from app.playground import scope_for
from app.runtime import mobile
from tools import android_demo as demo

from .api_helpers import issue, shared_client
from .run_helpers import DATABASE
from .test_booking_inquiries import live as live

NUMBER = "01000000000"
KEY = "demo-api-key"
EMAIL = "presenter@example.com"
SERVER = "https://hearts.invalid"
CALLBACK = "https://hearts.invalid/kat/result"
NEW_YEAR = date(2026, 12, 30)


@pytest.fixture
def scope(monkeypatch):
    owner = uuid4().hex
    for name, value in {
        "HEARTS_DEMO_OWNER": owner,
        "HEARTS_DEMO_ROUND": "round-1",
        "HEARTS_GOOGLE_CLIENT_IDS": "client.test",
        "HEARTS_GOOGLE_LOGIN_ALLOW": f"{EMAIL}={owner}",
        "HEARTS_DEMO_DATABASE_URL": DATABASE,
        "HEARTS_DEMO_SERVER": SERVER,
        "HEARTS_DEMO_API_KEY": KEY,
        "HEARTS_BOOKING_INQUIRY_NUMBERS": NUMBER,
        "HEARTS_MAIN_MODEL": "openai",
        "OPENAI_API_KEY": "offline-test",
        "KAT_API_KEY": "test-only",
        "KAT_RESULT_URL": CALLBACK,
        "KAT_RESULT_SECRET": "s" * 40,
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("HEARTS_KAT_CONFIRM_NUMBERS", "HEARTS_LLM_MODELS"):
        monkeypatch.delenv(name, raising=False)
    return scope_for("api", owner)


@pytest.fixture
def no_database(monkeypatch):
    def refuse(**kwargs):
        pytest.fail("DB에 접속하면 안 됩니다.")

    monkeypatch.setattr(demo, "open_store", refuse)


def period(start, end):
    return TimeWindow(start=datetime.fromisoformat(start), end=datetime.fromisoformat(end))


def seed(scope, day=NEW_YEAR, *, write=True):
    return asyncio.run(demo.seed(scope, demo.make_plan(scope, day, NUMBER), write=write))


async def rows(reopen, scope):
    """이 계정의 행만 읽는다. 다른 시험의 만료 기록은 그사이 정리될 수 있다."""
    async with reopen() as storage, storage.store.conn.connection() as db:
        result = await db.execute(
            "SELECT prefix, key, value FROM store "
            "WHERE position(%s in prefix || key || value::text) > 0",
            (str(scope.user_id),),
        )
        return {(row["prefix"], row["key"]): row["value"] for row in await result.fetchall()}


def in_agenda(reopen, scope, use):
    async def scenario():
        async with reopen() as storage:
            return await use(Agenda(storage.store, scope))

    return asyncio.run(scenario())


def test_relative_plan_crosses_the_year_in_korean_time(scope):
    plan = demo.make_plan(scope, NEW_YEAR, NUMBER)
    assert {label: event.window for label, event in plan.events.items()} == {
        demo.WORK: period("2026-12-31T09:00+09:00", "2026-12-31T12:00+09:00"),
        demo.CHECKUP: period("2026-12-31T10:00+09:00", "2026-12-31T10:30+09:00"),
    }
    assert plan.events[demo.CHECKUP].inquiry.windows == (
        period("2027-01-04T10:30+09:00", "2027-01-04T11:00+09:00"),
        period("2027-01-05T10:30+09:00", "2027-01-05T11:00+09:00"),
    )
    assert plan.events[demo.WORK].inquiry is None


@pytest.mark.parametrize("days", [-1, 4])
def test_day_must_be_today_or_a_few_days_ahead(days):
    with pytest.raises(demo.DemoError):
        demo.start_day(NEW_YEAR + timedelta(days=days), NEW_YEAR)
    assert demo.start_day(None, NEW_YEAR) == NEW_YEAR


@pytest.mark.parametrize("numbers", [None, "", " , ", f"{NUMBER},01000000001", "119"])
def test_unclear_number_refuses_before_opening_the_database(
    scope, no_database, monkeypatch, capsys, numbers
):
    if numbers is None:
        monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS")
    else:
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", numbers)
    assert demo.main(["seed", "--write", "--consented"]) == 1
    shown = capsys.readouterr()
    assert "HEARTS_BOOKING_INQUIRY_NUMBERS" in shown.err
    assert not any(part.strip() in shown.err for part in (numbers or "").split(",") if part.strip())


def test_the_one_listed_number_is_used_however_it_is_written(monkeypatch):
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "010-0000-0000")
    assert demo.team_number() == "01000000000"


def test_write_needs_consent_and_a_configured_account(scope, no_database, monkeypatch, capsys):
    assert demo.main(["seed", "--write"]) == 1
    assert "--consented" in capsys.readouterr().err
    monkeypatch.setenv("HEARTS_DEMO_ROUND", "잘못된 회차")
    for command in (["seed", "--write", "--consented"], ["read"], ["check", "--remote"]):
        assert demo.main(command) == 1
        assert "HEARTS_DEMO_ROUND" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HEARTS_DEMO_OWNER", EMAIL),
        ("HEARTS_DEMO_OWNER", KEY),
        ("HEARTS_GOOGLE_LOGIN_ALLOW", f"{EMAIL}=someone-else"),
        ("HEARTS_GOOGLE_LOGIN_ALLOW", ""),
        ("HEARTS_GOOGLE_CLIENT_IDS", ""),
    ],
)
def test_only_the_owner_mapped_by_google_login_is_accepted(
    scope, no_database, monkeypatch, capsys, name, value
):
    assert demo.account() == scope
    monkeypatch.setenv(name, value)
    for command in (["seed", "--write", "--consented"], ["read"], ["check", "--remote"]):
        assert demo.main(command) == 1
        shown = capsys.readouterr()
        assert "HEARTS_GOOGLE_LOGIN_ALLOW" in shown.err
        assert EMAIL not in shown.out + shown.err and KEY not in shown.out + shown.err


def test_database_address_is_required_and_never_printed(scope, monkeypatch, capsys):
    # 일반 서버 설정만 있을 때 그 DB에 쓰지 않는다.
    monkeypatch.setenv("RUNTIME_DATABASE_URL", "postgresql://app:hidden-password@db.invalid/agent")
    monkeypatch.delenv("HEARTS_DEMO_DATABASE_URL")
    assert demo.main(["read"]) == 1
    monkeypatch.setenv("HEARTS_DEMO_DATABASE_URL", "mysql://app:hidden-password@db.invalid/agent")
    assert demo.main(["read"]) == 1
    shown = capsys.readouterr()
    assert shown.err.count("HEARTS_DEMO_DATABASE_URL") == 2
    assert "hidden-password" not in shown.out + shown.err


@pytest.mark.parametrize(
    ("name", "value", "label"),
    [
        ("HEARTS_DEMO_OWNER", "", "Google 로그인에 연결된 계정과 회차"),
        ("HEARTS_BOOKING_INQUIRY_NUMBERS", "", "문의를 허용한 팀원 번호 하나"),
        ("KAT_RESULT_URL", "http://hearts.invalid/kat/result", "KAT 키와 통화 결과 수신 설정"),
        ("HEARTS_KAT_CONFIRM_NUMBERS", NUMBER, "예약 확정 전화를 허용한 번호 없음"),
        ("OPENAI_API_KEY", "", "모델 설정"),
    ],
)
def test_local_check_reports_each_missing_setting(
    scope, no_database, monkeypatch, capsys, name, value, label
):
    async def refuse(*args, **kwargs):
        pytest.fail("설정만 확인할 때 외부로 요청하면 안 됩니다.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    assert demo.main(["check"]) == 0
    monkeypatch.setenv(name, value)
    capsys.readouterr()
    assert demo.main(["check"]) == 1
    shown = capsys.readouterr()
    assert f"필요  {label}" in shown.out.splitlines()
    assert NUMBER not in shown.out + shown.err and "s" * 40 not in shown.out + shown.err


class Server:
    """서버 대역. 받은 요청과 돌려줄 설정만 가진다."""

    def __init__(self, scope):
        self.requests = []
        self.status = 200
        self.callback = httpx.Response(401, json={"detail": "결과 인증 실패"})
        self.config = {
            "inbox": {"lab": False, "live_model": False},
            # Android 앱은 푸시 토큰 없이 등록한다. FCM이 없는 서버가 기본 조건이다.
            "booking": {
                "proposals": True,
                "inquiry": True,
                "demo_notices": True,
                "push_platforms": [],
            },
            "user_id": str(scope.user_id),
            "shared": True,
            "web_session": False,
            "developer_keys": False,
            "default_mode": "openai",
            "openai_model": "test-model",
            "bedrock_model": None,
            "system_prompt": "",
            "tools": [],
            "mobile_use": MobileConfig(**mobile.SUPPORT.model_dump(), routing=True).model_dump(),
            "browser": None,
            "max_model_calls": 1,
            "max_tool_calls": 1,
        }

    def __call__(self, request):
        self.requests.append(request)
        if request.url.path == "/kat/result":
            return self.callback
        return httpx.Response(
            self.status,
            json=self.config,
            headers={"Location": "https://other.invalid/", "Set-Cookie": "session=private; Path=/"},
        )

    def failures(self, scope):
        checks = asyncio.run(demo.remote_checks(scope, httpx.MockTransport(self)))
        return [check.label for check in checks if not check.ok]


def test_remote_check_only_reads_config_and_probes_without_a_secret(scope):
    server = Server(scope)
    assert server.failures(scope) == []
    config, callback = server.requests
    assert (config.method, str(config.url)) == ("GET", f"{SERVER}/api/config")
    assert config.headers["x-api-key"] == KEY
    assert config.headers["x-hearts-platform"] == "android"
    # 전화 요청이 아니며 수신부가 결과로 받아들일 내용도 없다.
    assert (callback.method, str(callback.url), callback.content) == ("POST", CALLBACK, b"")
    assert not {"x-api-key", "authorization", "cookie"} & set(callback.headers)
    assert KEY not in str(callback.url) and KEY not in callback.headers.values()


@pytest.mark.parametrize(
    ("change", "label"),
    [
        ({"user_id": str(uuid4())}, "API 키가 준비한 계정의 것"),
        ({"inbox": {"lab": True, "live_model": True}}, "공용 서버이고 시험용 제안함이 아님"),
        ({"inbox": None}, "공용 서버이고 시험용 제안함이 아님"),
        ({"booking": {"proposals": True, "demo_notices": True}}, "시간 문의 전화"),
        ({"booking": {"inquiry": True, "demo_notices": True}}, "예약 제안"),
        ({"booking": {"proposals": True, "inquiry": True}}, "시연용 검진 알림"),
        ({"openai_model": None}, "서버의 모델"),
        ({"openai_model": " "}, "서버의 모델"),
        ({"default_mode": "bedrock"}, "서버의 모델"),
    ],
)
def test_remote_check_names_the_unready_part(scope, change, label):
    server = Server(scope)
    server.config |= change
    assert server.failures(scope) == [label]


@pytest.mark.parametrize("platforms", [None, ["ios"], ["android"]])
def test_remote_check_does_not_depend_on_push_delivery(scope, platforms):
    server = Server(scope)
    if platforms is None:
        del server.config["booking"]["push_platforms"]
    else:
        server.config["booking"]["push_platforms"] = platforms
    assert server.failures(scope) == []


@pytest.mark.parametrize(
    ("change", "ready"),
    [
        ({"capabilities": ["elements", "future"]}, True),
        ({"routing": False}, False),
        ({"routing": None}, False),
        ({"routing": "true"}, False),
        ({"version": 2}, False),
        ({"version": True}, False),
        ({"capabilities": ["tap", "scroll", "type"]}, False),
        ({"capabilities": None}, False),
    ],
)
def test_remote_check_reads_mobile_support_like_the_app(scope, change, ready):
    server = Server(scope)
    server.config["mobile_use"] |= change
    assert server.failures(scope) == ([] if ready else ["쇼핑 요청 분류"])


@pytest.mark.parametrize("field", ["version", "capabilities", "routing", None])
def test_remote_check_names_missing_mobile_support(scope, field):
    server = Server(scope)
    del (server.config["mobile_use"] if field else server.config)[field or "mobile_use"]
    assert server.failures(scope) == ["쇼핑 요청 분류"]


@pytest.mark.parametrize("missing", ["user_id", "default_mode", None])
def test_remote_check_stops_on_an_unreadable_config(scope, missing):
    server = Server(scope)
    if missing:
        del server.config[missing]
    else:
        server.config = []
    assert server.failures(scope) == ["서버 설정 조회"]
    assert len(server.requests) == 1


def test_remote_check_stops_on_redirect_and_rejects_a_proxy_401(scope):
    server = Server(scope)
    server.callback = httpx.Response(401, text="<html>Authorization Required</html>")
    assert server.failures(scope) == ["통화 결과 수신 주소 도달"]
    server = Server(scope)
    server.status = 302
    assert server.failures(scope) == ["서버 설정 조회"]
    assert len(server.requests) == 1  # 키를 다른 주소로 다시 보내지 않는다.


@pytest.mark.parametrize(
    "address",
    ["", "http://hearts.invalid", "https://user:pw@hearts.invalid", "https://hearts.invalid/x"],
)
def test_remote_check_sends_no_key_to_an_unclear_address(scope, monkeypatch, address):
    monkeypatch.setenv("HEARTS_DEMO_SERVER", address)
    server = Server(scope)
    with pytest.raises(demo.DemoError) as error:
        server.failures(scope)
    assert not server.requests and KEY not in str(error.value)


@pytest.mark.parametrize(
    ("name", "address", "label", "sent"),
    [
        ("HEARTS_DEMO_SERVER", "https://999.1.1.1", "서버 설정 조회", 0),
        ("KAT_RESULT_URL", "https://999.1.1.1/kat/result", "통화 결과 수신 주소 도달", 1),
    ],
)
def test_remote_check_reports_an_address_the_client_rejects(
    scope, monkeypatch, name, address, label, sent
):
    # urlsplit은 통과하지만 httpx가 요청 전에 거절한다. 주소가 든 오류를 그대로 내보내지 않는다.
    monkeypatch.setenv(name, address)
    server = Server(scope)
    assert server.failures(scope) == [label]
    assert len(server.requests) == sent


@pytest.mark.runtime_db
def test_dry_run_and_read_write_nothing_then_seed_adds_only_the_events(scope, reopen, capsys):
    assert asyncio.run(rows(reopen, scope)) == {}
    assert demo.main(["seed"]) == 0
    assert demo.main(["read"]) == 1
    assert asyncio.run(rows(reopen, scope)) == {}
    assert demo.main(["seed", "--write", "--consented"]) == 0
    assert demo.main(["read"]) == 0
    added = asyncio.run(rows(reopen, scope))
    owner = f"{scope.user_id}.{scope.assistant_id}"
    # 제안, 기억, 실행, 통화 기록은 만들지 않는다.
    assert [prefix for prefix, _ in added] == [f"calendar_v1.{owner}"] * 2
    shown = capsys.readouterr()
    assert NUMBER not in shown.out + shown.err


@pytest.mark.runtime_db
def test_read_only_connection_rejects_writes(scope, reopen):
    asyncio.run(rows(reopen, scope))  # 표를 먼저 만든다.

    async def scenario():
        async with demo.open_store() as store:
            plan = demo.make_plan(scope, NEW_YEAR, NUMBER)
            with pytest.raises(ResourceReadError):
                await Agenda(store, scope).put(plan.ids[demo.WORK], plan.events[demo.WORK])

    asyncio.run(scenario())
    assert not any(asyncio.run(demo.read(scope)).events.values())


@pytest.mark.runtime_db
def test_running_server_reads_the_same_source_for_that_account_only(scope, proxy, live, api):
    owner = os.environ["HEARTS_DEMO_OWNER"]
    assert demo.account() == scope
    with shared_client(proxy) as client:
        client.headers["X-Hearts-Platform"] = "android"
        me = {"X-API-Key": issue(client, owner)["api_key"]}
        other = {"X-API-Key": issue(client, uuid4().hex)["api_key"]}
        config = client.get("/api/config", headers=me).raise_for_status().json()
        assert config["user_id"] == str(scope.user_id)
        # 실제 설정 응답도 대역과 같은 기준으로 읽힌다.
        server = Server(scope)
        server.config = config
        assert server.failures(scope) == []
        config = client.get("/api/config", headers=other).raise_for_status().json()
        assert not config["booking"].get("demo_notices")
        state = seed(scope)
        for label, item in state.events.items():
            uri = f"/api/calendar/events/{item.event_id}"
            saved = client.get(uri, headers=me).raise_for_status().json()
            assert saved["revision"] == str(item.revision), label
            assert client.get(uri, headers=other).status_code == 404
    assert not api[0]


@pytest.mark.runtime_db
def test_repeating_keeps_revisions_and_refuses_another_day(scope, reopen):
    asyncio.run(rows(reopen, scope))
    first = seed(scope)
    assert first.ready
    assert seed(scope) == first == asyncio.run(demo.read(scope))
    # 같은 회차를 다른 날짜로 준비하면 두 벌을 만들지 않고 멈춘다.
    with pytest.raises(demo.DemoError):
        seed(scope, NEW_YEAR + timedelta(days=1))
    assert asyncio.run(demo.read(scope)) == first


@pytest.mark.runtime_db
@pytest.mark.parametrize("label", demo.LABELS)
def test_user_edit_is_never_overwritten(scope, reopen, label):
    asyncio.run(rows(reopen, scope))
    before = seed(scope)
    item = before.events[label]

    async def rename(agenda):
        values = item.model_dump(exclude={"event_id", "revision"}) | {"title": "직접 고친 제목"}
        return await agenda.put(
            item.event_id, AgendaWrite(**values, expected_revision=item.revision)
        )

    edited = in_agenda(reopen, scope, rename)
    for write in (False, True):
        with pytest.raises(demo.DemoError) as error:
            seed(scope, write=write)
        assert "직접 고친 제목" not in str(error.value)
    after = asyncio.run(demo.read(scope))
    assert after.events == before.events | {label: edited}


@pytest.mark.runtime_db
def test_deleted_event_stays_deleted_and_nothing_is_half_saved(scope, reopen):
    plan = demo.make_plan(scope, NEW_YEAR, NUMBER)

    async def add_and_delete(agenda):
        saved = await agenda.put(plan.ids[demo.CHECKUP], plan.events[demo.CHECKUP])
        await agenda.delete(saved.event_id, saved.revision)

    in_agenda(reopen, scope, add_and_delete)
    with pytest.raises(demo.DemoError):
        seed(scope)
    state = asyncio.run(demo.read(scope))
    assert not any(state.events.values())


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("start", "end", "allowed"),
    [
        ("2026-12-31T11:30+09:00", "2026-12-31T13:00+09:00", False),
        ("2027-01-05T01:30Z", "2027-01-05T02:30Z", False),
        ("2026-12-31T12:00+09:00", "2026-12-31T13:00+09:00", True),
    ],
)
def test_other_event_in_a_demo_window_blocks_seeding(scope, reopen, start, end, allowed):
    async def add(agenda):
        return await agenda.put(
            uuid4(), AgendaWrite(title="비공개 약속", window=period(start, end))
        )

    other = in_agenda(reopen, scope, add)
    if allowed:
        assert seed(scope).ready
    else:
        with pytest.raises(demo.DemoError) as error:
            seed(scope)
        assert "비공개 약속" not in str(error.value)
        assert not any(asyncio.run(demo.read(scope)).events.values())

    async def get(agenda):
        return await agenda.get(other.event_id)

    assert in_agenda(reopen, scope, get) == other


def test_unconfigured_account_is_refused_before_opening_the_database(scope, no_database):
    plan = demo.make_plan(scope, NEW_YEAR, NUMBER)
    stranger = scope_for("api", uuid4().hex)
    for attempt in (demo.seed(stranger, plan, write=True), demo.read(stranger)):
        with pytest.raises(ResourceReadError) as error:
            asyncio.run(attempt)
        assert error.value.code == "not_found"


def test_ids_differ_by_round_and_not_by_day(scope, monkeypatch):
    ids = demo.event_ids(scope)
    assert len(set(ids.values())) == 2 and all(isinstance(value, UUID) for value in ids.values())
    assert demo.make_plan(scope, NEW_YEAR + timedelta(days=1), NUMBER).ids == ids
    monkeypatch.setenv("HEARTS_DEMO_ROUND", "round-2")
    assert not set(demo.event_ids(scope).values()) & set(ids.values())
