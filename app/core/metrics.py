"""실행 로그를 날짜·배포·단계별 수치로 합산한다. 실행·사용자 ID와 원문은 남기지 않는다."""

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, NamedTuple

from .budget import KST
from .key_usage import today
from .logging import observers

logger = logging.getLogger(__name__)
RETENTION_DAYS = 90
SAVE_SECONDS = 15
MAX_RUNS = 512
# 서버가 켜졌다는 표시다. 아무도 쓰지 않은 배포도 시간 순서에서 빠지지 않게 한다.
BOOT = "boot"
# 시간이 서버가 아니라 사람의 결정에 달린 단계다.
HUMAN = frozenset({"approval", "clarification"})
FAILS = frozenset({"failed", "interrupted", "throttled", "queue_timeout"})
# 일찍 끝난 실패나 취소를 빨라진 것으로 보지 않게 이 상태의 시간만 비교한다.
_COMPARED = frozenset({"completed", "approved", "rejected", "answered"})
ENDS = FAILS | _COMPARED | {"cancelled", "stopped", "deferred", "expired"}


class Step(NamedTuple):
    label: str
    area: str
    # 실패나 경고만 기록하는 단계다. 전체 횟수를 모르므로 실패율을 계산하지 않는다.
    failures_only: bool = False
    # 외부 서비스를 부르지 않는다. 나머지 단계는 제공자가 느리거나 실패해도 수치가 나빠진다.
    internal: bool = False


# 로그의 단계, 모델 역할, 도구 이름을 화면 이름과 담당 영역에 연결한다. 여기 없는 도구는 other로 합친다.
STEPS = {
    "task": Step("실행 전체", "Runtime"),
    "model": Step("다음 행동 판단", "Runtime"),
    "decision_7c": Step("채팅 조회 판단", "Runtime", internal=True),
    "checkpoint": Step("실행 상태 저장", "Runtime", failures_only=True),
    "cleanup": Step("끝난 실행 정리", "Runtime", failures_only=True),
    "activity": Step("내 활동 저장", "Runtime", failures_only=True),
    "settlement": Step("모델 비용 정산", "Runtime", failures_only=True),
    "budget": Step("모델 예산 경고", "Runtime", failures_only=True),
    "approval": Step("사용자 승인", "Interaction"),
    "clarification": Step("추가 질문", "Interaction"),
    "plan": Step("웹 탐색 다음 동작 정하기", "Interaction"),
    "action": Step("웹 탐색 동작", "Interaction"),
    "verify": Step("웹 탐색 동작 확인", "Interaction", internal=True),
    "speech": Step("음성 합성", "Interaction"),
    "phone_result_wait": Step("전화 결과 대기", "Interaction"),
    "device_response_wait": Step("기기 응답 대기", "Interaction"),
    "search_api_wait": Step("웹 검색 API 응답 대기", "Interaction"),
    "public_api_wait": Step("공공데이터 API 응답 대기", "Integration"),
    "calendar_api_wait": Step("캘린더 API 응답 대기", "Integration"),
    "slot_reacquire_wait": Step("실행 슬롯 재확보 대기", "Runtime", internal=True),
    "phone_dial": Step("전화 발신 요청", "Interaction"),
    "memory": Step("기억 처리", "Memory", failures_only=True),
    "memory_load": Step("기억 불러오기", "Memory", internal=True),
    "memory_write": Step("기억 저장·삭제", "Memory", internal=True),
    "public_select": Step("공공데이터 후보 찾기", "Integration"),
    "collect": Step("새 소식 수집", "Integration"),
    "scheduler": Step("정기 확인 한 회차", "Proactivity"),
    "mail_classify": Step("메일 분류", "Proactivity"),
    "mail_group": Step("메일 묶기", "Proactivity"),
    "mail_compare": Step("바뀐 메일 비교", "Proactivity"),
    "check_time": Step("다가온 기한 확인", "Proactivity", internal=True),
    "tool.get_schedule": Step("일정 조회", "Integration", internal=True),
    "tool.update_calendar_event": Step("일정 변경", "Integration"),
    "tool.public_data": Step("공공데이터 조회", "Integration"),
    "tool.web_search": Step("웹 검색", "Interaction"),
    "tool.find_nearby_places": Step("주변 장소 찾기", "Interaction"),
    "tool.show_on_map": Step("지도에 보여 주기", "Interaction"),
    "tool.show_current_location": Step("현재 위치 보여 주기", "Interaction"),
    "tool.browser_use": Step("웹 탐색", "Interaction"),
    "tool.make_phone_call": Step("전화 걸기", "Interaction"),
    "tool.inspect_booking": Step("예약 대상 확인", "Runtime"),
    "tool.check_availability": Step("예약 후보 시간 확인", "Runtime"),
    # 모델이 제안할 때가 아니라 사용자가 승인한 전화를 실제로 걸 때 남는다.
    "tool.propose_booking": Step("예약 문의 전화", "Runtime"),
    "tool.propose_alternative": Step("다른 시간으로 예약 문의 전화", "Runtime"),
    "tool.update_booking_calendar": Step("확정한 예약을 일정에 반영", "Runtime"),
    "tool.visit_history": Step("결제처 조회", "Runtime", internal=True),
    "tool.venue_availability": Step("매장 좌석 확인", "Runtime", internal=True),
    "tool.venue_reservations": Step("매장 장부 조회", "Runtime", internal=True),
    "tool.reserve_venue": Step("시연 매장 예약", "Runtime", internal=True),
    "tool.prepare_venue_calendar": Step("캘린더 미리보기", "Runtime", internal=True),
    "tool.save_venue_schedule": Step("Iris 일정 저장", "Runtime", internal=True),
    "tool.remember_preference": Step("선호 기억", "Runtime"),
    "tool.change_setting": Step("설정 변경", "Runtime"),
    "tool.find_files": Step("파일 찾기", "Runtime", internal=True),
    "tool.open_file": Step("파일 열기", "Runtime", internal=True),
    "tool.delete_files": Step("파일 삭제", "Runtime"),
    "tool.other": Step("그 밖의 도구", "Runtime"),
    "llm.agent": Step("대화 판단 모델", "Runtime"),
    "llm.chat": Step("일반 대화 모델", "Runtime"),
    "llm.tool_select": Step("도구 선택 모델", "Runtime"),
    "llm.chat_reply": Step("채팅 답변 뜻 판단 모델", "Runtime"),
    "llm.mobile_route": Step("기기 작업 구분 모델", "Interaction"),
    "llm.mobile_plan": Step("기기 동작 판단 모델", "Interaction"),
    "llm.mobile_use": Step("기기 화면 조작 모델", "Interaction"),
    "llm.shopping": Step("상품 비교 모델", "Interaction"),
    "llm.answer": Step("조회 뒤 답변 모델", "Runtime"),
    "llm.reason": Step("심층 추론 모델", "Runtime"),
    "llm.synthesize": Step("여러 결과 종합 모델", "Runtime"),
    "llm.phone_draft": Step("전화 초안 모델", "Interaction"),
    "llm.browser_plan": Step("웹 탐색 판단 모델", "Interaction"),
    "llm.memory_select": Step("쓸 기억 고르기 모델", "Memory"),
    "llm.memory_extract": Step("기억 추출 모델", "Memory"),
    "llm.memory_judge": Step("직접 쓴 기억 분류 모델", "Memory"),
    "llm.notice_read": Step("알림 읽기 모델", "Integration"),
    "llm.notice_judge": Step("알림과 일정 비교 모델", "Proactivity"),
    "llm.notice_match": Step("이어지는 알림 찾기 모델", "Proactivity"),
    "llm.propose": Step("기억으로 제안하기 모델", "Proactivity"),
    "llm.mail_classify": Step("메일 분류 모델", "Proactivity"),
    "llm.mail_group": Step("메일 묶기 모델", "Proactivity"),
    "llm.mail_compare": Step("바뀐 메일 비교 모델", "Proactivity"),
    "llm.mail_summary": Step("메일 요약 모델", "Proactivity"),
}


# 여러 기능이 한 모델 역할을 함께 쓰면 요청한 응답 형식으로 나눈다. 여기 없으면 역할 하나로 합친다.
ANSWERS = {
    ("tool_select", "ReplyIntent"): "llm.chat_reply",
    ("tool_select", "RouteChoice"): "llm.mobile_route",
    ("mobile_plan", "Choice"): "llm.mobile_use",
    ("mobile_plan", "VisualChoice"): "llm.mobile_use",
    ("mobile_plan", "ShoppingAction"): "llm.shopping",
    ("memory_extract", "Judgement"): "llm.memory_judge",
    ("notice_read", "Reading"): "llm.notice_judge",
    ("notice_read", "Match"): "llm.notice_match",
}


class Cell(NamedTuple):
    """한 번 켜진 서버가 하루 동안 한 단계에서 합산한 수치."""

    day: str
    boot: str
    release: str
    step: str
    data: dict[str, int]


def bucket(value: float) -> int:
    """2배마다 여덟 칸으로 나눈다. 가운데 값으로 되돌릴 때의 오차는 4.5% 이하다."""
    return math.floor(8 * math.log2(max(value, 0.01)))


def midpoint(index: int) -> float:
    return 2 ** ((index + 0.5) / 8)


_CREATE = (
    "CREATE TABLE IF NOT EXISTS metric_cells (day TEXT, boot TEXT, step TEXT, release TEXT, "
    "data TEXT, PRIMARY KEY (day, boot, step)) WITHOUT ROWID"
)
# 더하지 않고 누적값으로 덮어쓴다. 커밋 여부를 모르는 실패 뒤에 다시 저장해도 두 번 세지 않는다.
_UPSERT = (
    "INSERT INTO metric_cells (day, boot, step, release, data) VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT (day, boot, step) DO UPDATE SET data = excluded.data"
)
type _Span = tuple[int, int]  # 시작과 끝, 마이크로초


@dataclass(slots=True)
class _Call:
    at: int
    human: bool
    spans: list[_Span] = field(default_factory=list)  # 하위 호출이 차지한 구간


@dataclass(slots=True)
class _Run:
    root: _Call | None = None
    open: dict[str | None, _Call] = field(default_factory=dict)
    waits: list[_Span] = field(default_factory=list)  # 사람을 기다린 구간
    calls: Counter[str] = field(default_factory=Counter)


def _covered(spans: list[_Span], start: int, end: int) -> int:
    """겹친 구간은 한 번만 세고 start와 end 밖은 버린다."""
    total = 0
    for low, high in sorted(spans):
        low, high = max(low, start), min(high, end)
        if high > low:
            total += high - low
            start = high
    return total


def _step(record: dict[str, Any], name: str | None) -> str:
    stage = record["stage"]
    if stage == "llm":
        return ANSWERS.get((record["role"], name), f"llm.{record['role']}")
    if stage != "tool":
        return stage
    # 저장된 로그를 다시 넣을 때는 로그에 남은 이름을 쓴다.
    name = name or record.get("tool_name", "other")
    # 공공 API의 상세 이름은 사용자의 관심사를 드러낼 수 있다.
    step = "tool.public_data" if name.startswith("kr_") else f"tool.{name}"
    return step if step in STEPS else "tool.other"


class MetricsLedger:
    """지금 켜진 서버의 누적값을 메모리에 두고, 경로가 있으면 바뀐 칸만 파일에 덮어쓴다."""

    def __init__(self):
        release = os.getenv("HEARTS_RELEASE", "")
        known = re.fullmatch(r"pr-[1-9][0-9]{0,6}|sha-[0-9a-f]{12}", release)
        self.release = release if known else "unknown"
        started = datetime.now(UTC)
        self.boot = started.isoformat(timespec="milliseconds")
        self._boot_day = started.astimezone(KST).date().isoformat()
        budget = Path(os.getenv("HEARTS_LLM_BUDGET_PATH", ""))
        self.path = budget.with_name(budget.name + ".metrics") if budget.is_absolute() else None
        # 파일을 쓰는 동안에도 이벤트를 받도록 저장 순서와 메모리를 따로 잠근다.
        self._saving = Lock()
        self._lock = Lock()
        self._cells: defaultdict[tuple[str, str], defaultdict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )
        self._changed: set[tuple[str, str]] = set()
        self._runs: dict[str, _Run] = {}
        self._saved: bool | None = None  # 아직 저장하지 않았으면 None
        self._cleaned: date | None = None

    @property
    def persistent(self) -> bool:
        return self._saved is True

    def _cell(self, day: str, step: str) -> defaultdict[str, int]:
        key = (day, step)
        self._changed.add(key)
        return self._cells[key]

    def observe(self, record: dict[str, Any], name: str | None = None) -> None:
        """시각은 로그에서만 읽는다. 같은 로그와 이름을 다시 넣으면 같은 수치가 나온다."""
        at = datetime.fromisoformat(record["at"])
        day = at.astimezone(KST).date().isoformat()
        step, status = _step(record, name), record["status"]
        with self._lock:
            data = self._cell(day, step)
            data[f"s.{status}"] += 1
            if code := record.get("error_code"):
                data[f"e.{code}"] += 1
            if status == "completed" and (outcome := record.get("tool_outcome")):
                data[f"o.{outcome}"] += 1
            if record["stage"] == "llm":
                self._count_request(data, record)
            self._follow(record, day, step, round(at.timestamp() * 1_000_000))

    @staticmethod
    def _count_request(data: defaultdict[str, int], record: dict[str, Any]) -> None:
        data["wait_us"] += round(record.get("wait_ms", 0) * 1000)
        data["sdk_us"] += round(record.get("sdk_ms", 0) * 1000)
        if not record["attempt"]:
            data["held"] += 1
            return
        data["sent"] += 1
        data["retries"] += record["attempt"] > 1
        data[f"m.{record['model_id']}"] += 1
        tokens = record.get("input_tokens")
        if tokens is None:
            data["no_usage"] += 1
        else:
            data["input"] += tokens
            data["output"] += record["output_tokens"]
            # 이전 기록에 남은 0토큰 항목은 입력 크기 분포에서 제외한다.
            if tokens:
                data[f"h.input.{bucket(tokens)}"] += 1
        if (cost := record.get("cost_nano_usd")) is None:
            data["no_cost"] += 1
        else:
            data["cost_nano"] += cost

    def _follow(self, record: dict[str, Any], day: str, step: str, at: int) -> None:
        """열린 호출을 실행별로 기억한다. 가장 오래 쓰지 않은 실행부터 잊는다."""
        run_id, call_id, status = record["run_id"], record.get("call_id"), record["status"]
        # 호출 ID 없이 남는 실패를 ID가 없는 실행의 끝으로 보지 않는다.
        named = call_id is not None or step == "task"
        run = self._runs.pop(run_id, None)
        if status == ("waiting" if step in HUMAN else "started"):
            if named:
                run = run or _Run()
                run.open[call_id] = call = _Call(at, step in HUMAN)
                if step == "task" and run.root is None:
                    run.root = call
        elif status in ENDS:
            root = run.root if run else None
            call = run.open.pop(call_id, None) if run and named else None
            if run and record.get("attempt") != 0:
                run.calls[step] += 1
            self._measure(record, day, step, at, run, call)
            if step == "task" and call is root:
                return
        if run and run.open:
            self._runs[run_id] = run
            if len(self._runs) > MAX_RUNS:
                del self._runs[next(iter(self._runs))]

    def _measure(
        self,
        record: dict[str, Any],
        day: str,
        step: str,
        at: int,
        run: _Run | None,
        call: _Call | None,
    ) -> None:
        # 같은 잠금 안에서 observe가 이미 이 칸을 저장 대상으로 등록했다.
        data, duration = self._cells[day, step], record.get("duration_ms")
        if call is None and record["stage"] != "llm":
            # 저장 실패처럼 호출이 아닌 이벤트는 처음부터 잴 시간이 없다.
            if record.get("call_id") or duration is not None:
                data["untimed"] += 1
            return
        if duration is not None:
            start = at - round(duration * 1000)
        else:
            assert call is not None  # 승인과 추가 질문만 시간을 남기지 않는다.
            # 서버 시계를 뒤로 맞추면 끝이 시작보다 앞설 수 있다.
            start = min(call.at, at)
        wall = at - start
        if run and call and call is run.root:
            # 승인을 기다리다 취소하면 기다리던 호출은 닫히지 않는다.
            for left in run.open.values():
                call.spans.append((left.at, at))
                if left.human:
                    run.waits.append((left.at, at))
            call.spans += run.waits
            wall -= _covered(run.waits, start, at)
            for name, count in run.calls.items():
                if name != "task" and not STEPS[name].failures_only:
                    self._cell(day, name)[f"h.calls.{min(count, 99)}"] += 1
        elif run:
            # 승인한 도구의 상위는 이미 끝난 승인이다. 이때는 실행 전체의 하위로 본다.
            if parent := run.open.get(record.get("parent_call_id"), run.root):
                parent.spans.append((start, at))
            if step in HUMAN:
                run.waits.append((start, at))
        compared = record["status"] in _COMPARED and record.get("attempt") != 0
        data["wall_us"] += wall
        if compared:
            data[f"h.wall.{bucket(wall / 1000)}"] += 1
        if step in HUMAN:
            return
        own = at - start - (_covered(call.spans, start, at) if call else 0)
        data["self_us"] += own
        if compared:
            data[f"h.self.{bucket(own / 1000)}"] += 1

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        assert self.path is not None
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute(_CREATE)
            yield db

    def cells(self, start: date) -> list[Cell]:
        """저장된 칸과 지금 켜진 서버의 칸. 파일을 읽지 못하면 일부만 돌려주지 않고 실패한다."""
        first = start.isoformat()
        # 파일을 읽는 사이에 저장을 마친 칸이 메모리에서 빠져도 놓치지 않게 먼저 복사한다.
        with self._lock:
            recent = [
                Cell(day, self.boot, self.release, step, dict(data))
                for (day, step), data in self._cells.items()
                if day >= first
            ]
        cells = []
        if self.path is not None:
            query = "SELECT day, boot, release, step, data FROM metric_cells WHERE day >= ?"
            with self._open() as db:
                cells = [
                    Cell(day, boot, release, step, json.loads(data))
                    for day, boot, release, step, data in db.execute(query, (first,))
                ]
        latest = {(cell.day, cell.boot, cell.step): cell for cell in (*cells, *recent)}
        return [latest[key] for key in sorted(latest)]

    def flush(self) -> None:
        with self._saving:
            now = today()
            cutoff = (now - timedelta(days=RETENTION_DAYS - 1)).isoformat()
            with self._lock:
                if self.path is None:
                    self._changed.clear()
                # 뺀 칸에 이벤트가 더 오면 저장한 값을 작은 값으로 덮어쓴다. 자정 직전의 이벤트가
                # 늦게 올 수 있어 어제 칸까지 남긴다.
                oldest = cutoff if self.path is None else (now - timedelta(days=1)).isoformat()
                for key in [k for k in self._cells if k[0] < oldest and k not in self._changed]:
                    del self._cells[key]
                changed = {key: self._cells[key].copy() for key in self._changed}
                self._changed.clear()
            if self.path is None or (not changed and self._cleaned == now):
                return
            rows = [
                (
                    day,
                    self.boot,
                    step,
                    self.release,
                    json.dumps(data, sort_keys=True, separators=(",", ":")),
                )
                for (day, step), data in changed.items()
            ]
            try:
                with self._open() as db:
                    db.executemany(_UPSERT, rows)
                    if self._cleaned != now:
                        db.execute("DELETE FROM metric_cells WHERE day < ?", (cutoff,))
            except (OSError, sqlite3.Error) as exc:
                with self._lock:
                    self._changed.update(changed)
                if self._saved is not False:
                    logger.warning("기능별 수치 저장 실패 (%s)", type(exc).__name__)
                self._saved = False
            else:
                self._saved, self._cleaned = True, now

    def close(self) -> None:
        """연결은 저장할 때만 연다. 진행 중인 저장을 기다린 뒤 마지막 값을 남긴다."""
        self.flush()

    @asynccontextmanager
    async def collecting(self) -> AsyncGenerator[None]:
        """서버가 켜져 있는 동안 관측한다. 켜진 직후에도 저장해 곧바로 꺼진 배포를 남긴다."""

        async def save() -> None:
            while True:
                await asyncio.to_thread(self.flush)
                await asyncio.sleep(SAVE_SECONDS)

        with self._lock:
            self._cell(self._boot_day, BOOT)["s.started"] = 1
        observers.append(self.observe)
        saving = asyncio.create_task(save())
        try:
            yield
        finally:
            observers.remove(self.observe)
            saving.cancel()
            await asyncio.gather(saving, return_exceptions=True)
            await asyncio.to_thread(self.close)
