import threading
from collections import Counter
from datetime import datetime, timedelta
from functools import partial
from itertools import count, permutations
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts import Scope
from app.proactivity.dispatcher import Job, JobQueue, State, Urgency, jobs, waits
from app.proactivity.inbox import metadata

from .conftest import NOW

SCOPE = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
MINUTE = timedelta(minutes=1)
URGENT, NORMAL, LOW = Urgency.URGENT, Urgency.NORMAL, Urgency.LOW


class Clock:
    now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def open_queue(connect, clock):
    """부를 때마다 프로그램을 다시 켠 것처럼 같은 DB를 새로 연다."""
    return lambda: JobQueue(connect(), clock)


@pytest.fixture
def queue(open_queue):
    return open_queue()


def job(kind="항공편 다시 찾기", **fields):
    return Job(**{"scope": SCOPE, "kind": kind} | fields)


def add(queue, kind="항공편 다시 찾기", **fields):
    made = job(kind, **fields)
    assert queue.add(made)
    return made.job_id


def taken(queue):
    """실행할 수 있는 업무를 모두 꺼낸 순서."""
    return [found.kind for found in iter(queue.take, None)]


def state(queue, job_id):
    return queue.status(job_id).state


def test_a_stored_job_survives_a_restart_with_everything_it_had(open_queue):
    made = job(
        payload={"notice_id": "n1"},
        urgency=LOW,
        case_id=uuid4(),
        run_after=NOW,
        expires_at=NOW + MINUTE,
    )
    assert open_queue().add(made)

    assert open_queue().take() == made
    # 꺼낸 것도 저장되므로 다시 켜도 두 번 꺼내지 않는다.
    assert open_queue().take() is None


def test_a_job_sent_twice_is_stored_once_and_keeps_its_progress(queue):
    first = add(queue, "먼저")
    made = job(waits_for=[first])
    assert queue.add(made)
    queue.take()
    queue.finish(first)
    assert queue.take().job_id == made.job_id

    assert not queue.add(made)
    assert state(queue, made.job_id) is State.RUNNING


def test_urgent_jobs_go_first_and_equal_ones_in_the_order_they_came(queue, clock):
    for kind, urgency in (("요금제 비교", LOW), ("장보기 목록", NORMAL), ("결항 알림", URGENT)):
        add(queue, kind, urgency=urgency)
    clock.now += MINUTE
    add(queue, "단수 알림", urgency=URGENT)

    assert taken(queue) == ["결항 알림", "단수 알림", "장보기 목록", "요금제 비교"]


@pytest.mark.parametrize("urgency", [NORMAL, LOW])
def test_a_less_urgent_job_runs_even_if_urgent_ones_never_stop(queue, clock, urgency):
    waiting = add(queue, "사진 정리", urgency=urgency)
    # 1분마다 급한 업무가 하나씩 오고 하나씩만 실행해, 급한 순서로만 고르면 차례가 오지 않는다.
    add(queue, urgency=URGENT)
    while state(queue, waiting) is State.WAITING:
        clock.now += MINUTE
        assert clock.now < NOW + timedelta(hours=2)
        add(queue, urgency=URGENT)
        queue.take()


def test_a_job_waits_for_its_time(queue, clock):
    later = add(queue, run_after=NOW + 5 * MINUTE)
    assert state(queue, later) is State.HELD
    clock.now += 5 * MINUTE - timedelta(microseconds=1)
    assert queue.take() is None

    clock.now += timedelta(microseconds=1)
    assert queue.take().job_id == later


def test_a_reserved_job_counts_its_wait_from_the_time_it_could_run(queue, clock):
    add(queue, "어제 예약한 브리핑", urgency=NORMAL, run_after=NOW + timedelta(days=1))
    clock.now += timedelta(days=1) + 5 * MINUTE
    # 맡긴 때부터 세면 예약한 업무가 앞지르고, 꺼낸 때부터 세면 꺼져 있던 5분이 사라진다.
    add(queue, "지금 온 급한 업무", urgency=URGENT)
    add(queue, "지금 온 보통 업무", urgency=NORMAL)
    clock.now += MINUTE

    assert taken(queue) == ["지금 온 급한 업무", "어제 예약한 브리핑", "지금 온 보통 업무"]


def test_a_job_waits_until_every_job_before_it_is_done(queue, clock):
    flight = add(queue, "항공편 예약", urgency=URGENT)
    clock.now += MINUTE
    ask = add(queue, "호텔에 문의", urgency=URGENT)
    hotel = add(queue, "호텔 날짜 변경", urgency=URGENT, waits_for=[flight, ask])
    assert taken(queue) == ["항공편 예약", "호텔에 문의"]

    queue.finish(flight)
    assert queue.take() is None
    clock.now += MINUTE
    add(queue, "먼저 온 업무", urgency=URGENT)
    clock.now += MINUTE
    queue.finish(ask)
    # 앞선 업무가 끝난 때부터 기다린 것으로 센다.
    assert taken(queue) == ["먼저 온 업무", "호텔 날짜 변경"]
    assert state(queue, hotel) is State.RUNNING


def test_a_job_waits_for_both_its_time_and_the_job_before_it(queue, clock):
    first = add(queue, "먼저")
    add(queue, "나중", run_after=NOW + 5 * MINUTE, waits_for=[first])
    queue.take()
    queue.finish(first)
    assert queue.take() is None

    clock.now += 5 * MINUTE
    assert taken(queue) == ["나중"]


def test_a_job_can_wait_for_one_that_is_already_done(queue):
    first = add(queue, "먼저")
    queue.take()
    queue.finish(first)
    add(queue, "나중", waits_for=[first])

    assert taken(queue) == ["나중"]


@pytest.mark.parametrize("again", [False, True])
def test_a_time_in_the_past_does_not_let_a_job_cut_in(queue, clock, again):
    done = add(queue, "끝난 업무")
    queue.take()
    queue.finish(done)
    clock.now += timedelta(hours=1)
    if again:
        add(queue, "끼어든 업무")
        queue.hold(queue.take().job_id, run_after=NOW)
    else:
        add(queue, "끼어든 업무", run_after=NOW, waits_for=[done])
    clock.now -= MINUTE
    add(queue, "먼저 온 업무")
    clock.now += MINUTE

    assert taken(queue) == ["먼저 온 업무", "끼어든 업무"]


@pytest.mark.parametrize("ending", ["fail", "cancel", "expire"])
def test_jobs_behind_one_that_never_finishes_are_dropped(queue, clock, ending):
    first = add(queue, "항공편 예약", urgency=URGENT, expires_at=NOW + 5 * MINUTE)
    second = add(queue, "호텔 날짜 변경", waits_for=[first])
    third = add(queue, "택시 시간 변경", waits_for=[second])
    other = add(queue, "상관없는 업무")
    if ending == "fail":
        assert queue.take().job_id == first
        queue.fail(first, "좌석 없음")
    elif ending == "cancel":
        queue.cancel(first, "사용자가 직접 예약함")
    else:
        clock.now += 5 * MINUTE

    queue.take()
    assert [state(queue, one) for one in (second, third)] == [State.CANCELLED] * 2
    assert queue.status(third).reason == "먼저 할 업무를 마치지 못함"
    assert state(queue, other) is State.RUNNING
    # 뒤늦게 맡겨도 영원히 기다리지 않는다.
    late = add(queue, waits_for=[first])
    assert queue.take() is None
    assert state(queue, late) is State.CANCELLED


@pytest.mark.parametrize("held", [False, True])
def test_a_job_past_its_deadline_is_never_run(queue, clock, held):
    late = add(
        queue,
        expires_at=NOW + 5 * MINUTE,
        run_after=NOW + 5 * MINUTE if held else None,
    )
    clock.now += 5 * MINUTE

    assert queue.take() is None
    assert queue.status(late).state is State.EXPIRED
    assert queue.status(late).reason == "기한이 지남"


def test_a_job_that_started_in_time_can_finish_after_its_deadline(queue, clock):
    started = add(queue, expires_at=NOW + 5 * MINUTE)
    queue.take()
    clock.now += 10 * MINUTE
    queue.take()

    assert queue.finish(started)


def test_ending_a_case_drops_only_its_jobs_that_have_not_started(queue):
    case, other = uuid4(), uuid4()
    running = add(queue, case_id=case, urgency=URGENT)
    queue.take()
    dropped = [add(queue, case_id=case), add(queue, case_id=case, run_after=NOW + MINUTE)]
    kept = add(queue, case_id=other)

    assert queue.cancel_case(case, "사용자가 직접 해결함") == 2
    assert [state(queue, one) for one in dropped] == [State.CANCELLED] * 2
    assert queue.status(dropped[0]).reason == "사용자가 직접 해결함"
    assert state(queue, running) is State.RUNNING
    assert queue.take().job_id == kept


# 어떤 순서로 와도 되는지 확인할 사건과, 그 사건을 받을 수 있는 상태.
EVENTS = {
    "take": lambda queue, one: queue.take() is not None,
    "finish": lambda queue, one: queue.finish(one),
    "fail": lambda queue, one: queue.fail(one, "실패"),
    "cancel": lambda queue, one: queue.cancel(one, "취소"),
    "hold": lambda queue, one: queue.hold(one, run_after=NOW + MINUTE),
}
ALLOWED = {
    (State.WAITING, "take"): State.RUNNING,
    (State.WAITING, "cancel"): State.CANCELLED,
    (State.HELD, "cancel"): State.CANCELLED,
    (State.RUNNING, "finish"): State.DONE,
    (State.RUNNING, "fail"): State.FAILED,
    (State.RUNNING, "hold"): State.HELD,
}


def test_events_in_any_order_only_make_allowed_changes(queue):
    for order in permutations(EVENTS):
        one, expected = add(queue), State.WAITING
        for event in order:
            after = ALLOWED.get((expected, event))
            assert EVENTS[event](queue, one) is (after is not None), order
            expected = after or expected
            assert state(queue, one) is expected, order
        queue.cancel(one, "다음 순서를 시험하려고 정리함")


def test_a_running_job_makes_room_while_its_parts_run(queue, clock):
    trip = add(queue, "여행 다시 잡기")
    queue.take()
    parts = [add(queue, kind) for kind in ("항공편", "호텔")]
    assert queue.hold(trip, waits_for=parts)
    assert sorted(taken(queue)) == ["항공편", "호텔"]

    for part in parts:
        assert state(queue, trip) is State.HELD
        queue.finish(part)
    assert queue.take().job_id == trip
    # 두 번째로 멈출 때 이미 끝난 업무를 다시 적어도 된다.
    more = add(queue, "택시")
    assert queue.hold(trip, waits_for=[*parts, more])
    assert taken(queue) == ["택시"]


def test_jobs_cannot_wait_for_each_other(queue):
    first = add(queue, "먼저")
    second = add(queue, "나중", waits_for=[first])
    third = add(queue, "마지막", waits_for=[second])
    queue.take()

    for target in (first, second, third):
        with pytest.raises(ValueError, match="서로"):
            queue.hold(first, waits_for=[target])
    # 거절한 기다림은 남지 않아 하던 일을 계속할 수 있다.
    assert state(queue, first) is State.RUNNING
    assert queue.finish(first)
    assert taken(queue) == ["나중"]


def test_a_job_that_could_wait_forever_is_refused(queue):
    made = job(waits_for=[uuid4()])
    with pytest.raises(ValueError, match="맡긴 적이 없는"):
        queue.add(made)
    assert queue.status(made.job_id) is None


@pytest.mark.parametrize("name", ["run_after", "expires_at"])
def test_a_time_without_a_zone_is_refused(queue, name):
    with pytest.raises(ValueError, match="시간대"):
        queue.add(job(**{name: datetime(2030, 4, 8, 12)}))


def test_finished_jobs_are_not_read_when_choosing_the_next_one():
    """끝난 업무까지 읽으면 업무가 쌓일수록 느려진다. 어떤 인덱스로 찾는지 DB에 물어본다."""
    engine = sa.create_engine("sqlite://")
    metadata.create_all(engine)
    queue, steps = JobQueue(engine, lambda: NOW), []
    add(queue)

    @sa.event.listens_for(engine, "before_cursor_execute")
    def explain(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(("SELECT", "UPDATE")):
            plan = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
            steps.extend(row[-1] for row in plan)

    assert queue.take()
    engine.dispose()
    scans = [step for step in steps if f" {jobs.name} " in f"{step} " and "job_id=?" not in step]
    # 기한이 지난 것, 뺄 것, 실행할 수 있게 된 것, 가장 급한 것을 차례로 찾는다. 셋 모두 아직 시작하지
    # 않은 업무만 담은 인덱스라 어느 것을 골라도 된다.
    used = [step.split("INDEX ")[-1].split(" ")[0] for step in scans]
    assert len(used) == 4
    assert set(used) <= {f"ix_{jobs.name}_{name}" for name in ("expires", "held", "waiting")}


@pytest.mark.parametrize("workers", [2, 8])
def test_workers_share_the_jobs_without_repeating_or_missing_any(open_queue, workers):
    queue, ready, got = open_queue(), threading.Barrier(workers), []
    made = [add(queue) for _ in range(40)]

    def work(mine):
        ready.wait()
        # 남은 업무가 있는데 "없음"을 받으면 여기서 멈춰, 아래에서 덜 꺼낸 것이 드러난다.
        got.extend(found.job_id for found in iter(mine.take, None))

    threads = [threading.Thread(target=work, args=(open_queue(),)) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert Counter(got) == Counter(made)


def test_a_worker_passes_over_a_job_another_one_is_taking(connect, open_queue, clock):
    queue = open_queue()
    add(queue, "가장 급한 업무", urgency=URGENT)
    clock.now += MINUTE
    add(queue, "그다음 업무", urgency=URGENT)
    engine = connect()
    if engine.dialect.name == "sqlite":
        pytest.skip("SQLite는 한 번에 한 워커만 쓰므로 잠긴 업무를 볼 일이 없음")
    with engine.connect() as other:
        first = sa.select(jobs.c.job_id).order_by(jobs.c.order_at).limit(1).with_for_update()
        other.execute(first)

        assert taken(queue) == ["그다음 업무"]
    assert taken(queue) == ["가장 급한 업무"]


def test_a_job_being_waited_for_is_not_passed_over(connect, open_queue):
    """기다림을 저장하면 외래 키가 기다릴 업무를 약하게 잠근다. 그래도 꺼낼 수 있어야 한다."""
    queue = open_queue()
    first, trip = add(queue, "먼저", urgency=URGENT), add(queue, "여행 다시 잡기")
    engine = connect()
    if engine.dialect.name == "sqlite":
        pytest.skip("SQLite에는 행 잠금이 없음")
    with engine.connect() as other:
        other.execute(waits.insert().values(job_id=trip, waits_for=first))

        assert queue.take().job_id == first


def test_an_expired_job_locked_by_another_worker_is_not_run(connect, open_queue, clock):
    queue = open_queue()
    late = add(queue, expires_at=NOW + MINUTE)
    clock.now += MINUTE
    engine = connect()
    if engine.dialect.name == "sqlite":
        pytest.skip("SQLite에는 행 잠금이 없음")
    other = engine.connect()
    other.execute(sa.select(jobs.c.job_id).with_for_update())

    # 정리하는 단계가 잠긴 업무를 건너뛴 직후에 잠금이 풀리는 경우다.
    @sa.event.listens_for(queue._engine, "commit")
    def release(conn):
        if not other.closed:
            other.close()

    assert queue.take() is None
    assert other.closed
    assert state(queue, late) is State.WAITING


def between(engine, step, competitor):
    """engine이 step번째 문장을 실행하기 직전에 competitor를 다른 스레드에서 시작한다.

    잠금 때문에 기다리는 쪽도 있으므로 잠깐만 기다려 주고 이어서 한다.
    """
    seen, threads = [], []

    @sa.event.listens_for(engine, "before_cursor_execute")
    def interrupt(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)
        if len(seen) == step:
            threads.append(threading.Thread(target=competitor))
            threads[0].start()
            threads[0].join(0.3)

    def done():
        sa.event.remove(engine, "before_cursor_execute", interrupt)
        for thread in threads:
            thread.join()
        return bool(threads)

    return done


def test_a_job_put_off_while_another_worker_looks_is_not_run_early(connect, clock):
    """한 워커가 때가 된 업무를 찾는 도중에, 다른 워커가 그 업무를 꺼냈다가 1시간 뒤로 미룬다."""
    engine = connect()
    slow, fast = JobQueue(engine, clock), JobQueue(connect(), clock)
    for step in count(1):
        one, later = add(fast, run_after=clock.now + MINUTE), []
        clock.now += 2 * MINUTE

        def put_off(later=later):
            if found := fast.take():
                later.append(fast.hold(found.job_id, run_after=clock.now + timedelta(hours=1)))

        done = between(engine, step, put_off)
        found = slow.take()
        if not done():
            break
        assert (found is None) == (later == [True]), step
        assert state(fast, one) is (State.HELD if later else State.RUNNING), step
        assert fast.cancel(one, "정리") or fast.finish(one)
    # 끼어들 수 있는 자리를 모두 시험했다.
    assert step > 5


def test_a_job_that_starts_waiting_in_the_middle_of_a_search_is_not_run(connect, clock):
    """찾는 문장 하나가 실행되는 동안 바뀐 업무다. 그 문장은 새로 생긴 기다림을 보지 못한다."""
    engine = connect()
    if engine.dialect.name == "sqlite":
        pytest.skip("SQLite에서는 찾는 동안 다른 워커가 쓰지 못함")
    slow, fast, threads = JobQueue(engine, clock), JobQueue(connect(), clock), []
    trip = add(fast, "여행 다시 잡기", urgency=URGENT, run_after=NOW + MINUTE)
    flight = add(fast, "항공편", run_after=NOW + timedelta(hours=1))
    clock.now += MINUTE

    def wait_for_flight():
        assert fast.take().job_id == trip
        assert fast.hold(trip, waits_for=[flight])

    @sa.event.listens_for(engine, "before_cursor_execute", retval=True)
    def nap(conn, cursor, statement, parameters, context, executemany):
        if not threads and "run_after <=" in statement:
            # 어디까지 커밋된 것을 볼지 정한 뒤, 행을 읽기 전에 1초 쉬게 한다.
            pause = " AND (SELECT pg_sleep(1)) IS NOT NULL FOR NO KEY UPDATE"
            statement = statement.replace(" FOR NO KEY UPDATE", pause)
            threads.append(threading.Thread(target=wait_for_flight))
            threads[0].start()
        return statement, parameters

    assert slow.take() is None
    threads[0].join()
    assert state(fast, trip) is State.HELD


def test_jobs_that_start_waiting_for_each_other_at_once_are_refused(connect):
    engine = connect()
    one, two = JobQueue(engine, lambda: NOW), JobQueue(connect(), lambda: NOW)
    for step in count(1):
        first, second = add(one, "먼저"), add(one, "나중")
        assert len(taken(one)) == 2
        refused = []

        def hold(queue, job_id, target, refused=refused):
            try:
                queue.hold(job_id, waits_for=[target])
            except ValueError:
                refused.append(job_id)

        done = between(engine, step, partial(hold, two, second, first))
        hold(one, first, second)
        if not done():
            break
        assert len(refused) == 1, step
        assert state(one, refused[0]) is State.RUNNING, step
        # 거절된 쪽을 끝내면 기다리던 쪽을 실행할 수 있다.
        assert one.finish(refused[0])
        assert one.finish(one.take().job_id)
    assert step > 5
