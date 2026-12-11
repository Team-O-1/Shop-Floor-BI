from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import JsonValue

from backend.llm.agent.action_selector import bind_result_references
from backend.llm.agent.state import AgentRunState
from backend.llm.contracts import Intent, Observation, ToolCall, ToolContext, ToolResult
from backend.rag import KnowledgeBaseService
from backend.tools import (
    AnalyticsMetricItem,
    AnalyticsOutput,
    CalculateTableTool,
    ComparePeriodsTool,
    DatabaseQueryResult,
    DetectAnomaliesTool,
    DiagnoseAnomaliesTool,
    ForecastShiftOutputTool,
    JoinResultsTool,
    SchemaSnapshot,
    StoredResultTable,
    ToolRegistry,
    TransformTableTool,
    build_default_registry,
)

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"
CTX = ToolContext(run_id="run-analytics", principal_id="lead-1", scope_ids=("S-102",))


class _InMemoryResultStore:
    def __init__(self) -> None:
        self.items: dict[str, StoredResultTable] = {}

    def get_result(self, result_id: str, *, context: ToolContext | None = None) -> StoredResultTable | None:
        return self.items.get(result_id)

    def save_result(self, table: StoredResultTable, *, context: ToolContext | None = None) -> None:
        self.items[table.result_id] = table


class _MockAnalyticsEngine:
    def __init__(self, *, crash: bool = False) -> None:
        self.crash = crash
        self.calls: list[tuple[str, Any, dict[str, JsonValue]]] = []

    def _maybe_crash(self) -> None:
        if self.crash:
            raise RuntimeError("secret-analytics-token-xyz")

    def calculate_table(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("calculate_table", table.result_id, dict(params or {})))
        total = sum(int(r.get("actual_qty") or 0) for r in table.rows)
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="sum_actual",
                    label="Суммарный выпуск",
                    value=total,
                    unit="шт",
                ),
            ),
            columns=("sum_actual",),
            rows=({"sum_actual": total},),
            period=table.period,
        )

    def compare_periods(
        self,
        baseline: StoredResultTable,
        current: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("compare_periods", (baseline.result_id, current.result_id), dict(params or {})))
        base_qty = sum(int(r.get("actual_qty") or 0) for r in baseline.rows)
        curr_qty = sum(int(r.get("actual_qty") or 0) for r in current.rows)
        delta = curr_qty - base_qty
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="delta_actual_qty",
                    label="Изменение выпуска",
                    value=delta,
                    unit="шт",
                ),
            ),
            period=f"{baseline.period} vs {current.period}",
        )

    def diagnose_anomalies(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("diagnose_anomalies", [t.result_id for t in tables], dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="root_cause_driver",
                    label="Основной фактор отклонения",
                    value="Простой подачи материала на S-102 (65 мин)",
                    unit="",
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
        self._maybe_crash()
        self.calls.append(("join_results", [t.result_id for t in tables], dict(params or {})))
        joined_row = {**tables[0].rows[0], "downtime_min": 65}
        return AnalyticsOutput(
            status="ok",
            items=(),
            columns=tuple(joined_row.keys()),
            rows=(joined_row,),
        )

    def transform_table(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("transform_table", table.result_id, dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(),
            columns=table.columns,
            rows=table.rows[:1],
        )

    def detect_anomalies(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("detect_anomalies", table.result_id, dict(params or {})))
        return AnalyticsOutput(
            status="incomplete",
            items=(
                AnalyticsMetricItem(
                    key="anomaly_s102",
                    label="Аномалия доли брака S-102",
                    value=15.99,
                    unit="%",
                ),
            ),
            notes=("Малый объём выборки для z-score.",),
        )

    def forecast_shift_output(
        self,
        table: StoredResultTable,
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("forecast_shift_output", table.result_id, dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="forecast_next_shift",
                    label="Прогноз выпуска следующей смены",
                    value=810,
                    unit="шт",
                ),
            ),
        )

    def run_what_if_scenario(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("run_what_if_scenario", [t.result_id for t in tables], dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="profit_delta",
                    label="Изменение прибыли",
                    value=45000,
                    unit="руб",
                ),
            ),
            columns=("scenario_name", "profit_delta"),
            rows=({"scenario_name": "base", "profit_delta": 45000},),
        )

    def compare_scenarios(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("compare_scenarios", [t.result_id for t in tables], dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="best_scenario",
                    label="Лучший сценарий",
                    value="S1",
                    unit="",
                ),
            ),
        )

    def find_bottleneck(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("find_bottleneck", [t.result_id for t in tables], dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="bottleneck_machine",
                    label="Узкое место",
                    value="S-102",
                    unit="",
                ),
            ),
        )

    def evaluate_action_effect(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        self._maybe_crash()
        self.calls.append(("evaluate_action_effect", [t.result_id for t in tables], dict(params or {})))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="effect_summary",
                    label="Эффект действия",
                    value="рост выпуска +18%",
                    unit="",
                ),
            ),
        )


class _DummyDb:
    def execute_query(self, sql, params=None, *, allowed_tables=(), limit=None) -> DatabaseQueryResult:
        return DatabaseQueryResult(columns=(), rows=())

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(tables={"production_metrics": ("id",)})


def test_analytics_tools_execute_chain_and_preserve_provenance() -> None:
    store = _InMemoryResultStore()
    store.save_result(
        StoredResultTable(
            result_id="res_base",
            columns=("shift_name", "machine_code", "actual_qty"),
            rows=({"shift_name": "Смена 1", "machine_code": "S-102", "actual_qty": 950},),
            period="Смена 1",
        ),
        context=CTX,
    )
    store.save_result(
        StoredResultTable(
            result_id="res_curr",
            columns=("shift_name", "machine_code", "actual_qty"),
            rows=({"shift_name": "Смена 2", "machine_code": "S-102", "actual_qty": 720},),
            period="Смена 2",
        ),
        context=CTX,
    )
    store.save_result(
        StoredResultTable(
            result_id="res_empty",
            columns=("shift_name",),
            rows=(),
            period="Смена 3",
        ),
        context=CTX,
    )

    analytics = _MockAnalyticsEngine()
    registry = ToolRegistry(
        [
            CalculateTableTool(store, analytics),
            ComparePeriodsTool(store, analytics),
            JoinResultsTool(store, analytics),
            TransformTableTool(store, analytics),
            DiagnoseAnomaliesTool(store, analytics),
            DetectAnomaliesTool(store, analytics),
            ForecastShiftOutputTool(store, analytics),
        ]
    )

    calc = registry.execute(
        ToolCall(name="calculate_table", arguments={"result_ids": ["res_curr"], "operation": "sum"}),
        CTX,
    )
    assert calc.status == "ok"
    assert calc.facts[0].value == 720
    assert calc.facts[0].source_ids == ("res_curr",)

    comp = registry.execute(
        ToolCall(name="compare_periods", arguments={"result_ids": ["res_base", "res_curr"]}),
        CTX,
    )
    assert comp.status == "ok"
    assert comp.facts[0].value == -230
    assert comp.period == "Смена 1 vs Смена 2"

    joined = registry.execute(
        ToolCall(
            name="join_results",
            arguments={"result_ids": ["res_curr", "res_base"], "join_keys": ["machine_code"]},
        ),
        CTX,
    )
    assert joined.status == "ok"
    assert joined.result_id in store.items
    assert any(f.label == "Количество строк результата" and f.value == 1 for f in joined.facts)

    # Chaining derived result_id into diagnose_anomalies
    diag = registry.execute(
        ToolCall(
            name="diagnose_anomalies",
            arguments={"result_ids": [joined.result_id], "focus_metric": "actual_qty"},
        ),
        CTX,
    )
    assert diag.status == "ok"
    assert diag.kind == "diagnosis"
    assert "65 мин" in str(diag.facts[0].value)

    trans = registry.execute(
        ToolCall(name="transform_table", arguments={"result_ids": ["res_curr"], "limit": 1}),
        CTX,
    )
    assert trans.status == "ok"
    assert trans.result_id in store.items

    detect = registry.execute(
        ToolCall(name="detect_anomalies", arguments={"result_ids": ["res_curr"], "method": "zscore"}),
        CTX,
    )
    assert detect.status == "incomplete"
    assert detect.kind == "diagnosis"
    assert detect.facts[0].value == 15.99

    forecast = registry.execute(
        ToolCall(name="forecast_shift_output", arguments={"result_ids": ["res_curr"], "horizon_shifts": 1}),
        CTX,
    )
    assert forecast.status == "ok"
    assert forecast.kind == "diagnosis"
    assert forecast.facts[0].value == 810

    # Missing & empty result_id guards
    missing = registry.execute(
        ToolCall(name="calculate_table", arguments={"result_ids": ["does_not_exist"]}),
        CTX,
    )
    assert missing.status == "failed"

    empty = registry.execute(
        ToolCall(name="calculate_table", arguments={"result_ids": ["res_empty"]}),
        CTX,
    )
    assert empty.status == "no_data"


def test_analytics_tools_error_isolation_and_bind_result_references() -> None:
    store = _InMemoryResultStore()
    store.save_result(
        StoredResultTable(result_id="r1", columns=("a",), rows=({"a": 1},)),
        context=CTX,
    )
    store.save_result(
        StoredResultTable(result_id="r2", columns=("a",), rows=({"a": 2},)),
        context=CTX,
    )
    crashing_registry = ToolRegistry([CalculateTableTool(store, _MockAnalyticsEngine(crash=True))])
    crashed = crashing_registry.execute(
        ToolCall(name="calculate_table", arguments={"result_ids": ["r1"]}),
        CTX,
    )
    assert crashed.status == "failed"
    assert "secret-analytics-token-xyz" not in " ".join(crashed.notes)

    kb = KnowledgeBaseService.from_directory(KB_DIR)
    full_registry = build_default_registry(
        kb=kb,
        db=_DummyDb(),
        result_store=store,
        analytics=_MockAnalyticsEngine(),
    )
    assert len(full_registry) == 18
    specs = full_registry.list_specs(CTX)

    # With 0 observations, all 9 result_refs tools are hidden by bind_result_references
    state0 = AgentRunState(
        context=CTX,
        original_question="Сравни смены",
        intent=Intent(mode="compare"),
        remaining_tool_calls=5,
    )
    names0 = {s.name for s in bind_result_references(state0, specs)}
    assert names0 == {
        "search_docs",
        "get_production_metrics",
        "get_downtime_events",
        "get_shop_floor_reference",
        "get_event_timeline",
        "describe_metric",
        "get_open_incidents",
        "find_bottleneck",
        "evaluate_action_effect",
    }

    # With 1 ok observation, 1-ref tools appear, 2-ref tools stay hidden
    state0.observations.append(
        Observation(
            call=ToolCall(name="get_production_metrics", arguments={}),
            result=ToolResult(result_id="r1", status="ok", kind="query"),
        )
    )
    names1 = {s.name for s in bind_result_references(state0, specs)}
    assert {
        "calculate_table",
        "transform_table",
        "diagnose_anomalies",
        "detect_anomalies",
        "forecast_shift_output",
        "run_what_if_scenario",
    } <= names1
    assert "compare_periods" not in names1
    assert "compare_scenarios" not in names1
    assert "join_results" not in names1

    # With 2 ok observations, compare_periods, compare_scenarios, and join_results appear with enum=["r1", "r2"]
    state0.observations.append(
        Observation(
            call=ToolCall(name="get_downtime_events", arguments={}),
            result=ToolResult(result_id="r2", status="ok", kind="query"),
        )
    )
    bound2 = {s.name: s for s in bind_result_references(state0, specs)}
    assert "compare_periods" in bound2
    assert "compare_scenarios" in bound2
    assert "join_results" in bound2
    assert bound2["compare_periods"].parameters["properties"]["result_ids"]["items"]["enum"] == ["r1", "r2"]
    assert bound2["compare_scenarios"].parameters["properties"]["result_ids"]["items"]["enum"] == ["r1", "r2"]
