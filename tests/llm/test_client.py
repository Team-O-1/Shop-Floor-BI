import logging

import httpx
import pytest

from backend.llm.client import LLMClient, require_success
from backend.llm.contracts import Intent, ProviderReply, ProviderRequest
from backend.llm.errors import AuthenticationError, ContractError, ProviderError, RateLimitError, TransportError

REQUEST = ProviderRequest(system="Инструкция", prompt="Вопрос")


class StubProvider:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        return next(self.replies)


@pytest.mark.parametrize("valid_second_reply", [True, False])
def test_structured_response_has_exactly_one_repair_attempt(valid_second_reply):
    second_reply = '{"mode":"report"}' if valid_second_reply else '{"mode":"unknown"}'
    provider = StubProvider((ProviderReply(text="not-json"), ProviderReply(text=second_reply)))
    client = LLMClient(provider, logging.getLogger(__name__))

    if valid_second_reply:
        assert client.generate_structured(REQUEST, Intent).mode == "report"
    else:
        with pytest.raises(ContractError):
            client.generate_structured(REQUEST, Intent)

    first, second = provider.requests
    assert first.output_schema == second.output_schema == Intent.model_json_schema()
    assert first.prompt == second.prompt == REQUEST.prompt
    assert second.feedback and not first.feedback


@pytest.mark.parametrize(("status", "error"), [
    (401, AuthenticationError), (403, AuthenticationError), (429, RateLimitError), (503, ProviderError),
])
def test_http_errors_are_mapped_without_response_body(status, error):
    with pytest.raises(error) as failure:
        require_success(httpx.Response(status, text="internal-provider-detail"))

    assert type(failure.value) is error
    assert "internal-provider-detail" not in str(failure.value)


def test_transport_error_is_mapped_and_diagnostics_use_llm_prefix(caplog):
    class TimeoutProvider:
        def complete(self, request):
            raise httpx.ReadTimeout("internal-transport-detail")

    client = LLMClient(TimeoutProvider(), logging.getLogger(__name__))
    with caplog.at_level(logging.DEBUG), pytest.raises(TransportError):
        client.complete(REQUEST)

    assert len(caplog.records) == 1
    assert caplog.records[0].getMessage().startswith("[LLM]: Провайдер=TimeoutProvider модель=-")
    assert "internal-transport-detail" not in caplog.text
    assert "Инструкция" not in caplog.text
