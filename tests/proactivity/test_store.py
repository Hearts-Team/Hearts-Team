"""제안, 기기, 보낼 알림의 저장. HEARTS_TEST_DATABASE_URL이 있으면 PostgreSQL에서도 실행한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.contracts import DeviceRegistration, Proposal, PushNotification, Scope
from app.contracts.proactivity import ConflictRef
from app.proactivity import inbox
from app.proactivity.store import Store, StoredPush, proposals

from .conftest import NOW

ME = Scope(user_id=uuid4(), assistant_id=uuid4())
OTHER = Scope(user_id=uuid4(), assistant_id=uuid4())


@pytest.fixture
def open_store(connect, monkeypatch):
    """부를 때마다 새로 연결한다. 표는 서버에 적용할 마이그레이션으로 만든다."""
    engine = connect()
    # alembic check가 관리 대상이 아닌 표를 지우라고 하지 않게 한다.
    inbox.metadata.drop_all(engine)
    url = engine.url
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            schema = conn.scalar(sa.select(sa.func.current_schema()))
        url = url.update_query_dict({"options": f"-csearch_path={schema}"})
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url.render_as_string(hide_password=False))
    command.upgrade(Config("alembic.ini"), "head")
    return lambda now=NOW: Store(connect(), lambda: now)


def phone(token="token-1", platform="android"):
    return DeviceRegistration(platform=platform, push_token=token)


def proposal(kind="schedule_conflict", hours=1):
    return Proposal(
        proposal_id=uuid4(),
        kind=kind,
        message="가상 예약이 팀 회의와 겹쳐요.",
        expires_at=NOW + timedelta(hours=hours),
    )


def approval(hours=1):
    return PushNotification(
        kind="approval", reference_id=uuid4(), expires_at=NOW + timedelta(hours=hours)
    )


def test_migration_and_code_describe_the_same_tables(open_store):
    command.check(Config("alembic.ini"))
    command.downgrade(Config("alembic.ini"), "0001_developer_keys")
    command.upgrade(Config("alembic.ini"), "head")


def test_registering_again_keeps_one_device_with_the_latest_token(open_store):
    store, device_id = open_store(), uuid4()
    for token in ("old", "old", "new"):
        store.register_device(ME, device_id, phone(token))
    store.register_device(ME, uuid4(), phone("tablet", "ios"))
    mine = {device.device_id: device for device in store.devices(ME)}
    assert len(mine) == 2
    assert mine[device_id].push_token == "new"
    assert "new" not in repr(mine[device_id])


def test_simultaneous_registrations_keep_one_device(open_store):
    store, device_id = open_store(), uuid4()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: store.register_device(ME, device_id, phone(f"t{n}")), range(40)))
    assert len(store.devices(ME)) == 1


def test_a_phone_belongs_only_to_the_last_person_who_registered_it(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone())
    store.register_device(OTHER, device_id, phone())
    assert store.devices(ME) == []
    assert [device.device_id for device in store.devices(OTHER)] == [device_id]


def test_unregistering_removes_only_my_device(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone())
    assert not store.unregister_device(OTHER, device_id)
    assert len(store.devices(ME)) == 1
    assert store.unregister_device(ME, device_id)
    assert store.devices(ME) == []
    assert not store.unregister_device(ME, device_id)


def test_a_proposal_is_saved_with_its_push(open_store):
    store = open_store()
    clash, due = proposal(), proposal("deadline_approaching", hours=2)
    meeting = ConflictRef(account_id=uuid4(), event_id="meeting", revision="v1")
    clash_event, due_event = uuid4(), uuid4()
    store.add_proposal(ME, clash, clash_event, conflict=meeting)
    store.add_proposal(ME, due, due_event, deadline=NOW + timedelta(days=1))

    saved = store.get_proposal(ME, clash.proposal_id)
    assert (saved.proposal, saved.event_id, saved.conflict) == (clash, clash_event, meeting)
    saved = store.get_proposal(ME, due.proposal_id)
    assert (saved.proposal, saved.event_id, saved.conflict) == (due, due_event, None)
    assert saved.deadline == NOW + timedelta(days=1)
    waiting = store.unsent_pushes()
    assert {one.push.reference_id for one in waiting} == {clash.proposal_id, due.proposal_id}
    assert {(one.scope, one.push.kind, one.result_version) for one in waiting} == {
        (ME, "proposal", None)
    }


def test_nothing_is_saved_when_the_second_write_fails(open_store):
    store, one = open_store(), proposal()
    taken = PushNotification(
        kind="proposal", reference_id=one.proposal_id, expires_at=one.expires_at
    )
    store.add_push(ME, taken)
    with pytest.raises(sa.exc.IntegrityError):
        store.add_proposal(ME, one, uuid4())
    assert store.get_proposal(ME, one.proposal_id) is None


def test_nothing_is_saved_when_the_connection_drops_between_the_writes(open_store):
    store, one, event_id = open_store(), proposal(), uuid4()

    @sa.event.listens_for(store._engine, "after_cursor_execute")
    def drop(conn, cursor, statement, *_):
        if statement.startswith(f"INSERT INTO {proposals.name}"):
            conn.connection.driver_connection.close()

    with pytest.raises(sa.exc.DBAPIError):
        store.add_proposal(ME, one, event_id)
    again = open_store()
    assert again.get_proposal(ME, one.proposal_id) is None
    assert again.unsent_pushes() == []
    # 아무것도 남지 않았으므로 처음부터 다시 저장할 수 있다.
    again.add_proposal(ME, one, event_id)
    assert again.get_proposal(ME, one.proposal_id).proposal == one
    assert len(again.unsent_pushes()) == 1


def test_everything_remains_after_reconnecting(open_store):
    store, device_id, one = open_store(), uuid4(), proposal()
    store.register_device(ME, device_id, phone())
    store.add_proposal(ME, one, uuid4())
    store._engine.dispose()

    again = open_store()
    assert [device.push_token for device in again.devices(ME)] == ["token-1"]
    assert again.get_proposal(ME, one.proposal_id).proposal == one
    assert [push.push.reference_id for push in again.unsent_pushes()] == [one.proposal_id]


def test_open_proposals_leave_out_resolved_expired_and_others(open_store):
    store = open_store()
    mine, resolved, expired, others = proposal(), proposal(), proposal(hours=0), proposal()
    for scope, one in ((ME, mine), (ME, resolved), (ME, expired), (OTHER, others)):
        store.add_proposal(scope, one, uuid4())
    assert store.resolve_proposal(ME, resolved.proposal_id)
    assert [one.proposal for one in store.open_proposals(ME)] == [mine]
    assert store.get_proposal(ME, others.proposal_id) is None
    assert not store.resolve_proposal(ME, others.proposal_id)


def test_resolving_twice_keeps_the_first_time(open_store):
    store, one = open_store(), proposal()
    store.add_proposal(ME, one, uuid4())
    assert store.resolve_proposal(ME, one.proposal_id)
    assert not open_store(NOW + timedelta(minutes=5)).resolve_proposal(ME, one.proposal_id)
    assert store.get_proposal(ME, one.proposal_id).resolved_at == NOW


def test_the_same_push_is_saved_once(open_store):
    store, ask = open_store(), approval()
    result = PushNotification(
        kind="result", reference_id=uuid4(), expires_at=NOW + timedelta(hours=1)
    )
    assert store.add_push(ME, ask)
    assert not store.add_push(ME, ask)
    assert store.add_push(ME, result, result_version=1)
    assert not store.add_push(ME, result, result_version=1)
    assert store.add_push(ME, result, result_version=2)
    assert sorted(one.result_version or 0 for one in store.unsent_pushes()) == [0, 1, 2]


def test_sent_and_expired_pushes_are_not_waiting(open_store):
    store, sent, waiting = open_store(), approval(), approval()
    for push in (sent, waiting, approval(hours=0)):
        store.add_push(ME, push)
    assert store.mark_sent(StoredPush(ME, sent, None))
    assert not store.mark_sent(StoredPush(ME, sent, None))
    assert not store.mark_sent(StoredPush(OTHER, waiting, None))
    assert store.unsent_pushes() == [StoredPush(ME, waiting, None)]


def test_wrong_versions_and_times_are_rejected(open_store):
    store, one = open_store(), proposal("deadline_approaching")
    result = PushNotification(kind="result", reference_id=uuid4(), expires_at=NOW)
    for push, version in ((approval(), 1), (result, None), (result, 0)):
        with pytest.raises(ValueError):
            store.add_push(ME, push, result_version=version)
    with pytest.raises(ValueError):
        store.add_proposal(ME, one, uuid4(), deadline=NOW.replace(tzinfo=None))
    assert store.get_proposal(ME, one.proposal_id) is None
