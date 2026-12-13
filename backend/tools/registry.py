from __future__ import annotations

from collections.abc import Iterable, Sequence
import logging

from backend.llm.contracts import ToolCall, ToolContext, ToolResult, ToolSpec
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    RESERVED_CONTROL_NAMES,
    TOOL_NAME_RE,
    ToolDependencyError,
    ToolError,
    ToolHandler,
    ToolKind,
    ToolNotFoundError,
    ToolRegistrationError,
    build_safe_error_result,
    fit_tool_result_to_limit,
    validate_tool_arguments,
    validate_tool_spec,
)

logger = logging.getLogger(__name__)
_PROBE_CONTEXT = ToolContext(run_id="__probe__", principal_id="__probe__", scope_ids=())


class ToolRegistry:
    """Validated registry of Block 4 tools producing ToolSpec and bounded ToolResult objects."""

    def __init__(
        self,
        tools: Sequence[ToolHandler] = (),
        *,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        if max_result_chars < 256:
            raise ValueError("max_result_chars must be at least 256")
        self._max_result_chars = max_result_chars
        self._tools: dict[str, ToolHandler] = {}
        self.register_many(tools)

    @property
    def names(self) -> tuple[str, ...]:
        """Return registered tool names in registration order."""
        return tuple(self._tools.keys())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._tools

    def register(self, tool: ToolHandler) -> None:
        """Register a single tool after validating its name, uniqueness, and ToolSpec."""
        name = getattr(tool, "name", "")
        if not isinstance(name, str) or not TOOL_NAME_RE.match(name):
            raise ToolRegistrationError(f"Invalid tool name: {name!r}")
        if name in RESERVED_CONTROL_NAMES:
            raise ToolRegistrationError(f"Tool name '{name}' conflicts with reserved control actions")
        if name in self._tools:
            raise ToolRegistrationError(f"Tool '{name}' is already registered")

        spec = tool.spec(_PROBE_CONTEXT)
        if spec.name != name:
            raise ToolRegistrationError(
                f"Tool '{name}' returned mismatched spec name '{spec.name}'"
            )
        validate_tool_spec(spec)
        self._tools[name] = tool

    def register_many(self, tools: Iterable[ToolHandler]) -> None:
        """Register multiple tools sequentially."""
        for tool in tools:
            self.register(tool)

    def get(self, name: str) -> ToolHandler:
        """Return a registered tool handler by name or raise ToolNotFoundError."""
        tool = self._tools.get(name)
        if tool is None:
            raise ToolNotFoundError(name)
        return tool

    def list_specs(self, context: ToolContext) -> tuple[ToolSpec, ...]:
        """Build and validate ToolSpec tuple for the given execution context."""
        specs: list[ToolSpec] = []
        for name, tool in self._tools.items():
            spec = tool.spec(context)
            if spec.name != name:
                raise ToolRegistrationError(
                    f"Tool '{name}' returned mismatched spec name '{spec.name}'"
                )
            validate_tool_spec(spec)
            specs.append(spec)
        return tuple(specs)

    def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        """Validate arguments, invoke the target tool, and enforce size and error safety."""
        tool = self._tools.get(call.name)
        if tool is None:
            return build_safe_error_result(
                call.name,
                call.arguments,
                context,
                kind="query",
                safe_message=f"Инструмент '{call.name}' не зарегистрирован.",
                status="failed",
                discriminator="ToolNotFoundError",
                max_chars=self._max_result_chars,
            )

        kind: ToolKind = getattr(tool, "kind", "query")
        mark_incomplete = bool(getattr(tool, "mark_incomplete_on_truncate", True))
        try:
            spec = tool.spec(context)
            if spec.name != tool.name:
                raise ToolRegistrationError(
                    f"Tool '{tool.name}' returned mismatched spec name '{spec.name}'"
                )
            validate_tool_spec(spec)
            validated_args = validate_tool_arguments(spec, call.arguments)
            result = tool.execute(validated_args, context)
            if not isinstance(result, ToolResult):
                raise ToolDependencyError("Инструмент вернул некорректный формат результата.")
            return fit_tool_result_to_limit(
                result,
                max_chars=self._max_result_chars,
                mark_incomplete_on_truncate=mark_incomplete,
            )
        except ToolError as err:
            return build_safe_error_result(
                call.name,
                call.arguments,
                context,
                kind=kind,
                safe_message=err.safe_message,
                status=err.status,
                discriminator=type(err).__name__,
                max_chars=self._max_result_chars,
            )
        except Exception as exc:
            logger.warning("[Tools]: Сбой реестра при вызове %s (%s)", call.name, type(exc).__name__)
            return build_safe_error_result(
                call.name,
                call.arguments,
                context,
                kind=kind,
                safe_message="Инструмент не смог подготовить результат.",
                status="failed",
                discriminator=type(exc).__name__,
                max_chars=self._max_result_chars,
            )
