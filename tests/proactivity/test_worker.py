import asyncio
import logging
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest

from app.contracts import Scope
from app.core.usage import active_usage
from app.proactivity import worker as worker_module
from app.proactivity.dispatcher import Job, JobQueue, State
from app.proactivity.worker import Worker

SCOPE = Scope(user_id=uuid4(), assistant_id=uuid4())
SOON = timedelta(milliseconds=10)


@pytest.fixture
def queue(connect):
    return JobQueue(connect())


def add(queue, count=1, kind="항공편 다시 찾기"):
    made = [Job(scope=SCOPE, kind=kind) for _ in range(count)]
    assert all(queue.add(job) for job in made)
    return [job.job_id for job in made]


def states(queue, ids):
    return Counter(queue.status(job_id).state for job_id in ids)


async def until(done, limit=10):
    async with asyncio.timeout(limit):
        while not done():
            await asyncio.sleep(0.01)


def run(workers, done):
    """done이 참이 될 때까지 워커들을 함께 돌리고 멈춘다."""

    async def main():
        stop = asyncio.Event()
        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            for worker in workers:
                group.create_task(worker.run(stop))
            try:
                await until(done)
            finally:
                stop.set()

    asyncio.run(main())


def test_workers_share_the_jobs_and_each_is_run_once(connect):
    """워커마다 DB 연결이 따로라 다른 프로세스에 있는 것과 같다."""
    queues, ran = [JobQueue(connect()) for _ in range(3)], []
    ids = add(queues[0], 30)

    def handler(number):
        async def handle(job):
            ran.append((number, job.job_id))
            await asyncio.sleep(0.02)

        return {"항공편 다시 찾기": handle}

    workers = [Worker(queue, handler(n), 2, SOON) for n, queue in enumerate(queues)]
    run(workers, lambda: states(queues[0], ids)[State.DONE] == 30)

    assert Counter(job_id for _, job_id in ran) == Counter(ids)
    assert len({number for number, _ in ran}) == 3


def test_jobs_overlap_only_up_to_the_slots(queue):
    ids, now, most = add(queue, 9), 0, 0

    async def handle(job):
        nonlocal now, most
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.1)
        # 자리가 없는데 미리 꺼내 두면 다른 워커가 가져갈 수 없다.
        assert states(queue, ids)[State.RUNNING] <= 3
        now -= 1

    run([Worker(queue, {"항공편 다시 찾기": handle}, 3, SOON)], lambda: now == 0 < most)

    assert most == 3


def test_every_slot_is_used_again_after_a_job_ends_or_fails(queue):
    ids = add(queue, 6)

    async def handle(job):
        if job.job_id in ids[:3]:
            raise RuntimeError("좌석 번호 12A")

    run(
        [Worker(queue, {"항공편 다시 찾기": handle}, 2, SOON)],
        lambda: states(queue, ids) == {State.FAILED: 3, State.DONE: 3},
    )

    # 오류의 글에는 업무의 내용이 섞일 수 있어 종류만 남긴다.
    assert queue.status(ids[0]).reason == "실행하지 못함: RuntimeError"


def test_a_job_no_one_knows_how_to_run_fails_instead_of_staying(queue):
    (one,) = add(queue, kind="모르는 일")
    run([Worker(queue, {}, idle=SOON)], lambda: queue.status(one).state is State.FAILED)

    assert queue.status(one).reason == "실행할 방법이 없음"


def test_a_job_added_while_idle_is_picked_up(queue):
    ran = []

    async def handle(job):
        ran.append(job.job_id)

    async def main():
        stop = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            # 빈손으로 여러 번 돌아와도 자리는 줄지 않아야 한다.
            group.create_task(Worker(queue, {"항공편 다시 찾기": handle}, 1, SOON).run(stop))
            await asyncio.sleep(0.3)
            ids = await asyncio.to_thread(add, queue)
            await until(lambda: ran == ids)
            stop.set()

    asyncio.run(main())


def test_stopping_finishes_what_is_running_and_takes_nothing_new(queue):
    ids, started = add(queue, 3), []

    async def main():
        stop = asyncio.Event()

        async def handle(job):
            started.append(job.job_id)
            stop.set()
            await asyncio.sleep(0.2)

        await Worker(queue, {"항공편 다시 찾기": handle}, 1, SOON).run(stop)

    asyncio.run(main())

    assert len(started) == 1
    assert states(queue, ids) == {State.DONE: 1, State.WAITING: 2}


def test_an_idle_worker_stops_at_once(queue):
    async def main():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        begin = time.monotonic()
        await Worker(queue, {}, idle=timedelta(minutes=1)).run(stop)
        assert time.monotonic() - begin < 5

    asyncio.run(main())


class SlowQueue:
    """DB의 답이 늦거나 오지 않는 큐. 업무는 하나뿐이다."""

    def __init__(self, delay=0.0, broken_takes=0, broken_saves=0):
        self.jobs = [Job(scope=SCOPE, kind="항공편 다시 찾기")]
        self.saved = []
        self._delay = delay
        self._broken = {"take": broken_takes, "save": broken_saves}

    def _answer(self, kind):
        time.sleep(self._delay)
        if self._broken[kind]:
            self._broken[kind] -= 1
            raise ConnectionError("주소와 비밀번호")

    def take(self):
        self._answer("take")
        return self.jobs.pop() if self.jobs else None

    def finish(self, job_id):
        self._answer("save")
        self.saved.append(job_id)
        return True


async def nothing(job):
    pass


def test_a_slow_database_does_not_stop_the_other_jobs():
    """이벤트 루프에서 DB를 바로 부르면 함께 실행하던 업무가 모두 멈춘다."""
    queue, gaps = SlowQueue(delay=0.3), []

    async def main():
        stop = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            group.create_task(Worker(queue, {"항공편 다시 찾기": nothing}, idle=SOON).run(stop))
            while not queue.saved:
                begin = time.monotonic()
                await asyncio.sleep(0.01)
                gaps.append(time.monotonic() - begin)
            stop.set()

    asyncio.run(main())

    assert max(gaps) < 0.2


def test_results_are_saved_even_if_models_use_up_the_default_threads():
    queue, release = SlowQueue(), threading.Event()

    async def main():
        loop, stop = asyncio.get_running_loop(), asyncio.Event()
        loop.set_default_executor(ThreadPoolExecutor(1))
        stuck = loop.run_in_executor(None, release.wait, 10)
        async with asyncio.TaskGroup() as group:
            group.create_task(Worker(queue, {"항공편 다시 찾기": nothing}, idle=SOON).run(stop))
            try:
                await until(lambda: queue.saved, 3)
            finally:
                release.set()
                stop.set()
        await stuck

    asyncio.run(main())


@pytest.mark.parametrize("broken", [{"broken_takes": 2}, {"broken_saves": 2}])
def test_a_worker_goes_on_after_the_database_comes_back(monkeypatch, caplog, broken):
    monkeypatch.setattr(worker_module, "SAVE_DELAYS", (0.01, 0.01))
    queue, ran = SlowQueue(**broken), []

    async def handle(job):
        ran.append(job.job_id)

    run([Worker(queue, {"항공편 다시 찾기": handle}, idle=SOON)], lambda: queue.saved)

    # 결과만 다시 저장하고 업무는 다시 실행하지 않는다.
    assert ran == queue.saved
    assert "비밀번호" not in caplog.text


def test_a_result_that_cannot_be_saved_is_reported(monkeypatch, caplog):
    monkeypatch.setattr(worker_module, "SAVE_DELAYS", (0.01, 0.01))
    queue = SlowQueue(broken_saves=3)
    with caplog.at_level(logging.ERROR):
        run(
            [Worker(queue, {"항공편 다시 찾기": nothing}, idle=SOON)],
            lambda: "저장하지 못해" in caplog.text,
        )

    assert not queue.saved


def test_the_cost_of_each_job_is_counted_apart_as_background_work(queue):
    ids, seen = add(queue, 2), []

    async def handle(job):
        seen.append(active_usage.get())

    run(
        [Worker(queue, {"항공편 다시 찾기": handle}, idle=SOON)],
        lambda: states(queue, ids)[State.DONE] == 2,
    )

    assert all(usage.background for usage in seen)
    assert seen[0] is not seen[1]
