from __future__ import annotations

from abc import abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.tools._query_helpers import (
    build_compact_row_facts,
    make_unique_fact_id,
    persist_stored_table,
)
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    BaseTool,
    ToolDependencyError,
    ToolError,
    ToolKind,
)
from backend.tools.ports import (
    AnalyticsOutput,
    AnalyticsPort,
    ResultStorePort,
    StoredResultTable,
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

        tables: list[StoredResultTable] = []
        for rid in result_ids:
            table = self._result_store.get_result(rid, context=context)
            if table is None:
                raise ToolError(
                    f"Сохранённый результат '{rid}' не найден или недоступен.",
                    status="failed",
                )
            tables.append(table)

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

        params = {
            key: val
            for key, val in arguments.items()
            if key != "result_ids" and val is not None
        }
        output = self._invoke_analytics(tables, params, context)
        if not isinstance(output, AnalyticsOutput):
            raise ToolDependencyError("Модуль аналитики вернул некорректный формат результата.")

        period = output.period or derived_period
        status = output.status
        if status in {"ok", "incomplete"} and not output.items and not output.rows:
            status = "no_data"

        result_id = self.make_result_id(arguments, context, status=status)
        if status in {"ok", "incomplete"} and output.rows:
            columns = output.columns or tuple(output.rows[0].keys())
            persist_stored_table(
                self._result_store,
                StoredResultTable(
                    result_id=result_id,
                    columns=columns,
                    rows=output.rows,
                    period=period,
                    source_tool=self.name,
                    metadata={"source_result_ids": result_ids},
                ),
                context=context,
            )

        facts = _analytics_output_to_facts(result_id, output, result_ids)
        return ToolResult(
            result_id=result_id,
            status=status,
            kind=self.kind,
            facts=facts,
            period=period,
            notes=output.notes,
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


__all__ = [
    "CalculateTableTool",
    "ComparePeriodsTool",
    "DetectAnomaliesTool",
    "DiagnoseAnomaliesTool",
    "ForecastShiftOutputTool",
    "JoinResultsTool",
    "TransformTableTool",
]
