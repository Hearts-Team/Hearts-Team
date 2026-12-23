"""각 모듈이 다른 모듈에 제공하는 인터페이스."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from langchain_core.tools import BaseTool
from pydantic import JsonValue

from .action import Action
from .result import ToolResult

Arguments = dict[str, JsonValue]


@dataclass(frozen=True, kw_only=True)
class ToolSpec:
    """runtime에 도구를 등록하는 규격. runtime은 도구 이름 대신 이 값만 보고 처리한다.

    needs_approval에는 기본값이 없다. 승인 여부를 적지 않은 도구는 등록할 수 없다.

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
