"""첨부 원본과 찾기 정보의 저장. 원본은 비공개 S3나 로컬 폴더에, 찾기 정보는 Runtime 저장소에 둔다.

저장은 만료된 기록, 원본, 실제 기록 순서다. 중간에 서버가 꺼져도 만료된 기록이 원본을 가리키므로 다음
정리가 함께 지운다. 삭제는 원본 다음에 기록이다. 예외는 두 가지다. 응답을 잃은 S3 쓰기가 삭제보다 늦게
끝난 원본은 버킷의 수명 주기 규칙이 지운다. DB 없이 실행하다 강제로 끄면 로컬 폴더의 원본이 남는다.
"""

import asyncio
import hashlib
import logging
import os
import random
import re
import secrets
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID
from weakref import WeakValueDictionary

from langgraph.store.base import BaseStore, PutOp
from pydantic import ValidationError

from app.contracts import Scope
from app.contracts.files import (
    MAX_STORED_BYTES,
    MAX_STORED_FILES,
    RETENTION_DAYS,
    UNSENT_MINUTES,
    FileContent,
    FileKind,
    FileProblem,
    Files,
    StoredFile,
)

from .file_reading import prepare, read_text

if TYPE_CHECKING:
    from psycopg import AsyncConnection

    from app.runtime.checkpoint import Storage

NAMESPACE = "files_v1"
# 저장소는 개수 제한 없이 읽는 방법을 제공하지 않는다.
NO_LIMIT = 2**31 - 1
WORK_SECONDS = 30
SWEEP_SECONDS = 5 * 60
_BLOB_NAME = re.compile(r"[0-9a-f]{32}")
logger = logging.getLogger(__name__)


class BlobError(Exception):
    """원본 저장소의 응답을 확인하지 못했다. 원래 오류에는 원본의 이름이 있어 연결하지 않는다."""


@contextmanager
def _blob_errors() -> Iterator[None]:
    try:
        yield
    except Exception:
        raise BlobError("원본 저장소를 확인하지 못했습니다.") from None


class Blobs(Protocol):
    """원본 저장소. 실패하면 BlobError를 낸다."""

    async def put(self, name: str, data: bytes) -> None: ...

    async def get(self, name: str) -> bytes | None: ...

    async def delete(self, name: str) -> None:
        """이미 없어도 성공이다."""
        ...


class S3Blobs:
    """비공개 버킷. 자격 증명은 인스턴스 역할에서 얻고 키를 설정에 두지 않는다."""

    def __init__(self, bucket: str, region: str):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            region_name=region,
            config=Config(
                connect_timeout=2,
                read_timeout=5,
                retries={"mode": "standard", "total_max_attempts": 2},
            ),
        )

    async def put(self, name: str, data: bytes) -> None:
        with _blob_errors():
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=name,
                Body=data,
                ServerSideEncryption="AES256",
            )

    def _read(self, name: str) -> bytes | None:
        try:
            reply = self.client.get_object(Bucket=self.bucket, Key=name)
        except self.client.exceptions.NoSuchKey:
            return None
        with closing(reply["Body"]) as body:
            return body.read()

    async def get(self, name: str) -> bytes | None:
        with _blob_errors():
            return await asyncio.to_thread(self._read, name)

    async def delete(self, name: str) -> None:
        with _blob_errors():
            await asyncio.to_thread(self.client.delete_object, Bucket=self.bucket, Key=name)


class LocalBlobs:
    """개발 PC의 폴더."""

    def __init__(self, folder: Path):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.folder = folder

    def _path(self, name: str) -> Path:
        if not _BLOB_NAME.fullmatch(name):
            raise ValueError("원본 이름이 아닙니다.")
        return self.folder / name

    def _read(self, name: str) -> bytes | None:
        try:
            return self._path(name).read_bytes()
        except FileNotFoundError:
            return None

    def _write(self, name: str, data: bytes) -> None:
        fd = os.open(self._path(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(data)

    async def put(self, name: str, data: bytes) -> None:
        with _blob_errors():
            await asyncio.to_thread(self._write, name, data)

    async def get(self, name: str) -> bytes | None:
        with _blob_errors():
            return await asyncio.to_thread(self._read, name)

    async def delete(self, name: str) -> None:
        with _blob_errors():
            await asyncio.to_thread(self._path(name).unlink, missing_ok=True)


def open_blobs(*, durable: bool) -> S3Blobs | LocalBlobs | None:
    """환경 변수로 원본 저장소를 고른다. 둘 다 비어 있으면 첨부를 끈다."""
    bucket = os.getenv("HEARTS_FILES_BUCKET", "").strip()
    folder = os.getenv("HEARTS_FILES_DIR", "").strip()
    if bucket and folder:
        raise RuntimeError("HEARTS_FILES_BUCKET과 HEARTS_FILES_DIR 중 하나만 설정하세요.")
    if bucket:
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise RuntimeError("HEARTS_FILES_BUCKET에 S3 버킷 이름만 적으세요.")
        if not durable:
            # 기록이 메모리에만 있으면 재시작한 뒤 버킷의 원본을 찾아 지울 수 없다.
            raise RuntimeError("HEARTS_FILES_BUCKET에는 RUNTIME_DATABASE_URL이 필요합니다.")
        return S3Blobs(bucket, os.getenv("AWS_REGION", "").strip() or "ap-northeast-2")
    if folder:
        if not Path(folder).is_absolute():
            raise RuntimeError("HEARTS_FILES_DIR에는 절대 경로가 필요합니다.")
        return LocalBlobs(Path(folder))
    return None


def files_for(storage: "Storage", scope: Scope) -> Files | None:
    """한 소유자의 파일. 원본 저장소를 설정하지 않은 서버에서는 None이다."""
    if storage.blobs is None:
        return None
    return OwnerFiles(storage.store, storage.blobs, scope)


def _now() -> datetime:
    return datetime.now(UTC)


# API 서버는 한 프로세스만 뜬다. runtime_owner의 DB 잠금이 중복 기동을 막으므로 소유자별 순서는
# 이 프로세스 안의 잠금으로 충분하다. 여러 프로세스로 나누면 DB 잠금으로 바꿔야 한다.
_locks: WeakValueDictionary = WeakValueDictionary()


def _lock(store: BaseStore, namespace: tuple[str, ...], file_id: UUID | None = None):
    """file_id가 있으면 그 파일의 업로드와 삭제를, 없으면 그 소유자의 모든 변경을 차례로 처리한다."""
    return _locks.setdefault((store, namespace, file_id), asyncio.Lock())


# 사진과 표를 펼치면 원본보다 훨씬 큰 메모리를 쓴다. 공용 서버의 2GB에 맞춰 두 개씩 처리하고,
# 끝나지 않는 파일이 있어도 다른 기능이 쓰는 스레드는 막지 않는다.
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="iris-files")


async def _work[T](call: Callable[..., T], *args) -> T:
    try:
        async with asyncio.timeout(WORK_SECONDS):
            return await asyncio.get_running_loop().run_in_executor(_workers, call, *args)
    except TimeoutError:
        raise FileProblem("unavailable") from None


_changes: set[asyncio.Task] = set()


async def _finish[T](change: Coroutine[Any, Any, T]) -> T:
    """요청이 끊겨도 끝까지 처리한다. 중간에 멈추면 원본이나 기록 하나만 남는다."""
    task = asyncio.create_task(change)
    _changes.add(task)
    task.add_done_callback(_changes.discard)
    return await asyncio.shield(task)


@contextmanager
def _available() -> Iterator[None]:
    """저장소 오류에는 주소나 저장한 값이 있을 수 있어 분류만 돌려준다."""
    try:
        yield
    except FileProblem:
        raise
    except Exception:
        raise FileProblem("unavailable") from None


class OwnerFiles:
    def __init__(self, store: BaseStore, blobs: Blobs, scope: Scope):
        self.store = store
        self.blobs = blobs
        # 사용자, 비서, 계정이 모두 같아야 같은 파일을 찾는다.
        self.namespace = (
            NAMESPACE,
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id or "-"),
        )

    async def _row(self, file_id: UUID) -> StoredFile | None:
        """만료된 기록도 돌려준다."""
        with _available():
            row = await self.store.aget(self.namespace, str(file_id), refresh_ttl=False)
            return StoredFile.model_validate(row.value) if row else None

    async def _rows(self) -> list[StoredFile]:
        """기한이 남은 기록만 돌려준다."""
        now = _now()
        with _available():
            rows = await self.store.asearch(self.namespace, limit=NO_LIMIT, refresh_ttl=False)
            files = [
                StoredFile.model_validate(row.value)
                for row in rows
                if row.namespace == self.namespace
            ]
        return [file for file in files if now < file.expires_at]

    async def _save(self, files: Sequence[StoredFile]) -> None:
        # ttl을 비우지 않으면 저장소의 일반 정리가 원본보다 먼저 기록을 지운다.
        with _available():
            await self.store.abatch(
                [
                    PutOp(
                        self.namespace,
                        str(file.file_id),
                        file.model_dump(mode="json"),
                        index=False,
                        ttl=None,
                    )
                    for file in files
                ]
            )

    async def _erase(self, file: StoredFile) -> None:
        # 원본을 지우지 못하면 기록을 남겨 다시 시도할 수 있게 한다.
        with _available():
            await self.blobs.delete(file.blob)
            await self.store.adelete(self.namespace, str(file.file_id))

    async def add(self, file_id: UUID, name: str, media_type: str, data: bytes) -> StoredFile:
        return await _finish(self._add(file_id, name, media_type, data))

    async def _add(self, file_id: UUID, name: str, media_type: str, data: bytes) -> StoredFile:
        digest = (await asyncio.to_thread(hashlib.sha256, data)).hexdigest()
        # 같은 파일의 재전송과 삭제는 앞선 업로드가 끝난 뒤 처리한다. 지운 파일이 되살아나지 않는다.
        async with _lock(self.store, self.namespace, file_id):
            saved = await self._row(file_id)
            if saved and _now() < saved.expires_at:
                if saved.digest != digest:
                    raise FileProblem("conflict")
                with _available():
                    if await self.blobs.get(saved.blob) is not None:
                        return saved
            ready = await _work(prepare, media_type, data)
            async with _lock(self.store, self.namespace):
                # 만료됐거나 원본이 사라진 이전 기록이다. 덮어쓰면 그 원본을 찾을 수 없다.
                if old := await self._row(file_id):
                    await self._erase(old)
                kept = await self._rows()
                size = len(ready.data)
                if (
                    len(kept) >= MAX_STORED_FILES
                    or sum(file.size for file in kept) + size > MAX_STORED_BYTES
                ):
                    raise FileProblem("full")
                now = _now()
                file = StoredFile(
                    file_id=file_id,
                    name=name,
                    media_type=ready.media_type,
                    kind=ready.kind,
                    size=size,
                    digest=digest,
                    blob=secrets.token_hex(16),
                    uploaded_at=now,
                    expires_at=now + timedelta(minutes=UNSENT_MINUTES),
                    pages=ready.pages,
                )
                await self._store(file, ready.data)
                return file

    async def _store(self, file: StoredFile, data: bytes) -> None:
        """소유자 잠금 안에서만 부른다. 정리도 같은 잠금을 기다리므로 올리는 중인 원본을 지우지 않는다."""
        stored = False
        try:
            # 사용자에게는 없는 파일이고 정리할 때는 보이는 기록을 원본보다 먼저 남긴다.
            await self._save([_expired(file)])
            with _available():
                await self.blobs.put(file.blob, data)
            await self._save([file])
            stored = True
        finally:
            if not stored:
                await self._undo(file)

    async def _undo(self, file: StoredFile) -> None:
        """실패로 보여도 저장됐을 수 있으므로 원본과 기록을 모두 지운다."""
        try:
            await self._erase(file)
        except FileProblem:
            # 만료된 기록으로 되돌려 정리할 때 원본을 다시 지운다.
            with suppress(FileProblem):
                await self._save([_expired(file)])

    async def send(self, file_ids: Sequence[UUID], said: str) -> list[StoredFile]:
        return await _finish(self._send(tuple(file_ids), said))

    async def _send(self, file_ids: tuple[UUID, ...], said: str) -> list[StoredFile]:
        async with _lock(self.store, self.namespace):
            files = [await self.get(file_id) for file_id in file_ids]
            until = _now() + timedelta(days=RETENTION_DAYS)
            changes = {"sent": True, "expires_at": until, "said": _short(said, 500)}
            sent = [file if file.sent else file.model_copy(update=changes) for file in files]
            if new := [file for file, before in zip(sent, files, strict=True) if not before.sent]:
                await self._save(new)
            return sent

    async def get(self, file_id: UUID) -> StoredFile:
        file = await self._row(file_id)
        if file is None or _now() >= file.expires_at:
            raise FileProblem("missing")
        return file

    async def recent(self) -> list[StoredFile]:
        files = [file for file in await self._rows() if file.sent]
        return sorted(files, key=lambda file: file.uploaded_at, reverse=True)

    async def open(self, file_id: UUID) -> FileContent:
        file = await self.get(file_id)
        with _available():
            data = await self.blobs.get(file.blob)
        if data is None:
            raise FileProblem("missing")
        text, truncated = None, False
        if file.kind is FileKind.DOCUMENT:
            text, truncated = await _work(read_text, file.media_type, data)
            data = None
        # 읽는 사이 지웠거나 만료된 파일은 모델에 보내지 않는다.
        current = await self.get(file_id)
        if current.blob != file.blob:
            raise FileProblem("missing")
        return FileContent(current, data=data, text=text, truncated=truncated)

    async def describe(self, file_id: UUID, summary: str, *, revision: str | None = None) -> None:
        await _finish(self._describe(file_id, summary, revision))

    async def _describe(self, file_id: UUID, summary: str, revision: str | None) -> None:
        async with _lock(self.store, self.namespace):
            file = await self._row(file_id)
            if (
                file
                and _now() < file.expires_at
                and (revision is None or file.revision == revision)
            ):
                await self._save([file.model_copy(update={"summary": _short(summary, 200)})])

    async def delete(self, file_id: UUID) -> bool:
        return await _finish(self._delete(file_id))

    async def _delete(self, file_id: UUID) -> bool:
        async with (
            _lock(self.store, self.namespace, file_id),
            _lock(self.store, self.namespace),
        ):
            file = await self._row(file_id)
            if file is None or _now() >= file.expires_at:
                return False
            await self._erase(file)
            return True


def _expired(file: StoredFile) -> StoredFile:
    return file.model_copy(update={"expires_at": file.uploaded_at})


def _short(text: str, limit: int) -> str:
    # PostgreSQL의 jsonb는 NUL 문자를 받지 않는다.
    return text.replace("\0", "")[:limit]


_EXPIRED = """CASE WHEN pg_input_is_valid(value->>'expires_at', 'timestamptz')
    THEN (value->>'expires_at')::timestamptz <= now() END"""


async def delete_expired_files(conn: "AsyncConnection", store: BaseStore, blobs: Blobs) -> int:
    """만료된 파일을 한 번에 100개까지, 원본부터 지운다.

    원본 저장소가 응답하지 않으면 그 파일의 기록을 남기고 멈춘다. 순서를 섞어 지워지지 않는
    파일 하나가 다른 파일의 정리를 계속 막지 못하게 한다.
    """
    found = await conn.execute(
        rf"SELECT prefix, key FROM store WHERE prefix LIKE 'files\_v1.%%' AND {_EXPIRED} "
        "ORDER BY random() LIMIT %s",
        (100,),
    )
    removed = unreadable = 0
    for row in await found.fetchall():
        prefix, key = row["prefix"], row["key"]
        # 기한을 늘리거나 같은 ID로 다시 올리는 요청과 겹치지 않게 잠근 뒤 다시 확인한다.
        async with _lock(store, tuple(prefix.split("."))), conn.transaction():
            claimed = await conn.execute(
                f"SELECT value FROM store WHERE prefix=%s AND key=%s AND {_EXPIRED} "
                "FOR UPDATE SKIP LOCKED",
                (prefix, key),
            )
            if (current := await claimed.fetchone()) is None:
                continue
            try:
                file = StoredFile.model_validate(current["value"])
            except ValidationError:
                unreadable += 1  # 원본을 찾을 수 없으므로 기록을 지우지 않는다.
                continue
            await blobs.delete(file.blob)
            await conn.execute("DELETE FROM store WHERE prefix=%s AND key=%s", (prefix, key))
            removed += 1
    if unreadable:
        raise RuntimeError("읽을 수 없는 첨부 기록이 있어 원본을 지우지 못했습니다.")
    return removed


async def sweep_memory(store: BaseStore, blobs: Blobs, *, everything: bool = False) -> int:
    """메모리 저장소의 만료된 파일을 지운다. everything이면 기한이 남은 파일도 지운다."""
    rows = await store.asearch((NAMESPACE,), limit=NO_LIMIT)
    random.shuffle(rows)
    removed = 0
    for row in rows:
        async with _lock(store, row.namespace):
            current = await store.aget(row.namespace, row.key)
            if current is None:
                continue
            file = StoredFile.model_validate(current.value)
            if everything or _now() >= file.expires_at:
                await blobs.delete(file.blob)
                await store.adelete(row.namespace, row.key)
                removed += 1
    return removed


@asynccontextmanager
async def memory_files(store: BaseStore, blobs: Blobs) -> AsyncIterator[None]:
    """DB 없이 실행할 때의 정리. 기록이 사라지는 종료 시점에 원본도 모두 지운다."""

    async def sweep() -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                await sweep_memory(store, blobs)
            except Exception:
                logger.warning("첨부 원본을 정리하지 못했습니다. 다음 주기에 다시 시도합니다.")

    task = asyncio.create_task(sweep())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.wait([task])
        try:
            await sweep_memory(store, blobs, everything=True)
        except Exception:
            logger.warning("첨부 원본을 모두 지우지 못했습니다. HEARTS_FILES_DIR을 확인하세요.")
