"""One model judgment over an already selected public browser observation (GW-06 B02)."""

import asyncio
from collections.abc import Callable
from copy import deepcopy
from enum import StrEnum

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage

from . import gateway
from .bedrock_limiter import WaitBudget
from .config import ModelRole
from .usage import UsageTracker, active_usage


class BrowserRead(StrEnum):
    STEP = "read_step"
    PLAN = "read_plan"


_NAMES = {BrowserRead.STEP: "NextStep", BrowserRead.PLAN: "NextPlan"}


class InvalidBrowserPlan(ValueError):
    """A missing, incomplete, ambiguous or stale choice cannot authorize an action."""


class _ForcedRead(gateway.ToolBindings):
    """Never reuse a tool binding across observations, even on the same SDK client."""

    def __init__(self, output: BrowserRead, spec: dict):
        if not isinstance(output, BrowserRead) or spec.get("name") != _NAMES[output]:
            raise InvalidBrowserPlan
        super().__init__([deepcopy(spec)])
        self.name = _NAMES[output]

    def bind(self, model):
        # A provider without forced tool choice must fail before sending.
        return model.bind_tools(list(self.tools), tool_choice=self.name)


def _arguments(reply: BaseMessage, name: str) -> dict:
    if not isinstance(reply, AIMessage) or isinstance(reply, AIMessageChunk):
        raise InvalidBrowserPlan
    meta = reply.response_metadata
    termination = (meta.get("stopReason"), meta.get("status"))
    if (
        termination not in (("tool_use", None), (None, "completed"))
        or meta.get("normalized_finish_reason") not in (None, "tool_call")
        or meta.get("incomplete_details") is not None
        or reply.additional_kwargs.get("refusal") is not None
        or reply.invalid_tool_calls
        or len(reply.tool_calls) != 1
    ):
        raise InvalidBrowserPlan
    call = reply.tool_calls[0]
    identifier = call.get("id")
    if (
        call.get("name") != name
        or not isinstance(identifier, str)
        or not identifier.strip()
        or not isinstance(call.get("args"), dict)
    ):
        raise InvalidBrowserPlan
    # tool_calls omits provider-side tools and individual completion status.
    # Both SDKs also retain the original tool block in list-form content.
    if isinstance(reply.content, list):
        blocks = [
            block
            for block in reply.content
            if isinstance(block, dict)
            and block.get("type") not in ("text", "reasoning", "reasoning_content")
        ]
        if len(blocks) != 1 or blocks[0].get("name") != name:
            raise InvalidBrowserPlan
        block = blocks[0]
        if meta.get("status") == "completed":
            if (
                block.get("type") != "function_call"
                or block.get("status") != "completed"
                or block.get("call_id") != identifier
            ):
                raise InvalidBrowserPlan
        elif (
            block.get("type") != "tool_use"
            or block.get("id") != identifier
            or block.get("input") != call["args"]
        ):
            raise InvalidBrowserPlan
    # Only the browser can check the proposed arguments against its live observation.
    return call["args"]


def build_browser_model():
    return gateway.build(ModelRole.BROWSER_PLAN)


class BrowserGateway:
    """Local adapter. SDK objects, send guards and accounting stay on this server."""

    def __init__(self, model_factory=build_browser_model):
        self._factory = model_factory
        self._model = None
        self._local_usage = None

    async def choose(
        self,
        *,
        output: BrowserRead,
        spec: dict,
        messages: list[BaseMessage],
        check_current: Callable[[], None],
    ) -> dict:
        binding = _ForcedRead(output, spec)
        check_current()
        if self._factory is not build_browser_model and self._model is None:
            self._model = await asyncio.to_thread(self._factory)
            if self._model is None:
                raise InvalidBrowserPlan
        # Production clients are selected and cached by gateway.resolve. Preserve
        # the same accounting context for direct calls outside an active Runtime.
        usage = active_usage.get()
        if usage is None:
            if self._local_usage is None:
                self._local_usage = UsageTracker()
            usage = self._local_usage
        reply = await gateway.invoke(
            role=ModelRole.BROWSER_PLAN,
            model=self._model,
            context=usage,
            tools=binding,
            messages=messages,
            budget=WaitBudget(before_send=check_current),
            delays=(),
        )
        check_current()
        return _arguments(reply, binding.name)
