"""가상 원본은 개발용 모델 평가와 공유한다."""

import asyncio

from mocks.check_fixtures import EXAMPLES as EXAMPLES
from mocks.check_fixtures import CheckExample as CheckExample


class Pause:
    """저장 전, 커밋 직후 또는 응답 직전에 await pause()로 멈춘다."""

    def __init__(self):
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self):
        self.reached.set()
        await self.release.wait()

    async def __aenter__(self):
        await self.reached.wait()

    async def __aexit__(self, *exc):
        self.release.set()
