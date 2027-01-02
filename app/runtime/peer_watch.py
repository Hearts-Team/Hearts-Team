"""전용 Unix 소켓을 연 프로세스의 종료만 커널에서 확인한다."""

import os
import select
import socket
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID, uuid4


def peer_pid(writer) -> int:
    sock = writer.get_extra_info("socket")
    if sys.platform == "linux":
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        pid, uid, _ = struct.unpack("iII", credentials)
        if uid != os.geteuid():
            raise ValueError("다른 실행 계정의 배정기입니다.")
        return pid
    if sys.platform == "darwin":
        # Darwin sys/un.h의 SOL_LOCAL, LOCAL_PEERPID는 Python에 노출되지 않는다.
        return sock.getsockopt(0, 0x002)
    raise OSError("process watch unavailable")


@dataclass
class PeerWatch:
    pid: int
    poll: Callable[[], bool]
    close: Callable[[], None]
    proof: UUID = field(default_factory=uuid4)
    pending: int = 0
    exited: bool = False

    def finished(self) -> bool:
        # kqueue의 한 번뿐인 종료 통지를 DB 재시도와 작업 정리 중에도 유지한다.
        if not self.exited:
            self.exited = self.poll()
        return self.exited


def observe(writer) -> PeerWatch | None:
    pid = peer_pid(writer)
    if pid <= 0:
        raise OSError("no peer process")
    if pid == os.getpid():
        return None
    if sys.platform == "linux" and hasattr(os, "pidfd_open"):
        poller = select.poll()
        fd = os.pidfd_open(pid)
        try:
            poller.register(fd, select.POLLIN)
        except Exception:
            os.close(fd)
            raise

        def exited():
            return any(flags & select.POLLIN for _, flags in poller.poll(0))

        return PeerWatch(pid, exited, lambda: os.close(fd))
    if sys.platform == "darwin":
        event = select.kevent(
            pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            fflags=select.KQ_NOTE_EXIT,
        )
        queue = select.kqueue()
        try:
            queue.control([event], 0, 0)
        except OSError:
            queue.close()
            raise

        def process_exited():
            return any(
                e.ident == pid
                and e.filter == select.KQ_FILTER_PROC
                and not e.flags & select.KQ_EV_ERROR
                and e.fflags & select.KQ_NOTE_EXIT
                for e in queue.control(None, 1, 0)
            )

        return PeerWatch(pid, process_exited, queue.close)
    raise OSError("process watch unavailable")
