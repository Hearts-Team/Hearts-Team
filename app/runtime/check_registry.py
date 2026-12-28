"""프로세스 안에서 제안별 실행 입력을 고정하고 마지막 사용이 끝나면 회수한다."""

import asyncio
import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from app.contracts import Scope
from app.contracts.operations import ResourceReadError

from .checks import ProposalNotRegistered

if TYPE_CHECKING:
    from .check_requests import CheckInputs

type ProposalKey = tuple[Scope, UUID]
logger = logging.getLogger(__name__)
_SWEEP_SECONDS = 60
# 회수된 키를 잊고 다른 입력을 허용하지 않도록 등록부 전체의 이력도 제한한다.
_MAX_KEYS = 65_536


def _fingerprint(key: ProposalKey) -> bytes:
    owner, pid = key
    return hashlib.sha256(
        owner.user_id.bytes
        + owner.assistant_id.bytes
        + (owner.account_id.bytes if owner.account_id else b"")
        + pid.bytes
    ).digest()


@dataclass(frozen=True)
class _Registration:
    inputs: "CheckInputs"
    until: datetime


class ProposalRegistry:
    """하나의 서버 이벤트 루프에서만 등록한다. 정리 중에는 외부 조회를 하지 않는다."""

    def __init__(
        self,
        proposals: Mapping[ProposalKey, "CheckInputs"] | None = None,
        *,
        capacity: int = 1024,
    ):
        if not 1 <= capacity <= _MAX_KEYS:
            raise ValueError("등록 가능한 제안 수를 확인해 주세요.")
        self._capacity = capacity
        self._registered: dict[ProposalKey, _Registration] = {}
        self._retired: set[bytes] = set()
        self._reserved: set[ProposalKey] = set()
        self._capacity_warning = False
        self._history_warning = False
        self._snapshot: Callable[[], tuple[datetime, set[ProposalKey]]] | None = None
        self._timer: asyncio.TimerHandle | None = None
        for (owner, pid), inputs in (proposals or {}).items():
            self.register(owner, pid, inputs)

    def register(
        self,
        owner: Scope,
        proposal_id: UUID,
        inputs: "CheckInputs",
        *,
        expires_at: datetime | None = None,
    ) -> None:
        key = owner, proposal_id
        previous = self._registered.get(key)
        if previous and previous.inputs is inputs:
            return  # 같은 객체를 다시 등록해도 처음 정한 기한을 연장하지 않는다.
        if previous or _fingerprint(key) in self._retired:
            raise ValueError("이미 등록된 제안의 실행 입력을 교체할 수 없습니다.")
        if not self._has_room(key):
            self.collect()
            if not self._has_room(key):
                raise ResourceReadError("unavailable")
        until = inputs.limits.dial_before
        if expires_at is not None:
            until = min(until, expires_at)
        self._registered[key] = _Registration(inputs, until)
        self._reserved.discard(key)
        self._warn_if_needed()

    def _has_room(self, key: ProposalKey) -> bool:
        # 복원 원본을 먼저 받는다. 복원 대상이 한도보다 많아도 한도 안에서 재개할 수 있다.
        used = len(self._registered)
        if key not in self._reserved:
            used += len(self._reserved)
        return used < self._capacity and used + len(self._retired) < _MAX_KEYS

    def _warn_if_needed(self) -> None:
        used = len(self._registered) + len(self._reserved)
        near_capacity = used * 10 >= self._capacity * 9
        if near_capacity and not self._capacity_warning:
            logger.warning("제안 등록부 용량 90%% 도달 (복원 포함 %d/%d)", used, self._capacity)
        self._capacity_warning = near_capacity
        if not self._history_warning and (used + len(self._retired)) * 10 >= _MAX_KEYS * 9:
            logger.warning("제안 등록부 누적 키 한도 90%% 도달 (한도 %d)", _MAX_KEYS)
            self._history_warning = True

    def _get(self, owner: Scope, proposal_id: UUID) -> _Registration:
        try:
            return self._registered[owner, proposal_id]
        except KeyError:
            raise ProposalNotRegistered from None

    def lookup(self, owner: Scope, proposal_id: UUID) -> "CheckInputs":
        # 이미 접수한 실행은 신규 접수 기한 뒤에도 원래 입력을 쓴다.
        return self._get(owner, proposal_id).inputs

    def accept_until(self, owner: Scope, proposal_id: UUID) -> datetime:
        return self._get(owner, proposal_id).until

    def start(self, snapshot: Callable[[], tuple[datetime, set[ProposalKey]]]) -> None:
        # 복원 중에는 아직 모든 참조를 알 수 없으므로 복원 완료 뒤에만 정리를 시작한다.
        if self._snapshot is not None:
            raise RuntimeError("사용 중인 제안 등록부입니다.")
        self._snapshot = snapshot
        try:
            self._sweep()
        except Exception:
            self.stop(snapshot)
            raise

    def stop(self, snapshot: Callable[[], tuple[datetime, set[ProposalKey]]]) -> None:
        if self._snapshot != snapshot:
            return
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._snapshot = None
        self._reserved.clear()

    def _sweep(self) -> None:
        try:
            self.collect()
        finally:
            self._timer = asyncio.get_running_loop().call_later(_SWEEP_SECONDS, self._sweep)

    def collect(self) -> None:
        if self._snapshot is None:
            return
        now, retained = self._snapshot()
        for key, entry in tuple(self._registered.items()):
            if now >= entry.until and key not in retained:
                self._retired.add(_fingerprint(key))
                del self._registered[key]
        # 복원과 제공자 등록 사이에 신규 제안이 기존 승인·재조회의 자리를 차지하지 않는다.
        self._reserved = retained.difference(self._registered)
        self._warn_if_needed()
