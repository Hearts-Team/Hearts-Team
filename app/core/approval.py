"""현재 승인 도구의 전송 조건. 도구 내부에서 준비를 기다렸다면 전송 직전에 다시 검사한다."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

from app.contracts import Action, Approval
from app.contracts.interfaces import ActionConflict

from .policy_access import same_arguments


class ChangeBlocked(ActionConflict):
    """전송 전에 확인한 중단 사유. 사용자에게 전달할 고정 문구만 사용한다."""


@dataclass(frozen=True)
class _Permit:
    action: Action
    execute_before: datetime
    stopped: asyncio.Event


_active: ContextVar[_Permit | None] = ContextVar("approved_change", default=None)


@contextmanager
def approved_change(approval: Approval, stopped: asyncio.Event):
    # Agent의 승인 카드 유효기간을 최초 전송 상한으로 쓴다. 도구로 넘기는 복사본과 분리한다.
    permit = _Permit(approval.action.model_copy(deep=True), approval.expires_at, stopped)
    token = _active.set(permit)
    try:
        yield
    finally:
        _active.reset(token)


def check_change(action: Action) -> None:
    """도구 호출, 실행권 획득 후, 외부 요청 직전에 호출한다. 결과 조회에는 적용하지 않는다."""
    permit = _active.get()
    if permit is None:  # 수동 통화처럼 Agent와 독립된 호출은 자체 승인 절차를 따른다.
        return
    if permit.stopped.is_set():
        raise ChangeBlocked("실행이 중지되어 요청을 보내지 않았습니다.")
    if permit.action != action or not same_arguments(permit.action.arguments, action.arguments):
        raise ChangeBlocked("승인한 내용이 달라 요청을 보내지 않았습니다.")
    if datetime.now(UTC) >= permit.execute_before:
        raise ChangeBlocked("실행 기한이 지나 요청을 보내지 않았습니다.")
