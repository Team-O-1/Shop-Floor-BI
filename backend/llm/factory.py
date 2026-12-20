from dataclasses import dataclass
from logging import Logger

from .agent.action_selector import NativeActionSelector, StructuredActionSelector
from .agent.runner import ToolCallingAgent
from .client import LLMClient
from .context import ContextBuilder
from .ports import LLMProvider, ToolGateway
from .providers.gigachat import GigaChatProvider
from .providers.ollama import OllamaProvider
from .settings import LLMSettings
from .tasks.answer_composer import AnswerComposer
from .tasks.intent_parser import IntentParser
from .tasks.sql_generator import SqlGenerator


@dataclass(frozen=True)
class LLMModule:
    agent: ToolCallingAgent
    intent_parser: IntentParser
    sql_generator: SqlGenerator
    composer: AnswerComposer
    _provider: LLMProvider

    def close(self) -> None:
        self._provider.close()

    def __enter__(self) -> "LLMModule":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def build_provider(settings: LLMSettings, logger: Logger) -> LLMProvider:
    if settings.provider == "gigachat" and settings.gigachat:
        return GigaChatProvider(settings.gigachat, settings.request_timeout, logger)
    if settings.provider == "ollama" and settings.ollama:
        return OllamaProvider(settings.ollama, settings.request_timeout, logger)
    raise ValueError("Invalid LLM provider configuration")


def build_llm_module(settings: LLMSettings, tool_gateway: ToolGateway, *, logger: Logger,
                     provider: LLMProvider | None = None,
                     terminal_tools: frozenset[str] = frozenset()) -> LLMModule:
    logger.info(f"[LLM]: Настройка провайдера {settings.provider}")
    if provider is None:
        provider = build_provider(settings, logger)

    client = LLMClient(provider, logger)
    context = ContextBuilder(settings.limits.max_context_chars)
    parser = IntentParser(client, logger)
    composer = AnswerComposer(client, context)
    selector_class = (NativeActionSelector if settings.tool_mode == "native" else StructuredActionSelector)
    agent = ToolCallingAgent(
        parser=parser,
        selector=selector_class(client, context),
        composer=composer,
        gateway=tool_gateway,
        limits=settings.limits,
        logger=logger,
        terminal_tools=terminal_tools,
    )
    return LLMModule(agent, parser, SqlGenerator(client, logger), composer, provider)
