from logging import Logger

from ..client import LLMClient
from ..context import encode, load_prompt
from ..contracts import Intent, ProviderRequest


class IntentParser:
    def __init__(self, client: LLMClient, logger: Logger) -> None:
        self._client = client
        self._logger = logger
        self._prompt = load_prompt("intent")

    def parse(self, question: str, dialogue_context: str = "") -> Intent:
        self._logger.debug("[LLM]: Разбор намерения пользователя")
        request = ProviderRequest(
            system=self._prompt,
            prompt=encode({"question": question, "dialogue_context": dialogue_context}),
        )
        return self._client.generate_structured(request, Intent)
