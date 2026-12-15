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
    _provider: LLMProvider

    def close(self) -> None:
        self._provider.close()

    def __enter__(self) -> "LLMModule":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def build_llm_module(settings: LLMSettings, tool_gateway: ToolGateway, *, logger: Logger,
                     provider: LLMProvider | None = None,
                     terminal_tools: frozenset[str] = frozenset()) -> LLMModule:
    logger.info(f"[LLM]: Настройка провайдера {settings.provider}")
    if provider is None:
        if settings.provider == "gigachat" and settings.gigachat:
            provider = GigaChatProvider(settings.gigachat, settings.request_timeout, logger)
        elif settings.provider == "ollama" and settings.ollama:
            provider = OllamaProvider(settings.ollama, settings.request_timeout, logger)
        else:
            raise ValueError("Invalid LLM provider configuration")

    client = LLMClient(provider, logger)
    context = ContextBuilder(settings.limits.max_context_chars)
    parser = IntentParser(client, logger)
    selector_class = (NativeActionSelector if settings.tool_mode == "native" else StructuredActionSelector)
    agent = ToolCallingAgent(
        parser=parser,
        selector=selector_class(client, context),
        composer=AnswerComposer(client, context),
        gateway=tool_gateway,
        limits=settings.limits,
        logger=logger,
        terminal_tools=terminal_tools,
    )
    return LLMModule(agent, parser, SqlGenerator(client, logger), provider)
