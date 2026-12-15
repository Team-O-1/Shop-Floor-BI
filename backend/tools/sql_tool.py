from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.llm.errors import ContractError, ProviderError
from backend.tools._query_helpers import (
    build_compact_row_facts,
    format_number,
    infer_period_label,
    make_unique_fact_id,
    persist_stored_table,
)
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    BaseTool,
    ToolKind,
    ToolDependencyError,
    ToolScopeError,
    ToolValidationError,
)
from backend.tools.ports import ResultStorePort, StoredResultTable
from backend.tools.sql.sql_executor import SqlExecutor
from backend.tools.sql.sql_validator import SqlValidator


class SqlQueryTool(BaseTool):
    name = "query_production_metrics"
    description = (
        "Выполняет read-only аналитические SQL-запросы по производственным данным "
        "(выпуск, брак, простои, НЗП, маршруты и инциденты) через семантический слой, "
        "валидатор и исполнитель БД."
    )
    kind: ToolKind = "query"

    def __init__(
        self,
        *,
        semantic_layer: Any,
        sql_generator: Any,
        sql_validator: SqlValidator,
        sql_executor: SqlExecutor,
        sql_request_cls: Any = None,
        result_store: ResultStorePort | None = None,
        dialect: str = "sqlite",
        max_retries: int = 2,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._semantic = semantic_layer
        self._generator = sql_generator
        self._validator = sql_validator
        self._executor = sql_executor
        self._sql_request_cls = sql_request_cls
        self._result_store = result_store
        self._dialect = dialect
        self._max_retries = max(0, int(max_retries))

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {"type": "string", "minLength": 1, "maxLength": 1000},
                "filters": {"type": "object"},
                "params": {"type": "object"},
                "allowed_parameters": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "expected_columns": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "period": {"type": "string", "maxLength": 128},
            },
            "required": ["question"],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        if context.scope_ids:
            raise ToolScopeError("Для этой области доступа используйте типовые аналитические запросы.")

        question = str(arguments.get("question") or "").strip()
        if not question:
            raise ToolValidationError("Параметр 'question' не может быть пустым.")

        raw_filters = arguments.get("filters")
        filters: dict[str, Any] = dict(raw_filters) if isinstance(raw_filters, Mapping) else {}

        raw_params = arguments.get("params")
        params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, Mapping) else {}

        explicit_period = str(arguments.get("period") or "").strip()
        allowed_params = tuple(
            str(item).strip()
            for item in (arguments.get("allowed_parameters") or ())
            if str(item).strip()
        )
        expected_cols = tuple(
            str(col).strip()
            for col in (arguments.get("expected_columns") or ())
            if str(col).strip()
        )

        schema_ctx = self._semantic.get_schema_context(filters)
        tables_map = schema_ctx.get("tables") if isinstance(schema_ctx, Mapping) else None
        allowed_tables = set(tables_map.keys()) if isinstance(tables_map, Mapping) else set()

        feedback = ""
        for _ in range(self._max_retries + 1):
            req = self._semantic.build_sql_request(
                question=question,
                sql_request_cls=self._sql_request_cls,
                filters=filters,
                allowed_parameters=allowed_params,
                expected_columns=expected_cols,
                dialect=self._dialect,
                feedback=feedback,
            )
            try:
                candidate = self._generator.generate(req)
            except ContractError:
                feedback = "Верни SQL, список имён разрешённых привязок без двоеточий и ожидаемые колонки по порядку."
                continue
            except ProviderError:
                raise ToolDependencyError("Модель для генерации SQL временно недоступна.") from None
            check = self._validator.validate_candidate(
                candidate,
                allowed_tables=allowed_tables,
                allowed_parameters=allowed_params,
                expected_columns=expected_cols,
            )

            if check.get("is_valid"):
                exec_res = self._executor.execute(check["sanitized_sql"], params=params)
                ok = exec_res.get("ok") if isinstance(exec_res, Mapping) else getattr(exec_res, "ok", True)
                if ok is False:
                    raise ToolDependencyError("Не удалось выполнить аналитический SQL-запрос.")
                rows, columns, notes = self._extract_rows_and_meta(exec_res)
                if expected_cols and not set(expected_cols) <= set(columns):
                    feedback = "Верни ожидаемые колонки в фактической проекции SELECT."
                    continue
                truncated = (
                    exec_res.get("truncated") if isinstance(exec_res, Mapping)
                    else getattr(exec_res, "truncated", False)
                )
                if truncated:
                    notes += ("Таблица усечена по лимиту строк.",)
                period = infer_period_label(rows, explicit_period=explicit_period)

                if not rows:
                    return self.build_result(
                        arguments,
                        context,
                        status="no_data",
                        facts=(),
                        period=period,
                        notes=notes or ("По заданному запросу данные в БД не найдены.",),
                    )

                status = "incomplete" if truncated else "ok"
                result_id = self.make_result_id(arguments, context, status=status)
                if self._result_store is not None:
                    resolved_cols = columns or tuple(rows[0].keys())
                    persist_stored_table(
                        self._result_store,
                        StoredResultTable(
                            result_id=result_id,
                            columns=resolved_cols,
                            rows=rows,
                            period=period,
                            source_tool=self.name,
                            metadata={
                                "question": question, "row_count": len(rows), "truncated": truncated,
                                "sql": check["sanitized_sql"], "parameter_names": sorted(params),
                            },
                        ),
                        context=context,
                    )

                facts = self._build_facts(result_id=result_id, rows=rows)
                return ToolResult(
                    result_id=result_id,
                    status=status,
                    kind=self.kind,
                    facts=facts,
                    period=period,
                    notes=tuple(notes),
                )

            raw_errors = check.get("errors") or ()
            errors = tuple(str(err) for err in raw_errors if str(err).strip())
            feedback = "; ".join(errors)

        raise ToolValidationError(
            f"SQL не прошёл валидацию: {feedback or 'неизвестная ошибка валидации'}"
        )

    def _extract_rows_and_meta(
        self,
        exec_res: Any,
    ) -> tuple[tuple[dict[str, JsonValue], ...], tuple[str, ...], tuple[str, ...]]:
        if isinstance(exec_res, Mapping):
            raw_rows = exec_res.get("rows") or ()
            raw_cols = exec_res.get("columns") or ()
            raw_notes = exec_res.get("notes") or ()
        else:
            raw_rows = getattr(exec_res, "rows", ()) or ()
            raw_cols = getattr(exec_res, "columns", ()) or ()
            raw_notes = getattr(exec_res, "notes", ()) or ()

        normalized_rows = [
            {str(k): v for k, v in row.items()}
            for row in raw_rows
            if isinstance(row, Mapping)
        ]
        columns = tuple(str(c) for c in raw_cols)
        notes = tuple(str(n) for n in raw_notes if str(n).strip())
        return tuple(normalized_rows), columns, notes

    def _build_facts(
        self,
        *,
        result_id: str,
        rows: tuple[dict[str, JsonValue], ...],
    ) -> tuple[Fact, ...]:
        used_ids: set[str] = set()
        facts: list[Fact] = [
            Fact(
                fact_id=make_unique_fact_id(result_id, "row_count", used_ids),
                label="Количество найденных строк",
                value=format_number(len(rows)),
                unit="шт",
                source_ids=(result_id,),
            )
        ]
        facts.extend(
            build_compact_row_facts(
                result_id,
                rows,
                max_rows=20,
                source_prefix="sql_row",
                default_source_ids=(result_id,),
            )
        )
        return tuple(facts)
