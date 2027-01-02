"""The server owns the sideband. Audio and playback stay between the phone and Live."""

import asyncio
import time
from contextlib import aclosing
from uuid import UUID

import anyio
from openai import AsyncOpenAI

from app.core.usage import UsageTracker
from app.memory.match import (
    END_QUESTION,
    WRAP_UP,
    asks_to_end,
    blocked,
    closing_turn,
    compose,
    focus,
    opening,
    script,
)
from app.memory.match_store import Match, MatchStore

from .live_voice import Conversation, Voice, _line, _receive


def initial_input(state: Match) -> list[dict]:
    # Give Live the first turn before the media clock starts. Keep user quotes out
    # of developer instructions, including on a reconnect after a text conversation.
    history = [
        {"role": "user", "content": [{"type": "input_text", "text": fact.quote}]}
        for fact in state.draft.facts[-8:]
    ]
    greeting = opening(state.agent, state.language)
    if asks_to_end(state.assistant):
        prompt = f"Repeat only this question, then listen: {END_QUESTION[state.language]}"
    elif state.remaining(time.time()) <= WRAP_UP:
        prompt = focus(0)
    elif history or (state.assistant and state.assistant != greeting):
        prompt = (
            "Speak now in English. Resume the conversation without introducing yourself. "
            "Ask one short follow-up about an unanswered topic, then pause and listen."
            if state.language == "en"
            else "지금 바로 한국어로 대화를 이어 가세요. 인사를 반복하지 말고 아직 답하지 않은 "
            "주제 하나만 짧게 물은 뒤 멈추고 들어 주세요."
        )
    elif state.language == "en":
        prompt = f"Greet the caller now in English. Say “{greeting}” Then pause and listen."
    else:
        prompt = f"지금 먼저 한국어로 “{greeting}”라고 인사한 뒤 멈추고 답을 들어 주세요."
    history.append({"role": "developer", "content": [{"type": "input_text", "text": prompt}]})
    return history


class Interview:
    def __init__(self, store: MatchStore, state: Match, context: UsageTracker):
        self.store = store
        self.state = state
        self.context = context
        self.question = state.assistant
        self.answer = ""
        self.speaker = ""
        self.finishing = False
        self.confirming = asks_to_end(self.question)
        self.turns: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=12)

    async def update(self, *, finishing=False):
        async with self.store.locked() as (conn, current):
            if (
                current is None
                or current.id != self.state.id
                or current.status != "talking"
                or current.connection != self.state.connection
            ):
                raise ValueError("session replaced")
            current.draft = self.state.draft
            if self.question and not blocked(self.question):
                current.assistant = self.question
            current.lease = time.time() + 35
            if finishing:
                current.finish()
            await self.store.save(conn, current)
            return current

    async def disconnect(self, connection: UUID):
        async with self.store.locked() as (conn, current):
            if current and current.id == self.state.id and current.connection == connection:
                current.connection = None
                current.lease = 0
                await self.store.save(conn, current)

    def flush(self):
        if self.answer.strip():
            intent = closing_turn(self.question, self.answer)
            self.confirming = intent == "confirm"
            if intent == "finish":
                self.finishing = True
            elif intent == "continue":
                self.turns.put_nowait((self.question, self.answer.strip()))
            self.answer = ""

    def caption(self, speaker: str, delta: str):
        if speaker == "user":
            self.answer = (self.answer + delta)[-2000:]
        else:
            self.flush()
            if self.finishing:
                return
            if self.speaker != "assistant":
                self.question = ""
            self.question = (self.question + delta)[-400:]
        self.speaker = speaker

    async def prepare(self):
        # A slow extraction must not block the conversation, the clock or keepalives.
        failed = False
        while True:
            question, answer = await self.turns.get()
            try:
                if blocked(answer) or blocked(question):
                    continue
                try:
                    draft, _ = await compose(
                        self.context,
                        self.state.agent,
                        self.state.language,
                        self.state.remaining(time.time()),
                        self.state.draft,
                        question,
                        answer,
                        text=False,
                    )
                except Exception:
                    # One failure skips its answer. Do not keep a call that can remember nothing.
                    if failed:
                        raise
                    failed = True
                    continue
                failed = False
                self.state.draft = draft
                await self.update()
            finally:
                self.turns.task_done()

    async def drain(self, worker):
        self.flush()
        joined = asyncio.create_task(self.turns.join())
        try:
            await asyncio.wait({joined, worker}, return_when=asyncio.FIRST_COMPLETED)
            if worker.done():
                worker.result()
        finally:
            joined.cancel()
            await asyncio.gather(joined, return_exceptions=True)

    async def listen(self, socket, worker):
        state = self.state
        started = False
        warned = state.remaining(time.time()) <= WRAP_UP
        last = ping = time.monotonic()
        startup = last + 18
        previous = None
        topic = focus(state.remaining(time.time()))
        while True:
            if worker.done():
                worker.result()
            event = await _receive(socket, 0.2)
            now = time.monotonic()
            left = state.remaining(time.time())
            kind = event.get("type")
            if kind in {"session.closed", "error"} or (not started and now > startup):
                raise ValueError("media connection lost")
            if left == 0:
                break
            if now >= ping:
                await self.update()
                yield _line(type="ping")
                ping = now + 5
            if left != previous and (previous is None or left % 5 == 0):
                previous = left
                yield _line(type="clock", seconds_left=left)
            if kind == "session.started" and not started:
                started = True
                yield _line(type="ready")
            if not started:
                continue
            if kind == "session.delegation.created":
                await socket.session.commentary.append(
                    delegation_id=event["delegation"]["id"],
                    content="지금은 첫 대화 중이라 어떤 외부 작업도 실행하지 않았어요.",
                )
            delta = event.get("delta")
            if (
                isinstance(delta, str)
                and delta
                and kind in {"session.input_transcript.delta", "session.output_transcript.delta"}
            ):
                speaker = "user" if kind == "session.input_transcript.delta" else "assistant"
                self.caption(speaker, delta)
                if self.finishing:
                    break
                last = now
                yield _line(type=speaker, text=delta)
            if self.answer and now - last > 1.8:
                self.flush()
                if self.finishing:
                    break
                if self.confirming:
                    # Live normally asks directly. Prompt it only if no reply has started.
                    await socket.session.commentary.append(
                        delegation_id=None, content=END_QUESTION[state.language]
                    )
            if self.confirming or asks_to_end(self.question):
                continue
            if left > WRAP_UP and focus(left) != topic:
                topic = focus(left)
                await socket.session.instructions.append(
                    delegation_id=None, content=topic + " 앞서 답한 내용은 건너뛰세요."
                )
            if left <= WRAP_UP and not warned and not self.answer:
                warned = True
                await socket.session.instructions.append(
                    delegation_id=None,
                    content=focus(left),
                )
                await socket.session.commentary.append(
                    delegation_id=None,
                    content="Before we wrap up, what would you like to ask me?"
                    if state.language == "en"
                    else "마치기 전에 저한테 궁금한 게 있나요?",
                )
                last = now
            elif now - last > 32 and not warned:
                await socket.session.instructions.append(
                    delegation_id=None,
                    content="생각할 시간을 주세요. 답하기 어렵다면 건너뛰고 다른 쉬운 질문 하나를 제안하세요.",
                )
                last = now

    async def run(self, sdp: str, key: str, *, voice: Voice):
        state = self.state
        connection = state.connection
        worker = asyncio.create_task(self.prepare())
        try:
            async with AsyncOpenAI(
                api_key=key, base_url="https://api.openai.com/v1", max_retries=0, timeout=12
            ) as client:
                result = await client.live.create(
                    session=dict(
                        model="gpt-live-1.2",
                        store=False,
                        input=initial_input(state),
                        instructions=script(
                            state.agent, state.language, state.remaining(time.time())
                        ),
                        audio={"output": {"voice": voice}},
                        delegation={"type": "client"},
                        client={
                            "data_channel": {
                                "allowed_client_events": [],
                                "allowed_server_events": [],
                            }
                        },
                    ),
                    transport={"type": "webrtc", "sdp": sdp},
                )
                async with client.live.sideband.connect(
                    session_id=result.session.id,
                    max_retries=0,
                    websocket_connection_options={
                        "open_timeout": 5,
                        "close_timeout": 1,
                        "max_size": 1048576,
                    },
                ) as socket:
                    try:
                        yield _line(type="answer", sdp=result.transport.sdp)
                        async with aclosing(self.listen(socket, worker)) as lines:
                            async for line in lines:
                                yield line
                        # Let the phone keep listening for the verdict after media disconnects.
                        yield _line(type="clock", seconds_left=0)
                    finally:
                        with anyio.move_on_after(3, shield=True):
                            await Conversation(0)._close(socket)
            async with asyncio.timeout(24):
                await self.drain(worker)
            current = await self.update(finishing=True)
            yield _line(
                type="verdict", together=current.status == "decide", name=current.draft.name
            )
            yield _line(type="end", reason="complete")
        except Exception:
            # Provider exceptions can contain transcripts and SDP. Never forward or log them.
            yield _line(type="end", reason="error")
        finally:
            # Preserve a final utterance on a short network loss. A decision to discard or
            # replacement of this connection must also prevent a late worker writing its draft.
            try:
                with anyio.move_on_after(8, shield=True):
                    if not worker.done() and (
                        self.answer or not self.turns.empty() or self.speaker
                    ):
                        async with self.store.locked() as (_, latest):
                            live = (
                                latest
                                and latest.status == "talking"
                                and latest.connection == connection
                            )
                        if live:
                            await self.drain(worker)
            except Exception:
                # The last partial caption cannot be saved if its connection is no longer valid.
                pass
            finally:
                with anyio.move_on_after(4, shield=True):
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                    await self.disconnect(connection)
