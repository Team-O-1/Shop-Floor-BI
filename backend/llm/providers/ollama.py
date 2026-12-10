from logging import Logger

import httpx

from ..client import require_success
from ..contracts import ProviderReply, ProviderRequest, ToolCall
from ..errors import ContractError
from ..settings import OllamaSettings


class OllamaProvider:
    def __init__(self, settings: OllamaSettings, timeout: float, logger: Logger,
                 client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._logger = logger
        self._owns_client = client is None
        self._client = (httpx.Client(timeout=timeout, trust_env=False) if client is None else client)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _payload(self, request: ProviderRequest) -> dict:
        messages = [{"role": "system", "content": request.system}, {"role": "user", "content": request.prompt}]
        for exchange in request.history:
            if exchange.provider != "ollama":
                raise ContractError("Invalid Ollama function history")
            messages.append(exchange.assistant)
            messages.append({
                "role": "tool",
                "tool_name": exchange.tool_name,
                "content": exchange.result.model_dump_json(),
            })
        if request.feedback:
            messages.append({"role": "user", "content": request.feedback})
        payload = {
            "model": self._settings.model,
            "messages": messages,
            "stream": False,
            "think": self._settings.think,
            "options": {"temperature": 0.1, "num_predict": self._settings.max_output_tokens},
        }
        if request.tools:
            payload["tools"] = [{"type": "function", "function": tool.function_definition()} for tool in request.tools]
        elif request.output_schema:
            payload["format"] = request.output_schema
        return payload

    def complete(self, request: ProviderRequest) -> ProviderReply:
        self._logger.debug(f"[LLM]: Запрос к модели Ollama {self._settings.model}")
        url = f"{self._settings.base_url.rstrip('/')}/api/chat"
        response = self._client.post(url, json=self._payload(request))
        require_success(response)
        try:
            body = response.json()
            message = body["message"]
            calls = tuple(
                ToolCall(name=tool["function"]["name"], arguments=tool["function"]["arguments"])
                for tool in message.get("tool_calls", ())
            )
            usage_fields = ("prompt_eval_count", "eval_count")
            return ProviderReply(
                text=message.get("content") or "",
                calls=calls,
                provider="ollama",
                assistant=message if calls else None,
                model=body.get("model", self._settings.model),
                usage={key: body[key] for key in usage_fields if key in body},
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ContractError("Invalid Ollama reply") from None
