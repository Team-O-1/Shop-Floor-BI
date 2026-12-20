import ssl
from logging import Logger
from math import isfinite
from threading import Lock
from time import monotonic, time
from uuid import uuid4

import httpx

from ..client import require_success
from ..contracts import ProviderReply, ProviderRequest, ToolCall
from ..errors import AuthenticationError, ContractError, TransportError
from ..settings import GigaChatSettings


class GigaChatTokenManager:
    def __init__(self, settings: GigaChatSettings, client: httpx.Client, logger: Logger) -> None:
        self._settings = settings
        self._client = client
        self._logger = logger
        self._lock = Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self._retry_after = 0.0

    def get(self, rejected_token: str | None = None) -> str:
        with self._lock:
            if (self._token and self._token != rejected_token and time() < self._expires_at - 30):
                return self._token
            if monotonic() < self._retry_after:
                raise TransportError("GigaChat OAuth temporarily unreachable")
            self._logger.debug("[LLM]: Обновление токена GigaChat")
            try:
                response = self._client.post(
                    self._settings.oauth_url,
                    headers={
                        "Authorization": f"Basic {self._settings.credentials.get_secret_value()}",
                        "RqUID": str(uuid4()),
                        "Accept": "application/json",
                    },
                    data={"scope": self._settings.scope},
                )
            except httpx.RequestError as error:
                self._retry_after = monotonic() + 15
                self._logger.warning("[LLM]: GigaChat OAuth недоступен (%s)", type(error).__name__)
                raise TransportError("GigaChat OAuth unreachable") from None
            require_success(response)
            try:
                body = response.json()
                token = body["access_token"]
                expires_at = float(body["expires_at"])
                if not isinstance(token, str) or not token.strip():
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise AuthenticationError("Invalid OAuth response") from None
            if expires_at >= 1e12:
                expires_at /= 1000
            if not isfinite(expires_at) or expires_at <= time():
                raise AuthenticationError("OAuth token already expired")
            self._token = token
            self._expires_at = expires_at
            return token


class GigaChatProvider:
    def __init__(self, settings: GigaChatSettings, timeout: float, logger: Logger,
                 client: httpx.Client | None = None) -> None:
        if not all(httpx.URL(url).scheme == "https" for url in (settings.base_url, settings.oauth_url)):
            raise ValueError("GigaChat endpoints must use HTTPS")
        self._settings = settings
        self._logger = logger
        self._owns_client = client is None
        if client is None:
            verify = (ssl.create_default_context(cafile=settings.ca_bundle) if settings.ca_bundle else True)
            client = httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 8)), verify=verify)
        self._client = client
        self._tokens = GigaChatTokenManager(settings, client, logger)
        self._completion_retry_after = 0.0

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _payload(self, request: ProviderRequest) -> dict:
        messages = [{"role": "system", "content": request.system}, {"role": "user", "content": request.prompt}]
        for exchange in request.history:
            if exchange.provider != "gigachat":
                raise ContractError("Invalid GigaChat function history")
            messages.append(exchange.assistant)
            messages.append({
                "role": "function",
                "name": exchange.tool_name,
                "content": exchange.result.model_dump_json(),
            })
        if request.feedback:
            messages.append({"role": "user", "content": request.feedback})
        payload = {"model": self._settings.model, "messages": messages}
        if request.tools:
            payload["functions"] = [tool.function_definition() for tool in request.tools]
            payload["function_call"] = "auto"
        elif request.output_schema:
            payload["response_format"] = {"type": "json_schema", "schema": request.output_schema}
        return payload

    def complete(self, request: ProviderRequest) -> ProviderReply:
        if monotonic() < self._completion_retry_after:
            raise TransportError("GigaChat completions temporarily unreachable")
        self._logger.debug(f"[LLM]: Запрос к модели GigaChat {self._settings.model}")
        payload = self._payload(request)
        url = f"{self._settings.base_url.rstrip('/')}/chat/completions"
        token = self._tokens.get()
        response = self._post_completion(url, payload, token)
        if response.status_code == 401:
            token = self._tokens.get(rejected_token=token)
            response = self._post_completion(url, payload, token)
        require_success(response)
        try:
            body = response.json()
            message = body["choices"][0]["message"]
            function = message.get("function_call")
            calls = ()
            if function:
                calls = (ToolCall(name=function["name"], arguments=function["arguments"]),)
            return ProviderReply(
                text=message.get("content") or "",
                calls=calls,
                provider="gigachat",
                assistant=message if calls else None,
                model=body.get("model", self._settings.model),
                usage=body.get("usage") or {},
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise ContractError("Invalid GigaChat reply") from None

    def _post_completion(self, url, payload, token):
        try:
            return self._client.post(url, json=payload, headers={"Authorization": f"Bearer {token}"})
        except httpx.RequestError as error:
            self._completion_retry_after = monotonic() + 15
            self._logger.warning("[LLM]: GigaChat completions недоступен (%s)", type(error).__name__)
            raise TransportError("GigaChat completions unreachable") from None
