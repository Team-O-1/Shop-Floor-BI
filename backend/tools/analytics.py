from __future__ import annotations

from abc import abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.tools._query_helpers import (
    add_in_clause,
    build_compact_row_facts,
    build_nullable_scope_where_clauses,
    filter_rows_for_scope_and_mock,
    infer_period_label,
    make_unique_fact_id,
    opt_str,
    persist_stored_table,
    require_tables,
    resolve_authorized_scope,
    scope_filter_properties,
)
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    BaseTool,
    ScopeRequest,
    ToolDependencyError,
    ToolError,
    ToolKind,
    ToolValidationError,
    check_data_coverage,
)
from backend.tools.ports import (
    AnalyticsOutput,
    AnalyticsPort,
    DatabasePort,
    DatabaseQueryResult,
    ResultStorePort,
    SchemaSnapshot,
    StoredResultTable,
)


def load_result_tables(
    result_store: ResultStorePort,
    result_ids: Sequence[str],
    *,
    context: ToolContext,
) -> list[StoredResultTable]:
    """Load stored tables by result_id or raise a safe ToolError if any is missing."""
    tables: list[StoredResultTable] = []
    for rid in result_ids:
        table = result_store.get_result(rid, context=context)
        if table is None:
            raise ToolError(
                f"Сохранённый результат '{rid}' не найден или недоступен.",
                status="failed",
            )
        tables.append(table)
    return tables


def finalize_analytics_output(
    *,
    tool: BaseTool,
    arguments: Mapping[str, JsonValue],
    context: ToolContext,
    output: AnalyticsOutput,
    source_result_ids: Sequence[str],
    derived_period: str,
    result_store: ResultStorePort | None,
    extra_notes: Sequence[str] = (),
) -> ToolResult:
    """Validate AnalyticsOutput, persist derived rows, and convert to ToolResult."""
    if not isinstance(output, AnalyticsOutput):
        raise ToolDependencyError("Модуль аналитики вернул некорректный формат результата.")

    period = output.period or derived_period
    status = output.status
    if status in {"ok", "incomplete"} and not output.items and not output.rows:
        status = "no_data"

    result_id = tool.make_result_id(arguments, context, status=status)
    if status in {"ok", "incomplete"} and output.rows and result_store is not None:
        columns = output.columns or tuple(output.rows[0].keys())
        persist_stored_table(
            result_store,
            StoredResultTable(
                result_id=result_id,
                columns=columns,
                rows=output.rows,
                period=period,
                source_tool=tool.name,
                metadata={"source_result_ids": list(source_result_ids)},
            ),
            context=context,
        )

    facts = _analytics_output_to_facts(result_id, output, source_result_ids)
    notes = tuple(dict.fromkeys([*extra_notes, *output.notes]))
    return ToolResult(
        result_id=result_id,
        status=status,
        kind=tool.kind,
        facts=facts,
        period=period,
        notes=notes,
    )


class _BaseAnalyticsTool(BaseTool):
    """Shared wrapper over ResultStorePort + Block 5 AnalyticsPort."""

    result_refs_field = "result_ids"
    min_result_ids: int = 1
    max_result_ids: int | None = 1
    require_all_non_empty: bool = True

    def __init__(
        self,
        result_store: ResultStorePort,
        analytics: AnalyticsPort,
        *,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._result_store = result_store
        self._analytics = analytics

    def _result_ids_schema(self, *, unique_items: bool = False) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "type": "array",
            "items": {"type": "string"},
            "minItems": self.min_result_ids,
        }
        if self.max_result_ids is not None:
            schema["maxItems"] = self.max_result_ids
        if unique_items:
            schema["uniqueItems"] = True
        return schema

    @abstractmethod
    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        """Invoke the corresponding Block 5 AnalyticsPort method."""

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_ids = arguments["result_ids"]
        result_ids = [str(item) for item in raw_ids]  # type: ignore[union-attr]
        tables = load_result_tables(self._result_store, result_ids, context=context)

        derived_period = " / ".join(dict.fromkeys(tbl.period for tbl in tables if tbl.period))
        has_empty = any(not tbl.rows for tbl in tables)
        all_empty = all(not tbl.rows for tbl in tables)
        if (self.require_all_non_empty and has_empty) or all_empty:
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=derived_period,
                notes=("Исходная выборка не содержит строк для анализа.",),
            )

        params = {key: val for key, val in arguments.items() if key != "result_ids"}
        output = self._invoke_analytics(tables, params, context)
        return finalize_analytics_output(
            tool=self,
            arguments=arguments,
            context=context,
            output=output,
            source_result_ids=result_ids,
            derived_period=derived_period,
            result_store=self._result_store,
        )


def _analytics_output_to_facts(
    result_id: str,
    output: AnalyticsOutput,
    source_result_ids: Sequence[str],
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    facts: list[Fact] = []
    fallback_sources = tuple(source_result_ids)

    for item in output.items:
        facts.append(
            Fact(
                fact_id=make_unique_fact_id(result_id, item.key, used_ids),
                label=item.label,
                value=item.value,
                unit=item.unit,
                source_ids=item.source_ids or fallback_sources,
            )
        )

    if not facts and output.rows:
        facts.append(
            Fact(
                fact_id=make_unique_fact_id(result_id, "row_count", used_ids),
                label="Количество строк результата",
                value=len(output.rows),
                unit="шт",
                source_ids=fallback_sources,
            )
        )
        facts.extend(
            build_compact_row_facts(
                result_id,
                output.rows,
                max_rows=20,
                source_prefix="an_row",
                default_source_ids=fallback_sources,
            )
        )

    return tuple(facts)


class CalculateTableTool(_BaseAnalyticsTool):
    """Run aggregations, KPIs, or ratios on a single stored result_id."""

    name = "calculate_table"
    description = (
        "Вычисляет агрегации, суммы, средние, доли и производные показатели по одному "
        "сохранённому результату выборки (1 result_id) через модуль аналитики."
    )
    kind: ToolKind = "query"
    min_result_ids = 1
    max_result_ids = 1

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(),
                "operation": {
                    "type": "string",
                    "enum": ["summary", "sum", "avg", "min", "max", "count", "ratio", "share", "custom"],
                },
                "target_columns": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                },
                "group_by": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "numerator_column": {"type": "string", "minLength": 1},
                "denominator_column": {"type": "string", "minLength": 1},
                "expression": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.calculate_table(tables[0], params=params, context=context)


class ComparePeriodsTool(_BaseAnalyticsTool):
    """Compare two stored result tables (baseline vs current) via AnalyticsPort."""

    name = "compare_periods"
    description = (
        "Сравнивает два сохранённых результата выборки (ровно 2 result_id: "
        "[базовый_период, сравниваемый_период]) по заданным метрикам и разрезам."
    )
    kind: ToolKind = "query"
    min_result_ids = 2
    max_result_ids = 2

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(unique_items=True),
                "metrics": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                },
                "group_by": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "baseline_label": {"type": "string", "minLength": 1, "maxLength": 100},
                "current_label": {"type": "string", "minLength": 1, "maxLength": 100},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.compare_periods(
            tables[0],
            tables[1],
            params=params,
            context=context,
        )


class JoinResultsTool(_BaseAnalyticsTool):
    """Join two or more stored result tables by common keys via AnalyticsPort."""

    name = "join_results"
    description = (
        "Объединяет два или более сохранённых результата выборки (например, показатели выпуска "
        "и события простоев) по общим ключам для дальнейшего анализа."
    )
    kind: ToolKind = "query"
    min_result_ids = 2
    max_result_ids = None
    require_all_non_empty = False

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(unique_items=True),
                "join_keys": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                },
                "join_type": {"type": "string", "enum": ["inner", "left", "outer"]},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.join_results(tables, params=params, context=context)


class TransformTableTool(_BaseAnalyticsTool):
    """Filter, sort, project, and limit a single stored result table via AnalyticsPort."""

    name = "transform_table"
    description = (
        "Фильтрует, сортирует, выбирает колонки и ограничивает число строк в одном "
        "сохранённом результате выборки (1 result_id)."
    )
    kind: ToolKind = "query"
    min_result_ids = 1
    max_result_ids = 1

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(),
                "filter_column": {"type": "string", "minLength": 1},
                "filter_operator": {
                    "type": "string",
                    "enum": ["eq", "ne", "gt", "gte", "lt", "lte", "contains"],
                },
                "filter_value": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "number"},
                        {"type": "boolean"},
                    ]
                },
                "sort_by": {"type": "string", "minLength": 1},
                "sort_order": {"type": "string", "enum": ["asc", "desc"]},
                "select_columns": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.transform_table(tables[0], params=params, context=context)


class DiagnoseAnomaliesTool(_BaseAnalyticsTool):
    """Decompose deviations and test diagnostic hypotheses over stored results."""

    name = "diagnose_anomalies"
    description = (
        "Выявляет причины отклонений от плана и всплесков брака, выполняет декомпозицию по "
        "разрезам (смена, участок, линия, станок, причина) и проверяет диагностические гипотезы "
        "по одному или нескольким сохранённым результатам."
    )
    kind: ToolKind = "diagnosis"
    min_result_ids = 1
    max_result_ids = None
    require_all_non_empty = False

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(unique_items=True),
                "focus_metric": {"type": "string", "minLength": 1},
                "dimension": {
                    "type": "string",
                    "enum": ["shift_name", "workshop_name", "line_code", "machine_code", "reason", "defect_reason"],
                },
                "hypothesis": {"type": "string", "minLength": 1, "maxLength": 300},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.diagnose_anomalies(tables, params=params, context=context)


class DetectAnomaliesTool(_BaseAnalyticsTool):
    """Detect statistical or threshold anomalies in a single stored result table."""

    name = "detect_anomalies"
    description = (
        "Обнаруживает статистические или пороговые аномалии в одном сохранённом результате "
        "(1 result_id) по выбранной метрике."
    )
    kind: ToolKind = "diagnosis"
    min_result_ids = 1
    max_result_ids = 1

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(),
                "metric": {"type": "string", "minLength": 1},
                "threshold": {"type": "number"},
                "method": {"type": "string", "enum": ["zscore", "iqr", "threshold", "auto"]},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.detect_anomalies(tables[0], params=params, context=context)


class ForecastShiftOutputTool(_BaseAnalyticsTool):
    """Forecast shift production output or defect/downtime trend from a stored result."""

    name = "forecast_shift_output"
    description = (
        "Прогнозирует сменный выпуск, долю брака или длительность простоев на заданный горизонт "
        "смен на основе одного сохранённого результата выборки (1 result_id)."
    )
    kind: ToolKind = "diagnosis"
    min_result_ids = 1
    max_result_ids = 1

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(),
                "horizon_shifts": {"type": "integer", "minimum": 1, "maximum": 14},
                "target_metric": {
                    "type": "string",
                    "enum": ["actual_qty", "defect_rate_pct", "downtime_min"],
                },
                "machine_code": {"type": "string", "minLength": 1, "maxLength": 64},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.forecast_shift_output(tables[0], params=params, context=context)


class RunWhatIfScenarioTool(_BaseAnalyticsTool):
    """Simulate a shop-floor what-if scenario (output, constraints, and profit impact)."""

    name = "run_what_if_scenario"
    description = (
        "Моделирует сценарий 'что если' (сокращение простоя, перераспределение загрузки на резервный "
        "станок, изменение брака или мощности) с учётом ограничений линии, спроса и экономики единицы "
        "продукции (unit_economics и capacity_and_demand из get_shop_floor_reference или допущений)."
    )
    kind: ToolKind = "scenario"
    min_result_ids = 1
    max_result_ids = None
    require_all_non_empty = False

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(unique_items=True),
                **{
                    key: {"type": ["number", "null"], "minimum": 0, "maximum": 1_000_000_000}
                    for key in (
                        "good_units_per_hour", "downstream_capacity_qty", "remaining_demand_qty",
                        "margin_per_unit", "implementation_cost",
                    )
                },
                "scenario_name": {"type": "string", "minLength": 1, "maxLength": 120},
                "scenario_type": {
                    "type": "string",
                    "enum": [
                        "reduce_downtime",
                        "reallocate_load",
                        "reduce_defect_rate",
                        "increase_capacity",
                        "change_shift_plan",
                        "custom",
                    ],
                },
                "target_machine": {"type": "string", "minLength": 1, "maxLength": 64},
                "backup_machine": {"type": "string", "minLength": 1, "maxLength": 64},
                "line_code": {"type": "string", "minLength": 1, "maxLength": 64},
                "change_description": {"type": "string", "minLength": 1, "maxLength": 300},
                "delta_downtime_min": {"type": "number"},
                "delta_defect_rate_pct": {"type": "number"},
                "delta_capacity_pct": {"type": "number"},
                "reallocated_qty": {"type": "number", "minimum": 0},
                "assumed_unit_price": {"type": "number", "minimum": 0},
                "assumed_variable_cost": {"type": "number", "minimum": 0},
                "assumed_defect_cost": {"type": "number", "minimum": 0},
                "assumed_remaining_demand_qty": {"type": "number", "minimum": 0},
                "assumed_changeover_min": {"type": "number", "minimum": 0},
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.run_what_if_scenario(tables, params=params, context=context)


class CompareScenariosTool(_BaseAnalyticsTool):
    """Compare two or more simulated what-if scenarios by profit, output, and constraints."""

    name = "compare_scenarios"
    description = (
        "Сравнивает два или более рассчитанных сценария (по их result_id из run_what_if_scenario "
        "или базовой выборки) по прибыли, выпуску, доле брака и реализуемости."
    )
    kind: ToolKind = "scenario"
    min_result_ids = 2
    max_result_ids = None
    require_all_non_empty = False

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "result_ids": self._result_ids_schema(unique_items=True),
                "metrics": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                },
                "baseline_result_id": {"type": "string", "minLength": 1, "maxLength": 120},
                "criterion": {
                    "type": "string",
                    "enum": ["profit", "output", "defect_rate", "feasibility", "balanced"],
                },
            },
            "required": ["result_ids"],
            "additionalProperties": False,
        }

    def _invoke_analytics(
        self,
        tables: Sequence[StoredResultTable],
        params: Mapping[str, JsonValue],
        context: ToolContext,
    ) -> AnalyticsOutput:
        return self._analytics.compare_scenarios(tables, params=params, context=context)


_ROUTE_COLUMNS: tuple[str, ...] = (
    "id",
    "route_code",
    "product_code",
    "step_order",
    "operation_name",
    "std_cycle_time_sec",
    "setup_time_min",
    "nominal_capacity_per_hour",
)

_WIP_COLUMNS: tuple[str, ...] = (
    "id",
    "recorded_at",
    "route_code",
    "step_order",
    "wip_qty",
    "queue_wait_min",
    "buffer_limit_qty",
    "actual_throughput_per_hour",
)


class FindBottleneckTool(BaseTool):
    """Identify shop-floor bottleneck operations from production routes, WIP inventory, and metrics."""

    name = "find_bottleneck"
    description = (
        "Выявляет узкое место (bottleneck) производственного маршрута на основе таблиц маршрутов "
        "(production_routes), незавершённого производства/НЗП (wip_inventory) и опционально "
        "переданных выборок (result_ids) через модуль аналитики."
    )
    kind: ToolKind = "diagnosis"
    result_refs_field = None

    def __init__(
        self,
        db: DatabasePort | None,
        analytics: AnalyticsPort,
        *,
        result_store: ResultStorePort | None = None,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._db = db
        self._analytics = analytics
        self._result_store = result_store

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **scope_filter_properties(),
                "route_code": {"type": "string", "minLength": 1, "maxLength": 64},
                "product_code": {"type": "string", "minLength": 1, "maxLength": 64},
                "result_ids": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                    "uniqueItems": True,
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        raw_ids = arguments.get("result_ids")
        result_ids = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else []
        route_code = opt_str(arguments.get("route_code"))
        product_code = opt_str(arguments.get("product_code"))
        limit = int(arguments["limit"]) if "limit" in arguments else 100

        scope_req = ScopeRequest(
            workshop_name=opt_str(arguments.get("workshop_name")),
            line_code=opt_str(arguments.get("line_code")),
            machine_code=opt_str(arguments.get("machine_code")),
            shift_name=opt_str(arguments.get("shift_name")),
            shift_type=opt_str(arguments.get("shift_type")),  # type: ignore[arg-type]
        )
        resolved = resolve_authorized_scope(context, scope_req, db=self._db)

        if self._db is None and not result_ids:
            raise ToolValidationError(
                "Укажите result_ids или подключите БД для поиска узкого места."
            )

        tables: list[StoredResultTable] = []
        source_ids: list[str] = []
        extra_notes: list[str] = []

        if result_ids:
            if self._result_store is None:
                raise ToolDependencyError("Хранилище сохранённых результатов недоступно.")
            loaded = load_result_tables(self._result_store, result_ids, context=context)
            tables.extend(loaded)
            source_ids.extend(result_ids)

        if self._db is not None:
            snapshot = self._db.get_schema_snapshot()
            if not result_ids:
                require_tables(snapshot, ("production_routes", "wip_inventory"))

            for tbl_name, alias, scalar_cols, tag in (
                ("production_routes", "pr", _ROUTE_COLUMNS, "routes"),
                ("wip_inventory", "wip", _WIP_COLUMNS, "wip"),
            ):
                if tbl_name not in snapshot.tables:
                    continue
                q_res = self._query_route_or_wip(
                    table_name=tbl_name,
                    alias=alias,
                    scalar_columns=scalar_cols,
                    snapshot=snapshot,
                    resolved=resolved,
                    scope_req=scope_req,
                    route_code=route_code,
                    product_code=product_code,
                    limit=limit,
                )
                coverage = check_data_coverage(q_res, limit=limit)
                extra_notes.extend(coverage.notes)
                if q_res.rows:
                    src_id = f"{self.name}:{tag}"
                    cols = q_res.columns or tuple(q_res.rows[0].keys())
                    tables.append(
                        StoredResultTable(
                            result_id=src_id,
                            columns=cols,
                            rows=q_res.rows,
                            period=scope_req.shift_name or "",
                            source_tool=src_id,
                            metadata={"table": tbl_name, "row_count": len(q_res.rows)},
                        )
                    )
                    source_ids.append(src_id)

        if not tables or all(not tbl.rows for tbl in tables):
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=scope_req.shift_name or "",
                notes=("Данные о маршрутах и НЗП по заданным фильтрам не найдены.",),
            )

        derived_period = infer_period_label(
            [row for tbl in tables for row in tbl.rows],
            shift_names=(scope_req.shift_name,) if scope_req.shift_name else (),
        )
        params = {
            key: val
            for key, val in arguments.items()
            if key != "result_ids" and val is not None
        }
        output = self._analytics.find_bottleneck(tables, params=params, context=context)
        return finalize_analytics_output(
            tool=self,
            arguments=arguments,
            context=context,
            output=output,
            source_result_ids=source_ids,
            derived_period=derived_period,
            result_store=self._result_store,
            extra_notes=extra_notes,
        )

    def _query_route_or_wip(
        self,
        *,
        table_name: str,
        alias: str,
        scalar_columns: tuple[str, ...],
        snapshot: SchemaSnapshot,
        resolved: Any,
        scope_req: ScopeRequest,
        route_code: str | None,
        product_code: str | None,
        limit: int,
    ) -> DatabaseQueryResult:
        table_cols = snapshot.tables[table_name]
        table_col_set = set(table_cols)
        allowed = [table_name]
        joins: list[str] = []
        select_cols = [
            f"{alias}.{col} AS {col}"
            for col in scalar_columns
            if col in table_col_set
        ]

        has_machines = "machine_id" in table_col_set and "machines" in snapshot.tables
        if has_machines:
            allowed.append("machines")
            joins.append(f"LEFT JOIN machines m ON {alias}.machine_id = m.machine_id")
            select_cols.extend(
                [
                    "m.machine_code AS machine_code",
                    "m.machine_type AS machine_type",
                    "m.max_capacity_per_hour AS max_capacity_per_hour",
                ]
            )

        has_lines = "lines" in snapshot.tables and ("line_id" in table_col_set or has_machines)
        if has_lines:
            allowed.append("lines")
            if "line_id" in table_col_set and has_machines:
                joins.append(f"LEFT JOIN lines l ON COALESCE({alias}.line_id, m.line_id) = l.line_id")
            elif "line_id" in table_col_set:
                joins.append(f"LEFT JOIN lines l ON {alias}.line_id = l.line_id")
            else:
                joins.append("LEFT JOIN lines l ON m.line_id = l.line_id")
            select_cols.append("l.line_code AS line_code")

        has_workshops = "workshops" in snapshot.tables and (
            "workshop_id" in table_col_set or has_machines or has_lines
        )
        if has_workshops:
            allowed.append("workshops")
            ws_sources: list[str] = []
            if "workshop_id" in table_col_set:
                ws_sources.append(f"{alias}.workshop_id")
            if has_machines:
                ws_sources.append("m.workshop_id")
            if has_lines:
                ws_sources.append("l.workshop_id")
            ws_expr = ws_sources[0] if len(ws_sources) == 1 else f"COALESCE({', '.join(ws_sources)})"
            joins.append(f"LEFT JOIN workshops w ON {ws_expr} = w.workshop_id")
            select_cols.append("w.workshop_name AS workshop_name")

        if "shift_id" in table_col_set and "shifts" in snapshot.tables:
            allowed.append("shifts")
            joins.append(f"LEFT JOIN shifts s ON {alias}.shift_id = s.shift_id")
            select_cols.extend(["s.shift_name AS shift_name", "s.shift_type AS shift_type"])

        clauses, params = build_nullable_scope_where_clauses(
            resolved,
            base_alias=alias,
            base_columns=table_cols,
            available_tables=snapshot.tables,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
            prefix=alias,
        )
        if route_code and "route_code" in table_col_set:
            add_in_clause(clauses, params, f"{alias}.route_code", (route_code,), f"{alias}_route", ascii_upper=True)
        if product_code and "product_code" in table_col_set:
            add_in_clause(
                clauses, params, f"{alias}.product_code", (product_code,), f"{alias}_prod", ascii_upper=True
            )

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        join_sql = f" {' '.join(joins)}" if joins else ""
        order_parts: list[str] = []
        if "route_code" in table_col_set:
            order_parts.append(f"{alias}.route_code ASC")
        if "step_order" in table_col_set:
            order_parts.append(f"{alias}.step_order ASC")
        if "id" in table_col_set:
            order_parts.append(f"{alias}.id ASC")
        order_sql = f" ORDER BY {', '.join(order_parts)}" if order_parts else ""
        sql = (
            f"SELECT {', '.join(select_cols)} "
            f"FROM {table_name} {alias}{join_sql}{where_sql}"
            f"{order_sql} LIMIT {int(limit)}"
        )
        res = self._db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
        return filter_rows_for_scope_and_mock(
            res,
            resolved,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
        )


__all__ = [
    "CalculateTableTool",
    "ComparePeriodsTool",
    "CompareScenariosTool",
    "DetectAnomaliesTool",
    "DiagnoseAnomaliesTool",
    "FindBottleneckTool",
    "ForecastShiftOutputTool",
    "JoinResultsTool",
    "RunWhatIfScenarioTool",
    "TransformTableTool",
    "finalize_analytics_output",
    "load_result_tables",
]
