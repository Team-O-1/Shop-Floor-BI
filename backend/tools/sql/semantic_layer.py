from __future__ import annotations

from typing import Any


DEFAULT_TABLES: dict[str, list[str]] = {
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

DEFAULT_RELATIONS: list[dict[str, str]] = [
    {
        "left_table": "production_metrics",
        "right_table": "shifts",
        "join_type": "LEFT",
        "on_condition": "production_metrics.shift_id = shifts.shift_id",
    },
    {
        "left_table": "production_metrics",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": "production_metrics.workshop_id = workshops.workshop_id",
    },
    {
        "left_table": "production_metrics",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": "production_metrics.line_id = lines.line_id",
    },
    {
        "left_table": "production_metrics",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "production_metrics.machine_id = machines.machine_id",
    },
    {
        "left_table": "downtime_events",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "downtime_events.machine_id = machines.machine_id",
    },
    {
        "left_table": "downtime_events",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(downtime_events.line_id, machines.line_id) = lines.line_id"
        ),
    },
    {
        "left_table": "downtime_events",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(machines.workshop_id, lines.workshop_id) = workshops.workshop_id"
        ),
    },
    {
        "left_table": "downtime_events",
        "right_table": "shifts",
        "join_type": "LEFT",
        "on_condition": "downtime_events.shift_id = shifts.shift_id",
    },
    {
        "left_table": "unit_economics",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "unit_economics.machine_id = machines.machine_id",
    },
    {
        "left_table": "unit_economics",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(unit_economics.line_id, machines.line_id) = lines.line_id"
        ),
    },
    {
        "left_table": "unit_economics",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(unit_economics.workshop_id, machines.workshop_id, lines.workshop_id) "
            "= workshops.workshop_id"
        ),
    },
    {
        "left_table": "capacity_and_demand",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "capacity_and_demand.machine_id = machines.machine_id",
    },
    {
        "left_table": "capacity_and_demand",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(capacity_and_demand.line_id, machines.line_id) = lines.line_id"
        ),
    },
    {
        "left_table": "capacity_and_demand",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(capacity_and_demand.workshop_id, machines.workshop_id, lines.workshop_id) "
            "= workshops.workshop_id"
        ),
    },
    {
        "left_table": "capacity_and_demand",
        "right_table": "shifts",
        "join_type": "LEFT",
        "on_condition": "capacity_and_demand.shift_id = shifts.shift_id",
    },
    {
        "left_table": "production_routes",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "production_routes.machine_id = machines.machine_id",
    },
    {
        "left_table": "production_routes",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(production_routes.line_id, machines.line_id) = lines.line_id"
        ),
    },
    {
        "left_table": "production_routes",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(production_routes.workshop_id, machines.workshop_id, lines.workshop_id) "
            "= workshops.workshop_id"
        ),
    },
    {
        "left_table": "wip_inventory",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "wip_inventory.machine_id = machines.machine_id",
    },
    {
        "left_table": "wip_inventory",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(wip_inventory.line_id, machines.line_id) = lines.line_id"
        ),
    },
    {
        "left_table": "wip_inventory",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(wip_inventory.workshop_id, machines.workshop_id, lines.workshop_id) "
            "= workshops.workshop_id"
        ),
    },
    {
        "left_table": "wip_inventory",
        "right_table": "shifts",
        "join_type": "LEFT",
        "on_condition": "wip_inventory.shift_id = shifts.shift_id",
    },
    {
        "left_table": "open_incidents",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "open_incidents.machine_id = machines.machine_id",
    },
    {
        "left_table": "open_incidents",
        "right_table": "lines",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(open_incidents.line_id, machines.line_id) = lines.line_id"
        ),
    },
    {
        "left_table": "open_incidents",
        "right_table": "workshops",
        "join_type": "LEFT",
        "on_condition": (
            "COALESCE(open_incidents.workshop_id, machines.workshop_id, lines.workshop_id) "
            "= workshops.workshop_id"
        ),
    },
    {
        "left_table": "open_incidents",
        "right_table": "shifts",
        "join_type": "LEFT",
        "on_condition": "open_incidents.shift_id = shifts.shift_id",
    },
    {
        "left_table": "open_incidents",
        "right_table": "downtime_events",
        "join_type": "LEFT",
        "on_condition": (
            "open_incidents.downtime_event_id = downtime_events.id"
        ),
    },
    {
        "left_table": "incident_actions",
        "right_table": "open_incidents",
        "join_type": "LEFT",
        "on_condition": (
            "incident_actions.incident_id = open_incidents.incident_id"
        ),
    },
    {
        "left_table": "incident_actions",
        "right_table": "machines",
        "join_type": "LEFT",
        "on_condition": "incident_actions.machine_id = machines.machine_id",
    },
    {
        "left_table": "incident_actions",
        "right_table": "shifts",
        "join_type": "LEFT",
        "on_condition": "incident_actions.shift_id = shifts.shift_id",
    },
]

DEFAULT_METRICS: dict[str, dict[str, str]] = {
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
    "total_wip_qty": {
        "formula_sql": "COALESCE(SUM(wip_qty), 0)",
        "description": "Суммарный объём НЗП (шт)",
        "unit": "pcs",
    },
    "avg_queue_wait_min": {
        "formula_sql": "ROUND(COALESCE(AVG(queue_wait_min), 0), 2)",
        "description": "Среднее время ожидания в очереди перед операцией (мин)",
        "unit": "min",
    },
}

DEFAULT_BUSINESS_RULES: list[str] = [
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
        "В unit_economics, capacity_and_demand, production_routes, wip_inventory "
        "и open_incidents уровни workshop_id, line_id и machine_id могут быть NULL; "
        "при соединении с оргструктурой используйте COALESCE."
    ),
    (
        "Узкие места (bottleneck) анализируются по production_routes и wip_inventory "
        "(сопоставление по route_code и step_order / machine_id)."
    ),
    (
        "Статусы инцидентов в open_incidents: 'open', 'in_progress', 'mitigated', 'closed'; "
        "уровни severity: 'low', 'medium', 'high', 'critical'."
    ),
    (
        "Согласованные алиасы колонок: shift_name, workshop_name, "
        "line_code, machine_code, planned_qty, actual_qty, "
        "defect_qty, defect_rate_pct, plan_deviation_pct, "
        "downtime_min."
    ),
]


class SemanticLayer:
    def __init__(
        self,
        tables: dict[str, list[str]] | None = None,
        relations: list[dict[str, str]] | None = None,
        metrics: dict[str, dict[str, str]] | None = None,
        business_rules: list[str] | None = None,
    ) -> None:
        self.tables: dict[str, list[str]] = (
            tables if tables is not None else {k: list(v) for k, v in DEFAULT_TABLES.items()}
        )
        self.relations: list[dict[str, str]] = (
            relations if relations is not None else [dict(r) for r in DEFAULT_RELATIONS]
        )
        self.metrics: dict[str, dict[str, str]] = (
            metrics if metrics is not None else {k: dict(v) for k, v in DEFAULT_METRICS.items()}
        )
        self.business_rules: list[str] = (
            business_rules if business_rules is not None else list(DEFAULT_BUSINESS_RULES)
        )

    def get_schema_context(
        self, filters: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        relevant_tables = dict(self.tables)
        relevant_relations = list(self.relations)

        if filters:
            selected: set[str] = set()
            has_domain_filter = False

            if filters.get("unit_economics") or filters.get("what_if"):
                selected.update({"unit_economics", "capacity_and_demand"})
                has_domain_filter = True
            if filters.get("capacity_and_demand") or filters.get("product_code"):
                selected.update({"capacity_and_demand", "unit_economics"})
                has_domain_filter = True
            if filters.get("bottleneck") or filters.get("route_code") or filters.get("wip"):
                selected.update({"production_routes", "wip_inventory"})
                has_domain_filter = True
            if filters.get("incidents") or filters.get("incident_id") or filters.get("action_id"):
                selected.update({"open_incidents", "incident_actions"})
                has_domain_filter = True
            if filters.get("downtime") or filters.get("min_downtime_min"):
                selected.update({"downtime_events", "machines", "lines", "shifts"})
                has_domain_filter = True

            if not selected:
                selected.add("production_metrics")

            if filters.get("machine") or filters.get("machine_code"):
                selected.add("machines")
                if not has_domain_filter:
                    selected.add("downtime_events")
                has_domain_filter = True
            if filters.get("line") or filters.get("line_code"):
                selected.add("lines")
                has_domain_filter = True
            if filters.get("workshop") or filters.get("workshop_name"):
                selected.add("workshops")
                has_domain_filter = True
            if filters.get("shift") or filters.get("shift_name"):
                selected.add("shifts")
                has_domain_filter = True

            if has_domain_filter:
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

    def build_sql_request(
        self,
        question: str,
        sql_request_cls: Any,
        filters: dict[str, Any] | None = None,
        allowed_parameters: tuple[str, ...] = (),
        expected_columns: tuple[str, ...] = (),
        dialect: str = "postgres",
        feedback: str = "",
    ) -> Any:
        context = self.get_schema_context(filters)
        return sql_request_cls(
            question=question,
            schema_context=context["schema_context"],
            allowed_parameters=tuple(allowed_parameters),
            expected_columns=tuple(expected_columns),
            dialect=dialect,
            feedback=feedback,
        )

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
