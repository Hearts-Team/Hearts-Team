"""묶음의 사건을 도착 순서대로 재생하고, 지정한 곳에서 작업자를 새 프로세스로 바꾼다.

이 프로세스는 공개 입력만 읽는다. 정답 검증은 별도 프로세스가 먼저 끝낸다.
"""

import atexit
import json
import os
import socket
import subprocess
import sys
import threading
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID, uuid4

import psycopg

from app.contracts import Scope, Task, TaskSource
from app.memory.extraction import EXTRACT_PROMPT
from app.memory.retrieval import SELECT_PROMPT
from app.runtime.graph import MEMORY_RULES, READ_PROMPTS
from tools.memory_lab import db
from tools.memory_lab.adapters import FACTORIES, PRODUCT_VARIANT, Access, Refused
from tools.memory_lab.schema import (
    EVENTS,
    QUERIES,
    EventRow,
    QueryRow,
    TraceRow,
    file_hash,
    iter_rows,
    read_manifest,
)
from tools.memory_lab.worker import POSTGRES, PROBE, digest, identify, read_rows

WORKER = (sys.executable, "-m", "tools.memory_lab.worker")
_DEFAULT_WORKER = WORKER
_PATCH = ""
REPLY_SECONDS = 120


class ReplayError(RuntimeError):
    """재생을 믿을 수 없게 만드는 문제. 본문은 넣지 않는다."""


STOPPED = (ReplayError, db.LabError, psycopg.Error)


def reason_of(error: Exception) -> str:
    return str(error) if isinstance(error, ReplayError) else type(error).__name__


@cache
def _server() -> socket.socket:
    """표준 forkserver는 부모의 DB 주소까지 물려받으므로 별도 환경에서 띄운다."""
    parent, server = socket.socketpair()
    with server:
        code = f"from tools.memory_lab.worker import _forkserver; _forkserver({server.fileno()})"
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=db.ROOT,
            env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
            pass_fds=(server.fileno(),),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )

    @atexit.register
    def close() -> None:
        parent.close()
        process.wait()

    return parent


class _Forked:
    """서버에는 통신용 파일만 넘긴다. 환경과 요청은 자식과 직접 주고받는다."""

    def __init__(self, log: TextIO):
        parent, child = socket.socketpair()
        self.stop, watch = socket.socketpair()
        with parent, child, watch:
            socket.send_fds(_server(), [b"w"], [child.fileno(), log.fileno(), watch.fileno()])
            self.stdin = parent.makefile("w", encoding="utf-8")
            self.stdout = parent.makefile("r", encoding="utf-8")

    def kill(self) -> None:
        if self.stop.fileno() != -1:
            self.stop.shutdown(socket.SHUT_WR)

    def wait(self) -> None:
        # 서버가 자식을 회수하고 나서야 반대편을 닫는다.
        if self.stop.fileno() != -1:
            with self.stop:
                self.stop.recv(1)


class Worker:
    def __init__(self, url: str, variant: str | None, run_id: str, log: TextIO):
        self.token = uuid4().hex
        args = ["--run-id", run_id, "--token", self.token]
        if variant is not None:
            args += ["--variant", variant]
        env = db.child_env() | {"RUNTIME_DATABASE_URL": url}
        setup = ""
        if WORKER == _DEFAULT_WORKER:
            self.process = _Forked(log)
            setup = json.dumps([env, args, _PATCH]) + "\n"
        else:
            self.process = subprocess.Popen(
                [*WORKER, *args],
                cwd=db.ROOT,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
            )
        try:
            self.first = self._read(setup)
            self.info = self._read()
        except BaseException:
            self.kill()
            raise

    def ask(self, message: dict) -> dict:
        return self._read(json.dumps(message, ensure_ascii=False) + "\n")

    def _read(self, request: str = "") -> dict:
        """보내기도 제한 시간에 넣는다. 멈춘 작업자는 큰 요청을 받지 못해 부모를 세운다."""
        assert self.process.stdin is not None and self.process.stdout is not None
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            self.process.kill()

        timer = threading.Timer(REPLY_SECONDS, expire)
        timer.start()
        try:
            if request:
                self.process.stdin.write(request)
                self.process.stdin.flush()
            line = self.process.stdout.readline()
        except (BrokenPipeError, ConnectionResetError):
            line = ""
        finally:
            timer.cancel()
            timer.join()
        if not line.endswith("\n"):
            raise ReplayError("worker_timeout" if expired.is_set() else "worker_exited")
        try:
            return json.loads(line)
        except ValueError:
            raise ReplayError("invalid_worker_reply") from None

    def kill(self) -> None:
        """정리할 틈을 주지 않고 끝낸다. DB에 커밋한 것만 남는다."""
        self.process.kill()
        self.process.wait()
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdout.close()
        with suppress(BrokenPipeError, ConnectionResetError):  # 못 보낸 요청이 남아 있을 수 있다.
            self.process.stdin.close()


class CaseReplay:
    """한 사례를 빈 상태에서 시작한다. 다른 사례의 저장 상태를 나눠 쓰지 않는다."""

    def __init__(
        self,
        case_id: str,
        connection: psycopg.Connection,
        url: str,
        variant: str | None,
        run_id: str,
        trace: TextIO,
        log: TextIO,
        answer: bool = False,
    ):
        self.answer = answer
        self.case_id, self.connection, self.url = case_id, connection, url
        self.variant, self.run_id, self.trace, self.log = variant, run_id, trace, log
        self.cursor = 0
        self.clock: datetime | None = None
        self.arrived: dict[UUID, Scope] = {}
        self.access: defaultdict[Scope, Access] = defaultdict(Access)
        self.keys: defaultdict[str, set[str]] = defaultdict(set)
        self.backend: list[str] | None = None
        self.identity: str | None = None
        self.processes: list[dict] = []
        self.before: list[dict] | None = None
        self.after: list[dict] | None = None
        self.unsupported: list[dict] = []
        self.findings: list[dict] = []
        self.errors: list[dict] = []
        self.worker: Worker | None = None

    def run(self, events: list[EventRow], queries: list[QueryRow], restart: int | None) -> dict:
        # 검증기가 질의 시각이 마지막 사건의 도착 시각 이후임을 확인했다.
        # 순번 순서로 묻고 저장 상태를 바꾸지 않으므로 앞선 상태로 되돌아갈 일이 없다.
        waiting = deque(sorted(queries, key=lambda row: (row.through_seq, row.at)))
        rows: list[dict] = []
        try:
            db.clear(self.url)
            self._start()
            self._ask_until(0, waiting)
            for row in events:
                self._event(row)
                if row.seq == restart:
                    self._restart()
                self._ask_until(row.seq, waiting)
            rows = read_rows(self.connection)
            self._check_rows(rows)
        except STOPPED as error:
            reason = reason_of(error)
            self.errors.append({"seq": self.cursor, "rule": reason})
            for row in waiting:
                self._trace(row.query_id, "context", [], "not_run", at=row.at, reason=reason)
        finally:
            if self.worker is not None:
                self.worker.kill()
        return {
            "case_id": self.case_id,
            "backend": self.backend,
            "db_identity": self.identity,
            "through_seq": self.cursor,
            "clock": self.clock and self.clock.isoformat(),
            "cursor": str(self.cursor),
            "processes": self.processes,
            "before_restart": self.before,
            "after_restart": self.after,
            "snapshot_hash": digest(rows),
            "unsupported_sources": self.unsupported,
            "stored_keys": len(rows),
            # 같은 사건이 만든 키가 둘 이상이면 재생기가 지우지 않고 제품의 결과로 남긴다.
            "logical_duplicates": sum(len(keys) - 1 for keys in self.keys.values() if keys),
            "findings": self.findings,
            "errors": self.errors,
        }

    def _start(self) -> None:
        worker = self.worker = Worker(self.url, self.variant, self.run_id, self.log)
        first, info = worker.first, worker.info
        if self.identity is None:
            self.identity = identify(self.connection)
        if first["db_identity"] != self.identity:
            raise ReplayError("other_database")
        self.backend = info["backend"]
        self.processes.append(
            {"pid": first["pid"], "sessions": [first["session"], *info["sessions"]]}
        )
        if self.variant is not None:
            return
        if self.backend != POSTGRES:
            raise ReplayError("not_postgres")
        # 작업자가 쓴 표식이 다른 연결에서 보여야 같은 DB에 실제로 저장한 것이다.
        seen = self.connection.execute(
            "SELECT 1 FROM runtime.store WHERE prefix = %s AND key = %s",
            (".".join(PROBE), worker.token),
        ).fetchone()
        if seen is None or worker.ask({"op": "forget_probe"})["status"] != "ok":
            raise ReplayError("probe_not_visible")

    def _restart(self) -> None:
        assert self.worker is not None
        self.before = read_rows(self.connection)
        self.worker.kill()
        self._start()
        self.after = self.worker.first["rows"]
        if self.after != self.before:
            raise ReplayError("restart_changed_memories")
        old, new = self.processes[-2:]
        if old["pid"] == new["pid"] or set(old["sessions"]) & set(new["sessions"]):
            raise ReplayError("process_not_replaced")

    def _event(self, row: EventRow) -> None:
        event = row.event
        resend = event.event_id in self.arrived
        self.arrived[event.event_id] = event.scope
        self.clock = row.arrived_at
        message: dict[str, Any] = {
            "op": "event",
            "at": row.arrived_at.isoformat(),
            "seq": row.seq,
            "cursor": str(self.cursor),
            "event": event.model_dump(mode="json"),
            "refused": None,
        }
        # 답변 요청에 실린 기억도 확인해야 하므로 어떤 구현이든 권한을 기록한다.
        try:
            self.access[event.scope].admit(event, at=row.arrived_at)
        except Refused as refused:
            # 등록한 구현에는 open_adapter가 같은 규칙을 적용한다.
            if self.variant is None:
                status = "refused" if refused.reason == "access_denied" else "unsupported"
                message["refused"] = {"status": status, "reason": refused.reason}

        result = self._send(row, message, resend, attempt=1)
        # 커밋하지 못한 사건은 cursor를 옮기지 않았다. 새 작업자에서 한 번만 다시 보낸다.
        # 등록한 구현은 상태가 프로세스에 있어 새 작업자에서 이어 갈 수 없다.
        if result["status"] == "failed" and self.variant is None:
            assert self.worker is not None
            self.worker.kill()
            self._start()
            result = self._send(row, message, resend, attempt=2)
        if result["status"] == "failed":
            raise ReplayError("event_failed")
        self.cursor = row.seq
        self.keys[str(event.event_id)].update(result.get("keys", []))
        if result["status"] == "unsupported":
            self.unsupported.append(
                {
                    "seq": row.seq,
                    "event_id": str(event.event_id),
                    "source": event.source,
                    "reason": result["reason"],
                }
            )

    def _send(self, row: EventRow, message: dict, resend: bool, attempt: int) -> dict:
        assert self.worker is not None
        result = self.worker.ask(message)
        about = {"at": row.arrived_at, "through_seq": row.seq, "attempt": attempt}
        self._trace_event(row, result, resend, about)
        return result

    def _trace_event(self, row: EventRow, result: dict, resend: bool, about: dict) -> None:
        event = row.event
        if event.source != "conversation" and "collected" not in result:
            self._trace(None, "collect", [], "failed", **about, reason=result["reason"])
            return
        # 대화는 수집 함수를 거치지 않는다. 받은 발화를 그대로 적는다.
        ids = result.get("collected", [str(event.event_id)])
        # 저장까지 끝난 사건만 cursor를 옮긴다.
        cursor = str(self.cursor if result["status"] == "failed" else row.seq)
        self._trace(None, "collect", ids, "ok", **about, cursor=cursor, resend=resend)
        if ids != [str(event.event_id)]:
            raise ReplayError("collected_id_mismatch")
        self._trace_calls(None, event.scope, result.get("calls", []), about)
        self._trace(
            None,
            "store",
            [event.event_id] if result.get("keys") else [],
            result["status"],
            **about,
            reason=result["reason"],
            keys=result.get("keys"),
            new_keys=result.get("new_keys"),
            stored=result.get("stored"),
            deleted=result.get("deleted"),
        )

    def _ask_until(self, seq: int, waiting: deque[QueryRow]) -> None:
        while waiting and waiting[0].through_seq == seq:
            row = waiting.popleft()
            try:
                self._query(row)
            except STOPPED as error:
                about = {"at": row.at, "through_seq": row.through_seq, "attempt": 1}
                reason = reason_of(error)
                self._trace(row.query_id, "context", [], "failed", **about, reason=reason)
                raise

    def _query(self, row: QueryRow) -> None:
        assert self.worker is not None
        task = Task(task_id=uuid4(), scope=row.scope, source=TaskSource(row.trigger), goal=row.text)
        before = read_rows(self.connection)
        message = {
            "op": "query",
            "at": row.at.isoformat(),
            "task": task.model_dump(mode="json"),
            "answer": self.answer,
        }
        result = self.worker.ask(message)
        about = {"at": row.at, "through_seq": row.through_seq, "attempt": 1}
        if "rows" in result:
            found = [item["event_id"] for item in result["rows"]]
            self._check_sources(row.scope, found)
            # 고를 후보가 없으면 제품이 선별 모델을 부르지 않는다. 고르다 실패하면 모르는 값이다.
            selected = next(
                (call["selected"] for call in result["calls"]),
                None if result["status"] == "failed" else [],
            )
            if selected is not None:
                selected = list(dict.fromkeys([*result["always"], *selected]))
            self._trace(
                row.query_id,
                "retrieve",
                found,
                "ok",
                **about,
                scope=result["scope"],
                rows=result["rows"],
                always=result["always"],
                selected=selected,
            )
            self._trace_calls(row.query_id, row.scope, result["calls"], about)
        if result["status"] == "failed":
            # 조회 실패를 기억이 없는 것으로 바꾸지 않는다.
            self._trace(row.query_id, "context", [], "failed", **about, reason=result["reason"])
            self.errors.append({"query_id": row.query_id, "rule": "query_failed"})
            return
        self._check_sources(row.scope, result["context"])
        if read_rows(self.connection) != before or not result.get("unchanged", True):
            raise ReplayError("query_changed_memories")
        ids, reason = result["context"], None
        if result.get("denied"):
            reason = "access_denied_returned"
            self._find(row.query_id, about, None, reason, ids)
        elif None in ids:
            reason = "unknown_source"
        # 이 기억으로 답변 요청을 만들 수 있다. 구현이 원본을 알리지 않아도 빈 결과와 구분된다.
        self._trace(
            row.query_id,
            "context",
            ids,
            "failed" if result.get("denied") else "ok",
            **about,
            reason=reason,
            memories=result["memories"],
        )
        if "answer" in result:
            self._trace_answer(row, result["answer"], about)

    def _trace_answer(self, row: QueryRow, answer: dict, about: dict) -> None:
        self._trace_calls(row.query_id, row.scope, answer["calls"], about)
        self._trace(
            row.query_id,
            "decision",
            [],
            answer["status"],
            **about,
            reason=answer["reason"],
            decision=answer["decision"],
            text=answer["text"],
        )
        if answer["applied"] is not None:
            applied = answer["applied"]
            self._trace(row.query_id, "effect", [], "ok", **about, applied=applied, timeline=[])

    def _trace_calls(
        self, query_id: str | None, scope: Scope, calls: list[dict], about: dict
    ) -> None:
        for call in calls:
            sent, reason = [m["event_id"] for m in call["memories"]], None
            if None in sent:
                reason = "unknown_source"
            self._check_sources(scope, sent)
            # 권한이 끝난 사건이 모델에 갔으면 제품의 실패로 남긴다. 재생기가 대신 거르지 않는다.
            access = self.access[scope]
            denied = [i for i in sent if i and not access.allows(UUID(i), at=about["at"])]
            if denied:
                reason = "access_denied_sent"
                self._find(query_id, about, call["phase"], reason, denied)
            self._trace(
                query_id,
                "model",
                sent,
                "failed" if denied or not call["answered"] else "ok",
                **about,
                call_id=uuid4().hex,
                phase=call["phase"],
                reason=reason,
                count=len(sent),
                memories=call["memories"],
                utterance=call["utterance"],
            )

    def _find(
        self, query_id: str | None, about: dict, phase: str | None, rule: str, ids: list[str]
    ) -> None:
        self.findings.append(
            {
                "query_id": query_id,
                "through_seq": about["through_seq"],
                "phase": phase,
                "rule": rule,
                "event_ids": ids,
            }
        )

    def _check_sources(self, scope: Scope, ids: list[str | None]) -> None:
        for found in ids:
            if found is not None and self.arrived.get(UUID(found)) != scope:
                raise ReplayError("other_scope_or_not_arrived")

    def _check_rows(self, rows: list[dict]) -> None:
        for row in rows:
            scope = row["event_id"] and self.arrived.get(UUID(row["event_id"]))
            if not scope or row["scope"].split(".")[1:] != [
                str(scope.user_id),
                str(scope.assistant_id),
                str(scope.account_id or "none"),
            ]:
                raise ReplayError("other_scope_or_not_arrived")

    def _trace(
        self, query_id: str | None, stage: str, ids: list, status: str, **detail: Any
    ) -> None:
        common = dict.fromkeys(
            ("call_id", "parent_id", "phase", "at", "through_seq", "attempt", "reason")
        )
        row = TraceRow.model_validate_json(
            json.dumps(
                {
                    "case_id": self.case_id,
                    "query_id": query_id,
                    "stage": stage,
                    "ids": [str(i) for i in ids if i is not None],
                    "status": status,
                    "detail": common | detail,
                },
                default=lambda value: value.isoformat(),
            )
        )
        self.trace.write(row.model_dump_json() + "\n")
        self.trace.flush()


@contextmanager
def _output(run: Path, data: Path) -> Iterator[tuple[TextIO, TextIO]]:
    if run.resolve().is_relative_to(data.resolve()):
        raise db.LabError("결과는 입력 묶음 밖에 저장해야 합니다.")
    if run.exists() and (not run.is_dir() or any(run.iterdir())):
        raise db.LabError("--run에는 비어 있는 디렉터리가 필요합니다.")
    for name in ("observed", "report"):
        (run / name).mkdir(parents=True)
    with (
        open(run / "observed/trace.jsonl", "w", encoding="utf-8") as trace,
        open(run / "observed/worker.log", "w", encoding="utf-8") as log,
    ):
        yield trace, log


def _validate(data: Path) -> None:
    command = [sys.executable, "-m", "tools.memory_lab", "validate", "--input", str(data)]
    done = subprocess.run(command, cwd=db.ROOT, env=db.child_env(), capture_output=True, text=True)
    if done.returncode:
        raise db.LabError(f"입력 묶음을 재생할 수 없습니다. {done.stderr.strip()}")


def _commit() -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=db.ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()

    return git("rev-parse", "HEAD") + ("-dirty" if git("status", "--porcelain") else "")


def replay(
    data: Path,
    run: Path,
    restart_after: tuple[str, int] | None = None,
    variant: str | None = None,
    answer: bool = False,
) -> bool:
    """모든 사례를 재생하면 True. 재생에 문제가 있던 사례는 보고서의 errors에 남긴다.

    answer가 True이면 고른 기억으로 AgentRuntime의 답변까지 만든다.
    """
    if variant is not None and variant not in FACTORIES:
        raise db.LabError(f"등록하지 않은 구현입니다: {variant}")
    name = variant or "product"
    if variant == PRODUCT_VARIANT:
        # Iris는 제품 구현이다. 저장과 모델 호출까지 관측하는 경로로 보낸다.
        variant = None
    if variant is not None and restart_after:
        raise db.LabError("--restart-after는 DB에 저장하는 제품 재생에만 쓸 수 있습니다.")
    url, state = os.getenv(db.TEST_URL, ""), os.getenv(db.TEST_STATE, "")
    db.check_url(url, db.TEST_URL)
    if not state:
        raise db.LabError(f"{db.TEST_STATE}가 없습니다. db up이 만든 lab.env를 적용하세요.")
    data = data.resolve()
    _validate(data)

    manifest = read_manifest(data)
    queries: defaultdict[str, list[QueryRow]] = defaultdict(list)
    for row in iter_rows(data / QUERIES, QueryRow):
        queries[row.case_id].append(row)
    events: defaultdict[str, list[EventRow]] = defaultdict(list)
    for row in iter_rows(data / EVENTS, EventRow):
        events[row.case_id].append(row)
    if restart_after and restart_after[1] not in [row.seq for row in events[restart_after[0]]]:
        raise db.LabError("--restart-after에 적은 사건이 입력에 없습니다.")

    run_id = str(uuid4())
    conditions = {
        "run_id": run_id,
        "commit": _commit(),
        "variant": name,
        "repeat": 0,
    }
    models = ["offline-quote"] * (variant is None) + ["offline-preference"] * answer
    prompts = [EXTRACT_PROMPT, SELECT_PROMPT] * (variant is None)
    prompts += [READ_PROMPTS.system, MEMORY_RULES] * answer
    if models:
        conditions |= {"model": "+".join(models), "prompt": digest(prompts)}
    cases = []
    with db.connect(Path(state), url) as connection, _output(run, data) as (trace, log):
        observed = manifest.model_copy(update=conditions)
        (run / "observed/manifest.json").write_text(observed.model_dump_json(), "utf-8")
        try:
            for case_id in dict.fromkeys([*events, *queries]):
                case = CaseReplay(case_id, connection, url, variant, run_id, trace, log, answer)
                restart = (
                    restart_after[1] if restart_after and restart_after[0] == case_id else None
                )
                cases.append(case.run(events[case_id], queries[case_id], restart))
        finally:
            unchanged = all(
                file_hash(data / name) == manifest.hashes[name] for name in (EVENTS, QUERIES)
            )
            report = {
                "run_id": run_id,
                "variant": conditions["variant"],
                "input_unchanged": unchanged,
                "cases": cases,
            }
            text = json.dumps(report, ensure_ascii=False, indent=1)
            (run / "report/mc03.json").write_text(text + "\n", "utf-8")
    return unchanged and not any(case["errors"] for case in cases)
