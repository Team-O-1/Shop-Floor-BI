from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Intent(Contract):
    mode: Literal["report", "diagnose", "compare", "what_if", "clarify"]
    subject: str = ""
    period: str = ""
    change: str = ""
    metrics: tuple[str, ...] = ()
    group_by: tuple[str, ...] = ()
    comparison: str = ""
    filters: dict[str, JsonValue] = Field(default_factory=dict)
    question: str = ""


class ToolSpec(Contract):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    description: str
    parameters: dict[str, Any]
    result_refs_field: str | None = None

    def function_definition(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"result_refs_field"})


class ToolCall(Contract):
    name: str
    arguments: dict[str, JsonValue]


class ToolContext(Contract):

    run_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    session_id: str | None = None
    scope_ids: tuple[str, ...] = ()


class Fact(Contract):
    fact_id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    value: str | int | float | bool | None
    unit: str = ""
    source_ids: tuple[str, ...] = ()


class ToolResult(Contract):
    result_id: str = Field(min_length=1)
    status: Literal["ok", "no_data", "incomplete", "forbidden", "failed"]
    kind: Literal["query", "diagnosis", "scenario", "knowledge"]
    facts: tuple[Fact, ...] = ()
    period: str = ""
    notes: tuple[str, ...] = ()


class CallTool(Contract):
    kind: Literal["call_tool"]
    tool: str
    arguments: dict[str, JsonValue]


class AskUser(Contract):
    kind: Literal["ask_user"]
    question: str = Field(min_length=1, max_length=600)


class FinishAnalysis(Contract):
    kind: Literal["finish"]
    fact_ids: tuple[str, ...] = ()


AgentAction = Annotated[CallTool | AskUser | FinishAnalysis, Field(discriminator="kind")]


class ActionResponse(Contract):
    action: AgentAction


class SqlRequest(Contract):
    question: str
    schema_context: str
    allowed_parameters: tuple[str, ...] = ()
    expected_columns: tuple[str, ...] = ()
    dialect: str = "postgres"
    feedback: str = ""


class SqlCandidate(Contract):
    sql: str = Field(min_length=1, max_length=20_000)
    parameters: tuple[str, ...]
    columns: tuple[str, ...]


class AnswerSection(Contract):
    kind: Literal["summary", "evidence", "scenario", "recommendations"]
    fact_ids: tuple[str, ...] = Field(min_length=1)


class AnswerDraft(Contract):
    sections: tuple[AnswerSection, ...] = Field(min_length=1, max_length=6)


class Observation(Contract):
    call: ToolCall
    result: ToolResult


class Checkpoint(Contract):
    context: ToolContext
    original_question: str
    intent: Intent
    pending_question: str
    dialogue_context: str = ""
    observations: tuple[Observation, ...] = ()
    clarifications: tuple[str, ...] = ()


class AgentInput(Contract):
    question: str = Field(min_length=1, max_length=8_000)
    context: ToolContext
    dialogue_context: str = Field(default="", max_length=12_000)
    checkpoint: Checkpoint | None = None


class TraceEvent(Contract):
    tool: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    status: str
    result_id: str | None = None


class AgentResult(Contract):
    status: Literal["ok", "clarification", "partial", "error"]
    text: str
    answer_source: Literal["model", "tool"] | None = None
    intent: Intent | None = None
    facts: tuple[Fact, ...] = ()
    notes: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    trace: tuple[TraceEvent, ...] = ()
    checkpoint: Checkpoint | None = None


class NativeExchange(Contract):
    provider: str
    assistant: dict[str, Any]
    tool_name: str
    result: ToolResult


class ProviderRequest(Contract):
    system: str
    prompt: str
    output_schema: dict[str, Any] | None = None
    tools: tuple[ToolSpec, ...] = ()
    history: tuple[NativeExchange, ...] = ()
    feedback: str = ""


class ProviderReply(Contract):
    text: str = ""
    calls: tuple[ToolCall, ...] = ()
    provider: str = ""
    assistant: dict[str, Any] | None = None
    model: str = ""
    usage: dict[str, Any] = Field(default_factory=dict)


class Selection(Contract):
    action: AgentAction
    reply: ProviderReply | None = None
