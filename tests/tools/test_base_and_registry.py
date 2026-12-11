from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import JsonValue, ValidationError

from backend.llm import AgentInput, LLMSettings, build_llm_module
from backend.llm.agent.action_selector import CONTROL_NAMES
from backend.llm.contracts import Fact, ProviderReply, ToolCall, ToolContext, ToolResult, ToolSpec
from backend.rag import KnowledgeBaseService
from backend.tools import (
    RESERVED_CONTROL_NAMES,
    AnalyticsOutput,
    BaseTool,
    DatabaseQueryResult,
    IncidentActionCreate,
    IncidentActionRecord,
    KnowledgeBasePort,
    SchemaSnapshot,
    StoredResultTable,
    ToolNotFoundError,
    ToolRegistrationError,
    ToolRegistry,
    ToolScopeError,
    build_default_registry,
    build_default_tools,
    fit_tool_result_to_limit,
    make_fact_id,
    make_result_id,
    normalize_json_value,
    validate_tool_arguments,
    validate_tool_spec,
)

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"
CTX = ToolContext(run_id="run-1", principal_id="user-1", scope_ids=("S-102", "S-103"))


class _EchoTool(BaseTool):
    name = "echo_metrics"
    description = "Echo authorized machine metrics for testing."
    kind = "query"

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        options = list(context.scope_ids) or ["S-101", "S-102"]
        return {
            "type": "object",
            "properties": {
                "machine_code": {"type": "string", "enum": options},
                "count": {"type": "integer", "minimum": 1},
            },
            "required": ["machine_code"],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        result_id = self.make_result_id(arguments, context)
        fact = Fact(
            fact_id=self.make_fact_id(result_id, f"out_{arguments['machine_code']}"),
            label=f"Выпуск {arguments['machine_code']}",
            value=720,
            unit="шт",
            source_ids=("db_row_1",),
        )
        return ToolResult(result_id=result_id, status="ok", kind=self.kind, facts=(fact,), period="Смена 2")


class _FlakyTool(BaseTool):
    name = "flaky_query"
    description = "Fails on the first invocation and succeeds on retry."
    kind = "query"

    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"machine_code": {"type": "string"}},
            "required": ["machine_code"],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("secret-connection-string-do-not-expose")
        return self.build_result(
            arguments,
            context,
            facts=(
                Fact(
                    fact_id=self.make_fact_id(self.make_result_id(arguments, context), "actual"),
                    label="Выпуск",
                    value=720,
                    unit="шт",
                    source_ids=("row_1",),
                ),
            ),
            period="Смена 2",
        )


def test_reserved_control_names_match_block_1() -> None:
    assert RESERVED_CONTROL_NAMES == CONTROL_NAMES


def test_ports_normalize_values_and_reject_non_finite() -> None:
    sample_uuid = UUID("12345678-1234-5678-1234-567812345678")
    dt = datetime(2026, 12, 10, 14, 30, tzinfo=timezone.utc)
    normalized = normalize_json_value(
        {
            "dec": Decimal("15.99"),
            "dt": dt,
            "d": date(2026, 12, 10),
            "uid": sample_uuid,
            "items": [1, True, None],
        }
    )
    assert normalized == {
        "dec": 15.99,
        "dt": "2026-12-10T14:30:00+00:00",
        "d": "2026-12-10",
        "uid": "12345678-1234-5678-1234-567812345678",
        "items": [1, True, None],
    }

    with pytest.raises(ValueError):
        normalize_json_value(float("nan"))
    with pytest.raises(ValueError):
        normalize_json_value(Decimal("Infinity"))

    table = StoredResultTable(
        result_id="res_1",
        columns=("shift_name", "defect_rate_pct"),
        rows=[{"shift_name": "Смена 2", "defect_rate_pct": Decimal("15.99")}],
    )
    assert table.rows == ({"shift_name": "Смена 2", "defect_rate_pct": 15.99},)

    db_res = DatabaseQueryResult(
        columns=("shift_name",),
        rows=[{"shift_name": "Смена 2"}],
    )
    assert db_res.row_count == 1

    with pytest.raises(ValidationError):
        StoredResultTable(result_id="res_bad", unexpected_field=1)  # type: ignore[call-arg]


def test_knowledge_base_service_satisfies_port() -> None:
    def run_kb_search(port: KnowledgeBasePort) -> int:
        res = port.search_docs("простой станка S-102", top_k=2, scope_ids=("S-102",))
        return len(res.chunks)

    service = KnowledgeBaseService.from_directory(KB_DIR)
    assert run_kb_search(service) == 2


def test_validate_tool_spec_enforces_block_1_invariants() -> None:
    valid = ToolSpec(
        name="diagnose_anomalies",
        description="Diagnose anomalies from prior query results.",
        parameters={
            "type": "object",
            "properties": {
                "result_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        },
        result_refs_field="result_ids",
    )
    validate_tool_spec(valid)

    with pytest.raises(ToolRegistrationError):
        validate_tool_spec(ToolSpec(
            name="request_clarification",
            description="Conflicts with control tool",
            parameters={"type": "object", "properties": {}},
        ))

    with pytest.raises(ToolRegistrationError):
        validate_tool_spec(ToolSpec(
            name="bad_ref_tool",
            description="Contains $ref",
            parameters={
                "type": "object",
                "$defs": {"Item": {"type": "string"}},
                "properties": {"item": {"$ref": "#/$defs/Item"}},
            },
        ))

    with pytest.raises(ToolRegistrationError):
        validate_tool_spec(ToolSpec(
            name="bad_refs_field",
            description="result_refs_field not in required",
            parameters={
                "type": "object",
                "properties": {"result_ids": {"type": "array", "items": {"type": "string"}}},
            },
            result_refs_field="result_ids",
        ))

    with pytest.raises(ToolRegistrationError):
        validate_tool_spec(ToolSpec(
            name="bad_refs_items",
            description="result_refs_field items wrong type",
            parameters={
                "type": "object",
                "properties": {"result_ids": {"type": "array", "items": {"type": "integer"}}},
                "required": ["result_ids"],
            },
            result_refs_field="result_ids",
        ))


def test_validate_tool_arguments_rejects_schema_and_nan() -> None:
    spec = _EchoTool().spec(CTX)
    valid = validate_tool_arguments(spec, {"machine_code": "S-102", "count": 2})
    assert valid == {"machine_code": "S-102", "count": 2}

    with pytest.raises(Exception):
        validate_tool_arguments(spec, {"machine_code": "S-999"})
    with pytest.raises(Exception):
        validate_tool_arguments(spec, {"machine_code": "S-102", "extra": 1})
    with pytest.raises(Exception):
        validate_tool_arguments(spec, {"machine_code": "S-102", "count": float("nan")})


def test_deterministic_ids_and_cyrillic_collision_freedom() -> None:
    id_a = make_result_id("get_metrics", {"shift": "Смена 2", "line": "L-A"}, CTX)
    id_b = make_result_id("get_metrics", {"line": "L-A", "shift": "Смена 2"}, CTX)
    assert id_a == id_b

    id_failed = make_result_id("get_metrics", {"shift": "Смена 2", "line": "L-A"}, CTX, status="failed")
    id_other_run = make_result_id(
        "get_metrics",
        {"shift": "Смена 2", "line": "L-A"},
        CTX.model_copy(update={"run_id": "run-2"}),
    )
    assert id_a != id_failed
    assert id_a != id_other_run

    f1 = make_fact_id(id_a, "Участок А")
    f2 = make_fact_id(id_a, "Участок Б")
    f3 = make_fact_id(id_a, "row_1_actual_qty")
    assert f1 != f2
    assert f3 == f"{id_a}:row_1_actual_qty"


def test_fit_tool_result_to_limit_handles_many_facts_and_oversized_fact() -> None:
    many_facts = tuple(
        Fact(
            fact_id=f"f_{idx}",
            label=f"Показатель смены {idx}",
            value=f"Детальное описание события номер {idx} на станке S-102 " * 2,
            unit="шт",
            source_ids=(f"row_{idx}",),
        )
        for idx in range(40)
    )
    large_query = ToolResult(
        result_id="res_many",
        status="ok",
        kind="query",
        facts=many_facts,
        period="последние 40 смен",
    )
    bounded_query = fit_tool_result_to_limit(large_query, max_chars=2_000)
    assert len(bounded_query.model_dump_json()) <= 2_000
    assert 0 < len(bounded_query.facts) < len(many_facts)
    assert bounded_query.status == "incomplete"
    assert bounded_query.notes

    knowledge_res = ToolResult(
        result_id="res_kb",
        status="ok",
        kind="knowledge",
        facts=tuple(
            Fact(
                fact_id=f"kb_{idx}",
                label=f"Регламент {idx}",
                value="Текст рекомендации по наладке датчика подачи " * 25,
                source_ids=(f"DOC-{idx}",),
            )
            for idx in range(5)
        ),
    )
    bounded_kb = fit_tool_result_to_limit(knowledge_res, max_chars=1_200)
    assert len(bounded_kb.model_dump_json()) <= 1_200
    assert bounded_kb.status == "ok"
    assert len(bounded_kb.facts) >= 1

    single_huge = ToolResult(
        result_id="res_huge",
        status="ok",
        kind="query",
        facts=(
            Fact(
                fact_id="huge_1",
                label="Большой текст",
                value="А" * 5_000,
                source_ids=("src_1",),
            ),
        ),
    )
    bounded_single = fit_tool_result_to_limit(single_huge, max_chars=600)
    assert len(bounded_single.model_dump_json()) <= 600
    assert len(bounded_single.facts) == 1
    assert str(bounded_single.facts[0].value).endswith("...")
    assert bounded_single.status == "incomplete"

    tight = fit_tool_result_to_limit(single_huge, max_chars=256)
    assert len(tight.model_dump_json()) <= 256


def test_result_store_ports_structural_compatibility() -> None:
    from backend.tools import ResultStorePort, ResultStoreWriterPort

    class _InMemoryStore:
        def __init__(self) -> None:
            self._items: dict[str, StoredResultTable] = {}

        def get_result(self, result_id: str, *, context: ToolContext | None = None) -> StoredResultTable | None:
            return self._items.get(result_id)

        def save_result(self, table: StoredResultTable, *, context: ToolContext | None = None) -> None:
            self._items[table.result_id] = table

    def write_and_read(writer: ResultStoreWriterPort, reader: ResultStorePort) -> StoredResultTable | None:
        table = StoredResultTable(result_id="res_1", columns=("a",), rows=({"a": 1},))
        writer.save_result(table, context=CTX)
        return reader.get_result("res_1", context=CTX)

    store = _InMemoryStore()
    loaded = write_and_read(store, store)
    assert loaded is not None
    assert loaded.rows == ({"a": 1},)


def test_registry_registration_execution_and_error_isolation(caplog: pytest.LogCaptureFixture) -> None:
    registry = ToolRegistry([_EchoTool()], max_result_chars=8_000)
    assert len(registry) == 1
    assert "echo_metrics" in registry
    assert registry.names == ("echo_metrics",)

    with pytest.raises(ToolRegistrationError):
        registry.register(_EchoTool())

    with pytest.raises(ToolNotFoundError):
        registry.get("missing_tool")

    specs = registry.list_specs(CTX)
    assert len(specs) == 1
    assert specs[0].parameters["properties"]["machine_code"]["enum"] == ["S-102", "S-103"]

    ok_res = registry.execute(ToolCall(name="echo_metrics", arguments={"machine_code": "S-102"}), CTX)
    assert ok_res.status == "ok"
    assert ok_res.facts[0].value == 720

    bad_args_res = registry.execute(ToolCall(name="echo_metrics", arguments={"machine_code": "S-999"}), CTX)
    assert bad_args_res.status == "failed"

    missing_res = registry.execute(ToolCall(name="unknown_tool", arguments={}), CTX)
    assert missing_res.status == "failed"

    class _ScopeDeniedTool(BaseTool):
        name = "scope_denied"
        description = "Always raises ToolScopeError."
        kind = "query"

        def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
            return {"type": "object", "properties": {}, "additionalProperties": False}

        def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
            raise ToolScopeError("Нет доступа к S-204.")

    class _CustomHandler:
        name = "custom_crasher"
        kind = "query"

        def spec(self, context: ToolContext) -> ToolSpec:
            return ToolSpec(
                name=self.name,
                description="Custom non-BaseTool handler.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            )

        def execute(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
            raise RuntimeError("internal-sql-password-12345")

    registry.register_many([_ScopeDeniedTool(), _CustomHandler()])
    denied = registry.execute(ToolCall(name="scope_denied", arguments={}), CTX)
    assert denied.status == "forbidden"
    assert "S-204" in denied.notes[0]

    with caplog.at_level(logging.WARNING):
        crashed = registry.execute(ToolCall(name="custom_crasher", arguments={}), CTX)
    assert crashed.status == "failed"
    assert "internal-sql-password-12345" not in " ".join(crashed.notes)
    assert "internal-sql-password-12345" not in caplog.text


def test_retry_after_failure_produces_no_id_conflict_in_tool_calling_agent() -> None:
    class _ScriptedProvider:
        def __init__(self, replies: list[ProviderReply]) -> None:
            self._replies = iter(replies)
            self.closed = False

        def complete(self, request: Any) -> ProviderReply:
            return next(self._replies)

        def close(self) -> None:
            self.closed = True

    class _StubGateway:
        def __init__(self, registry: ToolRegistry) -> None:
            self._registry = registry

        def list_tools(self, context: ToolContext) -> tuple[ToolSpec, ...]:
            return self._registry.list_specs(context)

        def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
            return self._registry.execute(call, context)

    flaky = _FlakyTool()
    registry = ToolRegistry([flaky])
    expected_result_id = make_result_id("flaky_query", {"machine_code": "S-102"}, CTX, status="ok")
    expected_fact_id = make_fact_id(expected_result_id, "actual")

    call_json = '{"action":{"kind":"call_tool","tool":"flaky_query","arguments":{"machine_code":"S-102"}}}'
    finish_json = f'{{"action":{{"kind":"finish","fact_ids":["{expected_fact_id}"]}}}}'
    answer_json = f'{{"sections":[{{"kind":"summary","fact_ids":["{expected_fact_id}"]}}]}}'

    provider = _ScriptedProvider(
        [
            ProviderReply(text='{"mode":"report"}'),
            ProviderReply(text=call_json),
            ProviderReply(text=call_json),
            ProviderReply(text=finish_json),
            ProviderReply(text=answer_json),
        ]
    )
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": "structured"})
    with build_llm_module(
        settings,
        _StubGateway(registry),
        logger=logging.getLogger(__name__),
        provider=provider,
    ) as module:
        result = module.agent.run(AgentInput(question="Покажи выпуск S-102", context=CTX))

    assert provider.closed
    assert flaky.attempts == 2
    assert result.status == "ok"
    assert [entry.status for entry in result.trace] == ["failed", "ok"]
    assert result.facts[0].value == 720


def test_build_default_tools_and_registry_configurations() -> None:
    class _MinimalKB:
        def search_docs(
            self,
            query: str,
            top_k: int = 5,
            filters: Any = None,
            scope_ids: tuple[str, ...] = (),
        ) -> Any:
            raise NotImplementedError

    class _MinimalDB:
        def execute_query(self, sql: str, params: dict[str, Any] | None = None) -> DatabaseQueryResult:
            return DatabaseQueryResult(columns=("a",), rows=({"a": 1},), row_count=1)

        def get_schema_snapshot(self) -> SchemaSnapshot:
            return SchemaSnapshot(tables=("production_metrics",), metrics={})

    class _MinimalDBWithWriter(_MinimalDB):
        def record_incident_action(
            self,
            action: IncidentActionCreate,
            *,
            context: ToolContext,
        ) -> IncidentActionRecord:
            return IncidentActionRecord(
                action_id="ACT-1",
                incident_id=action.incident_id,
                machine_id=action.machine_id,
                shift_id=action.shift_id,
                applied_at="2026-12-12T00:00:00Z",
                performed_by=action.performed_by,
                action_type=action.action_type,
                action_description=action.action_description,
                expected_effect=action.expected_effect,
                status="applied",
            )

    class _MinimalStore:
        def get_result(self, result_id: str, *, context: ToolContext) -> StoredResultTable | None:
            return None

    class _MinimalAnalytics:
        def run(
            self,
            operation: str,
            *,
            tables: dict[str, StoredResultTable],
            parameters: dict[str, Any],
            context: ToolContext,
        ) -> AnalyticsOutput:
            return AnalyticsOutput(notes=("ok",))

    assert build_default_tools() == ()

    with pytest.raises(ValueError, match="result_store is required"):
        build_default_tools(analytics=_MinimalAnalytics())

    kb_only = build_default_tools(kb=_MinimalKB())
    assert [tool.name for tool in kb_only] == ["search_docs"]

    db_only = build_default_tools(db=_MinimalDB())
    assert [tool.name for tool in db_only] == [
        "get_production_metrics",
        "get_downtime_events",
        "get_shop_floor_reference",
        "get_event_timeline",
        "describe_metric",
        "get_open_incidents",
    ]

    db_with_writer = build_default_tools(db=_MinimalDBWithWriter())
    assert "record_incident_action" in [tool.name for tool in db_with_writer]

    full_registry = build_default_registry(
        kb=_MinimalKB(),
        db=_MinimalDBWithWriter(),
        result_store=_MinimalStore(),
        analytics=_MinimalAnalytics(),
    )
    assert len(full_registry) == 19
    assert set(full_registry.names) == {
        "search_docs",
        "get_production_metrics",
        "get_downtime_events",
        "get_shop_floor_reference",
        "get_event_timeline",
        "describe_metric",
        "get_open_incidents",
        "record_incident_action",
        "calculate_table",
        "compare_periods",
        "join_results",
        "transform_table",
        "diagnose_anomalies",
        "detect_anomalies",
        "forecast_shift_output",
        "run_what_if_scenario",
        "compare_scenarios",
        "find_bottleneck",
        "evaluate_action_effect",
    }
    specs = full_registry.list_specs(CTX)
    assert len(specs) == 19
    assert all(isinstance(spec, ToolSpec) for spec in specs)


def test_backend_tools_public_exports_match_all() -> None:
    import backend.tools as tools_pkg

    for symbol in tools_pkg.__all__:
        assert hasattr(tools_pkg, symbol), f"Missing exported symbol: {symbol}"
