from typing import TYPE_CHECKING, Protocol

from .contracts import (ProviderReply, ProviderRequest, Selection, ToolCall, ToolContext, ToolResult, ToolSpec)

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


class ActionSelector(Protocol):
    def next_action(self, state: "AgentRunState", tools: tuple[ToolSpec, ...], feedback: str = "") -> Selection:
        ...
