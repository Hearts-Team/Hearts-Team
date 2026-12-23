"""최종 답변만 문장 단위로 내보내고, 선택한 캐릭터의 Eleven v4 음성을 합성한다."""

import asyncio
import base64
import logging
import os
import re
from collections.abc import Callable
from typing import Literal

import httpx

logger = logging.getLogger(__name__)
VoiceCharacter = Literal["woman", "man"]
VOICE_IDS: dict[VoiceCharacter, str] = {
    "woman": "uyVNoMrnUku1dZyVEXwD",
    "man": "PDoCXqBQFGsvfO0hNkEs",
}
SAMPLE_RATE = 16_000
CHUNK_BYTES = 3_200  # 16비트 모노 PCM 100ms
# 늦은 구독자에게도 재생하는 개발 서버의 실행별 메모리와 요청 수를 제한한다.
MAX_AUDIO_BYTES = 4 * 1024 * 1024
MAX_SYNTHESIS_CALLS = 32
BOUNDARY = re.compile(r"""[\r\n]+|[.!?。！？…]+["'”’」』)]*(?=\s|$|[가-힣])""")


def _speech_client() -> httpx.AsyncClient:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ElevenLabs API 키가 설정되지 않았습니다.")
    return httpx.AsyncClient(
        base_url="https://api.elevenlabs.io/v1/text-to-speech/",
        headers={"xi-api-key": key},
        timeout=httpx.Timeout(20, connect=3),
        trust_env=False,
    )


class VoiceOutput:
    def __init__(self, emit: Callable, *, synthesize: bool, character: VoiceCharacter = "woman"):
        self.emit = emit
        self.synthesize = synthesize
        self.voice_id = VOICE_IDS[character]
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
            async with _speech_client() as client:
                while item := await self.pending.get():
                    number, text = item
                    if number > MAX_SYNTHESIS_CALLS or len(text) > 3000:
                        raise ValueError("음성 합성 한도 초과")
                    before = remaining
                    async with client.stream(
                        "POST",
                        f"{self.voice_id}/stream",
                        params={"output_format": f"pcm_{SAMPLE_RATE}"},
                        json={"text": text, "model_id": "eleven_v4"},
                    ) as response:
                        response.raise_for_status()
                        # 네트워크 청크는 16비트 샘플 중간에서도 끊길 수 있다.
                        async for data in response.aiter_bytes(chunk_size=CHUNK_BYTES):
                            if len(data) % 2:
                                raise ValueError("잘못된 PCM 음성 응답")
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
            # 다른 모델로 재시도하지 않고 텍스트 생성만 계속한다. 오류 본문은 노출하지 않는다.
            logger.warning("음성 합성 중단 (%s)", type(exc).__name__)
            self.emit("audio_error", sentence_id=number)
