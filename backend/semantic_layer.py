from __future__ import annotations

from typing import Any


class SemanticLayer:
    def __init__(
        self,
        tables: dict[str, list[str]] | None = None,
        relations: list[dict[str, str]] | None = None,
        metrics: dict[str, dict[str, str]] | None = None,
        business_rules: list[str] | None = None,
    ) -> None:
        self.tables: dict[str, list[str]] = tables or {
            "production_metrics": [
                "id",
                "recorded_at",
                "shift_id",
                "workshop_id",
                "line_id",
                "machine_id",
                "planned_qty",
                "actual_qty",
                "defect_qty",
                "defect_reason",
                "order_status",
            ],
            "downtime_events": [
                "id",
                "machine_id",
                "line_id",
                "shift_id",
                "started_at",
                "ended_at",
                "duration_min",
                "reason",
                "incident_notes",
            ],
            "machines": [
                "machine_id",
                "machine_code",
                "line_id",
                "workshop_id",
                "machine_type",
                "max_capacity_per_hour",
            ],
            "lines": [
                "line_id",
                "line_code",
                "workshop_id",
                "line_name",
            ],
            "workshops": [
                "workshop_id",
                "workshop_code",
                "workshop_name",
            ],
            "shifts": [
                "shift_id",
                "shift_name",
                "shift_type",
                "start_time",
                "end_time",
            ],
        }

        self.relations: list[dict[str, str]] = relations or [
            {
                "left_table": "production_metrics",
                "right_table": "shifts",
                "join_type": "LEFT",
                "on_condition": (
                    "production_metrics.shift_id = shifts.shift_id"
                ),
            },
            {
                "left_table": "production_metrics",
                "right_table": "workshops",
                "join_type": "LEFT",
                "on_condition": (
                    "production_metrics.workshop_id = workshops.workshop_id"
                ),
            },
            {
                "left_table": "production_metrics",
                "right_table": "lines",
                "join_type": "LEFT",
                "on_condition": (
                    "production_metrics.line_id = lines.line_id"
                ),
            },
            {
                "left_table": "production_metrics",
                "right_table": "machines",
                "join_type": "LEFT",
                "on_condition": (
                    "production_metrics.machine_id = machines.machine_id"
                ),
            },
            {
                "left_table": "downtime_events",
                "right_table": "machines",
                "join_type": "LEFT",
                "on_condition": (
                    "downtime_events.machine_id = machines.machine_id"
                ),
            },
            {
                "left_table": "downtime_events",
                "right_table": "shifts",
                "join_type": "LEFT",
                "on_condition": (
                    "downtime_events.shift_id = shifts.shift_id"
                ),
            },
        ]

        self.metrics: dict[str, dict[str, str]] = metrics or {
            "defect_rate_pct": {
                "formula_sql": (
                    "ROUND(100.0 * COALESCE(SUM(defect_qty), 0) / "
                    "NULLIF(COALESCE(SUM(actual_qty), 0) + "
                    "COALESCE(SUM(defect_qty), 0), 0), 2)"
                ),
                "description": (
                    "Доля брака (%): defect_qty / "
                    "(actual_qty + defect_qty) * 100"
                ),
                "unit": "%",
            },
            "plan_deviation_pct": {
                "formula_sql": (
                    "ROUND(100.0 * (COALESCE(SUM(actual_qty), 0) - "
                    "COALESCE(SUM(planned_qty), 0)) / "
                    "NULLIF(COALESCE(SUM(planned_qty), 0), 0), 2)"
                ),
                "description": (
                    "Отклонение выпуска от плана (%): "
                    "(actual_qty - planned_qty) / planned_qty * 100"
                ),
                "unit": "%",
            },
            "total_downtime_min": {
                "formula_sql": "COALESCE(SUM(duration_min), 0)",
                "description": "Суммарная длительность простоев (мин)",
                "unit": "min",
            },
        }

        self.business_rules: list[str] = business_rules or [
            (
                "Доля брака: defect_qty / (actual_qty + defect_qty) * 100 "
                "с защитой NULLIF."
            ),
            (
                "Отклонение от плана (%): "
                "(actual_qty - planned_qty) / planned_qty * 100."
            ),
            (
                "Ночные смены фильтруются по shifts.shift_type = 'night'."
            ),
            (
                "Длительные простои по умолчанию: "
                "downtime_events.duration_min > 30."
            ),
            (
                "Согласованные алиасы колонок: shift_name, workshop_name, "
                "line_code, machine_code, planned_qty, actual_qty, "
                "defect_qty, defect_rate_pct, plan_deviation_pct, "
                "downtime_min."
            ),
        ]

    def get_schema_context(
        self, filters: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        relevant_tables = dict(self.tables)
        relevant_relations = list(self.relations)

        if filters:
            selected: set[str] = {"production_metrics"}
            if filters.get("machine") or filters.get("machine_code"):
                selected.update({"machines", "downtime_events"})
            if filters.get("line") or filters.get("line_code"):
                selected.add("lines")
            if filters.get("workshop") or filters.get("workshop_name"):
                selected.add("workshops")
            if filters.get("shift") or filters.get("shift_name"):
                selected.add("shifts")
            if filters.get("downtime") or filters.get("min_downtime_min"):
                selected.update({"downtime_events", "machines"})

            if len(selected) > 1:
                relevant_tables = {
                    k: v for k, v in self.tables.items() if k in selected
                }
                relevant_relations = [
                    r
                    for r in self.relations
                    if r["left_table"] in selected
                    and r["right_table"] in selected
                ]

        return {
            "tables": relevant_tables,
            "relations": relevant_relations,
            "metrics": self.metrics,
            "business_rules": self.business_rules,
            "schema_context": self._format_schema_text(
                relevant_tables, relevant_relations
            ),
        }

    def get_schema_text(
        self, filters: dict[str, Any] | None = None
    ) -> str:
        return self.get_schema_context(filters)["schema_context"]

    def _format_schema_text(
        self,
        tables: dict[str, list[str]],
        relations: list[dict[str, str]],
    ) -> str:
        lines: list[str] = ["TABLES:"]
        for tbl, cols in tables.items():
            lines.append(f"- {tbl}({', '.join(cols)})")

        lines.append("RELATIONS:")
        for rel in relations:
            lines.append(
                f"- {rel['left_table']} {rel['join_type']} JOIN "
                f"{rel['right_table']} ON {rel['on_condition']}"
            )

        lines.append("METRICS:")
        for name, meta in self.metrics.items():
            lines.append(
                f"- {name}: {meta['formula_sql']} "
                f"-- {meta['description']}"
            )

        lines.append("BUSINESS RULES:")
        for rule in self.business_rules:
            lines.append(f"- {rule}")

        return "\n".join(lines)
