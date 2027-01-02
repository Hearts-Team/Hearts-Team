"""가상 서명 키와 HTTP 대역으로만 APNs 요청을 검사한다."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from psycopg import OperationalError

from app.contracts import PushNotification
from app.interaction import apns, fcm
from app.interaction.apns import APNs
from app.interaction.push_failure import InvalidDevice, SendFailed
from app.proactivity.booking_store import BookingStore
from app.runtime.check_store import CheckConflict, CheckCorrupt

TOKEN = "ab" * 32
PREFIX = "HEARTS_APNS_"


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.delenv(PREFIX + "ENVIRONMENT", raising=False)
    key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "demo.p8"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    for name, value in {
        "TEAM_ID": "DEMO123456",
        "KEY_ID": "TEST123456",
        "KEY_FILE": str(path),
        "TOPIC": "org.example.hearts",
    }.items():
        monkeypatch.setenv(PREFIX + name, value)
    return key.public_key()


def notice():
    return PushNotification(
        kind="proposal", reference_id=uuid4(), expires_at=datetime.now(UTC) + timedelta(hours=2)
    )


async def refused(sending):
    """토큰을 지우는 InvalidDevice도 SendFailed에 속하므로 종류까지 확인한다."""
    with pytest.raises(SendFailed) as failure:
        await sending
    assert type(failure.value) is SendFailed
    return failure.value.status, failure.value.code


def test_apns_requires_complete_valid_settings(configured, monkeypatch):
    monkeypatch.setenv(PREFIX + "KEY_FILE", "/invalid/secret.p8")
    with pytest.raises(ValueError) as error:
        APNs.from_env()
    assert "secret" not in str(error.value)
    monkeypatch.delenv(PREFIX + "KEY_FILE")
    with pytest.raises(ValueError):
        APNs.from_env()
    for name in ("TEAM_ID", "KEY_ID", "TOPIC"):
        monkeypatch.delenv(PREFIX + name)
    assert APNs.from_env() is None


def test_production_signed_reference_and_token_reuse(configured, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    push = notice()
    now = int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(apns, "time", lambda: now)
    signatures = []

    def respond(req):
        assert str(req.url) == "https://api.push.apple.com/3/device/" + TOKEN
        assert req.method == "POST"
        assert req.headers["apns-topic"] == "org.example.hearts"
        assert req.headers["apns-push-type"] == "alert"
        assert req.headers["apns-expiration"] == str(int(push.expires_at.timestamp()))
        body = json.loads(req.content)
        assert body.pop("aps") == {
            "alert": "Hearts에 새 소식이 있어요.",
            "sound": "default",
            "category": "hearts.booking." + body["kind"],
        }
        assert body == push.model_dump(mode="json")
        signatures.append(req.headers["authorization"].removeprefix("bearer "))
        return httpx.Response(200)

    async def scenario():
        nonlocal now
        sender = APNs.from_env(transport=httpx.MockTransport(respond))
        try:
            await sender.send(TOKEN, push)
            now += 60
            await sender.send(TOKEN, push)
            now += 45 * 60
            await sender.send(TOKEN, push)
        finally:
            await sender.close()

    asyncio.run(scenario())
    first, reused, fresh = signatures
    assert first == reused and first != fresh
    assert jwt.get_unverified_header(first)["kid"] == "TEST123456"
    claims = jwt.decode(first, configured, algorithms=["ES256"])
    assert claims == {"iss": "DEMO123456", "iat": now - 46 * 60}
    assert TOKEN not in caplog.text and first not in caplog.text


@pytest.mark.parametrize("status", [202, 307, 403, None])
def test_apns_does_not_follow_redirects_or_claim_delivery(configured, status, caplog):
    calls = []

    def respond(req):
        calls.append(req.url.host)
        if status is None:
            raise httpx.ReadTimeout("sensitive echo")
        return httpx.Response(
            status, headers={"Location": "https://example.invalid/other"}, text="sensitive echo"
        )

    async def scenario():
        sender = APNs.from_env(transport=httpx.MockTransport(respond))
        try:
            for token in ("", TOKEN + "f", TOKEN + "/other", TOKEN + "?test"):
                assert await refused(sender.send(token, notice())) == (None, "token_format")
            expired = notice().model_copy(
                update={"expires_at": datetime.now(UTC) - timedelta(days=1)}
            )
            assert await refused(sender.send(TOKEN, expired)) == (None, "expired")
            if status is None:
                with pytest.raises(TimeoutError):
                    await sender.send(TOKEN, notice())
            else:
                assert await refused(sender.send(TOKEN, notice())) == (status, "other")
        finally:
            await sender.close()

    asyncio.run(scenario())
    assert calls == ["api.push.apple.com"]
    assert "sensitive echo" not in caplog.text


@pytest.mark.parametrize("status", [400, 410])
def test_permanent_token_rejection(configured, status):
    async def run():
        def reject(_):
            return httpx.Response(status, json={"reason": "BadDeviceToken"})

        sender = APNs.from_env(transport=httpx.MockTransport(reject))
        try:
            with pytest.raises(InvalidDevice):
                await sender.send(TOKEN, notice())
        finally:
            await sender.close()

    asyncio.run(run())


def test_outbox_restores_each_device_and_only_retries_failed_delivery(tmp_path):
    from types import SimpleNamespace

    import sqlalchemy as sa

    from app.contracts import DeviceRegistration, Scope
    from app.contracts.proactivity import HandoffKey
    from app.interaction.booking_outbox import BookingOutbox
    from app.proactivity.store import metadata

    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    engine = sa.create_engine("sqlite:///" + str(tmp_path / "outbox.db"))
    metadata.create_all(engine)
    clock = SimpleNamespace(now=datetime.now(UTC))
    store = BookingStore(engine, lambda: clock.now)
    first, second = uuid4(), uuid4()
    for key, token in ((first, "ab" * 32), (second, "cd" * 32)):
        store.register_device(owner, key, DeviceRegistration(platform="ios", push_token=token))
    push = PushNotification(
        kind="result", reference_id=uuid4(), expires_at=datetime.now(UTC) + timedelta(minutes=20)
    )
    key = HandoffKey(kind=push.kind, reference_id=push.reference_id, result_version=1)
    calls = []

    class Sender:
        async def send(self, token, notification):
            calls.append(token)
            assert notification == push
            if token == "cd" * 32:
                if calls.count(token) == 1:
                    raise SendFailed(503, "ServiceUnavailable")
                raise InvalidDevice

    async def run():
        out = BookingOutbox(store, engine, {"ios": Sender()})
        assert (await out.submit(owner, push, result_version=1)).status == "accepted"
        await out._flush()
        assert len(store.unsent_pushes()) == 1
        restarted = BookingOutbox(store, engine, {"ios": Sender()})
        assert (await restarted.lookup(owner, key)).status == "accepted"
        clock.now += timedelta(minutes=1)
        await restarted._flush()
        await restarted._flush()
        assert not store.unsent_pushes()
        assert calls.count("ab" * 32) == 1 and calls.count("cd" * 32) == 2
        assert {d.device_id: d.push_token for d in store.devices(owner)} == {
            first: "ab" * 32,
            second: None,
        }
        assert (await restarted.submit(owner, push, result_version=2)).status == "accepted"
        await restarted._flush()
        assert calls.count("ab" * 32) == 2

    try:
        asyncio.run(run())
    finally:
        engine.dispose()


def test_apns_sandbox_is_explicit(configured, monkeypatch):
    monkeypatch.setenv(PREFIX + "ENVIRONMENT", "sandbox")

    async def run():
        def respond(request):
            assert request.url.host == "api.sandbox.push.apple.com"
            return httpx.Response(200)

        sender = APNs.from_env(transport=httpx.MockTransport(respond))
        try:
            await sender.send(TOKEN, notice())
        finally:
            await sender.close()

    asyncio.run(run())
    monkeypatch.setenv(PREFIX + "ENVIRONMENT", "unknown")
    with pytest.raises(ValueError):
        APNs.from_env()


def test_android_uses_project_and_short_lived_credentials(tmp_path, monkeypatch, caplog):
    from urllib.parse import parse_qs

    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.interaction.fcm import FCM, SCOPE, TOKEN_URL

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "fcm-test.json"
    email = "unit@hearts-tests.iam.gserviceaccount.com"
    path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "hearts-tests",
                "client_email": email,
                "token_uri": "https://other.invalid/",
                "private_key": key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode(),
            }
        )
    )
    monkeypatch.setenv("HEARTS_FCM_KEY_FILE", str(path))
    caplog.set_level(logging.DEBUG)
    received = []
    grants = []
    push = notice()
    token = "test-device:" + "x" * 40

    def respond(request):
        if str(request.url) == TOKEN_URL:
            signed = parse_qs(request.content.decode())["assertion"][0]
            grants.append(signed)
            claims = jwt.decode(signed, key.public_key(), algorithms=["RS256"], audience=TOKEN_URL)
            assert claims["scope"] == SCOPE and claims["iss"] == email
            assert claims["exp"] - claims["iat"] == 3600
            return httpx.Response(
                200, json={"access_token": "test-token-value", "expires_in": 3600}
            )
        assert (
            str(request.url) == "https://fcm.googleapis.com/v1/projects/hearts-tests/messages:send"
        )
        assert request.headers["authorization"] == "Bearer test-token-value"
        message = json.loads(request.content)["message"]
        received.append(message)
        assert message["token"] == token
        assert message["data"] == push.model_dump(mode="json")
        assert all(type(value) is str for value in message["data"].values())
        # notification이 어디에라도 있으면 앱이 닫혀 있을 때 버튼 없는 알림이 된다.
        assert set(message) == {"token", "data", "android"}
        assert set(message["android"]) == {"ttl", "priority"}
        assert message["android"]["priority"] == "high"
        assert 0 < int(message["android"]["ttl"][:-1]) <= 7200
        count = len(received)
        if count == 1:
            return httpx.Response(200, json={"name": "projects/hearts-tests/messages/test"})
        if count == 2:
            return httpx.Response(401)
        if count == 3:
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
        if count == 4:
            return httpx.Response(307, headers={"location": "https://other.invalid/"})
        if count == 5:
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        return httpx.Response(404, json={"error": {"details": [{"errorCode": "UNREGISTERED"}]}})

    async def run():
        client = FCM.from_env(transport=httpx.MockTransport(respond))
        try:
            assert await refused(client.send("", push)) == (None, "token_format")
            expired = push.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(days=1)})
            assert await refused(client.send(token, expired)) == (None, "expired")
            await client.send(token, push)
            for answer in ((401, "other"), (404, "NOT_FOUND"), (307, "other")):
                assert await refused(client.send(token, push)) == answer
            with pytest.raises(TimeoutError):
                await client.send(token, push)
            with pytest.raises(InvalidDevice):
                await client.send(token, push)
        finally:
            await client.close()

    asyncio.run(run())
    assert len(grants) == 2 and len(received) == 6
    for hidden in (token, "test-token-value", *grants):
        assert hidden not in caplog.text
    path.write_text("{}")
    with pytest.raises(ValueError):
        FCM.from_env()


APPLE, GOOGLE, OAUTH = "api.push.apple.com", "fcm.googleapis.com", "oauth2.googleapis.com"
LEAK = "sensitive echo"


@pytest.mark.parametrize(
    "host,answer,logged",
    [
        (
            APPLE,
            (403, {"reason": "InvalidProviderToken"}),
            "HTTP 403, InvalidProviderToken), 처리: config",
        ),
        (APPLE, (410, {"reason": "Unregistered"}), "HTTP 410, Unregistered), 처리: invalid"),
        (APPLE, (503, {"reason": LEAK + TOKEN}), "HTTP 503, other), 처리: retry"),
        (APPLE, (500, [LEAK]), "HTTP 500, other), 처리: retry"),
        (APPLE, httpx.ConnectError(LEAK), "HTTP -, network), 처리: unknown"),
        (APPLE, httpx.ReadTimeout(LEAK), "HTTP -, timeout), 처리: unknown"),
        (
            GOOGLE,
            (
                403,
                {
                    "error": {
                        "status": "PERMISSION_DENIED",
                        "message": LEAK,
                        "details": [{"reason": LEAK}, {"errorCode": "SENDER_ID_MISMATCH"}],
                    }
                },
            ),
            "HTTP 403, SENDER_ID_MISMATCH), 처리: rejected",
        ),
        (
            GOOGLE,
            (404, {"error": {"details": [{"errorCode": "UNREGISTERED"}]}}),
            "HTTP 404, UNREGISTERED), 처리: invalid",
        ),
        (
            GOOGLE,
            (503, {"error": {"status": "UNAVAILABLE", "details": [{"errorCode": LEAK}]}}),
            "HTTP 503, UNAVAILABLE), 처리: retry",
        ),
        (GOOGLE, (200, {"result": LEAK}), "HTTP 200, bad_response), 처리: unknown"),
        (
            OAUTH,
            (400, {"error": "invalid_grant", "error_description": LEAK}),
            "HTTP 400, invalid_grant), 처리: config",
        ),
        (OAUTH, (400, {"error": LEAK}), "HTTP 400, other), 처리: config"),
    ],
)
def test_failure_reason_is_logged_without_private_values(tmp_path, caplog, host, answer, logged):
    import sqlalchemy as sa
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.contracts import DeviceRegistration, Scope
    from app.interaction.booking_outbox import BookingOutbox
    from app.proactivity.store import metadata

    for name in ("app", "httpx"):
        caplog.set_level(logging.DEBUG, logger=name)
    engine = sa.create_engine("sqlite:///" + str(tmp_path / "reason.db"))
    metadata.create_all(engine)
    store = BookingStore(engine)
    owner, device = Scope(user_id=uuid4(), assistant_id=uuid4()), uuid4()
    push = notice().model_copy(update={"kind": "result"})

    def respond(request):
        if request.url.host != host:
            return httpx.Response(200, json={"access_token": "test-access", "expires_in": 3600})
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body)

    transport = httpx.MockTransport(respond)
    if host == APPLE:
        platform, key = "ios", ec.generate_private_key(ec.SECP256R1())
        sender = APNs("DEMO123456", "TEST123456", key, "org.example.hearts", transport=transport)
    else:
        platform, key = "android", rsa.generate_private_key(public_exponent=65537, key_size=2048)
        sender = fcm.FCM("hearts-tests", "unit@example.invalid", key, transport=transport)

    async def run():
        try:
            await BookingOutbox(store, engine, {platform: sender})._flush()
        finally:
            await sender.close()

    try:
        store.register_device(
            owner, device, DeviceRegistration(platform=platform, push_token=TOKEN)
        )
        store.add_push(owner, push, result_version=1)
        asyncio.run(run())
        lines = [r.getMessage() for r in caplog.records if r.name.startswith("app.")]
        assert lines == [f"푸시 전송 실패 ({platform}, {logged}"]
        private = (LEAK, TOKEN, "test-access", owner.user_id, device, push.reference_id)
        assert not [value for value in private if str(value) in caplog.text]
    finally:
        engine.dispose()


def fcm_error(code):
    return {"error": {"status": "PERMISSION_DENIED", "details": [{"errorCode": code}]}}


@pytest.mark.parametrize(
    "failure,status,body,outcome,least",
    [
        (apns._failure, 400, {"reason": "PayloadEmpty"}, "rejected", None),
        (apns._failure, 400, {"reason": "DeviceTokenNotForTopic"}, "rejected", None),
        (apns._failure, 403, {"reason": "Forbidden"}, "rejected", None),
        (apns._failure, 403, {"reason": "ExpiredProviderToken"}, "config", None),
        (apns._failure, 400, {"reason": "TopicDisallowed"}, "config", None),
        (apns._failure, 400, {"reason": "IdleTimeout"}, "retry", 30),
        (apns._failure, 429, {"reason": "TooManyRequests"}, "retry", 60),
        (apns._failure, 429, {"reason": "TooManyProviderTokenUpdates"}, "retry", 20 * 60),
        (apns._failure, 503, {"reason": "ServiceUnavailable"}, "retry", 15 * 60),
        (fcm._failure, 400, fcm_error("INVALID_ARGUMENT"), "rejected", None),
        (fcm._failure, 401, fcm_error("THIRD_PARTY_AUTH_ERROR"), "rejected", None),
        (fcm._failure, 403, fcm_error("SENDER_ID_MISMATCH"), "rejected", None),
        (fcm._failure, 403, {"error": {"status": "PERMISSION_DENIED"}}, "config", None),
        (fcm._failure, 404, {"error": {"status": "NOT_FOUND"}}, "rejected", None),
        (fcm._failure, 429, fcm_error("QUOTA_EXCEEDED"), "retry", 60),
        (fcm._failure, 500, fcm_error("INTERNAL"), "retry", 30),
    ],
)
def test_reaction_depends_on_the_kind_of_failure(failure, status, body, outcome, least):
    options = {"issued": True} if failure is fcm._failure else {}
    result = failure(httpx.Response(status, json=body), **options)
    assert (result.status, result.outcome, result.after) == (status, outcome, None)
    if least:
        assert result.least == timedelta(seconds=least)


@pytest.mark.parametrize(
    "value,seconds", [("120", 120), ("Wed, 01 Jan 2020 00:00:00 GMT", 0), ("soon", None)]
)
def test_provider_can_choose_the_wait(value, seconds):
    response = httpx.Response(503, headers={"retry-after": value}, json={})
    expected = None if seconds is None else timedelta(seconds=seconds)
    assert apns._failure(response).after == expected
    assert fcm._failure(response, issued=False).after == expected


@pytest.mark.parametrize("status", [429, 503])
def test_busy_token_endpoint_does_not_pause_the_platform(tmp_path, status):
    from types import SimpleNamespace

    import sqlalchemy as sa
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.contracts import DeviceRegistration, Scope
    from app.interaction.booking_outbox import BookingOutbox
    from app.proactivity.store import metadata

    engine = sa.create_engine("sqlite:///" + str(tmp_path / "busy.db"))
    metadata.create_all(engine)
    clock = SimpleNamespace(now=datetime.now(UTC))
    store = BookingStore(engine, lambda: clock.now)
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    answers = [
        httpx.Response(status, json={}),
        httpx.Response(200, json={"access_token": "test-access", "expires_in": 3600}),
    ]
    sent = []

    def respond(request):
        if request.url.host == OAUTH:
            return answers.pop(0)
        sent.append(request)
        return httpx.Response(200, json={"name": "projects/hearts-tests/messages/test"})

    async def run():
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        transport = httpx.MockTransport(respond)
        sender = fcm.FCM("hearts-tests", "unit@example.invalid", key, transport=transport)
        out = BookingOutbox(store, engine, {"android": sender})
        try:
            await out._flush()
            assert not sent
            clock.now += timedelta(seconds=40)
            await out._flush()
        finally:
            await sender.close()

    try:
        store.register_device(
            owner, uuid4(), DeviceRegistration(platform="android", push_token=TOKEN)
        )
        store.add_push(owner, notice().model_copy(update={"kind": "result"}), result_version=1)
        asyncio.run(run())
        assert len(sent) == 1 and not store.unsent_pushes()
    finally:
        engine.dispose()


def test_only_a_freshly_issued_access_token_proves_a_wrong_setting():
    from cryptography.hazmat.primitives.asymmetric import rsa

    grants = []
    status = 200

    def respond(request):
        if request.url.host == OAUTH:
            grants.append(request)
            return httpx.Response(200, json={"access_token": "test-access", "expires_in": 3600})
        return httpx.Response(status, json={"name": "projects/hearts-tests/messages/test"})

    async def run():
        nonlocal status
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        transport = httpx.MockTransport(respond)
        sender = fcm.FCM("hearts-tests", "unit@example.invalid", key, transport=transport)
        try:
            await sender.send(TOKEN, notice())
            status = 401
            for outcome in ("retry", "config"):
                with pytest.raises(SendFailed) as failure:
                    await sender.send(TOKEN, notice())
                assert failure.value.outcome == outcome
        finally:
            await sender.close()

    asyncio.run(run())
    assert len(grants) == 2


@pytest.mark.parametrize(
    "failure", [None, OperationalError, CheckConflict, CheckCorrupt, TimeoutError]
)
def test_unavailable_source_does_not_block_other_users(tmp_path, failure):
    import sqlalchemy as sa

    from app.contracts import DeviceRegistration, Scope
    from app.contracts.operations import ResourceReadError
    from app.interaction.booking_outbox import BookingOutbox
    from app.proactivity.store import metadata

    engine = sa.create_engine("sqlite:///" + str(tmp_path / "queue.db"))
    metadata.create_all(engine)
    store = BookingStore(engine)
    owners = [Scope(user_id=uuid4(), assistant_id=uuid4()) for _ in range(2)]
    sent = []

    class Sender:
        async def send(self, token, notification):
            sent.append((token, notification.reference_id))
            return True

    async def check(scope, _pid):
        if scope == owners[0]:
            if failure:
                raise failure()
            raise ResourceReadError("unavailable")
        return True

    async def run():
        out = BookingOutbox(store, engine, {"ios": Sender()})
        out.current = check
        refs = []
        for i, scope in enumerate(owners):
            token = ("ab" if i == 0 else "cd") * 32
            store.register_device(
                scope, uuid4(), DeviceRegistration(platform="ios", push_token=token)
            )
            push = PushNotification(
                kind="proposal",
                reference_id=uuid4(),
                expires_at=datetime.now(UTC) + timedelta(minutes=20),
            )
            store.add_push(scope, push, result_version=None)
            refs.append(push.reference_id)
        await out._flush()
        assert sent == [("cd" * 32, refs[1])]
        assert [s.scope for s in store.unsent_pushes()] == owners[:1]

    try:
        asyncio.run(run())
    finally:
        engine.dispose()


def test_token_added_after_approval_receives_only_the_latest_result(tmp_path):
    from types import SimpleNamespace

    import sqlalchemy as sa

    from app.contracts import DeviceRegistration, Scope
    from app.interaction.booking_outbox import BookingOutbox
    from app.proactivity.store import metadata

    engine = sa.create_engine("sqlite:///" + str(tmp_path / "late.db"))
    metadata.create_all(engine)
    store = BookingStore(engine)
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    device = uuid4()
    expires = datetime.now(UTC) + timedelta(minutes=10)
    result = PushNotification(kind="result", reference_id=uuid4(), expires_at=expires)
    approval = PushNotification(kind="approval", reference_id=uuid4(), expires_at=expires)
    current = PushNotification(kind="approval", reference_id=uuid4(), expires_at=expires)
    sent = []

    class Sender:
        async def send(self, token, push):
            sent.append(push.reference_id)
            return True

    async def pending(scope):
        assert scope == owner
        return [SimpleNamespace(approval=SimpleNamespace(approval_id=current.reference_id))]

    async def run():
        out = BookingOutbox(store, engine, {"ios": Sender()})
        out.pending_views = pending
        store.register_device(owner, device, DeviceRegistration(platform="ios"))
        for push, version in ((approval, None), (result, 1), (result, 2), (current, None)):
            await out.submit(owner, push, result_version=version)
        await out._flush()
        assert not sent
        store.register_device(owner, device, DeviceRegistration(platform="ios", push_token=TOKEN))
        await out._flush()
        await out._flush()
        assert len(sent) == 2 and set(sent) == {result.reference_id, current.reference_id}

    try:
        asyncio.run(run())
    finally:
        engine.dispose()
