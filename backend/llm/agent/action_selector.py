from pydantic import ValidationError

from .state import AgentRunState
from ..client import LLMClient
from ..context import ContextBuilder, encode, load_prompt
from ..contracts import (ActionResponse, AskUser, CallTool, FinishAnalysis, ProviderRequest, Selection, ToolSpec)
from ..errors import ContractError

CLARIFY = "request_clarification"
FINISH = "finish_analysis"
CONTROL_TOOLS = (
    ToolSpec(
        name=CLARIFY,
        description="Задать вопрос о параметре, который требуется для анализа",
        parameters={
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        name=FINISH,
        description="Завершить анализ и перечислить факты для ответа",
        parameters={
            "type": "object",
            "properties": {"fact_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["fact_ids"],
            "additionalProperties": False,
        },
    ),
)
CONTROL_NAMES = frozenset(tool.name for tool in CONTROL_TOOLS)


def action_schema(tools: tuple[ToolSpec, ...], controls: tuple[ToolSpec, ...]) -> dict:
    branches = []
    for tool in tools:
        params = tool.parameters
        if any(key in encode(params) for key in ('"$ref"', '"$dynamicRef"')):
            params = {"type": "object"}
        fields = {"kind": {"enum": ["call_tool"]}, "tool": {"enum": [tool.name]}, "arguments": params}
        branches.append(action_branch(fields))
    if CLARIFY in {tool.name for tool in controls}:
        branches.append(action_branch({"kind": {"enum": ["ask_user"]}, "question": {"type": "string"}}))
    if FINISH in {tool.name for tool in controls}:
        branches.append(action_branch({
            "kind": {"enum": ["finish"]},
            "fact_ids": {"type": "array", "items": {"type": "string"}},
        }))
    action = branches[0] if len(branches) == 1 else {"anyOf": branches}
    return {"type": "object", "required": ["action"], "properties": {"action": action}, "additionalProperties": False}


def action_branch(fields: dict) -> dict:
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def bind_result_references(state: AgentRunState, tools: tuple[ToolSpec, ...]) -> tuple[ToolSpec, ...]:
    result_ids = state.successful_result_ids()
    available = []
    for tool in tools:
        if not tool.result_refs_field:
            available.append(tool)
            continue
        fields = tool.parameters.get("properties", {})
        ref = fields.get(tool.result_refs_field, {})
        item = ref.get("items", {})
        allowed = result_ids.intersection(item.get("enum", result_ids))
        if not allowed or len(allowed) < ref.get("minItems", 1):
            continue
        ref = {**ref, "items": {**item, "enum": sorted(allowed)}}
        fields = {**fields, tool.result_refs_field: ref}
        available.append(tool.model_copy(update={"parameters": {**tool.parameters, "properties": fields}}))
    return tuple(available)


def prepare_tool_specs(state: AgentRunState, tools: tuple[ToolSpec, ...]) -> tuple[ToolSpec, ...]:
    available = []
    for tool in bind_result_references(state, tools):
        params = tool.parameters
        fields = params.get("properties", {})
        if params.get("additionalProperties") is not False or len(fields) != 1:
            available.append(tool)
            continue
        name, field = next(iter(fields.items()))
        options = field.get("enum")
        if params.get("required") != [name] or not isinstance(options, list):
            available.append(tool)
            continue
        if not all(isinstance(value, str) for value in options):
            available.append(tool)
            continue
        answered = {
            entry.call.arguments[name]
            for entry in state.observations
            if entry.call.name == tool.name
            and entry.result.status in {"ok", "no_data", "forbidden"}
            and isinstance(entry.call.arguments.get(name), str)
        }
        remaining = [value for value in options if value not in answered]
        if remaining:
            available.append(tool.model_copy(update={
                "parameters": {**params, "properties": {name: {**field, "enum": remaining}}},
            }))
    return tuple(available)


def available_actions(state: AgentRunState,
                      tools: tuple[ToolSpec, ...]) -> tuple[tuple[ToolSpec, ...], tuple[ToolSpec, ...]]:
    callable_tools = (prepare_tool_specs(state, tools) if state.remaining_tool_calls else ())
    controls = []
    if state.can_clarify(bool(callable_tools)):
        controls.append(CONTROL_TOOLS[0])
    fact_ids = {fact.fact_id for fact in state.facts()}
    if fact_ids and (state.intent.mode != "what_if" or state.has_scenario(fact_ids)):
        controls.append(CONTROL_TOOLS[1])
    return callable_tools, tuple(controls)


class StructuredActionSelector:
    def __init__(self, client: LLMClient, context: ContextBuilder) -> None:
        self._client = client
        self._context = context
        self._prompt = load_prompt("next_action")

    def next_action(self, state: AgentRunState, tools: tuple[ToolSpec, ...], feedback: str = "") -> Selection:
        tools, controls = available_actions(state, tools)
        contracts = encode([tool.function_definition() for tool in tools])
        request = ProviderRequest(
            system=self._prompt + (
                "\nФормат действия: JSON с единственным полем action. "
                "kind=call_tool принимает tool и arguments; "
                "kind=ask_user принимает question; "
                "kind=finish принимает fact_ids. "
                "Включай только поля выбранного действия."
            ),
            prompt=(self._context.analysis(state) + "\nИнструменты: " + contracts),
            output_schema=action_schema(tools, controls),
            feedback=feedback,
        )
        response = self._client.generate_structured(request, ActionResponse)
        return Selection(action=response.action)


class NativeActionSelector:
    def __init__(self, client: LLMClient, context: ContextBuilder) -> None:
        self._client = client
        self._context = context
        self._prompt = load_prompt("next_action")

    def next_action(self, state: AgentRunState, tools: tuple[ToolSpec, ...], feedback: str = "") -> Selection:
        tools, controls = available_actions(state, tools)
        size = len(state.native_prompt) + sum(len(item.model_dump_json()) for item in state.native_history)
        active_names = {tool.name for tool in tools}
        if (not state.native_history or size > self._context.max_chars
            or any(item.tool_name not in active_names for item in state.native_history)):
            state.native_history.clear()
            state.native_prompt = self._context.analysis(state)
        request = ProviderRequest(
            system=self._prompt + (
                "\nВерни один нативный вызов. Для уточнения используй "
                "request_clarification, для завершения — finish_analysis."
            ),
            prompt=state.native_prompt,
            tools=tools + controls,
            history=tuple(state.native_history),
            feedback=feedback,
        )
        reply = self._client.complete(request)
        if len(reply.calls) != 1 or reply.assistant is None:
            raise ContractError("Expected exactly one native function call")
        call = reply.calls[0]
        try:
            if call.name == CLARIFY:
                action = AskUser(kind="ask_user", **call.arguments)
            elif call.name == FINISH:
                action = FinishAnalysis(kind="finish", **call.arguments)
            else:
                action = CallTool(kind="call_tool", tool=call.name, arguments=call.arguments)
        except (TypeError, ValidationError):
            raise ContractError("Invalid native action arguments") from None
        return Selection(action=action, reply=reply)
