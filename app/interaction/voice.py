"""최종 답변만 문장 단위로 내보내고, 같은 순서로 신경망 음성을 합성한다."""

import asyncio
import base64
import logging
import os
import re
from collections.abc import Callable
from contextlib import closing

import boto3
from botocore.config import Config

logger = logging.getLogger(__name__)
SAMPLE_RATE = 16_000
CHUNK_BYTES = 3_200  # 16비트 모노 PCM 100ms
# 늦은 구독자에게도 재생하는 개발 서버의 실행별 메모리와 요청 수를 제한한다.
MAX_AUDIO_BYTES = 4 * 1024 * 1024
MAX_SYNTHESIS_CALLS = 32
BOUNDARY = re.compile(r"""[\r\n]+|[.!?。！？…]+["'”’」』)]*(?=\s|$|[가-힣])""")


def _polly_client():
    return boto3.Session().client(
        "polly",
        region_name=os.getenv("AWS_REGION", "").strip() or "ap-northeast-2",
        config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1}),
    )


def _speech_stream(client, text: str):
    return client.synthesize_speech(
        Engine="neural",
        VoiceId="Seoyeon",
        LanguageCode="ko-KR",
        TextType="text",
        Text=text,
        OutputFormat="pcm",
        SampleRate=str(SAMPLE_RATE),
    )["AudioStream"]


async def _open_resource(factory: Callable, *args):
    # 코루틴이 취소돼도 동기 SDK 호출은 계속될 수 있다. 뒤늦게 열린 연결도 닫는다.
    def close_late(future):
        if not future.cancelled() and future.exception() is None:
            future.result().close()

    opening = asyncio.get_running_loop().run_in_executor(None, factory, *args)
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        opening.add_done_callback(close_late)
        raise


class VoiceOutput:
    def __init__(self, emit: Callable, *, synthesize: bool):
        self.emit = emit
        self.synthesize = synthesize
        self.buffer = ""
        self.number = 0
        self.pending: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        self.worker: asyncio.Task | None = None

    def feed(self, delta: str) -> None:
        self.buffer += delta
        start = 0
        for match in BOUNDARY.finditer(self.buffer):
            # 3.과 14가 다른 청크에 들어온 경우 소수점에서 자르지 않는다.
            if (
                match.end() == len(self.buffer)
                and match.group() == "."
                and self.buffer[match.start() - 1 : match.start()].isdigit()
            ):
                break
            self._sentence(self.buffer[start : match.end()])
            start = match.end()
        self.buffer = self.buffer[start:]

    def _sentence(self, text: str) -> None:
        text = text.strip()
        if not text or BOUNDARY.fullmatch(text):
            return
        self.number += 1
        self.emit("sentence", sentence_id=self.number, text=text)
        if self.synthesize:
            if self.worker is None:
                self.worker = asyncio.create_task(self._synthesize())
            if not self.worker.done():
                self.pending.put_nowait((self.number, text))

    async def finish(self) -> None:
        self._sentence(self.buffer)
        self.buffer = ""
        if self.worker:
            self.pending.put_nowait(None)
            await self.worker

    async def cancel(self) -> None:
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    async def _synthesize(self) -> None:
        number = 1
        remaining = MAX_AUDIO_BYTES
        try:
            with closing(await _open_resource(_polly_client)) as client:
                while item := await self.pending.get():
                    number, text = item
                    if number > MAX_SYNTHESIS_CALLS or len(text) > 3000:
                        raise ValueError("음성 합성 한도 초과")
                    before = remaining
                    with closing(await _open_resource(_speech_stream, client, text)) as body:
                        while data := await asyncio.to_thread(body.read, CHUNK_BYTES):
                            remaining -= len(data)
                            if remaining < 0:
                                raise ValueError("음성 크기 한도 초과")
                            self.emit(
                                "audio",
                                sentence_id=number,
                                format="pcm_s16le",
                                sample_rate=SAMPLE_RATE,
                                audio=base64.b64encode(data).decode("ascii"),
                            )
                    if remaining == before:
                        raise ValueError("빈 음성 응답")
                    self.emit("audio_end", sentence_id=number)
        except Exception as exc:
            # 음성이 중단돼도 텍스트 생성은 계속한다. AWS 오류 본문은 노출하지 않는다.
            logger.warning("음성 합성 중단 (%s)", type(exc).__name__)
            self.emit("audio_error", sentence_id=number)
