"""실행 복원용 사건과 구독 중에만 필요한 음성 프레임을 구분한다."""

import asyncio
import json
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, model_validator

from app.contracts import AgentEvent
from app.interaction.web_search import SearchPreview

EventKind = Literal["agent", "search", "approval", "clarification"]
VoiceKind = Literal["sentence", "audio", "audio_end", "audio_error"]


def _validate_trace(data: dict) -> None:
    # SSE는 null인 필드를 생략한다. 기존 사용량 계약에서 필수인 미확인 값만 복원해 검사한다.
    usage = data.get("bedrock")
    if isinstance(usage, dict):
        unknown = {"input_tokens": None, "output_tokens": None, "estimated_cost_usd": None}
        usage = unknown | usage
        for field in ("models", "roles"):
            items = usage.get(field)
            if isinstance(items, list):
                usage[field] = [unknown | row if isinstance(row, dict) else row for row in items]
        data = {**data, "bedrock": usage}
    AgentEvent.model_validate(data)


class RunEvent(BaseModel, frozen=True, extra="forbid"):
    """한 실행 안에서만 쓰는 순번과 원 사건의 식별자. 둘 다 SSE 본문에는 넣지 않는다."""

    seq: int = Field(strict=True, gt=0)
    sse_id: int = Field(strict=True, gt=0)
    event_key: str
    kind: EventKind
    data: dict[str, JsonValue]

    @staticmethod
    def key(seq: int, kind: EventKind, data: dict) -> str:
        # 같은 검색의 진행 상태가 여러 번 바뀔 수 있다.
        if kind == "search":
            return f"search:{seq}"
        field = {"agent": "sequence", "approval": "approval_id", "clarification": "question_id"}
        if kind not in field or not isinstance(data, dict) or field[kind] not in data:
            raise ValueError("실행 이벤트 식별자가 없습니다.")
        return f"{kind}:{data[field[kind]]}"

    @classmethod
    def create(cls, seq: int, kind: EventKind, data: dict, *, sse_id: int | None = None) -> Self:
        return cls(
            seq=seq,
            sse_id=seq if sse_id is None else sse_id,
            event_key=cls.key(seq, kind, data),
            kind=kind,
            data=data,
        )

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        if self.event_key != self.key(self.seq, self.kind, self.data):
            raise ValueError("실행 이벤트 식별자가 일치하지 않습니다.")
        if self.kind == "agent":
            if type(self.data.get("sequence")) is not int:
                raise ValueError("추적 순번이 정수가 아닙니다.")
            _validate_trace(self.data)
        elif self.kind == "search":
            if self.data.keys() != {"run_id", "search"}:
                raise ValueError("검색 이벤트 형식이 다릅니다.")
            SearchPreview.model_validate(self.data["search"], extra="forbid")
        else:
            field = "approval_id" if self.kind == "approval" else "question_id"
            if self.data.keys() != {"run_id", field} or not isinstance(self.data[field], str):
                raise ValueError("대기 알림에는 실행과 대기 식별자만 허용합니다.")
            UUID(self.data[field])
        return self


@dataclass(frozen=True)
class LiveFrame:
    """음성·위치 요청·예약 제안 알림은 복원 때 본문을 재전송하지 않는다."""

    sse_id: int
    kind: VoiceKind | Literal["location_request", "approval", "clarification"]
    data: dict


def read_events(
    items: list,
    *,
    legacy_offset: int = 0,
    omitted_notice: bool = False,
    sse_ids: list[int] | None = None,
) -> list[RunEvent]:
    """구버전 SSE 문자열은 읽을 때만 변환한다. 체크포인트는 전체 이력의 일부일 수 있다."""
    if not isinstance(items, list) or type(legacy_offset) is not int or legacy_offset < 0:
        raise ValueError("실행 이벤트 저장 형식이 다릅니다.")
    events = []
    legacy = bool(items) and isinstance(items[0], str)
    if sse_ids is not None and (
        not legacy or not isinstance(sse_ids, list) or len(sse_ids) != len(items)
    ):
        raise ValueError("저장 사건과 전송 위치의 수가 다릅니다.")
    for index, item in enumerate(items, legacy_offset + 1):
        if isinstance(item, str) != legacy:
            raise ValueError("실행 이벤트 저장 형식이 섞여 있습니다.")
        if legacy:
            name, sep, body = item.partition("\n")
            kind = "agent"
            if sep:
                if name not in ("event: search", "event: approval", "event: clarification"):
                    raise ValueError("알 수 없는 실행 알림입니다.")
                kind = name.removeprefix("event: ")
            else:
                body = name
            if not body.startswith("data: "):
                raise ValueError("실행 이벤트 본문이 없습니다.")
            event = RunEvent.create(
                index - int(omitted_notice),
                kind,
                json.loads(body[6:]),
                sse_id=index if sse_ids is None else sse_ids[len(events)],
            )
        else:
            event = RunEvent.model_validate(item)
        events.append(event)
    return events


def storage_events(events: list[RunEvent]) -> dict:
    """이전 서버도 읽는 문자열을 유지한다. 음성 등으로 건너뛴 전송 위치만 보완한다."""
    data = {"events": [sse_frame(event) for event in events]}
    if any(event.seq != event.sse_id for event in events):
        data["sse_ids"] = [event.sse_id for event in events]
    return data


class RunChanges(asyncio.Event):
    """기존 SSE 신호와 별개로 각 화면에 변경 사실만 남긴다."""

    def __init__(self):
        super().__init__()
        self._listeners: set[asyncio.Event] = set()

    @contextmanager
    def watch(self) -> Iterator[asyncio.Event]:
        wake = asyncio.Event()
        self._listeners.add(wake)
        try:
            yield wake
        finally:
            self._listeners.discard(wake)

    def set(self) -> None:
        super().set()
        for wake in self._listeners:
            wake.set()


class EventHistory(Sequence[str]):
    """실행 순번과 음성을 포함한 SSE 위치를 따로 관리하고, 읽을 때만 SSE로 변환한다."""

    def __init__(self, run_id: UUID, task_id: UUID):
        self.run_id = str(run_id)
        self.task_id = str(task_id)
        self.saved: list[RunEvent] = []
        self.frames: list[RunEvent | LiveFrame] = []
        self._keys: set[str] = set()
        self.last_sse_id = 0
        self._agent_sequence = 0

    def __len__(self) -> int:
        return len(self.frames)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [sse_frame(event) for event in self.frames[index]]
        return sse_frame(self.frames[index])

    def next_event(self, kind: EventKind, **fields) -> RunEvent:
        data = {"run_id": self.run_id, **fields}
        return RunEvent.create(len(self.saved) + 1, kind, data, sse_id=self.last_sse_id + 1)

    def live(self, frame: LiveFrame) -> None:
        if frame.sse_id != self.last_sse_id + 1:
            raise ValueError("전송 위치가 이어지지 않습니다.")
        self.frames.append(frame)
        self.last_sse_id = frame.sse_id

    def after(self, sse_id: int) -> int:
        # 재기동한 실행에는 음성 원문이 없어 같은 SSE 번호가 배열의 다른 위치에 있다.
        return bisect_right(self.frames, sse_id, key=lambda frame: frame.sse_id)

    def validate_batch(
        self,
        events: list[RunEvent],
        *,
        last_sse_id: int | None = None,
        trace_sequence: int | None = None,
    ) -> tuple[list[RunEvent], int, int]:
        """이미 공개한 구간과 새 구간을 모두 대조한다. 확인이 끝날 때까지 이력을 바꾸지 않는다."""
        pending = []
        keys = set()
        last_id = self.last_sse_id
        sequence = self._agent_sequence
        for index, event in enumerate(events):
            if event.data.get("run_id") != self.run_id:
                raise ValueError("다른 실행의 이벤트입니다.")
            if event.kind == "agent" and event.data["task_id"] != self.task_id:
                raise ValueError("다른 업무의 추적입니다.")
            if event.seq != events[0].seq + index:
                raise ValueError("저장된 실행 이벤트의 순서가 다릅니다.")
            if event.seq <= len(self.saved):
                if self.saved[event.seq - 1] != event:
                    raise ValueError("같은 순번의 실행 이벤트가 다릅니다.")
                continue
            if event.seq != len(self.saved) + len(pending) + 1:
                raise ValueError("실행 이벤트 순번이 이어지지 않습니다.")
            if event.sse_id <= last_id:
                raise ValueError("전송 위치가 증가하지 않습니다.")
            last_id = event.sse_id
            if event.kind == "agent":
                if event.data["sequence"] <= sequence:
                    raise ValueError("추적 순번이 증가하지 않습니다.")
                sequence = event.data["sequence"]
            if event.event_key in self._keys or event.event_key in keys:
                raise ValueError("중복된 실행 이벤트입니다.")
            keys.add(event.event_key)
            pending.append(event)
        if last_sse_id is not None:
            if type(last_sse_id) is not int or last_sse_id < last_id:
                raise ValueError("마지막 전송 위치가 저장한 사건보다 앞섭니다.")
            last_id = last_sse_id
        # 구형 기록은 음성 직전까지 저장했으므로 집계가 마지막 추적보다 앞설 수 있다.
        if trace_sequence is not None and (
            type(trace_sequence) is not int or trace_sequence < sequence
        ):
            raise ValueError("추적 집계가 저장된 사건과 다릅니다.")
        return pending, last_id, sequence

    def extend(
        self,
        events: list[RunEvent],
        *,
        last_sse_id: int | None = None,
        trace_sequence: int | None = None,
    ) -> None:
        pending, last_id, sequence = self.validate_batch(
            events, last_sse_id=last_sse_id, trace_sequence=trace_sequence
        )
        self.saved.extend(pending)
        self.frames.extend(pending)
        self._keys.update(event.event_key for event in pending)
        self._agent_sequence = sequence
        self.last_sse_id = last_id


def sse_frame(event: RunEvent | LiveFrame) -> str:
    name = "" if event.kind == "agent" else f"event: {event.kind}\n"
    separators = None if name else (",", ":")
    data = json.dumps(event.data, ensure_ascii=False, separators=separators)
    return f"{name}data: {data}"
