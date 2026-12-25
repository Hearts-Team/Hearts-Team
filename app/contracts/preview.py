"""실행 소유자에게 보여 주는 읽기 전용 정보. 실행 인자와 승인 권한은 담지 않는다."""

from typing import Literal

from pydantic import Field, PositiveInt

from ._base import Contract, NonBlank
from .result import TaskStatus, ToolOutcome
from .task import TaskSource


class PreviewField(Contract, frozen=True):
    label: NonBlank = Field(max_length=80)
    value: NonBlank = Field(max_length=4000)


class TaskPreview(Contract, frozen=True):
    """요청의 출처와 지금까지 확인한 업무 종류."""

    title: NonBlank = Field(max_length=100)
    source: TaskSource
    fields: tuple[PreviewField, ...] = Field(default=(), max_length=32)


class ProgressPreview(Contract, frozen=True):
    """실행 중인 단계. 동시에 실행하는 도구는 각각 한 행으로 표시한다."""

    title: NonBlank = Field(max_length=100)
    stage: Literal[
        "queued",
        "preparing",
        "model",
        "tool",
        "waiting_approval",
        "waiting_clarification",
        "resuming",
    ]
    fields: tuple[PreviewField, ...] = Field(default=(), max_length=32)


class ToolResultField(PreviewField):
    """도구별 결과. 같은 도구를 다시 호출해도 순번으로 구분한다."""

    call_index: PositiveInt
    outcome: ToolOutcome


class ResultPreview(Contract, frozen=True):
    """실행 종료 상태와 실제 도구의 처리 결과를 구분한다."""

    title: NonBlank = Field(max_length=100)
    status: Literal[
        TaskStatus.COMPLETED, TaskStatus.PARTIAL_FAILED, TaskStatus.FAILED, TaskStatus.CANCELLED
    ]
    fields: tuple[ToolResultField, ...] = Field(default=(), max_length=32)
    notice: NonBlank | None = Field(default=None, max_length=1000)
