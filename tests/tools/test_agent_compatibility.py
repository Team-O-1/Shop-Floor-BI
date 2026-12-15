from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
import sqlite3
from typing import Any

import pytest
from pydantic import JsonValue

from backend.llm import AgentInput, LLMSettings, build_llm_module
from backend.llm.agent.action_selector import (
    CONTROL_TOOLS,
    action_schema,
    prepare_tool_specs,
)
from backend.llm.agent.runner import ToolCallingAgent
from backend.llm.agent.state import AgentRunState
from backend.llm.context import encode
from backend.llm.contracts import (
    Intent,
    ProviderReply,
    ProviderRequest,
    ToolCall,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from backend.rag import KnowledgeBaseService
from backend.tools.sql.semantic_layer import SemanticLayer
from backend.tools.sql.sql_validator import SqlValidator
from backend.tools import (
    AnalyticsMetricItem,
    AnalyticsOutput,
    DatabaseQueryResult,
    IncidentActionCreate,
    IncidentActionRecord,
    MetricMetadata,
    SchemaSnapshot,
    StoredResultTable,
    ToolRegistry,
    build_default_registry,
    make_fact_id,
    make_result_id,
)

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"
UNRESTRICTED_CTX = ToolContext(run_id="compat-run", principal_id="lead-1", scope_ids=())
S102_CTX = ToolContext(run_id="compat-run", principal_id="op-s102", scope_ids=("S-102",))


class _RegistryToolGatewayStub:
    """Local test-stub implementing backend.llm.ports.ToolGateway over ToolRegistry."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry
        self.calls: list[ToolCall] = []
        self.results: list[ToolResult] = []

    def list_tools(self, context: ToolContext) -> tuple[ToolSpec, ...]:
        return self._registry.list_specs(context)

    def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        self.calls.append(call)
        result = self._registry.execute(call, context)
        self.results.append(result)
        return result


class _ScriptedProvider:
    def __init__(self, replies: Sequence[ProviderReply]) -> None:
        self._replies = iter(replies)
        self.requests: list[ProviderRequest] = []
        self.closed = False

    def complete(self, request: ProviderRequest) -> ProviderReply:
        self.requests.append(request)
        return next(self._replies)

    def close(self) -> None:
        self.closed = True


class _InMemoryResultStore:
    def __init__(self) -> None:
        self.items: dict[str, StoredResultTable] = {}

    def get_result(
        self,
        result_id: str,
        *,
        context: ToolContext | None = None,
    ) -> StoredResultTable | None:
        return self.items.get(result_id)

    def save_result(
        self,
        table: StoredResultTable,
        *,
        context: ToolContext | None = None,
    ) -> None:
        self.items[table.result_id] = table


class _CompatSqliteDatabase:
    """In-memory SQLite DB with 12-table Block 3 schema and SqlValidator."""

    def __init__(self, *, is_mocked: bool = False) -> None:
        self._is_mocked = is_mocked
        base = SemanticLayer()
        tables = {
            **{k: list(v) for k, v in base.tables.items()},
            "unit_economics": [
                "id",
                "workshop_id",
                "line_id",
                "machine_id",
                "product_code",
                "unit_price",
                "variable_cost_per_unit",
                "margin_per_unit",
                "defect_cost_per_unit",
                "fixed_cost_per_shift",
                "downtime_cost_per_hour",
                "currency",
                "effective_from",
            ],
            "capacity_and_demand": [
                "id",
                "workshop_id",
                "line_id",
                "machine_id",
                "shift_id",
                "product_code",
                "line_max_capacity_per_hour",
                "shift_capacity_qty",
                "demand_qty",
                "committed_qty",
                "remaining_demand_qty",
                "changeover_min",
                "startup_defect_rate_pct",
                "period_label",
            ],
            "production_routes": [
                "id",
                "route_code",
                "product_code",
                "step_order",
                "operation_name",
                "workshop_id",
                "line_id",
                "machine_id",
                "std_cycle_time_sec",
                "setup_time_min",
                "nominal_capacity_per_hour",
            ],
            "wip_inventory": [
                "id",
                "recorded_at",
                "shift_id",
                "workshop_id",
                "line_id",
                "machine_id",
                "route_code",
                "step_order",
                "wip_qty",
                "queue_wait_min",
                "buffer_limit_qty",
                "actual_throughput_per_hour",
            ],
            "open_incidents": [
                "incident_id",
                "opened_at",
                "closed_at",
                "shift_id",
                "workshop_id",
                "line_id",
                "machine_id",
                "downtime_event_id",
                "severity",
                "status",
                "category",
                "title",
                "description",
                "assigned_to",
            ],
            "incident_actions": [
                "action_id",
                "incident_id",
                "machine_id",
                "shift_id",
                "applied_at",
                "performed_by",
                "action_type",
                "action_description",
                "expected_effect",
                "status",
            ],
        }
        self._tables = {name: tuple(cols) for name, cols in tables.items()}
        self._validator = SqlValidator(allowed_tables=self._tables.keys())
        self._business_rules = tuple(base.business_rules)
        self._metrics = {
            name: MetricMetadata(
                name=name,
                formula_sql=meta["formula_sql"],
                description=meta["description"],
                unit=meta["unit"],
            )
            for name, meta in base.metrics.items()
        }
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self._seed()

    def _seed(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE workshops (
                workshop_id INTEGER PRIMARY KEY,
                workshop_code TEXT NOT NULL,
                workshop_name TEXT NOT NULL
            );
            CREATE TABLE lines (
                line_id INTEGER PRIMARY KEY,
                line_code TEXT NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_name TEXT NOT NULL
            );
            CREATE TABLE machines (
                machine_id INTEGER PRIMARY KEY,
                machine_code TEXT NOT NULL,
                line_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                machine_type TEXT NOT NULL,
                max_capacity_per_hour REAL NOT NULL
            );
            CREATE TABLE shifts (
                shift_id INTEGER PRIMARY KEY,
                shift_name TEXT NOT NULL,
                shift_type TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL
            );
            CREATE TABLE production_metrics (
                id INTEGER PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                shift_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                planned_qty INTEGER NOT NULL,
                actual_qty INTEGER NOT NULL,
                defect_qty INTEGER NOT NULL,
                defect_reason TEXT,
                order_status TEXT NOT NULL
            );
            CREATE TABLE downtime_events (
                id INTEGER PRIMARY KEY,
                machine_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                shift_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                duration_min INTEGER NOT NULL,
                reason TEXT NOT NULL,
                incident_notes TEXT
            );
            CREATE TABLE unit_economics (
                id INTEGER PRIMARY KEY,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER,
                product_code TEXT NOT NULL,
                unit_price REAL NOT NULL,
                variable_cost_per_unit REAL NOT NULL,
                margin_per_unit REAL NOT NULL,
                defect_cost_per_unit REAL NOT NULL,
                fixed_cost_per_shift REAL NOT NULL,
                downtime_cost_per_hour REAL NOT NULL,
                currency TEXT NOT NULL,
                effective_from TEXT NOT NULL
            );
            CREATE TABLE capacity_and_demand (
                id INTEGER PRIMARY KEY,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER,
                shift_id INTEGER,
                product_code TEXT NOT NULL,
                line_max_capacity_per_hour REAL NOT NULL,
                shift_capacity_qty INTEGER NOT NULL,
                demand_qty INTEGER NOT NULL,
                committed_qty INTEGER NOT NULL,
                remaining_demand_qty INTEGER NOT NULL,
                changeover_min REAL NOT NULL,
                startup_defect_rate_pct REAL NOT NULL,
                period_label TEXT NOT NULL
            );
            CREATE TABLE production_routes (
                id INTEGER PRIMARY KEY,
                route_code TEXT NOT NULL,
                product_code TEXT NOT NULL,
                step_order INTEGER NOT NULL,
                operation_name TEXT NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                std_cycle_time_sec REAL NOT NULL,
                setup_time_min REAL NOT NULL,
                nominal_capacity_per_hour REAL NOT NULL
            );
            CREATE TABLE wip_inventory (
                id INTEGER PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                shift_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                route_code TEXT NOT NULL,
                step_order INTEGER NOT NULL,
                wip_qty INTEGER NOT NULL,
                queue_wait_min REAL NOT NULL,
                buffer_limit_qty INTEGER NOT NULL,
                actual_throughput_per_hour REAL NOT NULL
            );
            CREATE TABLE open_incidents (
                incident_id TEXT PRIMARY KEY,
                opened_at TEXT NOT NULL,
                closed_at TEXT,
                shift_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                downtime_event_id INTEGER,
                severity TEXT NOT NULL,
                status TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                assigned_to TEXT NOT NULL
            );
            CREATE TABLE incident_actions (
                action_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                machine_id INTEGER NOT NULL,
                shift_id INTEGER NOT NULL,
                applied_at TEXT NOT NULL,
                performed_by TEXT NOT NULL,
                action_type TEXT NOT NULL,
                action_description TEXT NOT NULL,
                expected_effect TEXT NOT NULL,
                status TEXT NOT NULL
            );

            INSERT INTO workshops VALUES (1, 'WS-A', 'Участок А'), (2, 'WS-B', 'Участок Б');
            INSERT INTO lines VALUES (1, 'L-A', 1, 'Линия А'), (2, 'L-B', 2, 'Линия Б');
            INSERT INTO machines VALUES
                (1, 'S-101', 1, 1, 'CNC', 120.0),
                (2, 'S-102', 1, 1, 'CNC', 100.0),
                (3, 'S-204', 2, 2, 'Press', 90.0);
            INSERT INTO shifts VALUES
                (1, 'Смена 1', 'day', '08:00', '20:00'),
                (2, 'Смена 2', 'night', '20:00', '08:00');
            INSERT INTO production_metrics VALUES
                (1, '2026-12-10T10:00:00', 1, 1, 1, 1, 1000, 980, 20, NULL, 'completed'),
                (2, '2026-12-11T02:00:00', 2, 1, 1, 2, 1000, 720, 137, 'Сколы кромки', 'delayed'),
                (3, '2026-12-11T03:00:00', 2, 2, 2, 3, 900, 693, 103, 'Перегрев', 'delayed');
            INSERT INTO downtime_events VALUES
                (1, 2, 1, 2, '2026-12-11T01:10:00', '2026-12-11T02:15:00', 65,
                 'Перегрев шпинделя', 'Шпиндель S-102'),
                (2, 3, 2, 2, '2026-12-11T02:00:00', '2026-12-11T02:50:00', 50,
                 'Сбой пресса', 'Пресс S-204');
            INSERT INTO unit_economics VALUES
                (1, 1, 1, 2, 'PROD-X', 1500.0, 900.0, 600.0, 450.0, 12000.0, 18000.0, 'RUB', '2026-12-01');
            INSERT INTO capacity_and_demand VALUES
                (1, 1, 1, 2, 2, 'PROD-X', 100.0, 1000, 1150, 900, 250, 25.0, 4.5, '2026-W50');
            INSERT INTO production_routes VALUES
                (1, 'R-A', 'PROD-X', 10, 'Токарная', 1, 1, 2, 36.0, 15.0, 100.0);
            INSERT INTO wip_inventory VALUES
                (1, '2026-12-11T02:30:00', 2, 1, 1, 2, 'R-A', 10, 180, 40.0, 120, 72.0);
            INSERT INTO open_incidents VALUES
                ('INC-102', '2026-12-11T02:15:00', NULL, 2, 1, 1, 2, 1,
                 'high', 'open', 'equipment', 'Вибрация шпинделя S-102', 'Рост брака', 'master-a');
            """
        )
        self._conn.commit()

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, JsonValue] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        validation = self._validator.validate(sql, allowed_tables=allowed_tables or None)
        assert validation["is_valid"], f"SqlValidator rejected SQL: {validation['errors']} | SQL={sql}"
        sanitized_sql = validation["sanitized_sql"]
        cur = self._conn.execute(sanitized_sql, dict(params or {}))
        columns = tuple(desc[0] for desc in (cur.description or ()))
        rows = tuple({col: row[col] for col in columns} for row in cur.fetchall())
        if limit is not None and limit >= 0:
            rows = rows[:limit]
        return DatabaseQueryResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            execution_time_ms=1.0,
            is_mocked=self._is_mocked,
        )

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(
            tables=self._tables,
            metrics=self._metrics,
            business_rules=self._business_rules,
        )

    def record_incident_action(
        self,
        action: IncidentActionCreate,
        *,
        context: ToolContext,
    ) -> IncidentActionRecord:
        return IncidentActionRecord(
            action_id="ACT-COMPAT-1",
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


class _CompatAnalyticsPort:
    """Mock AnalyticsPort for contract compatibility testing."""

    def __init__(
        self,
        *,
        fail_message: str | None = None,
        many_metrics: int = 0,
        incomplete: bool = False,
    ) -> None:
        self.fail_message = fail_message
        self.many_metrics = many_metrics
        self.incomplete = incomplete
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _check_modes(self) -> AnalyticsOutput | None:
        if self.fail_message is not None:
            raise RuntimeError(self.fail_message)
        if self.many_metrics > 0:
            items = tuple(
                AnalyticsMetricItem(
                    key=f"metric_{idx}",
                    label=f"Метрика {idx} " + ("x" * 120),
                    value=float(idx),
                    unit="шт",
                )
                for idx in range(self.many_metrics)
            )
            return AnalyticsOutput(notes=("Большой расчёт",), items=items)
        return None

    def calculate_table(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("calculate_table", dict(params or {})))
        override = self._check_modes()
        if override is not None:
            return override
        return AnalyticsOutput(
            status="incomplete" if self.incomplete else "ok",
            notes=("Итоги расчёта по таблице",),
            items=(
                AnalyticsMetricItem(
                    key="total_actual_qty",
                    label="Суммарный выпуск",
                    value=1700,
                    unit="шт",
                ),
            ),
        )

    def compare_periods(
        self,
        baseline: StoredResultTable,
        current: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("compare_periods", dict(params or {})))
        override = self._check_modes()
        if override is not None:
            return override
        return AnalyticsOutput(
            notes=("Сравнение Смена 1 и Смена 2",),
            items=(
                AnalyticsMetricItem(
                    key="output_delta_pct",
                    label="Изменение выпуска",
                    value=-26.5,
                    unit="%",
                ),
            ),
        )

    def diagnose_anomalies(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("diagnose_anomalies", dict(params or {})))
        override = self._check_modes()
        if override is not None:
            return override
        return AnalyticsOutput(
            notes=("Основной фактор потерь — S-102 (перегрев шпинделя)",),
            items=(
                AnalyticsMetricItem(
                    key="top_driver",
                    label="Ключевой фактор S-102",
                    value=65,
                    unit="мин",
                ),
            ),
        )

    def join_results(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("join_results", dict(params or {})))
        return AnalyticsOutput(notes=("Объединение таблиц выполнено",))

    def transform_table(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("transform_table", dict(params or {})))
        return AnalyticsOutput(notes=("Преобразование таблицы выполнено",))

    def detect_anomalies(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("detect_anomalies", dict(params or {})))
        return AnalyticsOutput(notes=("Аномалии проанализированы",))

    def forecast_shift_output(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("forecast_shift_output", dict(params or {})))
        return AnalyticsOutput(notes=("Прогноз сменного выпуска сформирован",))

    def run_what_if_scenario(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("run_what_if_scenario", dict(params or {})))
        override = self._check_modes()
        if override is not None:
            return override
        return AnalyticsOutput(
            notes=("Прогноз при снижении простоев на S-102",),
            items=(
                AnalyticsMetricItem(
                    key="profit_delta",
                    label="Прирост маржи",
                    value=95000.0,
                    unit="RUB",
                ),
            ),
        )

    def compare_scenarios(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("compare_scenarios", dict(params or {})))
        return AnalyticsOutput(notes=("Сравнение сценариев выполнено",))

    def find_bottleneck(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("find_bottleneck", dict(params or {})))
        return AnalyticsOutput(notes=("Узкое место определено",))

    def evaluate_action_effect(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self.calls.append(("evaluate_action_effect", dict(params or {})))
        return AnalyticsOutput(notes=("Эффект действия оценён",))


def _build_full_stack(
    *,
    is_mocked: bool = False,
    analytics: _CompatAnalyticsPort | None = None,
) -> tuple[ToolRegistry, _RegistryToolGatewayStub, _InMemoryResultStore]:
    kb = KnowledgeBaseService.from_directory(KB_DIR)
    db = _CompatSqliteDatabase(is_mocked=is_mocked)
    store = _InMemoryResultStore()
    registry = build_default_registry(
        kb=kb,
        db=db,
        result_store=store,
        analytics=analytics or _CompatAnalyticsPort(),
    )
    return registry, _RegistryToolGatewayStub(registry), store


def _call_reply(mode: str, name: str, arguments: dict[str, Any]) -> ProviderReply:
    if mode == "native":
        return ProviderReply(
            provider="test",
            assistant={"function": name},
            calls=(ToolCall(name=name, arguments=arguments),),
        )
    payload = {"action": {"kind": "call_tool", "tool": name, "arguments": arguments}}
    return ProviderReply(text=encode(payload))


def _finish_reply(mode: str, fact_ids: list[str]) -> ProviderReply:
    if mode == "native":
        return ProviderReply(
            provider="test",
            assistant={"function": "finish_analysis"},
            calls=(ToolCall(name="finish_analysis", arguments={"fact_ids": fact_ids}),),
        )
    payload = {"action": {"kind": "finish", "fact_ids": fact_ids}}
    return ProviderReply(text=encode(payload))


def test_all_19_tool_specs_pass_agent_validation_and_action_schema() -> None:
    registry, gateway, _ = _build_full_stack()
    specs = gateway.list_tools(UNRESTRICTED_CTX)

    assert len(specs) == 19
    ToolCallingAgent._validate_tool_specs(specs)

    schema = action_schema(specs, CONTROL_TOOLS)
    assert schema["type"] == "object"
    for spec in specs:
        serialized = encode(spec.parameters)
        assert '"$ref"' not in serialized
        assert '"$dynamicRef"' not in serialized


@pytest.mark.parametrize(("mode", "keep_history"), [("structured", False), ("native", False), ("native", True)])
def test_agent_report_flow_binds_result_references(mode: str, keep_history: bool) -> None:
    _, gateway, _ = _build_full_stack()
    pm_args: dict[str, Any] = {"workshop_name": "Участок А"}
    pm_result_id = make_result_id("get_production_metrics", pm_args, UNRESTRICTED_CTX, status="ok")
    calc_args: dict[str, Any] = {
        "result_ids": [pm_result_id],
        "operation": "sum",
        "target_columns": ["actual_qty"],
    }
    calc_result_id = make_result_id("calculate_table", calc_args, UNRESTRICTED_CTX, status="ok")
    calc_fact_id = make_fact_id(calc_result_id, "total_actual_qty")

    # Verify calculate_table is hidden before any query result exists
    initial_state = AgentRunState(
        context=UNRESTRICTED_CTX,
        original_question="Покажи суммарный выпуск Участка А",
        intent=Intent(mode="report"),
        remaining_tool_calls=6,
    )
    initial_names = {spec.name for spec in prepare_tool_specs(initial_state, gateway.list_tools(UNRESTRICTED_CTX))}
    assert "get_production_metrics" in initial_names
    assert "calculate_table" not in initial_names

    provider = _ScriptedProvider(
        (
            ProviderReply(text='{"mode":"report"}'),
            _call_reply(mode, "get_production_metrics", pm_args),
            _call_reply(mode, "calculate_table", calc_args),
            _finish_reply(mode, [calc_fact_id]),
            ProviderReply(text=encode({"sections": [{"kind": "summary", "fact_ids": [calc_fact_id]}]})),
        )
    )
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": mode, "LLM_KEEP_NATIVE_HISTORY": str(keep_history).lower()})

    with build_llm_module(settings, gateway, logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(
            AgentInput(question="Покажи суммарный выпуск Участка А", context=UNRESTRICTED_CTX)
        )

    assert provider.closed
    assert result.status == "ok"
    assert [call.name for call in gateway.calls] == ["get_production_metrics", "calculate_table"]
    assert result.facts[0].fact_id == calc_fact_id
    assert result.facts[0].value == 1700
    if keep_history:
        assert provider.requests[2].history[0].result.result_id == pm_result_id


def test_agent_diagnose_and_knowledge_recommendations_flow() -> None:
    _, gateway, _ = _build_full_stack()
    pm_args: dict[str, Any] = {"machine_code": "S-102"}
    pm_result_id = make_result_id("get_production_metrics", pm_args, UNRESTRICTED_CTX, status="ok")
    dt_args: dict[str, Any] = {"machine_code": "S-102", "only_long_downtimes": True}
    dt_result_id = make_result_id("get_downtime_events", dt_args, UNRESTRICTED_CTX, status="ok")
    diag_args: dict[str, Any] = {"result_ids": [pm_result_id, dt_result_id]}
    diag_result_id = make_result_id("diagnose_anomalies", diag_args, UNRESTRICTED_CTX, status="ok")
    diag_fact_id = make_fact_id(diag_result_id, "top_driver")

    kb_args: dict[str, Any] = {"query": "перегрев шпинделя S-102", "top_k": 2}
    kb_preview = gateway.execute(ToolCall(name="search_docs", arguments=kb_args), UNRESTRICTED_CTX)
    assert kb_preview.status == "ok"
    assert kb_preview.facts
    kb_fact_id = kb_preview.facts[0].fact_id
    expected_doc_id = kb_preview.facts[0].source_ids[0]
    gateway.calls.clear()
    gateway.results.clear()

    provider = _ScriptedProvider(
        (
            ProviderReply(text='{"mode":"diagnose"}'),
            _call_reply("structured", "get_production_metrics", pm_args),
            _call_reply("structured", "get_downtime_events", dt_args),
            _call_reply("structured", "diagnose_anomalies", diag_args),
            _call_reply("structured", "search_docs", kb_args),
            _finish_reply("structured", [diag_fact_id, kb_fact_id]),
            ProviderReply(
                text=encode(
                    {
                        "sections": [
                            {"kind": "summary", "fact_ids": [diag_fact_id]},
                            {"kind": "recommendations", "fact_ids": [kb_fact_id]},
                        ]
                    }
                )
            ),
        )
    )
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": "structured"})
    with build_llm_module(settings, gateway, logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(
            AgentInput(question="Почему упал выпуск на S-102 и что делать?", context=UNRESTRICTED_CTX)
        )

    assert result.status == "ok"
    assert expected_doc_id in result.source_ids
    assert any(fact.fact_id == kb_fact_id for fact in result.facts)


def test_agent_compare_periods_requires_two_results() -> None:
    _, gateway, _ = _build_full_stack()
    s1_args: dict[str, Any] = {"shift_name": "Смена 1"}
    s2_args: dict[str, Any] = {"shift_name": "Смена 2"}
    s1_id = make_result_id("get_production_metrics", s1_args, UNRESTRICTED_CTX, status="ok")
    s2_id = make_result_id("get_production_metrics", s2_args, UNRESTRICTED_CTX, status="ok")
    cmp_args: dict[str, Any] = {"result_ids": [s1_id, s2_id]}
    cmp_id = make_result_id("compare_periods", cmp_args, UNRESTRICTED_CTX, status="ok")
    cmp_fact_id = make_fact_id(cmp_id, "output_delta_pct")

    specs = gateway.list_tools(UNRESTRICTED_CTX)
    one_obs_state = AgentRunState(
        context=UNRESTRICTED_CTX,
        original_question="Сравни Смену 1 и Смену 2",
        intent=Intent(mode="compare"),
        remaining_tool_calls=5,
    )
    s1_obs = gateway.execute(ToolCall(name="get_production_metrics", arguments=s1_args), UNRESTRICTED_CTX)
    from backend.llm.contracts import Observation

    one_obs_state.observations.append(
        Observation(call=ToolCall(name="get_production_metrics", arguments=s1_args), result=s1_obs)
    )
    names_after_one = {spec.name for spec in prepare_tool_specs(one_obs_state, specs)}
    assert "compare_periods" not in names_after_one

    provider = _ScriptedProvider(
        (
            ProviderReply(text='{"mode":"compare"}'),
            _call_reply("structured", "get_production_metrics", s1_args),
            _call_reply("structured", "get_production_metrics", s2_args),
            _call_reply("structured", "compare_periods", cmp_args),
            _finish_reply("structured", [cmp_fact_id]),
            ProviderReply(text=encode({"sections": [{"kind": "summary", "fact_ids": [cmp_fact_id]}]})),
        )
    )
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": "structured"})
    with build_llm_module(settings, gateway, logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(
            AgentInput(question="Сравни Смену 1 и Смену 2", context=UNRESTRICTED_CTX)
        )

    assert result.status == "ok"
    assert result.facts[0].fact_id == cmp_fact_id
    assert result.facts[0].value == -26.5


def test_agent_what_if_scenario_flow() -> None:
    _, gateway, _ = _build_full_stack()
    pm_args: dict[str, Any] = {"machine_code": "S-102"}
    ref_args: dict[str, Any] = {"reference_type": "unit_economics"}
    pm_id = make_result_id("get_production_metrics", pm_args, UNRESTRICTED_CTX, status="ok")
    ref_id = make_result_id("get_shop_floor_reference", ref_args, UNRESTRICTED_CTX, status="ok")
    what_if_args: dict[str, Any] = {
        "result_ids": [pm_id, ref_id],
        "scenario_name": "Перенос заказа на S-101",
        "scenario_type": "reduce_downtime",
        "target_machine": "S-102",
        "delta_downtime_min": -30,
    }
    what_if_id = make_result_id("run_what_if_scenario", what_if_args, UNRESTRICTED_CTX, status="ok")
    profit_fact_id = make_fact_id(what_if_id, "profit_delta")

    provider = _ScriptedProvider(
        (
            ProviderReply(text='{"mode":"what_if"}'),
            _call_reply("structured", "get_production_metrics", pm_args),
            _call_reply("structured", "get_shop_floor_reference", ref_args),
            _call_reply("structured", "run_what_if_scenario", what_if_args),
            _finish_reply("structured", [profit_fact_id]),
            ProviderReply(text=encode({"sections": [{"kind": "scenario", "fact_ids": [profit_fact_id]}]})),
        )
    )
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": "structured"})
    with build_llm_module(settings, gateway, logger=logging.getLogger(__name__), provider=provider) as module:
        result = module.agent.run(
            AgentInput(question="Что будет с маржой при снижении простоев на 50%?", context=UNRESTRICTED_CTX)
        )

    assert result.status == "ok"
    assert result.facts[0].fact_id == profit_fact_id
    assert result.facts[0].value == 95000.0


def test_agent_describe_metric_single_field_enum_filtering() -> None:
    _, gateway, _ = _build_full_stack()
    specs = gateway.list_tools(UNRESTRICTED_CTX)
    desc_spec = next(spec for spec in specs if spec.name == "describe_metric")
    all_metrics = list(desc_spec.parameters["properties"]["metric_name"]["enum"])
    assert "defect_rate_pct" in all_metrics

    state = AgentRunState(
        context=UNRESTRICTED_CTX,
        original_question="Как считается доля брака?",
        intent=Intent(mode="report"),
        remaining_tool_calls=5,
    )
    call = ToolCall(name="describe_metric", arguments={"metric_name": "defect_rate_pct"})
    obs_res = gateway.execute(call, UNRESTRICTED_CTX)
    assert obs_res.status == "ok"

    from backend.llm.contracts import Observation

    state.observations.append(Observation(call=call, result=obs_res))
    filtered_specs = prepare_tool_specs(state, specs)
    filtered_desc = next(spec for spec in filtered_specs if spec.name == "describe_metric")
    assert "defect_rate_pct" not in filtered_desc.parameters["properties"]["metric_name"]["enum"]


def test_agent_handles_incomplete_forbidden_failed_and_size_limit() -> None:
    # 1. Incomplete analytics output -> AgentResult.status == "partial"
    _, inc_gateway, _ = _build_full_stack(analytics=_CompatAnalyticsPort(incomplete=True))
    pm_args: dict[str, Any] = {"machine_code": "S-102"}
    pm_ok_id = make_result_id("get_production_metrics", pm_args, UNRESTRICTED_CTX, status="ok")
    inc_calc_args: dict[str, Any] = {
        "result_ids": [pm_ok_id],
        "operation": "sum",
        "target_columns": ["actual_qty"],
    }
    inc_calc_id = make_result_id("calculate_table", inc_calc_args, UNRESTRICTED_CTX, status="incomplete")
    inc_fact_id = make_fact_id(inc_calc_id, "total_actual_qty")

    provider_inc = _ScriptedProvider(
        (
            ProviderReply(text='{"mode":"report"}'),
            _call_reply("structured", "get_production_metrics", pm_args),
            _call_reply("structured", "calculate_table", inc_calc_args),
            _finish_reply("structured", [inc_fact_id]),
            ProviderReply(text=encode({"sections": [{"kind": "summary", "fact_ids": [inc_fact_id]}]})),
        )
    )
    settings = LLMSettings.from_env({"LLM_TOOL_MODE": "structured"})
    with build_llm_module(settings, inc_gateway, logger=logging.getLogger(__name__), provider=provider_inc) as mod:
        partial_res = mod.agent.run(AgentInput(question="Покажи выпуск S-102", context=UNRESTRICTED_CTX))
    assert partial_res.status == "partial"

    # 2. Scope forbidden + AnalyticsPort crash -> safe errors, no leak, agent completes
    crashing_analytics = _CompatAnalyticsPort(fail_message="SELECT secret_col FROM internal_db")
    _, safe_gateway, _ = _build_full_stack(analytics=crashing_analytics)
    s102_pm_id = make_result_id("get_production_metrics", pm_args, S102_CTX, status="ok")
    s102_fact_id = make_fact_id(s102_pm_id, "actual_qty")
    calc_args: dict[str, Any] = {
        "result_ids": [s102_pm_id],
        "operation": "sum",
        "target_columns": ["actual_qty"],
    }

    provider_err = _ScriptedProvider(
        (
            ProviderReply(text='{"mode":"report"}'),
            _call_reply("structured", "get_production_metrics", {"machine_code": "S-204"}),
            _call_reply("structured", "get_production_metrics", pm_args),
            _call_reply("structured", "calculate_table", calc_args),
            _finish_reply("structured", [s102_fact_id]),
            ProviderReply(text=encode({"sections": [{"kind": "summary", "fact_ids": [s102_fact_id]}]})),
        )
    )
    with build_llm_module(settings, safe_gateway, logger=logging.getLogger(__name__), provider=provider_err) as mod:
        recovered_res = mod.agent.run(AgentInput(question="Покажи выпуск", context=S102_CTX))

    assert recovered_res.status == "ok"
    assert [entry.status for entry in recovered_res.trace] == ["forbidden", "ok", "failed"]
    failed_result = safe_gateway.results[2]
    assert "secret_col" not in " ".join(failed_result.notes)
    assert "internal_db" not in " ".join(failed_result.notes)

    # 3. Size limit (<= 8000 chars) enforced by ToolRegistry so ToolCallingAgent does not trip ContractError
    large_analytics = _CompatAnalyticsPort(many_metrics=90)
    _, large_gateway, _ = _build_full_stack(analytics=large_analytics)
    pm_unrestricted_id = make_result_id("get_production_metrics", pm_args, UNRESTRICTED_CTX, status="ok")
    large_calc_args: dict[str, Any] = {
        "result_ids": [pm_unrestricted_id],
        "operation": "sum",
        "target_columns": ["actual_qty"],
    }
    pm_obs = large_gateway.execute(ToolCall(name="get_production_metrics", arguments=pm_args), UNRESTRICTED_CTX)
    assert pm_obs.status == "ok"
    large_res = large_gateway.execute(ToolCall(name="calculate_table", arguments=large_calc_args), UNRESTRICTED_CTX)
    assert len(large_res.model_dump_json()) <= 8000
    assert large_res.status == "incomplete"
