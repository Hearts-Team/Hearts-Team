"""두 전송기가 한 DB에서 맡는 알림. 외부 전송은 모두 대역으로 처리한다."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import DeviceRegistration, PushNotification, Scope
from app.interaction import booking_outbox
from app.interaction.apns import InvalidDevice
from app.interaction.booking_outbox import BookingOutbox
from app.proactivity.booking_store import BookingStore
from app.proactivity.store import accepted_devices, device_claims, devices, metadata, pushes

TOKEN = "ab" * 32
OTHER = "ef" * 32


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.runtime_db)])
def pair(request, tmp_path):
    if request.param == "postgres":
        if not (address := os.getenv("HEARTS_TEST_DATABASE_URL")):
            pytest.skip("HEARTS_TEST_DATABASE_URL이 없음")
        url = sa.make_url(address).set(drivername="postgresql+psycopg")
        options = {"options": "-c search_path=runtime"}
    else:
        url = sa.URL.create("sqlite", database=str(tmp_path / "workers.db"))
        options = {}
    engines = [sa.create_engine(url, hide_parameters=True, connect_args=options) for _ in range(2)]
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    clock = SimpleNamespace(now=datetime.now(UTC))
    push = PushNotification(
        kind="result", reference_id=uuid4(), expires_at=clock.now + timedelta(hours=1)
    )
    installation = uuid4()
    metadata.create_all(engines[0])
    try:
        boxes = [
            BookingOutbox(BookingStore(engine, lambda: clock.now), engine, {}) for engine in engines
        ]
        store = boxes[0].store
        store.register_device(
            owner, installation, DeviceRegistration(platform="ios", push_token=TOKEN)
        )
        store.add_push(owner, push, result_version=1)
        yield owner, installation, push, clock, boxes[0], boxes[1]
    finally:
        with engines[0].begin() as conn:
            for table in (device_claims, accepted_devices, devices, pushes):
                conn.execute(table.delete().where(table.c.user_id == owner.user_id))
        for engine in engines:
            engine.dispose()


def test_other_worker_and_new_device_do_not_resend_the_same_version(pair):
    owner, _, push, _, first, second = pair
    calls = []

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(token, notice):
            assert notice == push
            calls.append(token)
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return True

        first.senders = second.senders = {"ios": SimpleNamespace(send=send)}
        task = asyncio.create_task(first._flush())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            # 네트워크를 기다리는 동안에도 새 설치 등록과 다른 기기 전송은 끝나야 한다.
            second.store.register_device(
                owner, uuid4(), DeviceRegistration(platform="ios", push_token=OTHER)
            )
            await asyncio.wait_for(second._flush(), 5)
            assert calls == [TOKEN, OTHER]
            assert first.store.unsent_pushes()
        finally:
            release.set()
            await task
        assert not first.store.unsent_pushes()
        await first.submit(owner, push, result_version=2)
        await asyncio.gather(first._flush(), second._flush())
        assert calls.count(TOKEN) == calls.count(OTHER) == 2
        assert not second.store.unsent_pushes()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["cancel", "timeout", "commit"])
def test_uncertain_delivery_waits_for_recovery(pair, failure, monkeypatch):
    owner, _, _, clock, first, second = pair
    calls = []
    if failure == "timeout":
        monkeypatch.setattr(booking_outbox, "_SEND_TIMEOUT", 0.05)

    def fail_commit(_):
        raise sa.exc.SQLAlchemyError("접수 기록 중단")

    async def scenario():
        entered = asyncio.Event()

        async def send(token, notice):
            calls.append(token)
            if len(calls) == 1:
                if failure == "commit":
                    sa.event.listen(first.engine, "commit", fail_commit, once=True)
                else:
                    entered.set()
                    await asyncio.Event().wait()
            return True

        first.senders = second.senders = {"ios": SimpleNamespace(send=send)}
        if failure == "cancel":
            task = asyncio.create_task(first._flush())
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif failure == "commit":
            with pytest.raises(sa.exc.SQLAlchemyError, match="접수 기록 중단"):
                await first._flush()
        else:
            await first._flush()
        clock.now += timedelta(seconds=29)
        await second._flush()
        assert calls == [TOKEN] and second.store.unsent_pushes()
        clock.now += timedelta(seconds=1)
        await second._flush()
        await first._flush()
        assert calls == [TOKEN, TOKEN] and not first.store.unsent_pushes()
        assert first.store.devices(owner)[0].push_token == TOKEN

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", [True, False])
def test_late_response_cannot_finish_the_successors_attempt(pair, invalid):
    owner, _, _, clock, first, second = pair
    (item,) = first.store.unsent_pushes()
    (device,) = first.store.devices(owner)
    old, _ = first.store.claim(item, device)
    clock.now += timedelta(seconds=31)
    current, _ = second.store.claim(item, device)
    first.store.finish_delivery(item, device, old, "invalid" if invalid else "accepted")
    first.store.mark_delivered(item)
    assert second.store.unsent_pushes() and first.store.devices(owner) == [device]
    assert first.store.claim(item, device) is None
    second.store.finish_delivery(item, device, current, "accepted")
    second.store.mark_delivered(item)
    assert not first.store.unsent_pushes()


def test_token_rotation_and_expiry_during_send(pair):
    owner, installation, push, clock, first, second = pair
    calls = []

    async def send(token, notice):
        calls.append(token)
        if token == TOKEN:
            second.store.register_device(
                owner, installation, DeviceRegistration(platform="ios", push_token=OTHER)
            )
            raise InvalidDevice
        clock.now = push.expires_at
        return True

    first.senders = second.senders = {"ios": SimpleNamespace(send=send)}
    asyncio.run(first._flush())
    assert second.store.devices(owner)[0].push_token == OTHER
    asyncio.run(second._flush())
    assert calls == [TOKEN, OTHER]
    with first.engine.connect() as conn:
        assert (
            conn.execute(
                sa.select(pushes.c.sent_at).where(pushes.c.user_id == owner.user_id)
            ).scalar_one()
            is None
        )
        for table in (device_claims, accepted_devices):
            assert not conn.scalar(
                sa.select(table.c.device_id).where(table.c.user_id == owner.user_id)
            )


def test_expired_claim_cleanup_does_not_require_a_new_send(pair):
    owner, _, _, clock, first, second = pair
    (item,) = first.store.unsent_pushes()
    (device,) = first.store.devices(owner)
    assert first.store.claim(item, device)
    clock.now += timedelta(seconds=31)
    second.store.cleanup()
    with first.engine.connect() as conn:
        assert not conn.scalar(
            sa.select(device_claims.c.device_id).where(device_claims.c.user_id == owner.user_id)
        )
    assert second.store.unsent_pushes()
