"""가상 서명 키와 HTTP 대역으로만 개발용 APNs 요청을 검사한다."""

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

from app.contracts import PushNotification
from app.interaction import demo_apns
from app.interaction.demo_apns import DemoAPNs

TOKEN = "ab" * 32
PREFIX = "HEARTS_DEMO_APNS_"


@pytest.fixture
def configured(monkeypatch, tmp_path):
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


def test_apns_requires_complete_valid_settings(configured, monkeypatch):
    monkeypatch.setenv(PREFIX + "KEY_FILE", "/invalid/secret.p8")
    with pytest.raises(ValueError) as error:
        DemoAPNs.from_env()
    assert "secret" not in str(error.value)
    monkeypatch.delenv(PREFIX + "KEY_FILE")
    with pytest.raises(ValueError):
        DemoAPNs.from_env()
    for name in ("TEAM_ID", "KEY_ID", "TOPIC"):
        monkeypatch.delenv(PREFIX + name)
    assert DemoAPNs.from_env() is None


def test_sandbox_signed_reference_and_token_reuse(configured, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    push = notice()
    now = int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(demo_apns, "time", lambda: now)
    signatures = []

    def respond(req):
        assert str(req.url) == "https://api.sandbox.push.apple.com/3/device/" + TOKEN
        assert req.method == "POST"
        assert req.headers["apns-topic"] == "org.example.hearts"
        assert req.headers["apns-push-type"] == "alert"
        assert req.headers["apns-expiration"] == str(int(push.expires_at.timestamp()))
        body = json.loads(req.content)
        assert body.pop("aps") == {"alert": "Hearts에 새 소식이 있어요.", "sound": "default"}
        assert body == push.model_dump(mode="json")
        signatures.append(req.headers["authorization"].removeprefix("bearer "))
        return httpx.Response(200)

    async def scenario():
        nonlocal now
        sender = DemoAPNs.from_env(transport=httpx.MockTransport(respond))
        try:
            assert await sender.send(TOKEN, push)
            now += 60
            assert await sender.send(TOKEN, push)
            now += 45 * 60
            assert await sender.send(TOKEN, push)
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
        sender = DemoAPNs.from_env(transport=httpx.MockTransport(respond))
        try:
            for token in ("", TOKEN + "f", TOKEN + "/other", TOKEN + "?test"):
                assert not await sender.send(token, notice())
            expired = notice().model_copy(
                update={"expires_at": datetime.now(UTC) - timedelta(days=1)}
            )
            assert not await sender.send(TOKEN, expired)
            assert not await sender.send(TOKEN, notice())
        finally:
            await sender.close()

    asyncio.run(scenario())
    assert calls == ["api.sandbox.push.apple.com"]
    assert "sensitive echo" not in caplog.text


@pytest.mark.parametrize("status", [400, 410])
def test_permanent_token_rejection(configured, status):
    from app.interaction.demo_apns import InvalidDevice

    async def run():
        def reject(_):
            return httpx.Response(status, json={"reason": "BadDeviceToken"})

        sender = DemoAPNs.from_env(transport=httpx.MockTransport(reject))
        try:
            with pytest.raises(InvalidDevice):
                await sender.send(TOKEN, notice())
        finally:
            await sender.close()

    asyncio.run(run())


def test_outbox_restores_each_device_and_only_retries_failed_delivery(tmp_path):
    import sqlalchemy as sa

    from app.contracts import DeviceRegistration, Scope
    from app.contracts.proactivity import HandoffKey
    from app.interaction.demo_apns import InvalidDevice
    from app.interaction.demo_outbox import DemoOutbox
    from app.proactivity.store import Store, metadata

    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    engine = sa.create_engine("sqlite:///" + str(tmp_path / "outbox.db"))
    metadata.create_all(engine)
    store = Store(engine)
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
                    return False
                raise InvalidDevice
            return True

    async def run():
        out = DemoOutbox(owner, store, engine, Sender())
        out.setup()
        assert (await out.submit(owner, push, result_version=1)).status == "accepted"
        await out._flush()
        assert len(store.unsent_pushes()) == 1
        restarted = DemoOutbox(owner, store, engine, Sender())
        assert (await restarted.lookup(owner, key)).status == "accepted"
        await restarted._flush()
        await restarted._flush()
        assert not store.unsent_pushes()
        assert calls.count("ab" * 32) == 1 and calls.count("cd" * 32) == 2
        assert [d.device_id for d in store.devices(owner)] == [first]
        assert (await restarted.submit(owner, push, result_version=2)).status == "accepted"
        await restarted._flush()
        assert calls.count("ab" * 32) == 2

    try:
        asyncio.run(run())
    finally:
        engine.dispose()
