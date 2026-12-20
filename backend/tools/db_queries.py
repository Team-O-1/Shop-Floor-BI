from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.tools._query_helpers import (
    add_in_clause,
    build_nullable_scope_where_clauses,
    build_scope_where_clauses,
    filter_rows_for_scope_and_mock,
    format_number,
    infer_period_label,
    make_unique_fact_id,
    persist_stored_table,
    require_tables,
    resolve_authorized_scope,
    resolve_last_n_shifts,
)
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    BaseTool,
    ScopeRequest,
    ToolDependencyError,
    ToolValidationError,
    check_data_coverage,
)
from backend.tools.ports import (
    DatabasePort,
    DatabaseQueryResult,
    MetricMetadata,
    ResultStorePort,
    SchemaSnapshot,
    StoredResultTable,
)

_PROD_GROUP_MAP: dict[str, dict[str, Any]] = {
    "shift": {
        "table": "shifts",
        "select": ("s.shift_name AS shift_name", "s.shift_type AS shift_type"),
        "group": ("s.shift_name", "s.shift_type"),
    },
    "workshop": {
        "table": "workshops",
        "select": ("w.workshop_name AS workshop_name",),
        "group": ("w.workshop_name",),
    },
    "line": {
        "table": "lines",
        "select": ("l.line_code AS line_code",),
        "group": ("l.line_code",),
    },
    "machine": {
        "table": "machines",
        "select": ("m.machine_code AS machine_code",),
        "group": ("m.machine_code",),
    },
    "defect_reason": {
        "table": "production_metrics",
        "select": ("pm.defect_reason AS defect_reason",),
        "group": ("pm.defect_reason",),
    },
    "order_status": {
        "table": "production_metrics",
        "select": ("pm.order_status AS order_status",),
        "group": ("pm.order_status",),
    },
}

_DOWNTIME_GROUP_MAP: dict[str, dict[str, Any]] = {
    "shift": {
        "table": "shifts",
        "select": ("s.shift_name AS shift_name", "s.shift_type AS shift_type"),
        "group": ("s.shift_name", "s.shift_type"),
    },
    "workshop": {
        "table": "workshops",
        "select": ("w.workshop_name AS workshop_name",),
        "group": ("w.workshop_name",),
    },
    "line": {
        "table": "lines",
        "select": ("l.line_code AS line_code",),
        "group": ("l.line_code",),
    },
    "machine": {
        "table": "machines",
        "select": ("m.machine_code AS machine_code",),
        "group": ("m.machine_code",),
    },
    "reason": {
        "table": "downtime_events",
        "select": ("d.reason AS reason",),
        "group": ("d.reason",),
    },
}


def _opt_str(value: JsonValue | None) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _opt_str_list(value: JsonValue | None) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items: list[str] = []
    seen_cf: set[str] = set()
    for raw in value:
        if isinstance(raw, str) and raw.strip():
            cleaned = raw.strip()
            if cleaned.casefold() not in seen_cf:
                seen_cf.add(cleaned.casefold())
                items.append(cleaned)
    return tuple(items)


def _scope_filter_properties() -> dict[str, Any]:
    return {
        "workshop_name": {"type": "string", "minLength": 1, "maxLength": 128},
        "line_code": {"type": "string", "minLength": 1, "maxLength": 64},
        "machine_code": {"type": "string", "minLength": 1, "maxLength": 64},
        "shift_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "shift_type": {"type": "string", "enum": ["day", "night"]},
    }


class _BaseDatabaseTool(BaseTool):

    def __init__(
        self,
        db: DatabasePort,
        *,
        result_store: ResultStorePort | None = None,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._db = db
        self._result_store = result_store


class GetProductionMetricsTool(_BaseDatabaseTool):

    name = "get_production_metrics"
    description = (
        "Выборка показателей выпуска, плана, брака, отклонений и простоев по сменам по таблице "
        "production_metrics с фильтрацией по сменам (включая ночные и последние N смен), "
        "участкам, линиям и станкам, группировкой (group_by) и ранжированием сегментов."
    )
    kind = "query"

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **_scope_filter_properties(),
                "shift_names": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                    "maxItems": 50,
                },
                "last_n_shifts": {"type": "integer", "minimum": 1, "maximum": 50},
                "start_at": {"type": "string", "minLength": 1, "maxLength": 64},
                "end_at": {"type": "string", "minLength": 1, "maxLength": 64},
                "order_status": {"type": "string", "minLength": 1, "maxLength": 64},
                "defect_reason": {"type": "string", "minLength": 1, "maxLength": 128},
                "group_by": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["shift", "workshop", "line", "machine", "defect_reason", "order_status"],
                    },
                    "maxItems": 6,
                },
                "sort_by": {
                    "type": "string",
                    "enum": [
                        "plan_deviation_pct",
                        "defect_rate_pct",
                        "actual_qty",
                        "planned_qty",
                        "defect_qty",
                        "shift_name",
                        "machine_code",
                    ],
                },
                "sort_order": {"type": "string", "enum": ["asc", "desc"]},
                "include_kpis": {"type": "boolean"},
                "include_downtime": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        snapshot = self._db.get_schema_snapshot()
        require_tables(snapshot, ("production_metrics",))

        scope_req = ScopeRequest(
            workshop_name=_opt_str(arguments.get("workshop_name")),
            line_code=_opt_str(arguments.get("line_code")),
            machine_code=_opt_str(arguments.get("machine_code")),
            shift_name=_opt_str(arguments.get("shift_name")),
            shift_type=_opt_str(arguments.get("shift_type")),
        )
        resolved = resolve_authorized_scope(context, scope_req, db=self._db)

        raw_group_by = arguments.get("group_by")
        if raw_group_by is None:
            group_by = [
                dim
                for dim in ("shift", "workshop", "machine")
                if _PROD_GROUP_MAP[dim]["table"] in snapshot.tables
            ]
        else:
            group_by = [
                str(dim)
                for dim in raw_group_by
                if _PROD_GROUP_MAP[str(dim)]["table"] in snapshot.tables
            ]

        limit = int(arguments["limit"]) if "limit" in arguments else 50
        include_kpis = bool(arguments.get("include_kpis", True))

        explicit_shifts = _opt_str_list(arguments.get("shift_names"))
        last_n_shifts = int(arguments["last_n_shifts"]) if "last_n_shifts" in arguments else None
        extra_notes: list[str] = []
        target_shifts = explicit_shifts
        if not target_shifts and not scope_req.shift_name and last_n_shifts is not None:
            target_shifts, shift_note = resolve_last_n_shifts(
                self._db,
                snapshot,
                last_n_shifts,
                shift_type=scope_req.shift_type,
            )
            if shift_note:
                extra_notes.append(shift_note)
            if not target_shifts:
                return self.build_result(
                    arguments,
                    context,
                    status="no_data",
                    facts=(),
                    period=f"последние {last_n_shifts} смен",
                    notes=("В БД не найдены смены за запрошенный период.",),
                )

        sql, params, allowed_tables, selected_cols = _build_production_sql(
            snapshot=snapshot,
            resolved=resolved,
            scope_req=scope_req,
            shift_names=target_shifts,
            start_at=_opt_str(arguments.get("start_at")),
            end_at=_opt_str(arguments.get("end_at")),
            order_status=_opt_str(arguments.get("order_status")),
            defect_reason=_opt_str(arguments.get("defect_reason")),
            group_by=group_by,
            sort_by=_opt_str(arguments.get("sort_by")),
            sort_order=_opt_str(arguments.get("sort_order")),
            limit=limit + 1,
        )

        raw_res = self._db.execute_query(sql, params or None, allowed_tables=allowed_tables, limit=limit)
        filtered_res = filter_rows_for_scope_and_mock(
            raw_res,
            resolved,
            shift_names=target_shifts,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
        )
        if filtered_res.is_mocked and filtered_res.rows:
            filtered_res = _regroup_mock_production_rows(
                filtered_res,
                group_by=group_by,
                sort_by=_opt_str(arguments.get("sort_by")),
                sort_order=_opt_str(arguments.get("sort_order")),
                limit=limit,
            )

        expected_entities = (
            (scope_req.machine_code,)
            if scope_req.machine_code and "machine_code" in selected_cols
            else ()
        )
        expected_periods: tuple[str, ...] = ()
        if "shift_name" in selected_cols:
            if scope_req.shift_name:
                expected_periods = (scope_req.shift_name,)
            elif target_shifts:
                expected_periods = target_shifts

        coverage = check_data_coverage(
            filtered_res,
            limit=limit,
            entity_field="machine_code" if expected_entities else None,
            expected_entities=expected_entities,
            period_field="shift_name" if expected_periods else None,
            expected_periods=expected_periods,
            required_fields=("planned_qty", "actual_qty"),
        )
        period = infer_period_label(
            filtered_res.rows,
            shift_names=(scope_req.shift_name,) if scope_req.shift_name else target_shifts,
            start_at=_opt_str(arguments.get("start_at")),
            end_at=_opt_str(arguments.get("end_at")),
        )
        notes = tuple(dict.fromkeys([*extra_notes, *coverage.notes]))
        if coverage.status == "no_data":
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=period,
                notes=notes,
            )

        rows = filtered_res.rows
        note = ""
        separate_slice = arguments.get("order_status") or arguments.get("defect_reason") or filtered_res.is_mocked
        if arguments.get("include_downtime", True) and not separate_slice:
            from backend.analytics.shifts.equipment_time import add_shift_downtime

            rows, note, _ = add_shift_downtime(
                self._db, snapshot.tables, resolved, scope_req, rows, group_by,
                start=_opt_str(arguments.get("start_at")), end=_opt_str(arguments.get("end_at")),
            )
        if note:
            notes += (note,)
        status = "incomplete" if note else coverage.status
        result_id = self.make_result_id(arguments, context, status=status)
        columns = filtered_res.columns or (
            tuple(rows[0].keys()) if rows else ()
        )
        if rows and "downtime_min" in rows[0] and "downtime_min" not in columns:
            columns = (*columns, "downtime_min")
        if rows and "hours_expected" in rows[0] and "hours_expected" not in columns:
            columns = (*columns, "hours_expected")
        persist_stored_table(
            self._result_store,
            StoredResultTable(
                result_id=result_id,
                columns=columns,
                rows=rows,
                period=period,
                source_tool=self.name,
                metadata={
                    "group_by": group_by, "row_count": len(filtered_res.rows),
                    "truncated": filtered_res.truncated,
                },
            ),
            context=context,
        )

        facts = _build_production_facts(result_id, rows, include_kpis=include_kpis)
        return ToolResult(
            result_id=result_id,
            status=status,
            kind=self.kind,
            facts=facts,
            period=period,
            notes=notes,
        )


def _build_production_sql(
    *,
    snapshot: SchemaSnapshot,
    resolved: Any,
    scope_req: ScopeRequest,
    shift_names: tuple[str, ...],
    start_at: str | None,
    end_at: str | None,
    order_status: str | None,
    defect_reason: str | None,
    group_by: Sequence[str],
    sort_by: str | None,
    sort_order: str | None,
    limit: int,
) -> tuple[str, dict[str, Any], list[str], set[str]]:
    joins: list[str] = []
    allowed_tables = ["production_metrics"]
    for tbl, alias, fk in (
        ("shifts", "s", "shift_id"),
        ("workshops", "w", "workshop_id"),
        ("lines", "l", "line_id"),
        ("machines", "m", "machine_id"),
    ):
        if tbl in snapshot.tables:
            allowed_tables.append(tbl)
            joins.append(f"LEFT JOIN {tbl} {alias} ON pm.{fk} = {alias}.{fk}")

    select_parts: list[str] = []
    group_parts: list[str] = []
    selected_aliases: set[str] = set()
    for dim in group_by:
        spec = _PROD_GROUP_MAP[dim]
        select_parts.extend(spec["select"])
        group_parts.extend(spec["group"])
        for expr in spec["select"]:
            selected_aliases.add(expr.split(" AS ")[-1].strip())

    if "shift" in group_by and "demo_hourly_plan" in snapshot.tables:
        select_parts.append("(unixepoch(s.end_time) - unixepoch(s.start_time)) / 3600.0 AS hours_expected")
    select_parts.extend(
        [
            "COALESCE(SUM(pm.planned_qty), 0) AS planned_qty",
            "COALESCE(SUM(pm.actual_qty), 0) AS actual_qty",
            "COALESCE(SUM(pm.defect_qty), 0) AS defect_qty",
            (
                "ROUND(100.0 * COALESCE(SUM(pm.defect_qty), 0) / "
                "NULLIF(COALESCE(SUM(pm.actual_qty), 0) + COALESCE(SUM(pm.defect_qty), 0), 0), 2) "
                "AS defect_rate_pct"
            ),
            (
                "ROUND(100.0 * (COALESCE(SUM(pm.actual_qty), 0) - COALESCE(SUM(pm.planned_qty), 0)) / "
                "NULLIF(COALESCE(SUM(pm.planned_qty), 0), 0), 2) AS plan_deviation_pct"
            ),
            "COUNT(*) AS record_count",
        ]
    )
    selected_aliases.update(
        {
            "planned_qty",
            "actual_qty",
            "defect_qty",
            "defect_rate_pct",
            "plan_deviation_pct",
            "record_count",
        }
    )

    clauses, params = build_scope_where_clauses(
        resolved,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        available_tables=snapshot.tables,
    )
    if shift_names and "shifts" in snapshot.tables:
        add_in_clause(clauses, params, "s.shift_name", shift_names, "shift_list")
    if start_at:
        clauses.append("pm.recorded_at >= :start_at")
        params["start_at"] = start_at
    if end_at:
        clauses.append("pm.recorded_at < :end_at")
        params["end_at"] = end_at
    if order_status:
        clauses.append("(LOWER(pm.order_status) = :order_status_lower OR pm.order_status = :order_status_orig)")
        params["order_status_lower"] = order_status.casefold()
        params["order_status_orig"] = order_status
    if defect_reason:
        clauses.append(
            "(LOWER(pm.defect_reason) LIKE :defect_reason_like OR pm.defect_reason LIKE :defect_reason_orig)"
        )
        params["defect_reason_like"] = f"%{defect_reason.casefold()}%"
        params["defect_reason_orig"] = f"%{defect_reason}%"

    if sort_by is not None:
        if sort_by in {"shift_name", "machine_code"} and sort_by not in selected_aliases:
            raise ToolValidationError(
                f"Для сортировки по '{sort_by}' включите соответствующее измерение в group_by."
            )
        default_dir = "asc" if sort_by in {"plan_deviation_pct", "shift_name", "machine_code"} else "desc"
        direction = sort_order or default_dir
        order_sql = f"{sort_by} {direction.upper()}"
    elif group_parts:
        order_sql = "plan_deviation_pct ASC, defect_rate_pct DESC"
    else:
        order_sql = "planned_qty DESC"

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    group_sql = f" GROUP BY {', '.join(group_parts)}" if group_parts else " HAVING COUNT(*) > 0"
    join_sql = f" {' '.join(joins)}" if joins else ""
    sql = (
        f"SELECT {', '.join(select_parts)} "
        f"FROM production_metrics pm{join_sql}"
        f"{where_sql}{group_sql} "
        f"ORDER BY {order_sql} "
        f"LIMIT {int(limit)}"
    )
    return sql, params, allowed_tables, selected_aliases


def _regroup_mock_production_rows(
    res: DatabaseQueryResult,
    *,
    group_by: Sequence[str],
    sort_by: str | None,
    sort_order: str | None,
    limit: int,
) -> DatabaseQueryResult:
    key_fields = [
        expr.split(" AS ")[-1].strip()
        for dim in group_by
        for expr in _PROD_GROUP_MAP[dim]["select"]
        if any(expr.split(" AS ")[-1].strip() in row for row in res.rows)
    ]
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in res.rows:
        key = tuple(row.get(field) for field in key_fields)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {field: row.get(field) for field in key_fields}
            bucket["planned_qty"] = 0.0
            bucket["actual_qty"] = 0.0
            bucket["defect_qty"] = 0.0
            bucket["record_count"] = 0
            buckets[key] = bucket
        bucket["planned_qty"] += float(row.get("planned_qty") or 0)
        bucket["actual_qty"] += float(row.get("actual_qty") or 0)
        bucket["defect_qty"] += float(row.get("defect_qty") or 0)
        bucket["record_count"] += int(row.get("record_count") or 1)

    grouped: list[dict[str, JsonValue]] = []
    for bucket in buckets.values():
        planned = bucket["planned_qty"]
        actual = bucket["actual_qty"]
        defect = bucket["defect_qty"]
        total_units = actual + defect
        bucket["defect_rate_pct"] = round(100.0 * defect / total_units, 2) if total_units > 0 else None
        bucket["plan_deviation_pct"] = round(100.0 * (actual - planned) / planned, 2) if planned > 0 else None
        grouped.append(bucket)

    target_sort = sort_by or "plan_deviation_pct"
    reverse = (
        (sort_order == "desc")
        if sort_order
        else target_sort not in {"plan_deviation_pct", "shift_name", "machine_code"}
    )
    grouped.sort(
        key=lambda r: (r.get(target_sort) is None, r.get(target_sort, 0)),
        reverse=reverse,
    )
    sliced = tuple(grouped[:limit])
    cols = tuple(sliced[0].keys()) if sliced else res.columns
    return res.model_copy(update={"columns": cols, "rows": sliced, "row_count": len(sliced)})


def _build_production_facts(
    result_id: str,
    rows: tuple[dict[str, JsonValue], ...],
    *,
    include_kpis: bool,
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    facts: list[Fact] = []

    if include_kpis and rows:
        total_planned = sum(float(row.get("planned_qty") or 0) for row in rows)
        total_actual = sum(float(row.get("actual_qty") or 0) for row in rows)
        total_defect = sum(float(row.get("defect_qty") or 0) for row in rows)
        total_units = total_actual + total_defect
        defect_rate = round(100.0 * total_defect / total_units, 2) if total_units > 0 else None
        plan_dev = round(100.0 * (total_actual - total_planned) / total_planned, 2) if total_planned > 0 else None

        scope_suffix = ""
        if len(rows) == 1:
            parts = [
                str(rows[0][k])
                for k in ("shift_name", "workshop_name", "line_code", "machine_code", "defect_reason", "order_status")
                if rows[0].get(k) not in (None, "")
            ]
            if parts:
                scope_suffix = f" ({', '.join(parts)})"
        else:
            scope_suffix = " (итого)"

        kpi_specs = (
            ("planned_qty", f"Плановый выпуск{scope_suffix}", _clean_num(total_planned), "шт"),
            ("actual_qty", f"Фактический выпуск{scope_suffix}", _clean_num(total_actual), "шт"),
            ("defect_qty", f"Объём брака{scope_suffix}", _clean_num(total_defect), "шт"),
            ("defect_rate_pct", f"Доля брака{scope_suffix}", defect_rate, "%"),
            ("plan_deviation_pct", f"Отклонение от плана{scope_suffix}", plan_dev, "%"),
        )
        for key, label, value, unit in kpi_specs:
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, key, used_ids),
                    label=label,
                    value=value,
                    unit=unit,
                    source_ids=("production_metrics",),
                )
            )

    if len(rows) > 1 or not include_kpis:
        for idx, row in enumerate(rows[:25], start=1):
            parts = [
                str(row[k])
                for k in ("shift_name", "workshop_name", "line_code", "machine_code", "defect_reason", "order_status")
                if row.get(k) not in (None, "")
            ]
            label = ", ".join(parts) if parts else f"Сегмент {idx}"
            val_text = (
                f"план {format_number(row.get('planned_qty'))} шт, "
                f"факт {format_number(row.get('actual_qty'))} шт, "
                f"откл. {format_number(row.get('plan_deviation_pct'))}%, "
                f"брак {format_number(row.get('defect_qty'))} шт ({format_number(row.get('defect_rate_pct'))}%)"
            )
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"seg_{idx}", used_ids),
                    label=label,
                    value=val_text,
                    unit="",
                    source_ids=(f"production_metrics:seg_{idx}",),
                )
            )

    return tuple(facts)


def _clean_num(value: float) -> int | float:
    return int(value) if value.is_integer() else round(value, 2)


class GetDowntimeEventsTool(_BaseDatabaseTool):

    name = "get_downtime_events"
    description = (
        "Выборка событий и причин простоев оборудования из downtime_events. "
        "Поддерживает фильтр длительных простоев (only_long_downtimes=true -> >30 мин), "
        "поиск по причине (reason), фильтр по сменам/участкам/линиям/станкам и группировку."
    )
    kind = "query"

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **_scope_filter_properties(),
                "shift_names": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                    "maxItems": 50,
                },
                "last_n_shifts": {"type": "integer", "minimum": 1, "maximum": 50},
                "min_duration_min": {"type": "integer", "minimum": 0, "maximum": 10000},
                "only_long_downtimes": {"type": "boolean"},
                "reason": {"type": "string", "minLength": 1, "maxLength": 128},
                "start_at": {"type": "string", "minLength": 1, "maxLength": 64},
                "end_at": {"type": "string", "minLength": 1, "maxLength": 64},
                "group_by": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["machine", "line", "workshop", "shift", "reason"],
                    },
                    "maxItems": 5,
                },
                "sort_by": {"type": "string", "enum": ["duration_min", "started_at"]},
                "sort_order": {"type": "string", "enum": ["desc", "asc"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        snapshot = self._db.get_schema_snapshot()
        require_tables(snapshot, ("downtime_events",))

        scope_req = ScopeRequest(
            workshop_name=_opt_str(arguments.get("workshop_name")),
            line_code=_opt_str(arguments.get("line_code")),
            machine_code=_opt_str(arguments.get("machine_code")),
            shift_name=_opt_str(arguments.get("shift_name")),
            shift_type=_opt_str(arguments.get("shift_type")),
        )
        resolved = resolve_authorized_scope(context, scope_req, db=self._db)

        limit = int(arguments["limit"]) if "limit" in arguments else 50
        explicit_shifts = _opt_str_list(arguments.get("shift_names"))
        last_n_shifts = int(arguments["last_n_shifts"]) if "last_n_shifts" in arguments else None
        extra_notes: list[str] = []
        target_shifts = explicit_shifts
        if not target_shifts and not scope_req.shift_name and last_n_shifts is not None:
            target_shifts, shift_note = resolve_last_n_shifts(
                self._db, snapshot, last_n_shifts, shift_type=scope_req.shift_type
            )
            if shift_note:
                extra_notes.append(shift_note)
            if not target_shifts:
                return self.build_result(
                    arguments,
                    context,
                    status="no_data",
                    facts=(),
                    period=f"последние {last_n_shifts} смен",
                    notes=("В БД не найдены смены за запрошенный период.",),
                )

        raw_group_by = arguments.get("group_by") or []
        group_by = [
            str(dim)
            for dim in raw_group_by
            if _DOWNTIME_GROUP_MAP[str(dim)]["table"] in snapshot.tables
        ]

        sql, params, allowed_tables = _build_downtime_sql(
            snapshot=snapshot,
            resolved=resolved,
            scope_req=scope_req,
            shift_names=target_shifts,
            min_duration_min=(
                int(arguments["min_duration_min"]) if "min_duration_min" in arguments else None
            ),
            only_long=bool(arguments.get("only_long_downtimes", False)),
            reason=_opt_str(arguments.get("reason")),
            start_at=_opt_str(arguments.get("start_at")),
            end_at=_opt_str(arguments.get("end_at")),
            group_by=group_by,
            sort_by=_opt_str(arguments.get("sort_by")),
            sort_order=_opt_str(arguments.get("sort_order")),
            limit=limit,
        )

        raw_res = self._db.execute_query(sql, params or None, allowed_tables=allowed_tables, limit=limit)
        filtered_res = filter_rows_for_scope_and_mock(
            raw_res,
            resolved,
            shift_names=target_shifts,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
        )

        coverage = check_data_coverage(
            filtered_res,
            limit=limit,
            entity_field="machine_code" if scope_req.machine_code and (not group_by or "machine" in group_by) else None,
            expected_entities=(scope_req.machine_code,) if scope_req.machine_code else (),
        )
        period = infer_period_label(
            filtered_res.rows,
            shift_names=(scope_req.shift_name,) if scope_req.shift_name else target_shifts,
            start_at=_opt_str(arguments.get("start_at")),
            end_at=_opt_str(arguments.get("end_at")),
        )
        notes = tuple(dict.fromkeys([*extra_notes, *coverage.notes]))
        if coverage.status == "no_data":
            return self.build_result(arguments, context, status="no_data", facts=(), period=period, notes=notes)

        result_id = self.make_result_id(arguments, context, status=coverage.status)
        columns = filtered_res.columns or tuple(filtered_res.rows[0].keys())
        persist_stored_table(
            self._result_store,
            StoredResultTable(
                result_id=result_id,
                columns=columns,
                rows=filtered_res.rows,
                period=period,
                source_tool=self.name,
                metadata={"group_by": group_by, "row_count": len(filtered_res.rows)},
            ),
            context=context,
        )

        facts = _build_downtime_facts(result_id, filtered_res.rows, grouped=bool(group_by))
        return ToolResult(
            result_id=result_id,
            status=coverage.status,
            kind=self.kind,
            facts=facts,
            period=period,
            notes=notes,
        )


def _build_downtime_joins(snapshot: SchemaSnapshot) -> tuple[list[str], list[str]]:
    joins: list[str] = []
    allowed = ["downtime_events"]
    has_machines = "machines" in snapshot.tables
    has_lines = "lines" in snapshot.tables

    if has_machines:
        allowed.append("machines")
        joins.append("LEFT JOIN machines m ON d.machine_id = m.machine_id")
    if has_lines:
        allowed.append("lines")
        if has_machines:
            joins.append("LEFT JOIN lines l ON COALESCE(d.line_id, m.line_id) = l.line_id")
        else:
            joins.append("LEFT JOIN lines l ON d.line_id = l.line_id")
    if "workshops" in snapshot.tables:
        if has_machines and has_lines:
            allowed.append("workshops")
            joins.append("LEFT JOIN workshops w ON COALESCE(m.workshop_id, l.workshop_id) = w.workshop_id")
        elif has_machines:
            allowed.append("workshops")
            joins.append("LEFT JOIN workshops w ON m.workshop_id = w.workshop_id")
        elif has_lines:
            allowed.append("workshops")
            joins.append("LEFT JOIN workshops w ON l.workshop_id = w.workshop_id")
    if "shifts" in snapshot.tables:
        allowed.append("shifts")
        joins.append("LEFT JOIN shifts s ON d.shift_id = s.shift_id")

    return joins, allowed


def _build_downtime_sql(
    *,
    snapshot: SchemaSnapshot,
    resolved: Any,
    scope_req: ScopeRequest,
    shift_names: tuple[str, ...],
    min_duration_min: int | None,
    only_long: bool,
    reason: str | None,
    start_at: str | None,
    end_at: str | None,
    group_by: Sequence[str],
    sort_by: str | None,
    sort_order: str | None,
    limit: int,
) -> tuple[str, dict[str, Any], list[str]]:
    joins, allowed_tables = _build_downtime_joins(snapshot)
    clauses, params = build_scope_where_clauses(
        resolved,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        available_tables=snapshot.tables,
    )
    if shift_names and "shifts" in snapshot.tables:
        add_in_clause(clauses, params, "s.shift_name", shift_names, "dt_shift")
    if only_long:
        clauses.append("d.duration_min > 30")
    if min_duration_min is not None:
        clauses.append("d.duration_min >= :min_duration_min")
        params["min_duration_min"] = min_duration_min
    if reason:
        clauses.append("(LOWER(d.reason) LIKE :reason_like OR d.reason LIKE :reason_orig)")
        params["reason_like"] = f"%{reason.casefold()}%"
        params["reason_orig"] = f"%{reason}%"
    if start_at:
        clauses.append("d.started_at >= :start_at")
        params["start_at"] = start_at
    if end_at:
        clauses.append("d.started_at <= :end_at")
        params["end_at"] = end_at

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    join_sql = f" {' '.join(joins)}" if joins else ""

    if group_by:
        select_parts: list[str] = []
        group_parts: list[str] = []
        for dim in group_by:
            spec = _DOWNTIME_GROUP_MAP[dim]
            select_parts.extend(spec["select"])
            group_parts.extend(spec["group"])
        select_parts.extend(
            [
                "COUNT(*) AS event_count",
                "COALESCE(SUM(d.duration_min), 0) AS total_downtime_min",
                "ROUND(AVG(d.duration_min), 2) AS avg_downtime_min",
                "MAX(d.duration_min) AS max_downtime_min",
            ]
        )
        direction = (sort_order or "desc").upper()
        sql = (
            f"SELECT {', '.join(select_parts)} "
            f"FROM downtime_events d{join_sql}{where_sql} "
            f"GROUP BY {', '.join(group_parts)} "
            f"ORDER BY total_downtime_min {direction} "
            f"LIMIT {int(limit)}"
        )
        return sql, params, allowed_tables

    select_cols = [
        "d.id AS event_id",
        "d.started_at AS started_at",
        "d.ended_at AS ended_at",
        "d.duration_min AS duration_min",
        "d.reason AS reason",
        "d.incident_notes AS incident_notes",
    ]
    if "shifts" in snapshot.tables:
        select_cols.extend(["s.shift_name AS shift_name", "s.shift_type AS shift_type"])
    if "workshops" in snapshot.tables and ("machines" in snapshot.tables or "lines" in snapshot.tables):
        select_cols.append("w.workshop_name AS workshop_name")
    if "lines" in snapshot.tables:
        select_cols.append("l.line_code AS line_code")
    if "machines" in snapshot.tables:
        select_cols.append("m.machine_code AS machine_code")

    target_sort = sort_by or "duration_min"
    direction = (sort_order or "desc").upper()
    order_col = "d.started_at" if target_sort == "started_at" else "d.duration_min"
    sql = (
        f"SELECT {', '.join(select_cols)} "
        f"FROM downtime_events d{join_sql}{where_sql} "
        f"ORDER BY {order_col} {direction}, d.id DESC "
        f"LIMIT {int(limit)}"
    )
    return sql, params, allowed_tables


def _build_downtime_facts(
    result_id: str,
    rows: tuple[dict[str, JsonValue], ...],
    *,
    grouped: bool,
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    facts: list[Fact] = []

    if grouped:
        total_events = sum(int(row.get("event_count") or 0) for row in rows)
        total_min = sum(float(row.get("total_downtime_min") or 0) for row in rows)
    else:
        total_events = len(rows)
        total_min = sum(float(row.get("duration_min") or row.get("downtime_min") or 0) for row in rows)

    facts.append(
        Fact(
            fact_id=make_unique_fact_id(result_id, "event_count", used_ids),
            label="Количество событий простоя",
            value=total_events,
            unit="шт",
            source_ids=("downtime_events",),
        )
    )
    facts.append(
        Fact(
            fact_id=make_unique_fact_id(result_id, "total_downtime_min", used_ids),
            label="Суммарная длительность простоев",
            value=_clean_num(total_min),
            unit="мин",
            source_ids=("downtime_events",),
        )
    )

    for idx, row in enumerate(rows[:20], start=1):
        parts = [
            str(row[k])
            for k in ("shift_name", "workshop_name", "line_code", "machine_code", "reason")
            if row.get(k) not in (None, "")
        ]
        label = ", ".join(parts) if parts else f"Простой {idx}"
        if grouped:
            value = (
                f"событий {format_number(row.get('event_count'))}, "
                f"всего {format_number(row.get('total_downtime_min'))} мин "
                f"(сред. {format_number(row.get('avg_downtime_min'))} мин, "
                f"макс. {format_number(row.get('max_downtime_min'))} мин)"
            )
            src = (f"downtime_events:group_{idx}",)
        else:
            dur = row.get("duration_min") if row.get("duration_min") is not None else row.get("downtime_min")
            window = ""
            if row.get("started_at") or row.get("ended_at"):
                window = f" ({row.get('started_at') or '...'} — {row.get('ended_at') or '...'})"
            notes = f"; {row['incident_notes']}" if row.get("incident_notes") else ""
            value = f"{format_number(dur)} мин{window}{notes}"
            event_id = row.get("event_id")
            src = (f"downtime_events:{event_id}" if event_id is not None else f"downtime_events:{idx}",)

        facts.append(
            Fact(
                fact_id=make_unique_fact_id(result_id, f"dt_{idx}", used_ids),
                label=label,
                value=value,
                unit="",
                source_ids=src,
            )
        )
    return tuple(facts)


_UNIT_ECONOMICS_COLUMNS: tuple[str, ...] = (
    "id",
    "product_code",
    "unit_price",
    "variable_cost_per_unit",
    "margin_per_unit",
    "defect_cost_per_unit",
    "fixed_cost_per_shift",
    "downtime_cost_per_hour",
    "currency",
    "effective_from",
)

_CAPACITY_DEMAND_COLUMNS: tuple[str, ...] = (
    "id",
    "product_code",
    "line_max_capacity_per_hour",
    "shift_capacity_qty",
    "demand_qty",
    "committed_qty",
    "remaining_demand_qty",
    "changeover_min",
    "startup_defect_rate_pct",
    "period_label",
)


class GetShopFloorReferenceTool(_BaseDatabaseTool):

    name = "get_shop_floor_reference"
    description = (
        "Справочник цеха по таблицам БД: оборудование и мощность (equipment из machines), "
        "календарь смен (shift_calendar из shifts), линии (lines), участки (workshops), "
        "экономика единицы продукции (unit_economics: цена, затраты, маржа, стоимость брака) "
        "и ограничения мощности/спроса (capacity_and_demand: пропускная способность, остаточный спрос, переналадка)."
    )
    kind = "query"

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "reference_type": {
                    "type": "string",
                    "enum": [
                        "equipment",
                        "shift_calendar",
                        "lines",
                        "workshops",
                        "unit_economics",
                        "capacity_and_demand",
                        "all",
                    ],
                },
                **_scope_filter_properties(),
                "product_code": {"type": "string", "minLength": 1, "maxLength": 64},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        snapshot = self._db.get_schema_snapshot()
        ref_type = _opt_str(arguments.get("reference_type")) or "all"
        product_code = _opt_str(arguments.get("product_code"))
        limit = int(arguments["limit"]) if "limit" in arguments else 100

        if ref_type in {"unit_economics", "capacity_and_demand"}:
            require_tables(snapshot, (ref_type,))

        scope_req = ScopeRequest(
            workshop_name=_opt_str(arguments.get("workshop_name")),
            line_code=_opt_str(arguments.get("line_code")),
            machine_code=_opt_str(arguments.get("machine_code")),
            shift_name=_opt_str(arguments.get("shift_name")),
            shift_type=_opt_str(arguments.get("shift_type")),
        )
        has_entity_filter = any((scope_req.workshop_name, scope_req.line_code, scope_req.machine_code))
        require_entity_scope = ref_type != "shift_calendar" or has_entity_filter
        resolved = resolve_authorized_scope(
            context,
            scope_req,
            db=self._db,
            require_entity_scope=require_entity_scope,
        )

        sections = (
            ("equipment", "lines", "workshops", "shift_calendar", "unit_economics", "capacity_and_demand")
            if ref_type == "all"
            else (ref_type,)
        )

        combined_rows: list[dict[str, JsonValue]] = []
        notes: list[str] = []
        is_mocked_any = False

        for sec in sections:
            sec_res = self._query_reference_section(
                sec,
                snapshot,
                resolved,
                scope_req,
                limit,
                product_code=product_code,
            )
            if sec_res is None:
                continue
            is_mocked_any = is_mocked_any or sec_res.is_mocked
            for row in sec_res.rows:
                item = dict(row)
                if ref_type == "all":
                    item["ref_type"] = sec
                combined_rows.append(item)

        if not combined_rows:
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                notes=("По заданным параметрам справочные записи в БД не найдены.",),
            )

        if is_mocked_any:
            notes.append("Данные получены из тестовой витрины (mock).")

        result_id = self.make_result_id(arguments, context, status="ok")
        columns = tuple(dict.fromkeys(col for row in combined_rows for col in row.keys()))
        persist_stored_table(
            self._result_store,
            StoredResultTable(
                result_id=result_id,
                columns=columns,
                rows=tuple(combined_rows),
                period=scope_req.shift_name or "",
                source_tool=self.name,
                metadata={"reference_type": ref_type, "row_count": len(combined_rows)},
            ),
            context=context,
        )

        facts = _build_reference_facts(result_id, combined_rows, ref_type=ref_type)
        return ToolResult(
            result_id=result_id,
            status="ok",
            kind=self.kind,
            facts=facts,
            period=scope_req.shift_name or "",
            notes=tuple(notes),
        )

    def _query_reference_section(
        self,
        section: str,
        snapshot: SchemaSnapshot,
        resolved: Any,
        scope_req: ScopeRequest,
        limit: int,
        *,
        product_code: str | None = None,
    ) -> DatabaseQueryResult | None:
        if section == "equipment":
            if "machines" not in snapshot.tables:
                return None
            joins: list[str] = []
            allowed = ["machines"]
            select_cols = [
                "m.machine_code AS machine_code",
                "m.machine_type AS machine_type",
                "m.max_capacity_per_hour AS max_capacity_per_hour",
            ]
            if "lines" in snapshot.tables:
                allowed.append("lines")
                joins.append("LEFT JOIN lines l ON m.line_id = l.line_id")
                select_cols.extend(["l.line_code AS line_code", "l.line_name AS line_name"])
            if "workshops" in snapshot.tables:
                allowed.append("workshops")
                joins.append("LEFT JOIN workshops w ON m.workshop_id = w.workshop_id")
                select_cols.extend(["w.workshop_code AS workshop_code", "w.workshop_name AS workshop_name"])
            clauses, params = build_scope_where_clauses(
                resolved,
                requested_workshop=scope_req.workshop_name,
                requested_line=scope_req.line_code,
                available_tables=snapshot.tables,
            )
            where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            join_sql = f" {' '.join(joins)}" if joins else ""
            sql = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM machines m{join_sql}{where_sql} "
                f"ORDER BY m.machine_code ASC LIMIT {int(limit)}"
            )
            res = self._db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
            return filter_rows_for_scope_and_mock(
                res,
                resolved,
                requested_workshop=scope_req.workshop_name,
                requested_line=scope_req.line_code,
                requested_machine=scope_req.machine_code,
            )

        if section == "shift_calendar":
            if "shifts" not in snapshot.tables:
                return None
            clauses: list[str] = []
            params: dict[str, Any] = {}
            if scope_req.shift_name:
                add_in_clause(clauses, params, "s.shift_name", (scope_req.shift_name,), "ref_shift")
            if scope_req.shift_type:
                clauses.append("s.shift_type = :shift_type")
                params["shift_type"] = scope_req.shift_type
            where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = (
                "SELECT s.shift_name AS shift_name, s.shift_type AS shift_type, "
                "s.start_time AS start_time, s.end_time AS end_time "
                f"FROM shifts s{where_sql} "
                f"ORDER BY s.shift_id ASC LIMIT {int(limit)}"
            )
            return self._db.execute_query(sql, params or None, allowed_tables=["shifts"], limit=limit)

        if section == "lines":
            if "lines" not in snapshot.tables:
                return None
            joins = []
            allowed = ["lines"]
            select_cols = ["l.line_code AS line_code", "l.line_name AS line_name"]
            if "workshops" in snapshot.tables:
                allowed.append("workshops")
                joins.append("LEFT JOIN workshops w ON l.workshop_id = w.workshop_id")
                select_cols.extend(["w.workshop_code AS workshop_code", "w.workshop_name AS workshop_name"])
            clauses, params = _scope_clauses_for_lines_or_workshops(
                resolved, scope_req, snapshot.tables, is_lines=True
            )
            where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            join_sql = f" {' '.join(joins)}" if joins else ""
            sql = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM lines l{join_sql}{where_sql} "
                f"ORDER BY l.line_code ASC LIMIT {int(limit)}"
            )
            res = self._db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
            return filter_rows_for_scope_and_mock(
                res, resolved, requested_workshop=scope_req.workshop_name, requested_line=scope_req.line_code
            )

        if section == "workshops":
            if "workshops" not in snapshot.tables:
                return None
            clauses, params = _scope_clauses_for_lines_or_workshops(
                resolved, scope_req, snapshot.tables, is_lines=False
            )
            where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = (
                "SELECT w.workshop_code AS workshop_code, w.workshop_name AS workshop_name "
                f"FROM workshops w{where_sql} "
                f"ORDER BY w.workshop_code ASC LIMIT {int(limit)}"
            )
            res = self._db.execute_query(sql, params or None, allowed_tables=["workshops"], limit=limit)
            return filter_rows_for_scope_and_mock(res, resolved, requested_workshop=scope_req.workshop_name)

        if section == "unit_economics":
            return self._query_extended_reference_table(
                table_name="unit_economics",
                alias="ue",
                scalar_columns=_UNIT_ECONOMICS_COLUMNS,
                snapshot=snapshot,
                resolved=resolved,
                scope_req=scope_req,
                limit=limit,
                product_code=product_code,
            )

        if section == "capacity_and_demand":
            return self._query_extended_reference_table(
                table_name="capacity_and_demand",
                alias="cd",
                scalar_columns=_CAPACITY_DEMAND_COLUMNS,
                snapshot=snapshot,
                resolved=resolved,
                scope_req=scope_req,
                limit=limit,
                product_code=product_code,
            )

        raise ToolValidationError(f"Неизвестный тип справочника: {section}.")

    def _query_extended_reference_table(
        self,
        *,
        table_name: str,
        alias: str,
        scalar_columns: tuple[str, ...],
        snapshot: SchemaSnapshot,
        resolved: Any,
        scope_req: ScopeRequest,
        limit: int,
        product_code: str | None,
    ) -> DatabaseQueryResult | None:
        if table_name not in snapshot.tables:
            return None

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
            select_cols.append("m.machine_code AS machine_code")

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
            select_cols.extend(["w.workshop_code AS workshop_code", "w.workshop_name AS workshop_name"])

        if "shift_id" in table_col_set and "shifts" in snapshot.tables:
            allowed.append("shifts")
            joins.append(f"LEFT JOIN shifts s ON {alias}.shift_id = s.shift_id")
            select_cols.extend(["s.shift_name AS shift_name", "s.shift_type AS shift_type"])

        if not select_cols:
            return None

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
        if product_code and "product_code" in table_col_set:
            add_in_clause(clauses, params, f"{alias}.product_code", (product_code,), f"{alias}_prod", ascii_upper=True)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        join_sql = f" {' '.join(joins)}" if joins else ""
        order_col = f"{alias}.id" if "id" in table_col_set else select_cols[0].split(" AS ")[0]
        sql = (
            f"SELECT {', '.join(select_cols)} "
            f"FROM {table_name} {alias}{join_sql}{where_sql} "
            f"ORDER BY {order_col} ASC LIMIT {int(limit)}"
        )
        res = self._db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
        return filter_rows_for_scope_and_mock(
            res,
            resolved,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
        )


def _scope_clauses_for_lines_or_workshops(
    resolved: Any,
    scope_req: ScopeRequest,
    available_tables: Mapping[str, Sequence[str]],
    *,
    is_lines: bool,
) -> tuple[list[str], dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if is_lines and resolved.line_codes:
        add_in_clause(clauses, params, "l.line_code", resolved.line_codes, "ref_line", ascii_upper=True)
    elif resolved.workshop_names and "workshops" in available_tables:
        add_in_clause(clauses, params, "w.workshop_name", resolved.workshop_names, "ref_ws")
    if is_lines and scope_req.line_code:
        add_in_clause(clauses, params, "l.line_code", (scope_req.line_code,), "req_line", ascii_upper=True)
    if scope_req.workshop_name and "workshops" in available_tables:
        add_in_clause(clauses, params, "w.workshop_name", (scope_req.workshop_name,), "req_ws")
    return clauses, params


def _build_reference_facts(
    result_id: str,
    rows: Sequence[Mapping[str, JsonValue]],
    *,
    ref_type: str,
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    facts: list[Fact] = []
    for idx, row in enumerate(rows[:30], start=1):
        row_type = str(row.get("ref_type") or ref_type)
        if row_type == "equipment":
            code = row.get("machine_code") or f"Станок {idx}"
            meta_parts = [
                str(item)
                for item in (row.get("workshop_name"), row.get("line_code"), row.get("machine_type"))
                if item not in (None, "")
            ]
            cap = row.get("max_capacity_per_hour")
            cap_text = f"макс. мощность {format_number(cap)} шт/ч" if cap is not None else "справочник оборудования"
            val = f"{'; '.join(meta_parts)}; {cap_text}" if meta_parts else cap_text
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"eq_{code}_{idx}", used_ids),
                    label=f"Оборудование {code}",
                    value=val,
                    unit="",
                    source_ids=(f"machines:{code}",),
                )
            )
        elif row_type == "shift_calendar":
            sname = row.get("shift_name") or f"Смена {idx}"
            stype = row.get("shift_type") or ""
            window = f"{row.get('start_time') or '...'} — {row.get('end_time') or '...'}"
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"shift_{idx}", used_ids),
                    label=f"Смена {sname}",
                    value=f"тип {stype}, время {window}".strip(", "),
                    unit="",
                    source_ids=(f"shifts:{sname}",),
                )
            )
        elif row_type == "lines":
            lcode = row.get("line_code") or f"Линия {idx}"
            lname = row.get("line_name") or ""
            ws = row.get("workshop_name") or ""
            val = ", ".join(part for part in (str(lname), str(ws)) if part)
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"line_{lcode}_{idx}", used_ids),
                    label=f"Линия {lcode}",
                    value=val or str(lcode),
                    unit="",
                    source_ids=(f"lines:{lcode}",),
                )
            )
        elif row_type == "unit_economics":
            scope_parts = [
                str(row[k])
                for k in ("workshop_name", "line_code", "machine_code", "product_code")
                if row.get(k) not in (None, "")
            ]
            currency = str(row.get("currency") or "руб")
            econ_parts: list[str] = []
            if row.get("unit_price") is not None:
                econ_parts.append(f"цена {format_number(row.get('unit_price'))} {currency}/шт")
            if row.get("variable_cost_per_unit") is not None:
                econ_parts.append(
                    f"перем. затраты {format_number(row.get('variable_cost_per_unit'))} {currency}/шт"
                )
            if row.get("margin_per_unit") is not None:
                econ_parts.append(f"маржа {format_number(row.get('margin_per_unit'))} {currency}/шт")
            if row.get("defect_cost_per_unit") is not None:
                econ_parts.append(f"брак {format_number(row.get('defect_cost_per_unit'))} {currency}/шт")
            if row.get("downtime_cost_per_hour") is not None:
                econ_parts.append(
                    f"простой {format_number(row.get('downtime_cost_per_hour'))} {currency}/ч"
                )
            row_id = row.get("id") or idx
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"econ_{idx}", used_ids),
                    label=f"Экономика ({', '.join(scope_parts) or idx})",
                    value="; ".join(econ_parts) or "экономические нормативы",
                    unit="",
                    source_ids=(f"unit_economics:{row_id}",),
                )
            )
        elif row_type == "capacity_and_demand":
            scope_parts = [
                str(row[k])
                for k in ("workshop_name", "line_code", "machine_code", "product_code", "shift_name")
                if row.get(k) not in (None, "")
            ]
            cap_parts: list[str] = []
            if row.get("line_max_capacity_per_hour") is not None:
                cap_parts.append(
                    f"лимит линии {format_number(row.get('line_max_capacity_per_hour'))} шт/ч"
                )
            if row.get("shift_capacity_qty") is not None:
                cap_parts.append(f"мощность смены {format_number(row.get('shift_capacity_qty'))} шт")
            if row.get("remaining_demand_qty") is not None:
                cap_parts.append(
                    f"остаточный спрос {format_number(row.get('remaining_demand_qty'))} шт"
                )
            elif row.get("demand_qty") is not None:
                cap_parts.append(f"спрос {format_number(row.get('demand_qty'))} шт")
            if row.get("changeover_min") is not None:
                cap_parts.append(f"переналадка {format_number(row.get('changeover_min'))} мин")
            if row.get("startup_defect_rate_pct") is not None:
                cap_parts.append(
                    f"пусковой брак {format_number(row.get('startup_defect_rate_pct'))}%"
                )
            row_id = row.get("id") or idx
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"cap_{idx}", used_ids),
                    label=f"Мощность и спрос ({', '.join(scope_parts) or idx})",
                    value="; ".join(cap_parts) or "ограничения мощности и спроса",
                    unit="",
                    source_ids=(f"capacity_and_demand:{row_id}",),
                )
            )
        else:
            wcode = row.get("workshop_code") or f"Участок {idx}"
            wname = row.get("workshop_name") or str(wcode)
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"ws_{wcode}_{idx}", used_ids),
                    label=f"Участок {wname}",
                    value=f"код {wcode}",
                    unit="",
                    source_ids=(f"workshops:{wcode}",),
                )
            )
    return tuple(facts)


class GetEventTimelineTool(_BaseDatabaseTool):

    name = "get_event_timeline"
    description = (
        "Хронологическая временная шкала событий цеха по production_metrics.recorded_at "
        "и downtime_events.started_at (динамика выпуска, брака и наложение простоев)."
    )
    kind = "query"

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **_scope_filter_properties(),
                "shift_names": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                    "maxItems": 50,
                },
                "last_n_shifts": {"type": "integer", "minimum": 1, "maximum": 50},
                "start_at": {"type": "string", "minLength": 1, "maxLength": 64},
                "end_at": {"type": "string", "minLength": 1, "maxLength": 64},
                "event_types": {"type": "string", "enum": ["all", "production", "downtime"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        snapshot = self._db.get_schema_snapshot()
        event_types = _opt_str(arguments.get("event_types")) or "all"
        want_prod = event_types in {"all", "production"}
        want_dt = event_types in {"all", "downtime"}

        if want_prod and want_dt:
            if "production_metrics" not in snapshot.tables and "downtime_events" not in snapshot.tables:
                raise ToolDependencyError("В схеме БД отсутствуют таблицы production_metrics и downtime_events.")
        elif want_prod:
            require_tables(snapshot, ("production_metrics",))
        elif want_dt:
            require_tables(snapshot, ("downtime_events",))

        scope_req = ScopeRequest(
            workshop_name=_opt_str(arguments.get("workshop_name")),
            line_code=_opt_str(arguments.get("line_code")),
            machine_code=_opt_str(arguments.get("machine_code")),
            shift_name=_opt_str(arguments.get("shift_name")),
            shift_type=_opt_str(arguments.get("shift_type")),
        )
        resolved = resolve_authorized_scope(context, scope_req, db=self._db)

        limit = int(arguments["limit"]) if "limit" in arguments else 100
        start_at = _opt_str(arguments.get("start_at"))
        end_at = _opt_str(arguments.get("end_at"))
        explicit_shifts = _opt_str_list(arguments.get("shift_names"))
        last_n_shifts = int(arguments["last_n_shifts"]) if "last_n_shifts" in arguments else None
        extra_notes: list[str] = []
        target_shifts = explicit_shifts
        if not target_shifts and not scope_req.shift_name and last_n_shifts is not None:
            target_shifts, shift_note = resolve_last_n_shifts(
                self._db, snapshot, last_n_shifts, shift_type=scope_req.shift_type
            )
            if shift_note:
                extra_notes.append(shift_note)
            if not target_shifts:
                return self.build_result(
                    arguments,
                    context,
                    status="no_data",
                    facts=(),
                    period=f"последние {last_n_shifts} смен",
                    notes=("В БД не найдены смены за запрошенный период.",),
                )

        timeline: list[dict[str, JsonValue]] = []
        truncated = False
        is_mocked_any = False

        if want_prod and "production_metrics" in snapshot.tables:
            prod_res = self._fetch_production_timeline(
                snapshot, resolved, scope_req, target_shifts, start_at, end_at, limit
            )
            is_mocked_any = is_mocked_any or prod_res.is_mocked
            truncated = truncated or prod_res.truncated or len(prod_res.rows) >= limit
            for row in prod_res.rows:
                planned = float(row.get("planned_qty") or 0)
                actual = float(row.get("actual_qty") or 0)
                defect = float(row.get("defect_qty") or 0)
                total = actual + defect
                defect_pct = round(100.0 * defect / total, 2) if total > 0 else 0.0
                plan_dev = round(100.0 * (actual - planned) / planned, 2) if planned > 0 else None
                timeline.append(
                    {
                        "event_time": row.get("event_time"),
                        "event_type": "production",
                        "shift_name": row.get("shift_name"),
                        "shift_type": row.get("shift_type"),
                        "workshop_name": row.get("workshop_name"),
                        "line_code": row.get("line_code"),
                        "machine_code": row.get("machine_code"),
                        "planned_qty": row.get("planned_qty"),
                        "actual_qty": row.get("actual_qty"),
                        "defect_qty": row.get("defect_qty"),
                        "defect_rate_pct": defect_pct,
                        "plan_deviation_pct": plan_dev,
                        "duration_min": None,
                        "reason": row.get("defect_reason"),
                        "details": row.get("order_status"),
                    }
                )

        if want_dt and "downtime_events" in snapshot.tables:
            dt_res = self._fetch_downtime_timeline(
                snapshot, resolved, scope_req, target_shifts, start_at, end_at, limit
            )
            is_mocked_any = is_mocked_any or dt_res.is_mocked
            truncated = truncated or dt_res.truncated or len(dt_res.rows) >= limit
            for row in dt_res.rows:
                timeline.append(
                    {
                        "event_time": row.get("event_time"),
                        "event_type": "downtime",
                        "shift_name": row.get("shift_name"),
                        "shift_type": row.get("shift_type"),
                        "workshop_name": row.get("workshop_name"),
                        "line_code": row.get("line_code"),
                        "machine_code": row.get("machine_code"),
                        "planned_qty": None,
                        "actual_qty": None,
                        "defect_qty": None,
                        "defect_rate_pct": None,
                        "plan_deviation_pct": None,
                        "duration_min": row.get("duration_min"),
                        "reason": row.get("reason"),
                        "details": row.get("incident_notes"),
                    }
                )

        timeline.sort(
            key=lambda item: (
                str(item.get("event_time") or ""),
                0 if item.get("event_type") == "production" else 1,
            )
        )
        if len(timeline) > limit:
            timeline = timeline[:limit]
            truncated = True

        period = infer_period_label(
            timeline,
            shift_names=(scope_req.shift_name,) if scope_req.shift_name else target_shifts,
            start_at=start_at,
            end_at=end_at,
        )
        if not timeline:
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=period,
                notes=("События за указанный период и фильтры не найдены.",),
            )

        if truncated:
            extra_notes.append(f"Временная шкала ограничена лимитом ({len(timeline)} записей).")
        if is_mocked_any:
            extra_notes.append("Данные получены из тестовой витрины (mock).")
        status = "incomplete" if truncated else "ok"

        result_id = self.make_result_id(arguments, context, status=status)
        columns = tuple(timeline[0].keys())
        persist_stored_table(
            self._result_store,
            StoredResultTable(
                result_id=result_id,
                columns=columns,
                rows=tuple(timeline),
                period=period,
                source_tool=self.name,
                metadata={"event_types": event_types, "row_count": len(timeline)},
            ),
            context=context,
        )

        facts = _build_timeline_facts(result_id, timeline)
        return ToolResult(
            result_id=result_id,
            status=status,
            kind=self.kind,
            facts=facts,
            period=period,
            notes=tuple(dict.fromkeys(extra_notes)),
        )

    def _fetch_production_timeline(
        self,
        snapshot: SchemaSnapshot,
        resolved: Any,
        scope_req: ScopeRequest,
        shift_names: tuple[str, ...],
        start_at: str | None,
        end_at: str | None,
        limit: int,
    ) -> DatabaseQueryResult:
        joins: list[str] = []
        allowed = ["production_metrics"]
        select_cols = [
            "pm.recorded_at AS event_time",
            "pm.planned_qty AS planned_qty",
            "pm.actual_qty AS actual_qty",
            "pm.defect_qty AS defect_qty",
            "pm.defect_reason AS defect_reason",
            "pm.order_status AS order_status",
        ]
        for tbl, alias, fk, cols in (
            ("shifts", "s", "shift_id", ["s.shift_name AS shift_name", "s.shift_type AS shift_type"]),
            ("workshops", "w", "workshop_id", ["w.workshop_name AS workshop_name"]),
            ("lines", "l", "line_id", ["l.line_code AS line_code"]),
            ("machines", "m", "machine_id", ["m.machine_code AS machine_code"]),
        ):
            if tbl in snapshot.tables:
                allowed.append(tbl)
                joins.append(f"LEFT JOIN {tbl} {alias} ON pm.{fk} = {alias}.{fk}")
                select_cols.extend(cols)

        clauses, params = build_scope_where_clauses(
            resolved,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            available_tables=snapshot.tables,
        )
        if shift_names and "shifts" in snapshot.tables:
            add_in_clause(clauses, params, "s.shift_name", shift_names, "tl_shift")
        if start_at:
            clauses.append("pm.recorded_at >= :start_at")
            params["start_at"] = start_at
        if end_at:
            clauses.append("pm.recorded_at < :end_at")
            params["end_at"] = end_at

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        join_sql = f" {' '.join(joins)}" if joins else ""
        sql = (
            f"SELECT {', '.join(select_cols)} "
            f"FROM production_metrics pm{join_sql}{where_sql} "
            f"ORDER BY pm.recorded_at ASC, pm.id ASC LIMIT {int(limit)}"
        )
        res = self._db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
        return filter_rows_for_scope_and_mock(
            res,
            resolved,
            shift_names=shift_names,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
        )

    def _fetch_downtime_timeline(
        self,
        snapshot: SchemaSnapshot,
        resolved: Any,
        scope_req: ScopeRequest,
        shift_names: tuple[str, ...],
        start_at: str | None,
        end_at: str | None,
        limit: int,
    ) -> DatabaseQueryResult:
        joins, allowed = _build_downtime_joins(snapshot)
        select_cols = [
            "d.started_at AS event_time",
            "d.ended_at AS ended_at",
            "d.duration_min AS duration_min",
            "d.reason AS reason",
            "d.incident_notes AS incident_notes",
        ]
        if "shifts" in snapshot.tables:
            select_cols.extend(["s.shift_name AS shift_name", "s.shift_type AS shift_type"])
        if "workshops" in snapshot.tables and ("machines" in snapshot.tables or "lines" in snapshot.tables):
            select_cols.append("w.workshop_name AS workshop_name")
        if "lines" in snapshot.tables:
            select_cols.append("l.line_code AS line_code")
        if "machines" in snapshot.tables:
            select_cols.append("m.machine_code AS machine_code")

        clauses, params = build_scope_where_clauses(
            resolved,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            available_tables=snapshot.tables,
        )
        if shift_names and "shifts" in snapshot.tables:
            add_in_clause(clauses, params, "s.shift_name", shift_names, "tl_dt_shift")
        if start_at:
            clauses.append("d.started_at >= :start_at")
            params["start_at"] = start_at
        if end_at:
            clauses.append("d.started_at <= :end_at")
            params["end_at"] = end_at

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        join_sql = f" {' '.join(joins)}" if joins else ""
        sql = (
            f"SELECT {', '.join(select_cols)} "
            f"FROM downtime_events d{join_sql}{where_sql} "
            f"ORDER BY d.started_at ASC, d.id ASC LIMIT {int(limit)}"
        )
        res = self._db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
        return filter_rows_for_scope_and_mock(
            res,
            resolved,
            shift_names=shift_names,
            requested_workshop=scope_req.workshop_name,
            requested_line=scope_req.line_code,
            requested_machine=scope_req.machine_code,
        )


def _build_timeline_facts(
    result_id: str,
    timeline: Sequence[Mapping[str, JsonValue]],
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    prod_count = sum(1 for item in timeline if item.get("event_type") == "production")
    dt_count = sum(1 for item in timeline if item.get("event_type") == "downtime")
    facts: list[Fact] = [
        Fact(
            fact_id=make_unique_fact_id(result_id, "timeline_prod_count", used_ids),
            label="Записей выпуска на шкале",
            value=prod_count,
            unit="шт",
            source_ids=("production_metrics",),
        ),
        Fact(
            fact_id=make_unique_fact_id(result_id, "timeline_dt_count", used_ids),
            label="Событий простоя на шкале",
            value=dt_count,
            unit="шт",
            source_ids=("downtime_events",),
        ),
    ]

    for idx, item in enumerate(timeline[:20], start=1):
        ts = str(item.get("event_time") or "время н/д")
        scope = ", ".join(
            str(item[k])
            for k in ("shift_name", "machine_code")
            if item.get(k) not in (None, "")
        )
        prefix = f"{ts} ({scope})" if scope else ts
        if item.get("event_type") == "downtime":
            label = f"{prefix} — Простой"
            reason = f": {item['reason']}" if item.get("reason") else ""
            val = f"{format_number(item.get('duration_min'))} мин{reason}"
            src = ("downtime_events",)
        else:
            label = f"{prefix} — Выпуск"
            val = (
                f"факт {format_number(item.get('actual_qty'))} / "
                f"план {format_number(item.get('planned_qty'))} шт, "
                f"брак {format_number(item.get('defect_rate_pct'))}%"
            )
            src = ("production_metrics",)

        facts.append(
            Fact(
                fact_id=make_unique_fact_id(result_id, f"tl_{idx}", used_ids),
                label=label,
                value=val,
                unit="",
                source_ids=src,
            )
        )
    return tuple(facts)


class DescribeMetricTool(BaseTool):

    name = "describe_metric"
    description = (
        "Справочная метаинформация по показателям из SemanticLayer.metrics: формула расчёта, "
        "единица измерения, описание и связанные бизнес-правила."
    )
    kind = "query"

    def __init__(
        self,
        db: DatabasePort,
        *,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._db = db

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        metric_field: dict[str, Any] = {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": "Имя метрики из SemanticLayer или 'all' для получения всех метрик.",
        }
        try:
            snapshot = self._db.get_schema_snapshot()
            if snapshot.metrics:
                metric_field["enum"] = [*sorted(snapshot.metrics.keys()), "all"]
        except Exception:
            pass
        return {
            "type": "object",
            "properties": {"metric_name": metric_field},
            "required": ["metric_name"],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        snapshot = self._db.get_schema_snapshot()
        requested = str(arguments["metric_name"]).strip()
        if not snapshot.metrics:
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                notes=("В семантическом слое не зарегистрированы метрики.",),
            )

        selected: list[tuple[str, MetricMetadata]] = []
        if requested.casefold() == "all":
            selected = sorted(snapshot.metrics.items(), key=lambda pair: pair[0])
        else:
            direct = snapshot.metrics.get(requested)
            if direct is not None:
                selected = [(requested, direct)]
            else:
                for key, meta in snapshot.metrics.items():
                    if key.casefold() == requested.casefold():
                        selected = [(key, meta)]
                        break

        if not selected:
            available = ", ".join(sorted(snapshot.metrics.keys()))
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                notes=(f"Метрика '{requested}' не найдена. Доступные метрики: {available}.",),
            )

        result_id = self.make_result_id(arguments, context, status="ok")
        used_ids: set[str] = set()
        facts: list[Fact] = []
        for name, meta in selected:
            src = (f"semantic_layer:metrics:{name}",)
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, f"{name}_desc", used_ids),
                    label=f"Метрика {name}: описание",
                    value=meta.description or name,
                    unit="",
                    source_ids=src,
                )
            )
            if meta.unit:
                facts.append(
                    Fact(
                        fact_id=make_unique_fact_id(result_id, f"{name}_unit", used_ids),
                        label=f"Метрика {name}: единица измерения",
                        value=meta.unit,
                        unit="",
                        source_ids=src,
                    )
                )
            if meta.formula_sql:
                facts.append(
                    Fact(
                        fact_id=make_unique_fact_id(result_id, f"{name}_formula", used_ids),
                        label=f"Метрика {name}: формула",
                        value=meta.formula_sql,
                        unit="",
                        source_ids=src,
                    )
                )

        if snapshot.business_rules:
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, "business_rules", used_ids),
                    label="Бизнес-правила расчёта",
                    value="; ".join(snapshot.business_rules),
                    unit="",
                    source_ids=("semantic_layer:business_rules",),
                )
            )

        return ToolResult(
            result_id=result_id,
            status="ok",
            kind=self.kind,
            facts=tuple(facts),
            period="",
            notes=(),
        )


__all__ = [
    "DescribeMetricTool",
    "GetDowntimeEventsTool",
    "GetEventTimelineTool",
    "GetProductionMetricsTool",
    "GetShopFloorReferenceTool",
]
