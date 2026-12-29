"""두 전송기가 한 DB에서 맡는 알림. 외부 전송은 모두 대역으로 처리한다."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa

from app.contracts import DeviceRegistration, PushNotification, Scope
from app.interaction import apns, booking_outbox
from app.interaction.booking_outbox import BookingOutbox
from app.interaction.push_failure import InvalidDevice, SendFailed
from app.proactivity import booking_store
from app.proactivity.booking_store import BookingStore
from app.proactivity.store import (
    OutdatedRequest,
    accepted_devices,
    device_claims,
    devices,
    metadata,
    pushes,
)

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


def test_outage_doubles_the_wait_even_after_a_restart(pair, monkeypatch):
    _, _, push, clock, first, second = pair
    monkeypatch.setattr(booking_store, "uniform", lambda low, high: low)
    start, calls = clock.now, []

    async def send(token, notice):
        calls.append((clock.now - start).total_seconds())
        raise SendFailed(503, "UNAVAILABLE")

    first.senders = second.senders = {"ios": SimpleNamespace(send=send)}

    async def scenario():
        # 30초마다 서버를 다시 켠 것처럼 두 전송기가 번갈아 확인한다.
        for turn in range(121):
            clock.now = start + timedelta(seconds=30 * turn)
            await (first, second)[turn % 2]._flush()

    asyncio.run(scenario())
    # 간격은 30분을 넘지 않고, 알림이 만료되는 1시간 뒤에는 보내지 않는다.
    assert calls == [0, 30, 60, 120, 240, 480, 960, 1920]
    assert start + timedelta(hours=1) == push.expires_at


def told_to_wait(value):
    return apns._failure(httpx.Response(503, headers={"retry-after": value}, json={}))


@pytest.mark.parametrize(
    "failure,wait",
    [
        (SendFailed(400, "PayloadEmpty", "rejected"), None),
        (SendFailed(503, "UNAVAILABLE", after=timedelta(hours=5)), None),
        (told_to_wait("Fri, 31 Dec 9999 23:59:59 GMT"), None),
        (told_to_wait("0"), 30),
        (SendFailed(503, "UNAVAILABLE", after=timedelta(minutes=2)), 120),
        (SendFailed(503, "ServiceUnavailable", least=timedelta(minutes=15)), 900),
    ],
)
def test_refused_push_waits_as_told_but_never_past_expiry(pair, failure, wait, monkeypatch):
    owner, _, push, clock, first, second = pair
    monkeypatch.setattr(booking_store, "uniform", lambda low, high: low)
    start, calls = clock.now, []

    async def send(token, notice):
        calls.append(notice.reference_id)
        if notice == push:
            raise failure

    first.senders = second.senders = {"ios": SimpleNamespace(send=send)}
    other = push.model_copy(update={"reference_id": uuid4()})

    async def scenario():
        await first._flush()
        if wait:
            clock.now = start + timedelta(seconds=wait - 1)
            await second._flush()
            assert len(calls) == 1
            clock.now = start + timedelta(seconds=wait)
            await second._flush()
            assert len(calls) == 2
            return
        clock.now = push.expires_at - timedelta(seconds=1)
        await second._flush()
        # 같은 기기로 가는 다른 알림은 막지 않는다.
        await second.submit(owner, other, result_version=1)
        await second._flush()
        clock.now = push.expires_at
        await second._flush()
        assert calls == [push.reference_id, other.reference_id]

    asyncio.run(scenario())
    assert first.store.devices(owner)[0].push_token == TOKEN


REJECTED = SendFailed(400, "DeviceTokenNotForTopic", "rejected")
OUTAGE = SendFailed(503, "ServiceUnavailable", least=timedelta(minutes=15))


@pytest.mark.parametrize("failure", [REJECTED, OUTAGE])
@pytest.mark.parametrize("change", ["replaced", "while sending", "logged in again", "lent"])
def test_new_token_receives_what_the_old_one_could_not(pair, failure, change):
    owner, installation, _, clock, first, second = pair
    start, calls = clock.now, []

    def register_new_token():
        if change == "logged in again":
            second.store.unregister_device(owner, installation)
        new = DeviceRegistration(platform="ios", push_token=OTHER)
        if change == "lent":
            # 다른 사람이 새 토큰으로 로그인했다가 원래 사용자가 돌아왔다.
            friend = Scope(user_id=uuid4(), assistant_id=uuid4())
            second.store.register_device(friend, installation, new)
        second.store.register_device(owner, installation, new)

    async def send(token, notice):
        calls.append((token, (clock.now - start).total_seconds()))
        if token == TOKEN:
            if change == "while sending":
                register_new_token()
                # 앞의 전송이 끝나기 전에는 새 토큰으로도 보내지 않는다.
                await second._flush()
                assert len(calls) == 1
            raise failure

    first.senders = second.senders = {"ios": SimpleNamespace(send=send)}

    async def scenario():
        await first._flush()
        clock.now += timedelta(seconds=10)
        if change != "while sending":
            register_new_token()
        for _ in range(3):
            await first._flush()
            await second._flush()
            clock.now += timedelta(seconds=40)

    asyncio.run(scenario())
    assert calls == [(TOKEN, 0), (OTHER, 10)]
    assert not first.store.unsent_pushes()


def test_late_registration_does_not_release_a_rejected_push(pair):
    owner, installation, _, clock, box, _ = pair
    calls = []

    async def send(token, notice):
        calls.append(token)
        if token == TOKEN:
            raise REJECTED

    def register(token, sequence):
        registration = DeviceRegistration(platform="ios", push_token=token, sequence=sequence)
        box.store.register_device(owner, installation, registration)

    box.senders = {"ios": SimpleNamespace(send=send)}
    register(TOKEN, 2)
    asyncio.run(box._flush())
    clock.now += timedelta(minutes=1)
    with pytest.raises(OutdatedRequest):
        register(OTHER, 1)
    asyncio.run(box._flush())
    assert calls == [TOKEN]
    assert box.store.unregister_device(owner, installation, 3)
    register(OTHER, 4)
    asyncio.run(box._flush())
    asyncio.run(box._flush())
    assert calls == [TOKEN, OTHER] and not box.store.unsent_pushes()


def test_registration_waits_while_a_delivery_is_being_recorded(pair):
    owner, installation, _, _, first, second = pair
    new = DeviceRegistration(platform="ios", push_token=OTHER, sequence=1)
    with ThreadPoolExecutor(1) as pool:
        with first.store._turn(owner):
            change = pool.submit(second.store.register_device, owner, installation, new)
            assert not wait([change], timeout=0.3).done
        change.result(timeout=5)
    assert second.store.devices(owner)[0].push_token == OTHER


def test_registering_the_same_token_does_not_retry_a_rejected_push(pair):
    owner, installation, _, clock, first, second = pair
    calls = []

    async def send(token, notice):
        calls.append(token)
        raise REJECTED

    first.senders = second.senders = {"ios": SimpleNamespace(send=send)}
    asyncio.run(first._flush())
    clock.now += timedelta(minutes=5)
    second.store.register_device(
        owner, installation, DeviceRegistration(platform="ios", push_token=TOKEN)
    )
    asyncio.run(second._flush())
    assert calls == [TOKEN]


def test_unexpected_error_does_not_stop_other_pushes(pair, caplog):
    owner, _, push, _, box, _ = pair
    # 오류가 나는 기기보다 뒤에 확인한다.
    last = UUID(int=2**128 - 1)
    box.store.register_device(owner, last, DeviceRegistration(platform="ios", push_token=OTHER))
    sent = asyncio.Queue()

    async def send(token, notice):
        if token == TOKEN:
            raise RuntimeError("sensitive echo " + token)
        sent.put_nowait(notice.reference_id)

    box.senders = {"ios": SimpleNamespace(send=send)}
    later = push.model_copy(update={"reference_id": uuid4()})

    async def scenario():
        worker = asyncio.create_task(box.run())
        try:
            assert await asyncio.wait_for(sent.get(), 5) == push.reference_id
            await box.submit(owner, later, result_version=1)
            assert await asyncio.wait_for(sent.get(), 5) == later.reference_id
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())
    errors = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert errors == ["푸시 처리 실패 (RuntimeError)"] * 2
    assert "sensitive echo" not in caplog.text and TOKEN not in caplog.text


def test_unreadable_queue_does_not_stop_the_worker(pair, monkeypatch, caplog):
    owner, _, push, _, box, _ = pair
    sent = asyncio.Queue()

    async def send(token, notice):
        sent.put_nowait(notice.reference_id)

    box.senders = {"ios": SimpleNamespace(send=send)}
    read = box.store.unsent_pushes

    def broken():
        monkeypatch.setattr(box.store, "unsent_pushes", read)
        raise ValueError("sensitive echo")

    monkeypatch.setattr(box.store, "unsent_pushes", broken)

    async def scenario():
        worker = asyncio.create_task(box.run())
        try:
            async with asyncio.timeout(5):
                while "푸시 확인 실패 (ValueError)" not in caplog.text:
                    await asyncio.sleep(0.01)
            box.changed.set()
            assert await asyncio.wait_for(sent.get(), 5) == push.reference_id
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())
    assert "sensitive echo" not in caplog.text


def test_wrong_setting_pauses_only_its_platform_until_restart(pair, monkeypatch, caplog):
    owner, _, _, clock, first, second = pair
    now = 1000.0
    monkeypatch.setattr(booking_outbox, "monotonic", lambda: now)
    for platform, token in (("ios", OTHER), ("android", "test-device:" + "x" * 40)):
        first.store.register_device(
            owner, uuid4(), DeviceRegistration(platform=platform, push_token=token)
        )
    refused, sent = [], []

    async def refuse(token, notice):
        refused.append(token)
        raise SendFailed(403, "InvalidProviderToken", "config")

    async def send(token, notice):
        sent.append(token)

    first.senders = {
        "ios": SimpleNamespace(send=refuse),
        "android": SimpleNamespace(send=send),
    }
    # 키를 고치고 다시 켠 서버
    second.senders = {"ios": SimpleNamespace(send=send)}

    async def scenario():
        nonlocal now
        await first._flush()
        clock.now += timedelta(minutes=5)
        now += 599
        await first._flush()
        # 같은 키를 쓰는 두 기기 중 하나만 시도했고, 다른 플랫폼은 그대로 보냈다.
        assert len(refused) == len(sent) == 1
        now += 1
        await first._flush()
        assert len(refused) == 2
        await second._flush()
        assert sorted(sent[1:]) == sorted([TOKEN, OTHER])
        assert not second.store.unsent_pushes()

    asyncio.run(scenario())
    errors = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert errors == ["푸시 전송 실패 (ios, HTTP 403, InvalidProviderToken), 처리: config"] * 2


def test_waits_are_spread_out():
    least = timedelta(minutes=1)
    waits = {booking_store._wait(timedelta(0), least, None) for _ in range(20)}
    assert len(waits) > 1 and all(least <= wait <= least * 1.25 for wait in waits)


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
