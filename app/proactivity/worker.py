"""업무 큐에서 업무를 꺼내 겹쳐서 실행하는 워커.

프로세스 하나가 비동기로 업무 여러 개를 함께 실행한다. 업무는 대부분 모델이나 다른 서비스의 답을
기다리기 때문이다. 더 많이 처리하려면 같은 DB를 보는 프로세스를 늘린다. 서버는 아직 이 코드를 실행하지
않는다.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import timedelta
from functools import partial

from app.core.usage import log_phase

from .dispatcher import Job, JobQueue

logger = logging.getLogger(__name__)

# 한 프로세스가 함께 실행하는 업무의 수(임시값).
SLOTS = 4
# 꺼낼 업무가 없을 때 다시 볼 때까지 기다리는 시간. 새 업무는 늦어도 이만큼 뒤에 시작한다(임시값).
IDLE = timedelta(seconds=1)
# DB 호출은 답을 기다리는 동안 스레드를 붙잡는다. 모델 호출도 기본 스레드 풀을 쓰므로, 모델의 답이
# 늦을 때 결과 저장까지 밀리지 않도록 스레드를 따로 둔다.
DB_THREADS = 2
# 결과를 저장하지 못하면 이만큼 기다렸다가 다시 한다(초).
SAVE_DELAYS = (0.5, 2.0)

type Handler = Callable[[Job], Awaitable[None]]


class Worker:
    """kind마다 정해 둔 handler로 업무를 실행한다. handler가 오류 없이 끝나면 마친 것으로 본다.

    handler 안에서 답을 기다리는 일은 모두 await로 한다. 스레드를 붙잡으면 함께 실행하던 업무가 모두
    멈춘다.
    """

    def __init__(
        self,
        queue: JobQueue,
        handlers: Mapping[str, Handler],
        slots: int = SLOTS,
        idle: timedelta = IDLE,
    ):
        self._queue = queue
        self._handlers = handlers
        self._slots = slots
        self._idle = idle.total_seconds()

    async def run(self, stop: asyncio.Event) -> None:
        """stop이 켜질 때까지 실행한다. 켜지면 새로 꺼내지 않고, 실행 중인 업무를 마친 뒤 끝난다."""
        free = asyncio.Semaphore(self._slots)
        with ThreadPoolExecutor(DB_THREADS, "proactivity-db") as threads:
            async with asyncio.TaskGroup() as running:
                while not stop.is_set():
                    # 자리가 난 뒤에 꺼낸다. 먼저 꺼내 두면 다른 워커가 실행할 수 있는 업무가 여기서
                    # 기다린다.
                    await free.acquire()
                    if not stop.is_set() and (job := await self._take(threads)):
                        running.create_task(self._work(job, threads, free))
                        continue
                    free.release()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), self._idle)

    async def _take(self, threads: ThreadPoolExecutor) -> Job | None:
        try:
            return await asyncio.get_running_loop().run_in_executor(threads, self._queue.take)
        except Exception as error:
            # DB가 잠시 멈춰도 워커는 계속한다. 오류의 글에 업무의 내용이 섞일 수 있어 종류만 남긴다.
            logger.error("업무를 꺼내지 못함, 잠시 뒤 다시 함: %s", type(error).__name__)
            return None

    async def _work(self, job: Job, threads: ThreadPoolExecutor, free: asyncio.Semaphore) -> None:
        try:
            if reason := await self._execute(job):
                logger.warning("업무 %s(%s) 실패: %s", job.job_id, job.kind, reason)
                await self._save(partial(self._queue.fail, job.job_id, reason), job, threads)
            else:
                await self._save(partial(self._queue.finish, job.job_id), job, threads)
        finally:
            free.release()

    async def _execute(self, job: Job) -> str | None:
        """실행하지 못했으면 이유를 돌려준다. 업무 하나의 오류로 다른 업무를 멈추지 않는다."""
        if (handler := self._handlers.get(job.kind)) is None:
            return "실행할 방법이 없음"
        try:
            # 사용자가 기다리는 요청이 아니므로 모델 비용을 백그라운드 한도에서 쓴다.
            with log_phase("task", background=True):
                await handler(job)
        except Exception as error:
            return f"실행하지 못함: {type(error).__name__}"
        return None

    async def _save(
        self, change: Callable[[], bool], job: Job, threads: ThreadPoolExecutor
    ) -> None:
        """이미 저장됐는데 답만 받지 못했어도, 실행 중일 때만 바뀌므로 다시 해도 된다."""
        for delay in (*SAVE_DELAYS, None):
            try:
                await asyncio.get_running_loop().run_in_executor(threads, change)
                return
            except Exception as error:
                name = type(error).__name__
            if delay is not None:
                await asyncio.sleep(delay)
        logger.error("업무 %s의 결과를 저장하지 못해 실행 중으로 남음: %s", job.job_id, name)
