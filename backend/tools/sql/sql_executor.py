from contextlib import closing
import time
from typing import Any, Callable


class SqlExecutor:
    UNIT_MAP: dict[str, str] = {
        "defect_rate_pct": "%",
        "startup_defect_rate_pct": "%",
        "plan_deviation_pct": "%",
        "downtime_min": "мин",
        "duration_min": "мин",
        "changeover_min": "мин",
        "setup_time_min": "мин",
        "queue_wait_min": "мин",
        "std_cycle_time_sec": "сек",
        "planned_qty": "шт",
        "actual_qty": "шт",
        "defect_qty": "шт",
        "shift_capacity_qty": "шт",
        "demand_qty": "шт",
        "committed_qty": "шт",
        "remaining_demand_qty": "шт",
        "wip_qty": "шт",
        "buffer_limit_qty": "шт",
        "max_capacity_per_hour": "шт/ч",
        "line_max_capacity_per_hour": "шт/ч",
        "nominal_capacity_per_hour": "шт/ч",
        "actual_throughput_per_hour": "шт/ч",
        "unit_price": "руб",
        "variable_cost_per_unit": "руб",
        "margin_per_unit": "руб",
        "defect_cost_per_unit": "руб",
        "fixed_cost_per_shift": "руб",
        "downtime_cost_per_hour": "руб/ч",
    }

    LABEL_MAP: dict[str, str] = {
        "actual_qty": "Фактический выпуск",
        "planned_qty": "Плановый выпуск",
        "defect_qty": "Объём брака",
        "defect_rate_pct": "Доля брака",
        "startup_defect_rate_pct": "Пусковой брак",
        "plan_deviation_pct": "Отклонение от плана",
        "downtime_min": "Длительность простоя",
        "duration_min": "Длительность простоя",
        "changeover_min": "Время переналадки",
        "setup_time_min": "Время наладки",
        "queue_wait_min": "Ожидание в очереди",
        "std_cycle_time_sec": "Нормативное время цикла",
        "shift_capacity_qty": "Мощность смены",
        "demand_qty": "Спрос по заказам",
        "committed_qty": "Законтрактованный объём",
        "remaining_demand_qty": "Остаточный спрос",
        "wip_qty": "Объём НЗП",
        "buffer_limit_qty": "Лимит буфера НЗП",
        "max_capacity_per_hour": "Макс. производительность станка",
        "line_max_capacity_per_hour": "Макс. производительность линии",
        "nominal_capacity_per_hour": "Нормативная производительность",
        "actual_throughput_per_hour": "Фактическая пропускная способность",
        "unit_price": "Цена за единицу",
        "variable_cost_per_unit": "Переменные затраты на ед.",
        "margin_per_unit": "Маржа на единицу",
        "defect_cost_per_unit": "Потери на ед. брака",
        "fixed_cost_per_shift": "Постоянные затраты за смену",
        "downtime_cost_per_hour": "Стоимость часа простоя",
    }

    def __init__(
        self,
        db_connection_factory: Callable[[], Any] | None = None,
        mock_rows: list[dict[str, Any]] | None = None,
        max_facts_per_call: int = 100,
        *,
        max_rows: int | None = None,
    ) -> None:
        self.db_connection_factory = db_connection_factory
        self.max_facts_per_call = max_facts_per_call
        self.max_rows = max_rows
        self.mock_rows: list[dict[str, Any]] = (
            mock_rows
            if mock_rows is not None
            else [
                {
                    "shift_name": "Смена 1 (день)",
                    "workshop_name": "Цех сборки №1",
                    "line_code": "LN-1",
                    "machine_code": "M-02",
                    "planned_qty": 400,
                    "actual_qty": 340,
                    "defect_qty": 15,
                    "defect_rate_pct": 4.23,
                    "plan_deviation_pct": -15.0,
                    "downtime_min": 45,
                },
            ]
        )

    def _fetch_rows(
        self, conn: Any, sql: str, params: dict[str, Any]
    ) -> tuple[list[str], list[dict[str, Any]], bool]:
        cursor = conn.cursor()
        try:
            cursor.execute(sql, params)
            raw_rows = cursor.fetchall() if self.max_rows is None else cursor.fetchmany(self.max_rows + 1)
            truncated = self.max_rows is not None and len(raw_rows) > self.max_rows
            col_names = [desc[0] for desc in (cursor.description or [])]
            rows = [
                r if isinstance(r, dict) else dict(zip(col_names, r))
                for r in raw_rows[:self.max_rows]
            ]
            return col_names, rows, truncated
        finally:
            close_cursor = getattr(cursor, "close", None)
            if callable(close_cursor):
                close_cursor()

    def execute(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        started = time.perf_counter()

        if self.db_connection_factory is not None:
            try:
                with closing(self.db_connection_factory()) as conn:
                    col_names, rows, truncated = self._fetch_rows(conn, sql, params or {})
                elapsed_ms = round(
                    (time.perf_counter() - started) * 1000.0, 2
                )
                return {
                    "ok": True,
                    "columns": col_names,
                    "rows": rows,
                    "row_count": len(rows),
                    "truncated": truncated,
                    "execution_time_ms": elapsed_ms,
                    "is_mocked": False,
                    "error": None,
                }
            except Exception as exc:
                elapsed_ms = round(
                    (time.perf_counter() - started) * 1000.0, 2
                )
                return {
                    "ok": False,
                    "columns": [],
                    "rows": [],
                    "row_count": 0,
                    "execution_time_ms": elapsed_ms,
                    "is_mocked": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        rows = [dict(r) for r in self.mock_rows]
        columns = list(rows[0].keys()) if rows else []
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "execution_time_ms": elapsed_ms,
            "is_mocked": True,
            "error": None,
        }

    def build_tool_result(
        self,
        exec_result: dict[str, Any],
        result_id: str,
        fact_cls: Any,
        tool_result_cls: Any,
        period: str = "",
        fact_prefix: str = "sql",
        source_ids: tuple[str, ...] = (),
    ) -> Any:
        if not exec_result.get("ok", True):
            err_msg = exec_result.get("error") or "Ошибка выполнения SQL."
            return tool_result_cls(
                result_id=result_id,
                status="failed",
                kind="query",
                facts=(),
                period=period,
                notes=(err_msg,),
            )

        rows: list[dict[str, Any]] = exec_result.get("rows", [])
        if not rows:
            return tool_result_cls(
                result_id=result_id,
                status="no_data",
                kind="query",
                facts=(),
                period=period,
                notes=("По заданным фильтрам данные не найдены.",),
            )

        facts: list[Any] = []
        truncated = False
        for idx, row in enumerate(rows, start=1):
            scope_parts = [
                str(row[k])
                for k in (
                    "shift_name",
                    "workshop_name",
                    "line_code",
                    "machine_code",
                    "product_code",
                    "route_code",
                    "incident_id",
                )
                if row.get(k) not in (None, "")
            ]
            scope = f" ({', '.join(scope_parts)})" if scope_parts else ""
            row_sources = source_ids or (f"db_row_{idx}",)
            for col, val in row.items():
                if col in self.LABEL_MAP and val is not None:
                    if len(facts) >= self.max_facts_per_call:
                        truncated = True
                        break
                    facts.append(
                        fact_cls(
                            fact_id=f"{fact_prefix}_{result_id}_{idx}_{col}",
                            label=f"{self.LABEL_MAP[col]}{scope}",
                            value=val,
                            unit=self.UNIT_MAP.get(col, ""),
                            source_ids=row_sources,
                        )
                    )
            if truncated:
                break

        notes_list: list[str] = []
        if exec_result.get("is_mocked"):
            notes_list.append("Данные получены из тестовой витрины (mock).")
        if truncated:
            notes_list.append(
                f"Список фактов ограничен лимитом {self.max_facts_per_call}."
            )

        return tool_result_cls(
            result_id=result_id,
            status="ok",
            kind="query",
            facts=tuple(facts),
            period=period,
            notes=tuple(notes_list),
        )
