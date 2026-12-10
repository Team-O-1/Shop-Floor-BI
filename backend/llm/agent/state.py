from dataclasses import dataclass, field

from ..contracts import (Checkpoint, Fact, Intent, NativeExchange, Observation, ToolContext, TraceEvent)


@dataclass
class AgentRunState:
    context: ToolContext
    original_question: str
    intent: Intent
    remaining_tool_calls: int
    dialogue_context: str = ""
    observations: list[Observation] = field(default_factory=list)
    clarifications: list[str] = field(default_factory=list)
    trace: list[TraceEvent] = field(default_factory=list)
    native_history: list[NativeExchange] = field(default_factory=list)
    native_prompt: str = ""

    def facts(self) -> tuple[Fact, ...]:
        items = {}
        for observation in self.observations:
            if observation.result.status in {"ok", "incomplete"}:
                for fact in observation.result.facts:
                    items[fact.fact_id] = fact
        return tuple(items.values())

    def successful_result_ids(self) -> set[str]:
        return {entry.result.result_id for entry in self.observations if entry.result.status == "ok"}

    def scenario_fact_ids(self, matches: set[str]) -> set[str]:
        required = set()
        for observation in self.observations:
            result = observation.result
            if result.kind == "scenario" and result.status == "ok":
                ids = {fact.fact_id for fact in result.facts}
                if ids & matches:
                    required.update(ids)
        return required

    def has_scenario(self, fact_ids: set[str]) -> bool:
        return bool(self.scenario_fact_ids(fact_ids))

    def can_clarify(self, has_tools: bool) -> bool:
        return (
            not has_tools or not self.remaining_tool_calls
            or any(entry.result.status != "ok" for entry in self.observations)
        )

    def checkpoint(self, question: str) -> Checkpoint:
        return Checkpoint(
            context=self.context,
            original_question=self.original_question,
            intent=self.intent,
            pending_question=question,
            dialogue_context=self.dialogue_context,
            observations=tuple(self.observations),
            clarifications=tuple(self.clarifications),
        )
