import json
from logging import Logger
from time import monotonic
from typing import Literal
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .action_selector import CONTROL_NAMES, prepare_tool_specs
from .state import AgentRunState
from ..tasks.answer_composer import AnswerComposer, render_plain
from ..context import encode
from ..contracts import (
    AgentInput,
    AgentResult,
    AskUser,
    CallTool,
    FinishAnalysis,
    Fact,
    Intent,
    NativeExchange,
    Observation,
    Selection,
    ToolCall,
    ToolResult,
    ToolSpec,
    TraceEvent,
)
from ..errors import ContractError, LLMError
from ..tasks.intent_parser import IntentParser
from ..ports import ActionSelector, ToolGateway
from ..settings import AgentLimits


def result_from_facts(status: Literal["ok", "clarification", "partial", "error"], text: str, state: AgentRunState,
                      facts: tuple[Fact, ...]) -> AgentResult:
    return AgentResult(
        status=status,
        text=text,
        intent=state.intent,
        facts=facts,
        source_ids=tuple(dict.fromkeys(source for fact in facts for source in fact.source_ids)),
        trace=tuple(state.trace),
    )


def call_signature(call: ToolCall) -> str:
    return json.dumps(call.model_dump(mode="json"), sort_keys=True)


class ToolCallingAgent:
    def __init__(self, *, parser: IntentParser, selector: ActionSelector, composer: AnswerComposer,
                 gateway: ToolGateway, limits: AgentLimits, logger: Logger,
                 terminal_tools: frozenset[str] = frozenset()) -> None:
        self._parser = parser
        self._selector = selector
        self._composer = composer
        self._gateway = gateway
        self._limits = limits
        self._terminal_tools = terminal_tools
        self._logger = logger

    def run(
        self, request: AgentInput, *,
        intent_hint: Intent | None = None,
        allowed_tools: frozenset[str] | None = None,
    ) -> AgentResult:
        state = None
        deadline = monotonic() + self._limits.max_seconds
        self._logger.info(f"[LLM]: Запуск анализа {request.context.run_id}")
        try:
            state = self._initialize(request, intent_hint)
            self._check_deadline(deadline)
            if state.intent.mode == "clarify":
                question = state.intent.question.strip()
                if not question:
                    question = "Какой показатель и период вас интересуют?"
                return self._clarify(state, question)
            return self._run_steps(state, deadline, allowed_tools)
        except (LLMError, TimeoutError) as error:
            self._logger.warning(f"[LLM]: Анализ прерван ({type(error).__name__})")
            if state is not None and state.facts():
                return self._partial(state, "Анализ завершён частично. Ниже доступные факты.")
            return AgentResult(
                status="error",
                text="Анализ прерван. Повторите запрос или проверьте "
                     "доступность выбранной модели.",
                intent=state.intent if state else None,
                trace=tuple(state.trace) if state else (),
            )

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        if monotonic() >= deadline:
            raise TimeoutError("Analysis deadline exceeded")

    def _initialize(self, request: AgentInput, intent_hint: Intent | None = None) -> AgentRunState:
        checkpoint = request.checkpoint
        if checkpoint is None:
            intent = intent_hint or self._parser.parse(request.question, request.dialogue_context)
            return AgentRunState(
                request.context, request.question, intent,
                self._limits.max_tool_calls,
                dialogue_context=request.dialogue_context,
            )
        if checkpoint.context != request.context:
            raise ContractError("Cannot resume under a different scope")
        clarifications = [*checkpoint.clarifications, f"{checkpoint.pending_question} Ответ: {request.question}"]
        intent = checkpoint.intent
        if intent.mode == "clarify":
            intent = self._parser.parse(
                checkpoint.original_question,
                encode({"dialogue_context": checkpoint.dialogue_context, "clarifications": clarifications}),
            )
        return AgentRunState(
            context=request.context,
            original_question=checkpoint.original_question,
            intent=intent,
            remaining_tool_calls=self._limits.max_tool_calls,
            dialogue_context=checkpoint.dialogue_context,
            observations=list(checkpoint.observations),
            clarifications=clarifications,
            trace=[
                TraceEvent(
                    tool=entry.call.name, arguments=entry.call.arguments,
                    status=entry.result.status,
                    result_id=entry.result.result_id,
                )
                for entry in checkpoint.observations
            ],
        )

    def _clarify(self, state: AgentRunState, question: str) -> AgentResult:
        self._logger.info("[LLM]: Запрашиваю уточнение")
        return AgentResult(
            status="clarification",
            text=question,
            intent=state.intent,
            facts=state.facts(),
            trace=tuple(state.trace),
            checkpoint=state.checkpoint(question),
        )

    def _run_steps(
        self, state: AgentRunState, deadline: float, allowed_tools: frozenset[str] | None,
    ) -> AgentResult:
        try:
            tools = tuple(
                tool for tool in self._gateway.list_tools(state.context)
                if allowed_tools is None or tool.name in allowed_tools
            )
        except Exception as error:
            self._logger.warning(f"[LLM]: Не удалось получить инструменты ({type(error).__name__})")
            raise ContractError("Cannot load available tools") from None
        self._validate_tool_specs(tools)
        previous = {
            call_signature(observation.call)
            for observation in state.observations
            if observation.result.status in {"ok", "no_data", "forbidden"}
        }
        feedback = ""
        for _ in range(self._limits.max_steps):
            self._check_deadline(deadline)
            try:
                selection = self._selector.next_action(state, tools, feedback)
            except ContractError:
                feedback = "Верни ровно одно действие в ожидаемом формате."
                continue
            self._check_deadline(deadline)
            action = selection.action
            self._logger.debug(f"[LLM]: Выбрано действие {action.kind}")
            if isinstance(action, AskUser):
                if not state.can_clarify(bool(tools)):
                    feedback = ("Проверь недостающие данные инструментом.")
                    continue
                return self._clarify(state, action.question)
            if isinstance(action, CallTool):
                feedback = self._execute_action(state, selection, tools, previous)
                self._check_deadline(deadline)
                if not feedback and action.tool in self._terminal_tools:
                    result = state.observations[-1].result
                    if result.facts and (state.intent.mode != "what_if" or result.kind == "scenario"):
                        status = "ok" if result.status == "ok" else "partial"
                        return result_from_facts(status, render_plain(result.facts), state, result.facts)
                continue
            assert isinstance(action, FinishAnalysis)
            facts = state.facts()
            if action.fact_ids:
                selected = set(action.fact_ids)
                if selected - {fact.fact_id for fact in facts}:
                    feedback = "Укажи существующие ID фактов."
                    continue
                facts = tuple(fact for fact in facts if fact.fact_id in selected)
            if not facts:
                feedback = "Уточни вопрос или получи факты через инструмент."
                continue
            if state.intent.mode == "what_if":
                selected = {fact.fact_id for fact in facts}
                required = state.scenario_fact_ids(selected)
                if not required:
                    feedback = "Нужен факт расчёта сценария или уточнение."
                    continue
                facts += tuple(fact for fact in state.facts() if fact.fact_id in required - selected)
            result = self._finish(state, facts)
            self._check_deadline(deadline)
            self._logger.info(f"[LLM]: Анализ завершён со статусом {result.status}, фактов: {len(result.facts)}")
            return result
        return self._partial(state, "Достигнут лимит шагов анализа.")

    @staticmethod
    def _validate_tool_specs(tools: tuple[ToolSpec, ...]) -> None:
        names = set()
        for tool in tools:
            if tool.name in CONTROL_NAMES or tool.name in names:
                raise ContractError("Conflicting tool name")
            try:
                Draft202012Validator.check_schema(tool.parameters)
            except SchemaError:
                raise ContractError("Invalid tool schema") from None
            if tool.result_refs_field:
                fields = tool.parameters.get("properties", {})
                field = fields.get(tool.result_refs_field, {})
                if (tool.result_refs_field not in tool.parameters.get("required", ())
                    or field.get("type") != "array"
                    or not isinstance(field.get("items"), dict)
                    or field["items"].get("type") != "string"):
                    raise ContractError("Invalid result references field")
            names.add(tool.name)

    def _execute_action(self, state: AgentRunState, selection: Selection, tools: tuple[ToolSpec, ...],
                        previous: set[str]) -> str:
        action = selection.action
        assert isinstance(action, CallTool)
        available = prepare_tool_specs(state, tools)
        tool = next((t for t in available if t.name == action.tool), None)
        if tool is None:
            return "Выбери инструмент из доступного списка."
        try:
            validator = Draft202012Validator(tool.parameters, registry=Registry())
            valid = validator.is_valid(action.arguments)
        except Unresolvable:
            raise ContractError("Cannot resolve tool schema") from None
        if not valid:
            return "Аргументы не соответствуют схеме инструмента."
        call = ToolCall(name=action.tool, arguments=action.arguments)
        signature = call_signature(call)
        if signature in previous:
            return "Этот вызов уже выполнен. Используй его результат."
        if state.remaining_tool_calls == 0:
            return "Бюджет инструментов исчерпан. Заверши анализ или уточни."
        state.remaining_tool_calls -= 1
        self._logger.info(f"[LLM]: Вызов инструмента {call.name}")
        result = self._call_tool(state, call)
        self._logger.info(f"[LLM]: Инструмент {call.name} завершён со статусом {result.status}")
        if result.status in {"ok", "no_data", "forbidden"}:
            previous.add(signature)
        state.observations.append(Observation(call=call, result=result))
        state.trace.append(TraceEvent(
            tool=call.name, arguments=call.arguments,
            status=result.status, result_id=result.result_id,
        ))
        reply = selection.reply
        if reply is not None and reply.assistant is not None:
            state.native_history.append(NativeExchange(
                provider=reply.provider,
                assistant=reply.assistant,
                tool_name=call.name,
                result=result,
            ))
        return ""

    def _call_tool(self, state: AgentRunState, call: ToolCall) -> ToolResult:
        try:
            result = self._gateway.execute(call, state.context)
            if len(result.model_dump_json()) > self._limits.max_result_chars:
                raise ContractError("Tool response exceeded the size limit")
            for observation in state.observations:
                previous = observation.result
                if previous.result_id == result.result_id:
                    if previous != result:
                        raise ContractError("Conflicting tool result ID")
            prior_facts = {fact.fact_id: fact for fact in state.facts()}
            for fact in result.facts:
                if fact.fact_id in prior_facts:
                    if fact != prior_facts[fact.fact_id]:
                        raise ContractError("Tool returned conflicting facts")
                prior_facts[fact.fact_id] = fact
            return result
        except Exception as error:
            self._logger.warning(f"[LLM]: Ошибка инструмента {call.name} ({type(error).__name__})")
            return ToolResult(
                result_id=uuid4().hex, status="failed", kind="query",
                notes=("Инструмент не смог подготовить результат.",),
            )

    def _finish(self, state: AgentRunState, facts: tuple[Fact, ...]) -> AgentResult:
        try:
            text, facts = self._composer.compose(state, facts)
        except LLMError:
            self._logger.warning("[LLM]: Формирую ответ из собранных фактов")
            text = render_plain(facts)
        complete_ids = {
            fact.fact_id
            for observation in state.observations
            if observation.result.status == "ok"
            for fact in observation.result.facts
        }
        if any(fact.fact_id not in complete_ids for fact in facts):
            text = f"Часть исходных данных неполная.\n\n{text}"
            return result_from_facts("partial", text, state, facts)
        return result_from_facts("ok", text, state, facts)

    def _partial(self, state: AgentRunState, reason: str) -> AgentResult:
        self._logger.info("[LLM]: Возвращаю частичный результат")
        facts = state.facts()
        text = f"{reason}\n\n{render_plain(facts)}" if facts else reason
        return result_from_facts("partial", text, state, facts)
