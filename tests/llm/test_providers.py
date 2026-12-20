import json
import logging
from time import time

import httpx
import pytest

from backend.llm.contracts import NativeExchange, ProviderRequest, ToolResult, ToolSpec
from backend.llm.errors import TransportError
from backend.llm.providers.gigachat import GigaChatProvider
from backend.llm.providers.ollama import OllamaProvider
from backend.llm.settings import GigaChatSettings, OllamaSettings

LOGGER = logging.getLogger(__name__)


def test_gigachat_refreshes_rejected_token_and_reuses_replacement():
    oauth_tokens = []
    authorization = []

    def respond(request):
        if request.url.path.endswith("/oauth"):
            assert request.headers["Authorization"] == "Basic test"
            token = f"token-{len(oauth_tokens) + 1}"
            oauth_tokens.append(token)
            return httpx.Response(200, json={"access_token": token, "expires_at": int((time() + 1800) * 1000)})
        authorization.append(request.headers["Authorization"])
        if authorization[-1] == "Bearer token-1":
            return httpx.Response(401)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        provider = GigaChatProvider(GigaChatSettings(model="mock", credentials="test"), 5, LOGGER, http)
        request = ProviderRequest(system="Инструкция", prompt="Вопрос")
        assert provider.complete(request).text == "ok"
        assert provider.complete(request).text == "ok"

    assert oauth_tokens == ["token-1", "token-2"]
    assert authorization == ["Bearer token-1", "Bearer token-2", "Bearer token-2"]


@pytest.mark.parametrize("fail_at_oauth", [True, False])
def test_gigachat_suspends_requests_after_connection_timeout(fail_at_oauth):
    seen = []

    def respond(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/oauth") and not fail_at_oauth:
            return httpx.Response(200, json={"access_token": "test", "expires_at": int(time() + 1000)})
        raise httpx.ConnectTimeout("TLS timeout", request=request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        provider = GigaChatProvider(GigaChatSettings(model="mock", credentials="test"), 5, LOGGER, http)
        for _ in range(2):
            with pytest.raises(TransportError):
                provider.complete(ProviderRequest(system="Инструкция", prompt="Вопрос"))
    assert seen == (["/api/v2/oauth"] if fail_at_oauth else ["/api/v2/oauth", "/v1/chat/completions"])


def test_ollama_round_trips_native_tool_result_and_structured_schema():
    payloads = []

    def respond(request):
        assert request.url.path == "/api/chat"
        payload = json.loads(request.content)
        payloads.append(payload)
        if "format" in payload:
            return httpx.Response(200, json={"message": {"role": "assistant", "content": "{}"}})
        if payload["messages"][-1]["role"] == "tool":
            return httpx.Response(200, json={"message": {"role": "assistant", "content": "Готово"}})
        return httpx.Response(200, json={"message": {
            "role": "assistant", "tool_calls": [{"function": {"name": "read_data", "arguments": {}}}],
        }})

    request = ProviderRequest(system="Инструкция", prompt="Вопрос")
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        provider = OllamaProvider(OllamaSettings(), 5, LOGGER, http)
        schema = {"type": "object"}
        assert provider.complete(request.model_copy(update={"output_schema": schema})).text == "{}"

        tool = ToolSpec(name="read_data", description="Read data", parameters={"type": "object"})
        native = request.model_copy(update={"tools": (tool,)})
        reply = provider.complete(native)
        assert reply.calls[0].name == "read_data"
        observation = NativeExchange(
            provider=reply.provider, assistant=reply.assistant, tool_name="read_data",
            result=ToolResult(result_id="data-1", status="ok", kind="query"),
        )
        assert provider.complete(native.model_copy(update={"history": (observation,)})).text == "Готово"

    assert payloads[0]["format"] == schema
    assert payloads[1]["tools"][0]["function"]["name"] == "read_data"
    message = payloads[2]["messages"][-1]
    assert message["tool_name"] == "read_data"
    assert json.loads(message["content"])["result_id"] == "data-1"
