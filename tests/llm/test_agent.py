import logging

import pytest

from backend.llm import AgentInput, LLMSettings, SqlRequest, ToolContext, build_llm_module
from backend.llm.contracts import Fact, ProviderReply, ToolCall, ToolResult, ToolSpec
from backend.llm.errors import ContractError

CONTEXT = ToolContext(run_id="report", principal_id="tester", scope_ids=("S-102", "S-103"))
REPORT = ProviderReply(text='{"mode":"report"}')
READ = '{"action":{"kind":"call_tool","tool":"read_output","arguments":{"machine":"S-102"}}}'
FINISH = '{"action":{"kind":"finish","fact_ids":["output"]}}'
ANSWER = ProviderReply(text='{"sections":[{"kind":"summary","fact_ids":["output"]}]}')


class ScriptedProvider:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []
        self.closed = False

    def complete(self, request):
        self.requests.append(request)
        return next(self.replies)

    def close(self):
        self.closed = True


class OutputGateway:
    def __init__(self, status="ok", machines=("S-102",)):
        self.status = status
        self.machines = machines
        self.calls = []

    def list_tools(self, context):
        assert context == CONTEXT
        return (ToolSpec(
            name="read_output",
            description="Read production output for the authorized machine",
            parameters={
                "type": "object",
                "properties": {"machine": {"enum": list(self.machines)}},
                "required": ["machine"],
                "additionalProperties": False,
            },
        ),)

    def execute(self, call, context):
        assert context == CONTEXT
        self.calls.append(call)
        return ToolResult(
            result_id="shift-output", status=self.status, kind="query",
            facts=(Fact(fact_id="output", label="Выпуск", value=42, unit="шт.", source_ids=("shift-1",)),),
        )


def claim(name, arguments):
    return ProviderReply(
        provider="test", assistant={"function": name},
        calls=(ToolCall(name=name, arguments=arguments),),
    )


@pytest.mark.parametrize(("mode", "keep_history"), [("structured", False), ("native", False), ("native", True)])
def test_agent_feeds_tool_result_back_to_model(mode, keep_history):
    if mode == "native":
        calls = (claim("read_output", {"machine": "S-102"}), claim("finish_analysis", {"fact_ids": ["output"]}))
    else:
        calls = (ProviderReply(text=READ), ProviderReply(text=FINISH))
    provider = ScriptedProvider((REPORT, *calls, ANSWER))
    machines = ("S-102", "S-103") if keep_history else ("S-102",)
    gateway = OutputGateway(machines=machines)
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": mode})

    with build_llm_module(settings, gateway, logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск S-102", context=CONTEXT))

    assert provider.closed
    assert result.status == "ok"
    assert result.facts[0].value == 42
    assert result.source_ids == ("shift-1",)
    assert result.trace[0].arguments == {"machine": "S-102"}
    assert len(gateway.calls) == 1
    if keep_history:
        assert provider.requests[2].history[0].result.result_id == "shift-output"
    else:
        assert '"result_id":"shift-output"' in provider.requests[2].prompt


def test_rejects_forbidden_tool_arguments_before_execution():
    invalid = READ.replace("S-102", "S-999")
    provider = ScriptedProvider((REPORT, ProviderReply(text=invalid), ProviderReply(text=READ),
                                 ProviderReply(text=FINISH), ANSWER))
    gateway = OutputGateway()

    with build_llm_module(LLMSettings.from_env({}), gateway, logger=logging.getLogger(__name__),
                          provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))

    assert result.status == "ok"
    assert [call.arguments for call in gateway.calls] == [{"machine": "S-102"}]
    assert "$.machine" in provider.requests[2].feedback
    assert "S-102" in provider.requests[2].feedback


def test_checkpoint_resumes_with_existing_observations():
    ask = ProviderReply(text='{"action":{"kind":"ask_user","question":"Продолжить с неполным срезом?"}}')
    provider = ScriptedProvider((REPORT, ProviderReply(text=READ), ask, ProviderReply(text=FINISH), ANSWER))
    gateway = OutputGateway(status="incomplete")

    with build_llm_module(LLMSettings.from_env({}), gateway, logger=logging.getLogger(__name__),
                          provider=provider) as module:
        first = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))
        assert first.status == "clarification"
        assert first.checkpoint.observations[0].result.result_id == "shift-output"
        denied = module.agent.run(AgentInput(
            question="Да", context=CONTEXT.model_copy(update={"principal_id": "another-user"}),
            checkpoint=first.checkpoint,
        ))
        resumed = module.agent.run(AgentInput(question="Да", context=CONTEXT, checkpoint=first.checkpoint))

    assert denied.status == "error"
    assert resumed.status == "partial"
    assert resumed.facts[0].value == 42
    assert len(gateway.calls) == 1
    assert "Ответ: Да" in provider.requests[3].prompt


@pytest.mark.parametrize("column", ["output", "unexpected"])
def test_sql_candidate_obeys_requested_columns(column):
    reply = ProviderReply(text=(
        '{"sql":"SELECT output FROM bi.shift_output WHERE machine = :machine",'
        '"parameters":["machine"],"columns":["' + column + '"]}'
    ))
    provider = ScriptedProvider((reply,))
    query = SqlRequest(
        question="Покажи выпуск станка", schema_context="bi.shift_output(machine, output)",
        allowed_parameters=("machine",), expected_columns=("output",),
    )
    with build_llm_module(LLMSettings.from_env({}), OutputGateway(), logger=logging.getLogger(__name__),
                          provider=provider) as module:
        if column == "output":
            candidate = module.sql_generator.generate(query)
            assert candidate.parameters == ("machine",)
            assert ":machine" in candidate.sql
        else:
            with pytest.raises(ContractError):
                module.sql_generator.generate(query)


def test_what_if_runs_simulator_before_reporting_profit():
    simulate = ProviderReply(text=(
        '{"action":{"kind":"call_tool","tool":"simulate","arguments":{"result_ids":["shift-output"]}}}'
    ))
    finish_profit = ProviderReply(text='{"action":{"kind":"finish","fact_ids":["profit"]}}')
    answer_profit = ProviderReply(text='{"sections":[{"kind":"scenario","fact_ids":["profit"]}]}')
    provider = ScriptedProvider((
        ProviderReply(text='{"mode":"what_if"}'), ProviderReply(text=READ), ProviderReply(text=FINISH),
        simulate, finish_profit, answer_profit,
    ))

    class ScenarioGateway(OutputGateway):
        def list_tools(self, context):
            return (*super().list_tools(context), ToolSpec(
                name="simulate",
                description="Calculate the effect from verified tool results",
                parameters={
                    "type": "object",
                    "properties": {"result_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
                    "required": ["result_ids"],
                },
                result_refs_field="result_ids",
            ))

        def execute(self, call, context):
            if call.name == "read_output":
                return super().execute(call, context)
            assert call.name == "simulate"
            assert call.arguments == {"result_ids": ["shift-output"]}
            return ToolResult(
                result_id="scenario", status="ok", kind="scenario",
                facts=(Fact(fact_id="profit", label="Изменение прибыли", value=2500, unit="₽"),),
            )

    with build_llm_module(LLMSettings.from_env({}), ScenarioGateway(), logger=logging.getLogger(__name__),
                          provider=provider) as module:
        result = module.agent.run(AgentInput(question="Как изменится прибыль?", context=CONTEXT))

    assert result.status == "ok"
    assert [entry.tool for entry in result.trace] == ["read_output", "simulate"]
    assert provider.requests[3].feedback
    assert result.facts[0].value == 2500


def test_agent_renders_verified_facts_if_model_invents_fact_id():
    invalid = ProviderReply(text='{"sections":[{"kind":"summary","fact_ids":["invented"]}]}')
    provider = ScriptedProvider((REPORT, ProviderReply(text=READ), ProviderReply(text=FINISH), invalid))
    logger = logging.getLogger(__name__)

    with build_llm_module(LLMSettings.from_env({}), OutputGateway(), logger=logger, provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))

    assert result.status == "ok"
    assert result.text == "- Выпуск — 42 шт."
    assert result.source_ids == ("shift-1",)


def test_step_limit_preserves_facts_and_tool_trace():
    provider = ScriptedProvider((REPORT, ProviderReply(text=READ)))
    settings = LLMSettings.from_env({"LLM_MAX_STEPS": "1"})

    with build_llm_module(settings, OutputGateway(), logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))

    assert result.status == "partial"
    assert result.text == "Удалось подтвердить следующие данные. Полный ответ пока недоступен.\n\n- Выпуск — 42 шт."
    assert result.trace[0].result_id == "shift-output"
    assert len(provider.requests) == 2


def test_repeated_tool_selection_stops_without_spending_entire_step_budget():
    provider = ScriptedProvider((REPORT, *(ProviderReply(text=READ) for _ in range(4))))
    gateway = OutputGateway()
    with build_llm_module(LLMSettings.from_env({}), gateway, logger=logging.getLogger(__name__),
                          provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))

    assert result.status == "partial"
    assert result.text.endswith("- Выпуск — 42 шт.")
    assert len(gateway.calls) == 1
    assert len(provider.requests) == 5


def test_deadline_preserves_tool_result_received_after_deadline(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("backend.llm.agent.runner.monotonic", lambda: clock[0])

    class SlowGateway(OutputGateway):
        def execute(self, call, context):
            clock[0] = 2.0
            return super().execute(call, context)

    provider = ScriptedProvider((REPORT, ProviderReply(text=READ)))
    settings = LLMSettings.from_env({"LLM_MAX_SECONDS": "1"})

    with build_llm_module(settings, SlowGateway(), logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))

    assert result.status == "partial"
    assert result.facts[0].value == 42
    assert result.trace[0].status == "ok"
    assert len(provider.requests) == 2


def test_failed_tool_is_returned_to_model_without_exception_details(caplog):
    class FailingGateway(OutputGateway):
        def execute(self, call, context):
            raise RuntimeError("internal-database-detail")

    ask = ProviderReply(text='{"action":{"kind":"ask_user","question":"Уточни источник данных"}}')
    provider = ScriptedProvider((REPORT, ProviderReply(text=READ), ask))

    with build_llm_module(LLMSettings.from_env({}), FailingGateway(), logger=logging.getLogger(__name__),
                          provider=provider) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск", context=CONTEXT))

    assert result.status == "clarification"
    assert result.trace[0].status == "failed"
    assert not result.facts
    assert '"status":"failed"' in provider.requests[2].prompt
    assert "internal-database-detail" not in provider.requests[2].prompt
    assert "internal-database-detail" not in caplog.text
