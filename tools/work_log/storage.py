"""작업 기록을 저장소 밖의 개인 디렉터리에 JSON 파일 하나로 보관한다.

쓰는 쪽만 잠근다. 새 내용은 임시 파일에 쓴 뒤 한 번에 바꾸므로 읽는 쪽은 언제나 완성된 파일을 본다.
권한이나 내용이 예상과 다르면 고치지 않고 거부한다.
"""

import errno
import fcntl
import json
import math
import os
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from tools.work_log import records

LEDGER = "ledger.json"
LOCK = "ledger.lock"
VERSION = 1
# 입력에서 생략하면 처음 기록할 때 현재 시각으로 채우는 필드
_CLOCKS = {"finish": "ended_us", "focus": "at_us", "pause": "at_us"}

# O_PATH는 읽기 권한이 없는 상위 디렉터리도 지나가게 한다. macOS에는 없다.
_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", os.O_RDONLY)
# O_NONBLOCK이 없으면 FIFO를 열 때 멈춘다.
_FILE = os.O_NOFOLLOW | os.O_NONBLOCK


def loads(text: str) -> dict:
    """중복 키와 유한하지 않은 수를 거부하고 JSON 객체 하나를 읽는다."""
    try:
        value = json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_finite,
            parse_float=_finite,
        )
    except (ValueError, RecursionError):
        raise ValueError("JSON 형식이 올바르지 않습니다.") from None
    if not isinstance(value, dict):
        raise ValueError("JSON 객체가 필요합니다.")
    return value


def read(root: Path) -> list[dict]:
    """작업 목록을 돌려준다. 저장소가 아직 없을 때만 빈 목록이다."""
    with _store(root, create=False) as directory:
        return [] if directory is None else _load(directory)


def size(root: Path) -> int | None:
    """기록 파일의 크기다. 읽을 때와 같은 권한·링크 검사를 거친다. 파일이 없으면 None이다."""
    with _store(root, create=False) as directory:
        if directory is None:
            return None
        try:
            file = _open(directory, LEDGER, os.O_RDONLY)
        except FileNotFoundError:
            return None
        try:
            return os.fstat(file).st_size
        finally:
            os.close(file)


def record(root: Path, work: int, data: dict) -> bool:
    """작업을 열거나 사건을 더한다. 새 기록이면 True, 같은 기록이 이미 있으면 False다."""
    if not isinstance(data, dict):
        raise ValueError("작업 기록 입력이 올바르지 않습니다.")
    if "event" in data or "kind" in data:
        return record_many(root, work, [data])
    if "work" in data or "events" in data:
        raise ValueError("작업 시작 입력이 올바르지 않습니다.")
    return _record(root, work, data, [])


def record_many(root: Path, work: int, events: list[dict]) -> bool:
    """사건 여러 개를 모두 더하거나 하나도 더하지 않는다. 새 사건이 하나라도 있으면 True다."""
    if not isinstance(events, list) or not events:
        raise ValueError("사건 목록이 필요합니다.")
    keys = [event.get("event") if isinstance(event, dict) else None for event in events]
    if any(type(key) is not int for key in keys) or len(set(keys)) != len(keys):
        raise ValueError("사건마다 서로 다른 번호가 필요합니다.")
    return _record(root, work, None, events)


def _record(root: Path, work: int, opening: dict | None, events: list[dict]) -> bool:
    now = time.time_ns() // 1000
    if type(work) is not int or work < 1:
        raise ValueError("작업 기록 입력이 올바르지 않습니다.")
    with _store(root, create=True) as directory, _locked(directory):
        items = _load(directory)
        item = next((item for item in items if item["work"] == work), None)
        if opening is not None:
            old = None if item is None else {**item, "events": []}
            new = {"work": work, **opening, "events": []}
            added = _add(items, old, new, "started_us", now)
        elif item is None:
            raise ValueError("먼저 작업을 시작해야 합니다.")
        else:
            added = _add_events(item["events"], events, now)
        if added:
            records.validate(items)
            _publish(directory, items)
        # 앞선 시도가 파일을 바꾼 직후 끊겼을 수 있으므로 중복일 때도 디스크에 확정한다.
        _sync(directory)
        return added


def _add_events(target: list[dict], events: list[dict], now: int) -> bool:
    stored = {event["event"]: event for event in target}
    added = False
    for event in events:  # 새 사건을 찾은 뒤에도 나머지가 충돌하는지 모두 확인한다.
        kind = event.get("kind")
        clock = _CLOCKS.get(kind) if isinstance(kind, str) else None
        if _add(target, stored.get(event["event"]), dict(event), clock, now):
            added = True
    return added


def _add(target: list[dict], old: dict | None, new: dict, clock: str | None, now: int) -> bool:
    automatic = clock is not None and clock not in new
    if old is None:
        if automatic:
            new[clock] = now
        target.append(new)
        return True
    if automatic:  # 시각을 생략한 재시도는 처음 기록한 시각을 따른다.
        old = {key: value for key, value in old.items() if key != clock}
    if _canonical(old) != _canonical(new):
        raise ValueError("같은 번호에 다른 내용이 이미 있습니다.")
    return False


def _canonical(value: dict) -> str:
    """파이썬 비교와 달리 1, 1.0, true를 서로 다른 값으로 본다."""
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("작업 기록 입력이 올바르지 않습니다.") from None


def _unique(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


@contextmanager
def _store(root: Path, *, create: bool) -> Iterator[int | None]:
    """저장소 디렉터리를 연다. create가 아니고 디렉터리가 없으면 None이다."""
    if not root.is_absolute() or ".." in root.parts or len(root.parts) < 2:
        raise ValueError("저장소는 ..이 없는 절대 경로여야 합니다.")
    try:
        directory = _walk(root, create)
        try:
            yield directory
        finally:
            if directory is not None:
                os.close(directory)
    except OSError as error:  # 기본 오류에는 경로가 들어 있다.
        raise OSError(error.errno, error.strerror) from None


def _walk(root: Path, create: bool) -> int | None:
    """검사한 디렉터리가 바뀌지 않도록 한 단계씩 연 채로 내려간다. 심볼릭 링크는 열리지 않는다."""
    current = os.open(root.anchor, _DIRECTORY)
    try:
        _reject_repository(current)
        for name in root.parts[1:]:
            try:
                child = os.open(name, _DIRECTORY, dir_fd=current)
            except FileNotFoundError:
                if not create:
                    os.close(current)
                    return None
                with suppress(FileExistsError):  # 다른 명령이 방금 만들었을 수 있다.
                    os.mkdir(name, 0o700, dir_fd=current)
                _sync(current)
                child = os.open(name, _DIRECTORY, dir_fd=current)
            os.close(current)
            current = child
            _reject_repository(current)
        _require_private(os.fstat(current))
    except BaseException:
        with suppress(OSError):
            os.close(current)
        raise
    return current


def _reject_repository(directory: int) -> None:
    try:
        os.stat(".git", dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("Git 저장소 안에는 작업 기록을 둘 수 없습니다.")


def _require_private(info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError(errno.EPERM, "작업 기록은 본인만 접근할 수 있어야 합니다.")


def _require_file(info: os.stat_result) -> None:
    # 읽는 중에 파일이 교체되면 링크 수가 0이 되므로 2 이상만 거부한다.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise PermissionError(errno.EPERM, "작업 기록은 링크가 아닌 일반 파일이어야 합니다.")
    _require_private(info)


def _open(directory: int, name: str, flags: int) -> int:
    file = os.open(name, flags | _FILE, 0o600, dir_fd=directory)
    try:
        _require_file(os.fstat(file))
    except BaseException:
        os.close(file)
        raise
    return file


@contextmanager
def _locked(directory: int) -> Iterator[None]:
    """잠금 파일은 지우지 않는다. 지우면 두 명령이 서로 다른 파일을 잠글 수 있다."""
    file = _open(directory, LOCK, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(file, fcntl.LOCK_EX)
        if os.fstat(file).st_nlink != 1:
            raise OSError(errno.ESTALE, "잠금 파일이 바뀌었습니다. 다시 실행하세요.")
        yield
    finally:
        os.close(file)


def _load(directory: int) -> list[dict]:
    try:
        file = _open(directory, LEDGER, os.O_RDONLY)
    except FileNotFoundError:
        return []
    with os.fdopen(file, "rb") as stream:
        raw = stream.read()
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        raise ValueError("작업 기록 파일이 손상되었습니다.") from None
    value = loads(text)
    if (
        value.keys() != {"version", "items"}
        or type(value["version"]) is not int
        or value["version"] != VERSION
        or not isinstance(value["items"], list)
    ):
        raise ValueError("지원하지 않는 작업 기록 형식입니다.")
    records.validate(value["items"])
    return value["items"]


def _publish(directory: int, items: list[dict]) -> None:
    content = json.dumps({"version": VERSION, "items": items}, separators=(",", ":")).encode()
    # 이미 있던 파일은 사용자의 것일 수 있어 지우지 않는다. 새 이름으로 직접 만든 파일만 치운다.
    pending = f"{LEDGER}.{secrets.token_hex(8)}.tmp"
    file = _open(directory, pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(file, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, LEDGER, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        with suppress(OSError):
            os.unlink(pending, dir_fd=directory)
        raise


def _sync(directory: int) -> None:
    """O_PATH로 연 디렉터리는 fsync할 수 없어 다시 연다."""
    file = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=directory)
    try:
        os.fsync(file)
    finally:
        os.close(file)
