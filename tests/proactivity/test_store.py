"""제안, 기기, 보낼 알림의 저장. HEARTS_TEST_DATABASE_URL이 있으면 PostgreSQL에서도 실행한다."""

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from itertools import permutations
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.contracts import DeviceRegistration, Proposal, PushNotification, Scope
from app.contracts.proactivity import ConflictRef
from app.proactivity import store as store_module
from app.proactivity.store import OutdatedRequest, StoredPush, proposals

from .conftest import NOW

ME = Scope(user_id=uuid4(), assistant_id=uuid4())
OTHER = Scope(user_id=uuid4(), assistant_id=uuid4())


def phone(token="token-1", platform="android", sequence=None):
    return DeviceRegistration(platform=platform, push_token=token, sequence=sequence)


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


def test_registration_sent_before_logout_does_not_revive_the_phone(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone(sequence=1))
    # 2번 등록보다 3번 해제가 먼저 도착했다.
    assert store.unregister_device(ME, device_id, 3)
    for late in (1, 2, 3):
        with pytest.raises(OutdatedRequest):
            store.register_device(ME, device_id, phone(sequence=late))
    assert store.devices(ME) == []
    # 같은 휴대폰에 다른 사람이 새로 로그인하면 등록되고, 앞사람의 늦은 요청은 건드리지 못한다.
    store.register_device(OTHER, device_id, phone(sequence=4))
    with pytest.raises(OutdatedRequest):
        store.register_device(ME, device_id, phone(sequence=2))
    with pytest.raises(OutdatedRequest):
        store.unregister_device(OTHER, device_id, 3)
    assert store.devices(ME) == []
    assert [device.device_id for device in store.devices(OTHER)] == [device_id]
    # 응답을 받지 못해 같은 요청을 다시 보내도 된다. 다른 기기의 순번과는 관계없다.
    store.register_device(OTHER, device_id, phone(sequence=4))
    store.register_device(ME, uuid4(), phone("tablet", sequence=1))
    assert len(store.devices(ME)) == 1


def test_app_with_an_old_counter_learns_where_to_continue(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone(sequence=20))
    # 백업을 복원해 순번이 10으로 돌아간 앱의 로그아웃과 등록
    with pytest.raises(OutdatedRequest) as behind:
        store.unregister_device(ME, device_id, 11)
    assert behind.value.sequence == 20
    assert store.unregister_device(ME, device_id, behind.value.sequence + 1)
    with pytest.raises(OutdatedRequest) as behind:
        store.register_device(ME, device_id, phone(sequence=12))
    assert behind.value.sequence == 21
    store.register_device(ME, device_id, phone(sequence=behind.value.sequence + 1))
    assert len(store.devices(ME)) == 1


def test_a_reused_sequence_does_not_hand_the_phone_back(open_store):
    """A가 20번으로 등록한 뒤 백업을 복원한 B도 20번을 쓴다. 응답을 잃은 A의 재전송이 뒤에 도착한다."""
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone("a", sequence=20))
    with pytest.raises(OutdatedRequest) as reused:
        store.register_device(OTHER, device_id, phone("b", sequence=20))
    assert reused.value.sequence == 20
    # 같은 등록을 그대로 다시 보낸 것은 받는다. 토큰이나 플랫폼만 달라도 다른 등록이다.
    store.register_device(ME, device_id, phone("a", sequence=20))
    for other in (phone("new", sequence=20), phone("a", "ios", sequence=20)):
        with pytest.raises(OutdatedRequest):
            store.register_device(ME, device_id, other)
    store.register_device(OTHER, device_id, phone("b", sequence=21))
    with pytest.raises(OutdatedRequest):
        store.register_device(ME, device_id, phone("a", sequence=20))
    assert store.devices(ME) == []
    assert [device.push_token for device in store.devices(OTHER)] == ["b"]
    # 순번이 같으면 해제가 먼저다. 상한까지 센 앱도 이렇게 기기를 지우고 새로 시작한다.
    assert store.unregister_device(OTHER, device_id, 21)
    with pytest.raises(OutdatedRequest):
        store.register_device(OTHER, device_id, phone("b", sequence=21))


def test_stranger_cannot_use_up_the_sequence_of_my_phone(open_store):
    store, device_id = open_store(), uuid4()

    def attack():
        assert not store.unregister_device(OTHER, device_id, 2**53 - 1)

    attack()
    store.register_device(ME, device_id, phone(sequence=7))
    attack()
    store.register_device(ME, device_id, phone("new", sequence=8))
    assert [device.push_token for device in store.devices(ME)] == ["new"]
    assert store.unregister_device(ME, device_id, 9)
    attack()
    store.register_device(ME, device_id, phone(sequence=10))
    assert store.unregister_device(ME, device_id, 11)


def test_phone_stays_logged_out_in_any_arrival_order(open_store):
    store = open_store()
    # 한 휴대폰에서 OTHER가 로그인하고 로그아웃한 뒤 ME가 로그인하고 로그아웃했다.
    sent = {1: (OTHER, False), 2: (OTHER, True), 3: (ME, False), 4: (ME, True)}
    revived = []
    for arrival in permutations(sent):
        device_id = uuid4()
        for sequence in arrival:
            person, logout = sent[sequence]
            try:
                if logout:
                    store.unregister_device(person, device_id, sequence)
                else:
                    store.register_device(person, device_id, phone(sequence=sequence))
            except OutdatedRequest:
                pass
        if store.registered(ME, device_id) or store.registered(OTHER, device_id):
            revived.append(arrival)
    assert revived == []


def test_logout_is_remembered_even_if_the_linked_account_changes(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(OTHER, device_id, phone(sequence=1))
    linked = ME.model_copy(update={"account_id": uuid4()})
    assert not store.unregister_device(linked, device_id, 4)
    with pytest.raises(OutdatedRequest):
        store.register_device(ME, device_id, phone(sequence=3))
    assert store.registered(OTHER, device_id)


def test_old_logout_does_not_remove_a_phone_registered_meanwhile(open_store, monkeypatch):
    store, device_id = open_store(), uuid4()
    registered, login = store.registered, []
    with ThreadPoolExecutor(1) as pool:

        def check(*args):
            owned = registered(*args)
            # 주인이 아니라고 확인한 직후에 더 최근의 등록이 도착한다.
            login.append(pool.submit(store.register_device, ME, device_id, phone(sequence=5)))
            wait(login, timeout=0.3)
            return owned

        monkeypatch.setattr(store, "registered", check)
        assert not store.unregister_device(ME, device_id, 3)
        login[0].result(timeout=5)
    assert len(store.devices(ME)) == 1


def test_logout_before_the_first_registration_arrives(open_store):
    store, device_id = open_store(), uuid4()
    assert not store.unregister_device(ME, device_id, 2)
    with pytest.raises(OutdatedRequest):
        store.register_device(ME, device_id, phone(sequence=1))
    # 다시 켜면 순번을 잊지만 새 로그인은 막지 않는다.
    again = open_store()
    again.register_device(ME, device_id, phone(sequence=3))
    assert len(again.devices(ME)) == 1


def test_requests_without_a_sequence_are_applied_as_they_arrive(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone(sequence=1))
    assert store.unregister_device(ME, device_id, 2)
    store.register_device(ME, device_id, phone())
    assert len(store.devices(ME)) == 1
    assert store.unregister_device(ME, device_id)


def test_logout_wins_when_both_arrive_together(open_store):
    store = open_store()

    def register(device_id):
        try:
            store.register_device(ME, device_id, phone(str(device_id), sequence=1))
        except OutdatedRequest:
            pass

    with ThreadPoolExecutor(8) as pool:
        for device_id in [uuid4() for _ in range(20)]:
            pool.submit(register, device_id)
            pool.submit(store.unregister_device, ME, device_id, 2)
    assert store.devices(ME) == []


def test_failed_request_can_be_sent_again(open_store):
    store, device_id = open_store(), uuid4()
    store.register_device(ME, device_id, phone(sequence=1))

    def fail(_):
        raise sa.exc.SQLAlchemyError("저장 중단")

    sa.event.listen(store._engine, "commit", fail, once=True)
    with pytest.raises(sa.exc.SQLAlchemyError, match="저장 중단"):
        store.unregister_device(ME, device_id, 2)
    assert store._orders == {(device_id,): (1, False)}
    assert store.unregister_device(ME, device_id, 2)
    assert store.devices(ME) == []


def test_sequences_of_the_oldest_devices_are_forgotten(open_store, monkeypatch):
    monkeypatch.setattr(store_module, "_MAX_ORDERS", 2)
    store = open_store()
    old, forgotten, new = uuid4(), uuid4(), uuid4()
    for device_id, sequence in ((old, 1), (forgotten, 1), (old, 2)):
        store.register_device(ME, device_id, phone(str(device_id), sequence=sequence))
    # 등록하지 않은 기기의 해제는 보낸 사람의 순번으로 기억하고 함께 센다.
    store.unregister_device(ME, new, 1)
    assert list(store._orders) == [(old,), (new, ME.user_id, ME.assistant_id)]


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
