"""각 모듈이 다른 모듈에 제공하는 인터페이스."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from langchain_core.tools import BaseTool
from pydantic import JsonValue

from .action import Action
from .result import ToolOutcome, ToolResult

Arguments = dict[str, JsonValue]


class StepStop(Exception):
    """단계 실행을 마치고 도구가 알아볼 수 있는 중단 사유를 finish에 전달한다."""


class StepDriver(Protocol):
    """호출 하나의 임시 자원. 실제 명령과 관찰 자료는 이 객체에만 둔다."""

    @property
    def model_calls(self) -> int: ...

    async def plan_one(self) -> str | None:
        """명령 하나를 준비하고 공개 가능한 동작 종류만 반환한다. None이면 종료."""
        ...

    async def act_one(self) -> None:
        """준비한 명령을 한 번만 보내고 관찰 결과를 보관한다."""
        ...

    def verify_one(self) -> bool:
        """방금 받은 관찰을 검증한다. 더 실행할 필요가 없으면 True."""
        ...

    async def finish(self, reason: str | None) -> tuple[str, ToolOutcome] | str:
        """모델에 보낼 내용과 확인된 결과를 반환한다. 문자열만 반환하면 결과는 미확인이다."""
        ...

    async def close(self) -> None: ...


@dataclass(frozen=True, kw_only=True)
class StepSpec:
    """create(검증된 인자, 사용한 행동 수, 사용한 모델 호출 수)는 I/O 없이 생성한다."""

    create: Callable[[Arguments, int, int], StepDriver]
    max_steps: int
    timeout: float
    # 세션 유실 후 처음부터 재관찰해도 안전한 공개 조회만 허용한다.
    allow_reopen: bool = False

    def __post_init__(self):
        if self.max_steps < 1 or self.timeout <= 0:
            raise ValueError("단계 수와 제한 시간은 양수여야 합니다.")


@dataclass(frozen=True, kw_only=True)
class ToolSpec:
    """runtime에 도구를 등록하는 규격. runtime은 도구 이름 대신 이 값만 보고 처리한다.

    needs_approval에는 기본값이 없다. 승인 여부를 적지 않은 도구는 등록할 수 없다.

    일반 조회는 content_and_artifact 형식으로 (내용, ToolOutcome)을 반환할 수 있다.
    승인이 필요한 도구는 `action: Annotated[Action, InjectedToolArg]` 인자를 받고 ToolResult를
    반환한다. 이 인자는 모델에 보이지 않으며, 사용자가 승인한 값과 operation_id가 담긴다.
    """

    tool: BaseTool
    needs_approval: bool
    # 승인안을 만들기 전에 인자를 검사하고 정리한다. ValueError의 문구는 모델에 전달된다.
    prepare: Callable[[Arguments], Arguments] | None = None
    # 승인 시 사용자 수정이 허용되는 도구만 등록한다. 허용 항목과 최종 값을 함께 검사한다.
    revise: Callable[[Arguments, dict[str, str]], Arguments] | None = None
    # 실행 도중 서버가 재시작됐을 때 다시 실행하지 않고 결과만 확인한다. 없으면 unknown으로 처리한다.
    recover: Callable[[Action], Awaitable[ToolResult]] | None = None
    stepper: StepSpec | None = None

    def __post_init__(self):
        if self.stepper is not None and self.needs_approval:
            raise ValueError("단계 실행은 승인 없이 가능한 조회 도구에만 지원합니다.")
