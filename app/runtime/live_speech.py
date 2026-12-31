"""GPT-Live sideband의 세션 시각으로 자막과 원음을 맞춘 뒤에만 재생을 허용한다."""

import base64
import re
import struct
import unicodedata
from collections import deque
from dataclasses import dataclass, field

_BYTES_MS = 24 * 2  # 24 kHz, mono PCM16LE
_FRAME_MS = 20
_PAUSE_MS = 300
_EDGE_MS = 100  # Captions use approximate boundaries. Never play the uncovered edges.
_MAX_MS = 6_000
_WAIT = 1.5  # 마지막 말소리 이후 자막을 기다리는 최대 초
_MAX_AGE = _MAX_MS / 1000 + _WAIT
_AUDIO = "session.output_audio.delta"
_TEXT = "session.output_transcript.delta"

# 대화 시험에는 작업 결과가 없다. 상태 보고, 작업 동사, 과거형은 보수적으로 막는다.
# 자막의 언어·내용을 제한하는 휴리스틱이지 실제로 들리는 말의 의미를 증명하지는 않는다.
_ACTION = re.compile(
    "완료|완수|성공|실패|처리|결과|해결|정상|반영|확인|확정|승인|진행|접수|시작|종료|끝|중단|취소|"
    "재생|틀어|틀게|틀고|트는중|나오고|나와요|나옵니다|바꾸|바꿔|변경|전환|"
    "일시정지|멈추|멈춰|실행|작동|연결|열어|열려|닫아|닫혀|켜|꺼|누르|눌러|설정|등록|저장|"
    "삭제|추가|제거|수정|전송|발송|보내|보냄|전달|예약|결제|주문|구매|로그인|해제|"
    "된|돼|됨|되|됩|해둔|해놓|해놔|해드|마무리|요청대로|말씀하신대로|"
    "(?:음악|노래|곡|뮤직|플레이리스트).{0,20}(?:들리|들려|흐르|흘러|나오|나옵|바뀌)"
)
_ENDING = re.compile(r"[가-힣]+(?:요|죠|니다|니까|구나)|네|예|응|그래|안녕|좋아|반가워|고마워")


def _conversation(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text).strip()
    if not re.fullmatch(r"[가-힣0-9 ,.!?~\n]+", text):
        return False
    compact = re.sub(r"[^가-힣]", "", text)
    # 한글 종성 ㅆ(과거형). '있어요', '알겠어요'도 같은 받침을 쓴다.
    if _ACTION.search(compact) or any(
        (ord(ch) - ord("가")) % 28 == 20 and ch not in "있겠" for ch in compact
    ):
        return False
    sentences = re.split(r"[.!?~\n]+", text.rstrip(".!?~\n "))
    return all(_ENDING.fullmatch(re.sub(r"[ ,0-9]", "", part)) for part in sentences)


@dataclass
class _Segment:
    start: int
    first_at: float
    last_at: float
    pcm: bytearray = field(default_factory=bytearray)
    voiced: list[tuple[int, int]] = field(default_factory=list)

    @property
    def end(self) -> int:
        return self.voiced[-1][1]

    def add_voice(self, start: int, end: int, now: float) -> None:
        if self.voiced and self.end == start:
            start, _ = self.voiced.pop()
        self.voiced.append((start, end))
        self.last_at = now

    def covered(self, parts: list[tuple[int, int, str]], paused: bool) -> tuple[int, int] | None:
        # Only trim after observing trailing silence, never on network delay alone.
        first = last = None
        for a, b, text in parts:
            if any(ch.isalnum() for ch in text):
                if first is None:
                    first = a
                last = b
        if first is None or last is None:
            return None
        left = max(self.start, first)
        right = min(self.end, last)
        trim = _EDGE_MS if paused else 0
        if (
            left >= right
            or left - self.start > trim
            or self.end - right > trim
            or left >= self.voiced[0][1]
            or right <= self.voiced[-1][0]
        ):
            return None
        index = 0
        for start, end in self.voiced:
            start = max(start, left)
            while start < min(end, right):
                while index < len(parts) and parts[index][1] <= start:
                    index += 1
                if index == len(parts):
                    return None
                a, b, text = parts[index]
                # A short separator between words belongs to the same utterance.
                if a > start or (b - a > _EDGE_MS and not any(ch.isalnum() for ch in text)):
                    return None
                start = b
        return left, right


class SpeechGate:
    """세션마다 하나. now는 수신한 단조 시각(초), start_ms/end_ms는 세션 시각이다."""

    def __init__(self) -> None:
        self._queue: deque[_Segment] = deque()
        self._parts: dict[tuple[int, int], tuple[str, float]] = {}
        self._audio_end = 0
        self._retired = 0
        self._mute_until = 0

    def interrupt(self) -> None:
        """이미 받은 구간과 그 뒤에 끊기지 않고 이어지는 말소리를 버린다."""
        last = max((end for _, end in self._parts), default=0)
        if self._queue:
            last = max(last, self._queue[-1].end)
        if last:
            self._mute_until = max(self._mute_until, last + _PAUSE_MS)
        self._retired = max(self._audio_end, self._retired, last)
        self._queue.clear()
        self._parts.clear()

    def feed(self, event: dict, now: float) -> list[dict]:
        if self._parts and now - next(iter(self._parts.values()))[1] >= _MAX_AGE:
            self.interrupt()
            return [{"type": "blocked"}]
        kind = event.get("type")
        if kind in (_AUDIO, _TEXT):
            start, end, data = event.get("start_ms"), event.get("end_ms"), event.get("delta")
            try:
                if not (
                    type(start) is int
                    and type(end) is int
                    and 0 <= start <= end
                    and end - start <= _MAX_MS
                    and isinstance(data, str)
                    and data
                ):
                    raise ValueError
                if start == end and (kind != _TEXT or not re.fullmatch(r"[ ,.!?~\n]+", data)):
                    raise ValueError
                if end <= self._retired or (kind == _AUDIO and end <= self._audio_end):
                    return self._drain(now)
                if start < self._retired:
                    raise ValueError
                if kind == _AUDIO:
                    self._audio(start, end, data, now)
                elif start >= self._mute_until:
                    self._transcript(start, end, data, now)
            except ValueError:
                self.interrupt()
                return [{"type": "blocked"}]
        return self._drain(now)

    def _audio(self, start: int, end: int, data: str, now: float) -> None:
        size = (end - start) * _BYTES_MS
        if start < self._audio_end or len(data) != size * 4 // 3:
            raise ValueError
        pcm = memoryview(base64.b64decode(data, validate=True))
        if len(pcm) != size:
            raise ValueError
        for left in range(start, end, _FRAME_MS):
            right = min(left + _FRAME_MS, end)
            frame = pcm[(left - start) * _BYTES_MS : (right - start) * _BYTES_MS]
            voiced = any(abs(sample) >= 180 for (sample,) in struct.iter_unpack("<h", frame))
            previous = self._queue[-1] if self._queue else None
            if left < self._mute_until:
                if voiced:
                    self._mute_until = right + _PAUSE_MS
                self._retired = right
            elif previous and left - previous.end < _PAUSE_MS:
                if (
                    left != self._audio_end
                    or right - previous.start > _MAX_MS
                    or now - previous.last_at >= _WAIT
                ):
                    raise ValueError
                previous.pcm.extend(frame)
                if voiced:
                    previous.add_voice(left, right, now)
            elif voiced:
                if len(self._queue) >= 4:
                    raise ValueError
                segment = _Segment(left, now, now)
                segment.add_voice(left, right, now)
                segment.pcm.extend(frame)
                self._queue.append(segment)
            self._audio_end = right

    def _transcript(self, start: int, end: int, data: str, now: float) -> None:
        existing = self._parts.get((start, end))
        if existing and existing[0] == data:
            return
        if (
            len(data) > 256
            or len(self._parts) >= 128
            or any(start < right and end > left for left, right in self._parts)
        ):
            raise ValueError
        self._parts[start, end] = data, now

    def _drain(self, now: float) -> list[dict]:
        events = []
        while self._queue:
            segment = self._queue[0]
            if now - segment.first_at >= _MAX_AGE:
                self.interrupt()
                events.append({"type": "blocked"})
                break
            paused = self._audio_end - segment.end >= _PAUSE_MS
            if not paused and now - segment.last_at < _PAUSE_MS / 1000:
                break
            expired = now - segment.last_at >= _WAIT
            parts = []
            if not expired:
                parts = sorted(
                    (start, end, text)
                    for (start, end), (text, _) in self._parts.items()
                    if start < segment.end + _PAUSE_MS and end > segment.start - _PAUSE_MS
                )
            bounds = segment.covered(parts, paused)
            if not expired and (bounds is None or parts[-1][1] > self._audio_end):
                break
            text = "".join(part for _, _, part in parts)
            if (
                bounds is not None
                and segment.start - parts[0][0] < _PAUSE_MS
                and parts[-1][1] <= segment.end + _PAUSE_MS
                and _conversation(text)
            ):
                left, right = bounds
                original = memoryview(segment.pcm)[
                    (left - segment.start) * _BYTES_MS : (right - segment.start) * _BYTES_MS
                ]
                events.append(
                    {
                        "type": "speech",
                        "text": text,
                        "pcm": base64.b64encode(original).decode("ascii"),
                        "hold_ms": round((now - segment.first_at) * 1000),
                    }
                )
            else:
                events.append({"type": "blocked"})
            self._queue.popleft()
            self._retired = segment.end
            self._mute_until = segment.end + _PAUSE_MS
            self._parts = {
                key: value for key, value in self._parts.items() if key[0] >= self._mute_until
            }
        return events
