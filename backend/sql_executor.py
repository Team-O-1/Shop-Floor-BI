from __future__ import annotations

import time
from typing import Any, Callable


class SqlExecutor:
    def __init__(
        self,
        db_connection_factory: Callable[[], Any] | None = None,
        mock_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.db_connection_factory = db_connection_factory
        self.mock_rows: list[dict[str, Any]] = (
            mock_rows
            if mock_rows is not None
            else [
                {
                    "shift_name": "Смена 1",
                    "workshop_name": "Участок А",
                    "machine_code": "S-101",
                    "planned_qty": 1000,
                    "actual_qty": 960,
                    "defect_qty": 40,
                    "defect_rate_pct": 4.0,
                    "plan_deviation_pct": -4.0,
                    "downtime_min": 15,
                },
                {
                    "shift_name": "Смена 2",
                    "workshop_name": "Участок А",
                    "machine_code": "S-102",
                    "planned_qty": 1000,
                    "actual_qty": 720,
                    "defect_qty": 137,
                    "defect_rate_pct": 15.99,
                    "plan_deviation_pct": -28.0,
                    "downtime_min": 65,
                },
                {
                    "shift_name": "Смена 3",
                    "workshop_name": "Участок Б",
                    "machine_code": "S-201",
                    "planned_qty": 900,
                    "actual_qty": 880,
                    "defect_qty": 27,
                    "defect_rate_pct": 2.98,
                    "plan_deviation_pct": -2.22,
                    "downtime_min": 10,
                },
                {
                    "shift_name": "Смена 4",
                    "workshop_name": "Участок Б",
                    "machine_code": "S-204",
                    "planned_qty": 900,
                    "actual_qty": 693,
                    "defect_qty": 103,
                    "defect_rate_pct": 12.94,
                    "plan_deviation_pct": -23.0,
                    "downtime_min": 50,
                },
            ]
        )

    def execute(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        started = time.perf_counter()

        if self.db_connection_factory is not None:
            conn = self.db_connection_factory()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(sql, params or {})
                    raw_rows = cursor.fetchall()
                    col_names = [
                        desc[0] for desc in (cursor.description or [])
                    ]
                    rows = [
                        r if isinstance(r, dict) else dict(zip(col_names, r))
                        for r in raw_rows
                    ]
                elapsed_ms = round(
                    (time.perf_counter() - started) * 1000.0, 2
                )
                return {
                    "columns": col_names,
                    "rows": rows,
                    "row_count": len(rows),
                    "execution_time_ms": elapsed_ms,
                    "is_mocked": False,
                }
            finally:
                close_fn = getattr(conn, "close", None)
                if callable(close_fn):
                    close_fn()

        rows = [dict(r) for r in self.mock_rows]
        columns = list(rows[0].keys()) if rows else []
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "execution_time_ms": elapsed_ms,
            "is_mocked": True,
        }

    @staticmethod
    def build_tool_result(
        exec_result: dict[str, Any],
        result_id: str,
        period: str = "",
        fact_prefix: str = "sql",
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = exec_result.get("rows", [])
        if not rows:
            return {
                "result_id": result_id,
                "status": "no_data",
                "kind": "query",
                "facts": (),
                "period": period,
                "notes": ("По заданным фильтрам данные не найдены.",),
            }

        unit_map = {
            "defect_rate_pct": "%",
            "plan_deviation_pct": "%",
            "downtime_min": "мин",
            "duration_min": "мин",
            "planned_qty": "шт",
            "actual_qty": "шт",
            "defect_qty": "шт",
        }
        label_map = {
            "actual_qty": "Фактический выпуск",
            "planned_qty": "Плановый выпуск",
            "defect_qty": "Объём брака",
            "defect_rate_pct": "Доля брака",
            "plan_deviation_pct": "Отклонение от плана",
            "downtime_min": "Длительность простоя",
            "duration_min": "Длительность простоя",
        }

        facts: list[dict[str, Any]] = []
        for idx, row in enumerate(rows, start=1):
            scope_parts = [
                str(row[k])
                for k in (
                    "shift_name",
                    "workshop_name",
                    "line_code",
                    "machine_code",
                )
                if row.get(k) not in (None, "")
            ]
            scope = f" ({', '.join(scope_parts)})" if scope_parts else ""
            for col, val in row.items():
                if col in label_map:
                    facts.append(
                        {
                            "fact_id": (
                                f"{fact_prefix}_{result_id}_{idx}_{col}"
                            ),
                            "label": f"{label_map[col]}{scope}",
                            "value": val,
                            "unit": unit_map.get(col, ""),
                            "source_ids": (f"db_row_{idx}",),
                        }
                    )

        notes = (
            ("Данные получены из тестовой витрины (mock).",)
            if exec_result.get("is_mocked")
            else ()
        )
        return {
            "result_id": result_id,
            "status": "ok",
            "kind": "query",
            "facts": tuple(facts),
            "period": period,
            "notes": notes,
        }
