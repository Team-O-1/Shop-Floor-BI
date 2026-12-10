from logging import Logger
from hashlib import sha256
from time import monotonic
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .contracts import ProviderReply, ProviderRequest
from .errors import (AuthenticationError, ContractError, ProviderError, RateLimitError, TransportError)
from .ports import LLMProvider

ResponseT = TypeVar("ResponseT", bound=BaseModel)


def require_success(response: httpx.Response) -> None:
    status = response.status_code
    if status in {401, 403}:
        raise AuthenticationError(f"Provider returned HTTP {status}")
    if status == 429:
        raise RateLimitError("Provider returned HTTP 429")
    if not response.is_success:
        raise ProviderError(f"Provider returned HTTP {status}")


class LLMClient:
    def __init__(self, provider: LLMProvider, logger: Logger) -> None:
        self.provider = provider
        self._logger = logger

    def complete(self, request: ProviderRequest) -> ProviderReply:
        start = monotonic()
        reply = None
        try:
            reply = self.provider.complete(request)
        except httpx.RequestError:
            raise TransportError("Inference provider unreachable") from None
        finally:
            model = reply.model if reply else "-"
            prompt_hash = sha256(request.system.encode()).hexdigest()[:12]
            duration_ms = int((monotonic() - start) * 1000)
            self._logger.debug(
                f"[LLM]: Провайдер={type(self.provider).__name__} модель={model} "
                f"промпт={prompt_hash} время={duration_ms} мс"
            )
        return reply

    def generate_structured(self, request: ProviderRequest, response_type: type[ResponseT]) -> ResponseT:
        schema = request.output_schema or response_type.model_json_schema()
        request = request.model_copy(update={"output_schema": schema})
        for attempt in range(2):
            reply = self.complete(request)
            try:
                if not reply.calls:
                    return response_type.model_validate_json(reply.text)
            except ValidationError as error:
                issues = [(issue["loc"][:1], issue["type"]) for issue in error.errors(include_input=False)]
                self._logger.debug(f"[LLM]: Ответ не соответствует схеме: {issues}")
            if attempt == 0:
                request = request.model_copy(update={
                    "feedback": ("Предыдущий ответ нарушил контракт. " "Верни только JSON по заданной схеме."),
                })
        raise ContractError("The provider returned invalid structured output")
