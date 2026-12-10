from ..agent.state import AgentRunState
from ..client import LLMClient
from ..context import ContextBuilder, load_prompt
from ..contracts import AnswerDraft, Fact, ProviderRequest
from ..errors import ContractError

HEADINGS = {
    "summary": "Результат",
    "evidence": "Данные",
    "scenario": "Расчёт сценария",
    "recommendations": "Рекомендации из источников",
}


class AnswerComposer:
    def __init__(self, client: LLMClient, context: ContextBuilder) -> None:
        self._client = client
        self._context = context
        self._prompt = load_prompt("answer")

    def compose(self, state: AgentRunState, facts: tuple[Fact, ...]) -> tuple[str, tuple[Fact, ...]]:
        request = ProviderRequest(
            system=self._prompt,
            prompt=self._context.answer(state.original_question, facts, state.clarifications),
        )
        draft = self._client.generate_structured(request, AnswerDraft)
        by_id = {fact.fact_id: fact for fact in facts}
        sections = []
        rendered = set()
        for section in draft.sections:
            if any(fact_id not in by_id for fact_id in section.fact_ids):
                raise ContractError("Answer references an unknown fact")
            if section.kind == "recommendations":
                allowed = {
                    fact.fact_id
                    for observation in state.observations
                    if observation.result.kind == "knowledge"
                    and observation.result.status == "ok"
                    for fact in observation.result.facts
                }
                if set(section.fact_ids) - allowed:
                    raise ContractError("Recommendation has no source")
            lines = []
            for fact_id in section.fact_ids:
                if fact_id not in rendered:
                    lines.append(render_fact(by_id[fact_id]))
                    rendered.add(fact_id)
            if lines:
                body = "\n".join(f"- {line}" for line in lines)
                sections.append(f"**{HEADINGS[section.kind]}**\n{body}")
        if state.intent.mode == "what_if":
            required = state.scenario_fact_ids(set(by_id))
            if not required or not required <= rendered:
                raise ContractError("Answer omits scenario facts")
        return "\n\n".join(sections), tuple(fact for fact in facts if fact.fact_id in rendered)


def render_fact(fact: Fact) -> str:
    value = "нет данных" if fact.value is None else str(fact.value)
    unit = f" {fact.unit}" if fact.value is not None and fact.unit else ""
    return f"{fact.label} — {value}{unit}"


def render_plain(facts: tuple[Fact, ...]) -> str:
    return "\n".join(f"- {render_fact(fact)}" for fact in facts)
