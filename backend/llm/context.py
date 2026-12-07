import json
from pathlib import Path
from typing import TYPE_CHECKING

from .contracts import Fact

if TYPE_CHECKING:
    from .agent.state import AgentRunState


def load_prompt(name: str) -> str:
    return (Path(__file__).parent / "prompts" / f"{name}.md").read_text(encoding="utf-8")


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ContextBuilder:
    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars

    def analysis(self, state: "AgentRunState") -> str:
        payload = {
            "question": state.original_question,
            "dialogue_context": state.dialogue_context,
            "intent": state.intent.model_dump(mode="json"),
            "clarifications": state.clarifications,
            "remaining_tool_calls": state.remaining_tool_calls,
            "observations": [],
        }
        observations = payload["observations"]
        used = len(encode(payload))
        omitted = 0
        for observation in reversed(state.observations):
            entry = observation.model_dump(mode="json")
            size = len(encode(entry)) + 1
            if size + used > self.max_chars:
                omitted += 1
                continue
            observations.insert(0, entry)
            used += size
        payload["omitted_observations"] = omitted
        return encode(payload)

    def answer(self, question: str, facts: tuple[Fact, ...], assumptions: list[str]) -> str:
        data = {"question": question, "assumptions": assumptions, "facts": []}
        used = len(encode(data))
        for fact in facts:
            item = fact.model_dump(mode="json")
            size = len(encode(item)) + 1
            if size + used > self.max_chars:
                continue
            data["facts"].append(item)
            used += size
        return encode(data)
