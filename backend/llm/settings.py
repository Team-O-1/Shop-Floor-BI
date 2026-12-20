import os
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, model_validator


class AgentLimits(BaseModel):
    max_steps: int = Field(default=10, ge=1, le=30)
    max_tool_calls: int = Field(default=8, ge=1, le=25)
    max_seconds: float = Field(default=120, gt=0, le=900)
    max_context_chars: int = Field(default=32_000, ge=4_000)
    max_result_chars: int = Field(default=8_000, ge=1_000)


class GigaChatSettings(BaseModel):
    model: str = Field(min_length=1)
    credentials: SecretStr
    scope: str = "GIGACHAT_API_PERS"
    base_url: str = "https://api.giga.chat/v1"
    oauth_url: str = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    ca_bundle: str | None = None


class OllamaSettings(BaseModel):
    model: str = "qwen3:8b"
    base_url: str = "http://127.0.0.1:11434"
    think: bool = False
    max_output_tokens: int = Field(default=1536, ge=128, le=8192)


class LLMSettings(BaseModel):
    provider: Literal["gigachat", "ollama"]
    tool_mode: Literal["native", "structured"]
    agent_first: bool = False
    request_timeout: float = Field(default=45, gt=0, le=300)
    gigachat: GigaChatSettings | None = None
    ollama: OllamaSettings | None = None
    limits: AgentLimits = Field(default_factory=AgentLimits)

    @model_validator(mode="after")
    def check_active_profile(self) -> "LLMSettings":
        if self.provider == "gigachat":
            if self.gigachat is None:
                raise ValueError("GigaChat credentials and model required")
            if not self.gigachat.credentials.get_secret_value().strip():
                raise ValueError("GIGACHAT_CREDENTIALS is empty")
        elif self.ollama is None:
            raise ValueError("Ollama settings are required")
        return self

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "LLMSettings":
        env = os.environ if environ is None else environ
        provider = env.get("LLM_PROVIDER", "ollama")
        default_mode = "native" if provider == "gigachat" else "structured"
        timeout, run_timeout = (("45", "120") if provider == "gigachat" else ("90", "360"))
        settings = {
            "provider": provider,
            "tool_mode": env.get("LLM_TOOL_MODE", default_mode),
            "agent_first": env.get("LLM_AGENT_FIRST", "false"),
            "request_timeout": env.get("LLM_REQUEST_TIMEOUT", timeout),
            "limits": {
                "max_steps": env.get("LLM_MAX_STEPS", "10"),
                "max_tool_calls": env.get("LLM_MAX_TOOL_CALLS", "8"),
                "max_seconds": env.get("LLM_MAX_SECONDS", run_timeout),
                "max_context_chars": env.get("LLM_MAX_CONTEXT_CHARS", "32000"),
                "max_result_chars": env.get("LLM_MAX_RESULT_CHARS", "8000"),
            },
        }
        if provider == "gigachat":
            settings["gigachat"] = {
                "credentials": env.get("GIGACHAT_CREDENTIALS", ""),
                "model": env.get("GIGACHAT_MODEL") or env.get("LLM_MODEL", ""),
                "scope": env.get("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
                "base_url": env.get("GIGACHAT_BASE_URL", "https://api.giga.chat/v1"),
                "oauth_url": env.get("GIGACHAT_OAUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"),
                "ca_bundle": env.get("GIGACHAT_CA_BUNDLE") or None,
            }
        elif provider == "ollama":
            settings["ollama"] = {
                "model": env.get("LLM_MODEL", "qwen3:8b"),
                "think": env.get("OLLAMA_THINK", "false"),
                "max_output_tokens": env.get("OLLAMA_MAX_OUTPUT_TOKENS", "1536"),
                "base_url": env.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            }
        return cls.model_validate(settings)
