from __future__ import annotations

from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from pydantic import JsonValue

from backend.llm.contracts import (
    ProviderReply,
    ProviderRequest,
    Selection,
    ToolCall,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from backend.tools.base import DEFAULT_MAX_RESULT_CHARS, ToolHandler
from backend.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from .agent.state import AgentRunState


class LLMProvider(Protocol):
    def complete(self, request: ProviderRequest) -> ProviderReply:
        ...

    def close(self) -> None:
        ...


class ToolGateway(Protocol):
    def list_tools(self, context: ToolContext) -> tuple[ToolSpec, ...]:
        ...

    def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        ...


class RegistryToolGateway:
    def __init__(
        self,
        registry: ToolRegistry | None = None,
        *,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        self._registry = registry or ToolRegistry(max_result_chars=max_result_chars)

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    def register(self, tool: ToolHandler) -> None:
        self._registry.register(tool)

    def list_tools(self, context: ToolContext) -> tuple[ToolSpec, ...]:
        return self._registry.list_specs(context)

    def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        args: dict[str, JsonValue] = dict(call.arguments)
        normalized_call = ToolCall(name=call.name, arguments=args)
        try:
            return self._registry.execute(normalized_call, context)
        except Exception:
            return ToolResult(
                result_id=uuid4().hex,
                status="failed",
                kind="query",
                facts=(),
                notes=(f"Ошибка при вызове инструмента '{call.name}'.",),
            )


class ActionSelector(Protocol):
    def next_action(
        self,
        state: "AgentRunState",
        tools: tuple[ToolSpec, ...],
        feedback: str = "",
    ) -> Selection:
        ...
