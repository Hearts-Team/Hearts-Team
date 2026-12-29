"""단일 서버에서 판정과 실행권을 함께 저장한다. 본문·자격 원문을 받는 인자는 없다."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from app.contracts.policy import PolicyDecision

_SCHEMA = """
CREATE TABLE events (
    seq INTEGER PRIMARY KEY,
    event TEXT UNIQUE NOT NULL,
    occurred TEXT NOT NULL,
    operation TEXT NOT NULL,
    attempt TEXT NOT NULL,
    phase TEXT NOT NULL,
    rule TEXT NOT NULL,
    version INTEGER,
    source_version INTEGER NOT NULL,
    restriction INTEGER,
    grant_version INTEGER,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX by_attempt ON events (attempt,seq);
CREATE TABLE starts (
    operation TEXT NOT NULL,
    attempt TEXT NOT NULL,
    purpose TEXT NOT NULL,
    event TEXT NOT NULL REFERENCES events(event),
    result TEXT REFERENCES events(event),
    PRIMARY KEY(operation,purpose),
    UNIQUE(attempt,purpose)
);
-- 송신 시도에만 필요하다. 결합 검사용 표시는 값 없이 같은 행에 기록한다.
CREATE TABLE sends (
    operation TEXT PRIMARY KEY,
    attempt TEXT NOT NULL UNIQUE,
    owner TEXT NOT NULL,
    assistant TEXT NOT NULL,
    account TEXT,
    target TEXT NOT NULL,
    credential_ref TEXT NOT NULL,
    authority TEXT NOT NULL,
    source TEXT NOT NULL,
    consent INTEGER NOT NULL,
    input_ref TEXT NOT NULL,
    destination TEXT NOT NULL,
    exposure TEXT CHECK(exposure IN ('district','hour')),
    output_ref TEXT
);
CREATE INDEX by_owner ON sends (owner,exposure);
"""


class AuditUnavailable(RuntimeError):
    """저장·판정의 확정 여부를 모른다. 새 작업을 시작하지 않는다."""


class AuditTrail:
    """검증 환경은 임시 폴더에 한 번 생성한다. 재기동 시 파일을 새로 만들지 않는다."""

    def __init__(self, path: Path):
        self._uri = path.resolve().as_uri() + "?mode=rw"

    @classmethod
    def create(cls, path: Path):
        path.touch(mode=0o600, exist_ok=False)
        trail = cls(path)
        with closing(sqlite3.connect(trail._uri, uri=True)) as db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "COMMIT;")
        return trail

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self._uri, uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
        except sqlite3.Error:
            raise AuditUnavailable("감사 저장을 확인할 수 없습니다.") from None

    @staticmethod
    def record(
        db: sqlite3.Connection, attempt: UUID, decision: PolicyDecision, now: datetime
    ) -> str:
        event = uuid4().hex
        db.execute(
            "INSERT INTO events(event,occurred,operation,attempt,phase,rule,version,"
            "source_version,restriction,grant_version,outcome,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event,
                now.astimezone(UTC).isoformat(),
                decision.operation_id.hex,
                attempt.hex,
                decision.phase,
                decision.rule_id or "unregistered",
                decision.rule_version,
                decision.versions.source,
                decision.versions.restriction,
                decision.versions.grant,
                decision.outcome,
                decision.reason,
            ),
        )
        return event

    @staticmethod
    def start(
        db: sqlite3.Connection, operation: UUID, attempt: UUID, purpose: str, event: str
    ) -> None:
        # 같은 트랜잭션의 허용만 사용한다. 한 단계가 시작된 뒤 결과 유실은 미확정이다.
        db.execute(
            "INSERT INTO starts(operation,attempt,purpose,event) VALUES (?,?,?,?)",
            (operation.hex, attempt.hex, purpose, event),
        )

    def finish(
        self,
        operation: UUID,
        attempt: UUID,
        purpose: str,
        now: datetime,
        *,
        output_ref: UUID | None = None,
    ) -> None:
        with self.transaction() as db:
            start = db.execute(
                "SELECT * FROM starts WHERE operation=? AND attempt=? AND purpose=?",
                (operation.hex, attempt.hex, purpose),
            ).fetchone()
            if not start or (purpose == "send") != (output_ref is not None):
                raise AuditUnavailable("원 시도와 결과가 일치하지 않습니다.")
            if output_ref is not None:
                pair = db.execute(
                    "SELECT output_ref FROM sends WHERE operation=? AND attempt=?",
                    (operation.hex, attempt.hex),
                ).fetchone()
                if pair is None or pair[0] not in (None, output_ref.hex):
                    raise AuditUnavailable("앞서 확인한 결과와 다릅니다.")
                db.execute(
                    "UPDATE sends SET output_ref=? WHERE attempt=?",
                    (output_ref.hex, attempt.hex),
                )
            if start["result"]:
                return
            event = uuid4().hex
            inserted = db.execute(
                "INSERT INTO events(event,occurred,operation,attempt,phase,rule,version,"
                "source_version,restriction,grant_version,outcome,reason) "
                "SELECT ?,?,operation,attempt,phase,rule,version,source_version,restriction,"
                "grant_version,'DONE',? FROM events WHERE event=? AND outcome='ALLOW'",
                (
                    event,
                    now.astimezone(UTC).isoformat(),
                    "received" if output_ref else "used",
                    start["event"],
                ),
            )
            if inserted.rowcount != 1:
                raise AuditUnavailable("시작 근거를 확인할 수 없습니다.")
            db.execute("UPDATE starts SET result=? WHERE event=?", (event, start["event"]))
