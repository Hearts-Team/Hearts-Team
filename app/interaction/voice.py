"""첫 문장은 즉시, 이후 짧은 문장은 묶어서 선택한 캐릭터의 Eleven v4 음성을 합성한다."""

import asyncio
import base64
import logging
import os
import re
from collections.abc import Callable
from typing import Literal

import httpx

from app.core.http import direct_transport
from app.core.run_access import AccessRevoked, AccessUnavailable, require_access
from app.core.usage import log_phase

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
MAX_GROUP_SENTENCES = 3
MAX_GROUP_CHARS = 100
GROUP_WAIT_SECONDS = 0.35
# 문장 부호 묶음은 첫 글자에서만 검사한다. 거기서 실패하면 묶음 중간에서도 항상 실패한다.
BOUNDARY = re.compile(r"""[\r\n]+|(?<![.!?。！？…])[.!?。！？…]+["'”’」』)]*(?=\s|$|[가-힣])""")


def _speech_client() -> httpx.AsyncClient:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ElevenLabs API 키가 설정되지 않았습니다.")
    return httpx.AsyncClient(
        base_url="https://api.elevenlabs.io/v1/text-to-speech/",
        headers={"xi-api-key": key},
        timeout=httpx.Timeout(20, connect=3),
        transport=direct_transport(),
        trust_env=False,
    )


class VoiceOutput:
    def __init__(self, emit: Callable, *, synthesize: bool, character: VoiceCharacter = "woman"):
        self.emit = emit
        self.synthesize = synthesize
        self.voice_id = VOICE_IDS[character]
        self._parts: list[str] = []
        self._only_marker = False  # _parts가 목록 번호와 공백뿐인지 여부
        self.number = 0
        self.group: list[str] = []
        self.timer: asyncio.TimerHandle | None = None
        self.pending: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        self.worker: asyncio.Task | None = None

    def feed(self, delta: str) -> None:
        if not delta:
            return
        # 이전 청크에서 경계 판단을 미룬 숫자 뒤의 점만 다시 검사한다.
        if self._parts and self._parts[-1] == ".":
            delta = self._parts.pop() + delta
        start = 0
        for match in BOUNDARY.finditer(delta):
            if match.end() == len(delta) and match.group() == ".":
                if start < match.start():
                    self._append(delta[start : match.start()])
                if self._parts and self._parts[-1][-1].isdigit():
                    # 3.과 14가 다른 청크에 들어온 경우 소수점에서 자르지 않는다.
                    self._append(".")
                    return
                start = match.start()
            self._append(delta[start : match.end()])
            start = match.end()
            # 목록 번호 뒤에 공백만 이어지면 앞부분을 다시 합치지 않는다.
            if self._only_marker:
                continue
            text = self._take_text()
            # 목록 번호는 다음 항목과 함께 읽는다.
            if re.fullmatch(r"\d{1,3}\.", text.strip()):
                self._parts.append(text)
                self._only_marker = True
                continue
            self._sentence(text)
        if start < len(delta):
            self._append(delta[start:])

    def _append(self, part: str) -> None:
        self._parts.append(part)
        self._only_marker = self._only_marker and part.isspace()

    def _take_text(self) -> str:
        text = "".join(self._parts)
        self._parts.clear()
        self._only_marker = False
        return text

    def discard_incomplete(self, text: str) -> str:
        """길이 제한으로 끝났을 때 발화가 확정된 원문만 남긴다."""
        tail = self._take_text()
        if not self.number or not text.endswith(tail):
            return ""
        return text.removesuffix(tail).rstrip()

    def _sentence(self, text: str) -> None:
        text = text.strip()
        if not text or BOUNDARY.fullmatch(text):
            return
        if not self.synthesize or self.number == 0:
            self._dispatch(text)
            return

        size = len(text) + sum(len(part) + 1 for part in self.group)
        if self.group and size > MAX_GROUP_CHARS:
            self._flush_group()
            size = len(text)
        self.group.append(text)
        if len(self.group) >= MAX_GROUP_SENTENCES or size >= MAX_GROUP_CHARS:
            self._flush_group()
        elif self.timer is None:
            # 모델이 느려도 묶음의 첫 문장부터 기다린 시간에 상한을 둔다.
            self.timer = asyncio.get_running_loop().call_later(
                GROUP_WAIT_SECONDS, self._flush_group
            )

    def _flush_group(self) -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.group:
            self._dispatch(" ".join(self.group))
            self.group.clear()

    def _dispatch(self, text: str) -> None:
        self.number += 1
        self.emit("sentence", sentence_id=self.number, text=text)
        if self.synthesize:
            if self.worker is None:
                self.worker = asyncio.create_task(self._synthesize())
            if not self.worker.done():
                self.pending.put_nowait((self.number, text))

    async def finish(self) -> None:
        self._sentence(self._take_text())
        self._flush_group()
        if self.worker:
            self.pending.put_nowait(None)
            await self.worker

    async def cancel(self) -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.group.clear()
        if self.worker:
            if not self.worker.done():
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
                    with log_phase("speech"):
                        await require_access()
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
        except (AccessRevoked, AccessUnavailable):
            raise
        except Exception as exc:
            # 다른 모델로 재시도하지 않고 텍스트 생성만 계속한다. 오류 본문은 노출하지 않는다.
            if isinstance(exc, httpx.HTTPStatusError):
                logger.warning("음성 합성 중단 (HTTP %d)", exc.response.status_code)
            else:
                logger.warning("음성 합성 중단 (%s)", type(exc).__name__)
            self.emit("audio_error", sentence_id=number)
