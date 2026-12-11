from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.tools._query_helpers import (
    add_in_clause,
    build_nullable_entity_joins,
    build_nullable_scope_where_clauses,
    build_scope_where_clauses,
    filter_rows_for_scope_and_mock,
    format_number,
    infer_period_label,
    make_unique_fact_id,
    opt_str,
    persist_stored_table,
    require_tables,
    resolve_authorized_scope,
    scope_filter_properties,
)
from backend.tools.analytics import finalize_analytics_output, load_result_tables
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    BaseTool,
    ResolvedScope,
    ScopeRequest,
    ToolDependencyError,
    ToolKind,
    ToolScopeError,
    ToolValidationError,
    check_data_coverage,
)
from backend.tools.ports import (
    AnalyticsPort,
    DatabasePort,
    DatabaseQueryResult,
    IncidentActionCreate,
    IncidentActionRecord,
    IncidentActionWritePort,
    ResultStorePort,
    SchemaSnapshot,
    StoredResultTable,
)

_INCIDENT_COLUMNS: tuple[str, ...] = (
    "incident_id",
    "opened_at",
    "closed_at",
    "downtime_event_id",
    "severity",
    "status",
    "category",
    "title",
    "description",
    "assigned_to",
)

_ACTION_COLUMNS: tuple[str, ...] = (
    "action_id",
    "incident_id",
    "applied_at",
    "performed_by",
    "action_type",
    "action_description",
    "expected_effect",
    "status",
)


class GetOpenIncidentsTool(BaseTool):
    """Query open and active shop-floor incident cards with linked action summaries."""

    name = "get_open_incidents"
    description = (
        "Выборка карточек открытых и активных производственных инцидентов из open_incidents "
        "(статус, критичность, станок/линия/участок, ответственный и число действий мастера)."
    )
    kind: ToolKind = "query"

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

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **scope_filter_properties(),
                "status": {
                    "type": "string",
                    "enum": ["open", "in_progress", "mitigated", "all_active", "closed", "all"],
                },
                "severity": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "critical"],
                },
                "category": {"type": "string", "minLength": 1, "maxLength": 64},
                "incident_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        snapshot = self._db.get_schema_snapshot()
        require_tables(snapshot, ("open_incidents",))

        incident_id = opt_str(arguments.get("incident_id"))
        status_filter = opt_str(arguments.get("status")) or ("all" if incident_id else "all_active")
        severity = opt_str(arguments.get("severity"))
        category = opt_str(arguments.get("category"))
        limit = int(arguments["limit"]) if "limit" in arguments else 50

        scope_req = ScopeRequest(
            workshop_name=opt_str(arguments.get("workshop_name")),
            line_code=opt_str(arguments.get("line_code")),
            machine_code=opt_str(arguments.get("machine_code")),
            shift_name=opt_str(arguments.get("shift_name")),
            shift_type=opt_str(arguments.get("shift_type")),  # type: ignore[arg-type]
        )
        resolved = resolve_authorized_scope(context, scope_req, db=self._db)

        if incident_id and not resolved.unrestricted:
            raw_lookup = _query_incidents_raw(
                self._db,
                snapshot,
                incident_id=incident_id,
                limit=5,
            )
            if raw_lookup.rows:
                scoped_lookup = filter_rows_for_scope_and_mock(raw_lookup, resolved)
                if not scoped_lookup.rows:
                    raise ToolScopeError("Нет доступа к инциденту за пределами разрешённой области.")

        res = _query_incidents_filtered(
            self._db,
            snapshot,
            resolved=resolved,
            scope_req=scope_req,
            status_filter=status_filter,
            severity=severity,
            category=category,
            incident_id=incident_id,
            limit=limit,
        )

        if res.rows and "incident_actions" in snapshot.tables:
            res = _enrich_incidents_with_action_counts(self._db, res)

        coverage = check_data_coverage(
            res,
            limit=limit,
            entity_field="machine_code" if scope_req.machine_code else None,
            expected_entities=(scope_req.machine_code,) if scope_req.machine_code else (),
        )
        period = infer_period_label(
            res.rows,
            shift_names=(scope_req.shift_name,) if scope_req.shift_name else (),
        )
        if coverage.status == "no_data":
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=period,
                notes=("Открытые инциденты по заданным фильтрам не найдены.",),
            )

        result_id = self.make_result_id(arguments, context, status=coverage.status)
        columns = res.columns or tuple(res.rows[0].keys())
        persist_stored_table(
            self._result_store,
            StoredResultTable(
                result_id=result_id,
                columns=columns,
                rows=res.rows,
                period=period,
                source_tool=self.name,
                metadata={"status_filter": status_filter, "row_count": len(res.rows)},
            ),
            context=context,
        )

        facts = _build_incident_facts(result_id, res.rows)
        return ToolResult(
            result_id=result_id,
            status=coverage.status,
            kind=self.kind,
            facts=facts,
            period=period,
            notes=coverage.notes,
        )


def _query_incidents_raw(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    *,
    incident_id: str,
    limit: int,
) -> DatabaseQueryResult:
    table_cols = snapshot.tables["open_incidents"]
    table_col_set = set(table_cols)
    allowed, joins, join_cols = build_nullable_entity_joins(
        table_name="open_incidents",
        base_alias="oi",
        base_columns=table_cols,
        available_tables=snapshot.tables,
    )
    select_cols = [f"oi.{col} AS {col}" for col in _INCIDENT_COLUMNS if col in table_col_set]
    select_cols.extend(join_cols)
    join_sql = f" {' '.join(joins)}" if joins else ""
    sql = (
        f"SELECT {', '.join(select_cols)} "
        f"FROM open_incidents oi{join_sql} "
        "WHERE UPPER(oi.incident_id) = :inc_id_upper "
        f"LIMIT {int(limit)}"
    )
    return db.execute_query(
        sql,
        {"inc_id_upper": incident_id.upper()},
        allowed_tables=allowed,
        limit=limit,
    )


def _query_incidents_filtered(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    *,
    resolved: ResolvedScope,
    scope_req: ScopeRequest,
    status_filter: str,
    severity: str | None,
    category: str | None,
    incident_id: str | None,
    limit: int,
) -> DatabaseQueryResult:
    table_cols = snapshot.tables["open_incidents"]
    table_col_set = set(table_cols)
    allowed, joins, join_cols = build_nullable_entity_joins(
        table_name="open_incidents",
        base_alias="oi",
        base_columns=table_cols,
        available_tables=snapshot.tables,
    )
    select_cols = [f"oi.{col} AS {col}" for col in _INCIDENT_COLUMNS if col in table_col_set]
    select_cols.extend(join_cols)

    clauses, params = build_nullable_scope_where_clauses(
        resolved,
        base_alias="oi",
        base_columns=table_cols,
        available_tables=snapshot.tables,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        requested_machine=scope_req.machine_code,
        prefix="oi",
    )

    if "status" in table_col_set and status_filter != "all":
        if status_filter == "all_active":
            add_in_clause(clauses, params, "oi.status", ("open", "in_progress"), "oi_status", ascii_upper=True)
        else:
            clauses.append("LOWER(oi.status) = :oi_status_single")
            params["oi_status_single"] = status_filter.casefold()
    if severity and "severity" in table_col_set:
        clauses.append("LOWER(oi.severity) = :oi_severity")
        params["oi_severity"] = severity.casefold()
    if category and "category" in table_col_set:
        clauses.append("LOWER(oi.category) = :oi_category")
        params["oi_category"] = category.casefold()
    if incident_id and "incident_id" in table_col_set:
        clauses.append("UPPER(oi.incident_id) = :oi_incident_id")
        params["oi_incident_id"] = incident_id.upper()

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    join_sql = f" {' '.join(joins)}" if joins else ""
    order_parts: list[str] = []
    if "opened_at" in table_col_set:
        order_parts.append("oi.opened_at DESC")
    if "incident_id" in table_col_set:
        order_parts.append("oi.incident_id ASC")
    order_sql = f" ORDER BY {', '.join(order_parts)}" if order_parts else ""
    sql = (
        f"SELECT {', '.join(select_cols)} "
        f"FROM open_incidents oi{join_sql}{where_sql}"
        f"{order_sql} LIMIT {int(limit)}"
    )
    res = db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
    filtered = filter_rows_for_scope_and_mock(
        res,
        resolved,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        requested_machine=scope_req.machine_code,
    )
    if filtered.is_mocked and filtered.rows:
        rows = list(filtered.rows)
        if status_filter == "all_active":
            rows = [r for r in rows if str(r.get("status") or "").casefold() in {"open", "in_progress"}]
        elif status_filter != "all":
            rows = [r for r in rows if str(r.get("status") or "").casefold() == status_filter.casefold()]
        if severity:
            rows = [r for r in rows if str(r.get("severity") or "").casefold() == severity.casefold()]
        if category:
            rows = [r for r in rows if str(r.get("category") or "").casefold() == category.casefold()]
        if incident_id:
            rows = [r for r in rows if str(r.get("incident_id") or "").casefold() == incident_id.casefold()]
        filtered = filtered.model_copy(update={"rows": tuple(rows[:limit]), "row_count": min(len(rows), limit)})
    return filtered


def _enrich_incidents_with_action_counts(
    db: DatabasePort,
    incidents_res: DatabaseQueryResult,
) -> DatabaseQueryResult:
    inc_ids = [
        str(row["incident_id"])
        for row in incidents_res.rows
        if row.get("incident_id") not in (None, "")
    ]
    if not inc_ids:
        return incidents_res

    clauses: list[str] = []
    params: dict[str, Any] = {}
    add_in_clause(clauses, params, "ia.incident_id", inc_ids, "act_inc", ascii_upper=True)
    sql = (
        "SELECT ia.incident_id AS incident_id, COUNT(*) AS action_count, "
        "MAX(ia.applied_at) AS last_action_at "
        "FROM incident_actions ia "
        f"WHERE {' AND '.join(clauses)} "
        "GROUP BY ia.incident_id "
        f"LIMIT {len(inc_ids)}"
    )
    act_res = db.execute_query(sql, params, allowed_tables=["incident_actions"], limit=len(inc_ids))
    stats_by_inc = {
        str(row["incident_id"]).casefold(): row
        for row in act_res.rows
        if row.get("incident_id") not in (None, "")
    }
    enriched: list[dict[str, JsonValue]] = []
    for row in incidents_res.rows:
        item = dict(row)
        stat = stats_by_inc.get(str(row.get("incident_id") or "").casefold())
        item["action_count"] = int(stat.get("action_count") or 0) if stat else 0
        item["last_action_at"] = stat.get("last_action_at") if stat else None
        enriched.append(item)
    cols = tuple(dict.fromkeys((*incidents_res.columns, "action_count", "last_action_at")))
    return incidents_res.model_copy(update={"columns": cols, "rows": tuple(enriched)})


def _build_incident_facts(
    result_id: str,
    rows: Sequence[Mapping[str, JsonValue]],
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    facts: list[Fact] = [
        Fact(
            fact_id=make_unique_fact_id(result_id, "incident_count", used_ids),
            label="Количество найденных инцидентов",
            value=len(rows),
            unit="шт",
            source_ids=("open_incidents",),
        )
    ]
    for idx, row in enumerate(rows[:20], start=1):
        inc_id = str(row.get("incident_id") or f"INC-{idx}")
        scope_parts = [
            str(row[k])
            for k in ("machine_code", "line_code", "workshop_name", "shift_name")
            if row.get(k) not in (None, "")
        ]
        title = str(row.get("title") or row.get("description") or inc_id)
        label = f"Инцидент {inc_id} ({', '.join(scope_parts)})" if scope_parts else f"Инцидент {inc_id}"
        details = [f"статус {row.get('status') or 'open'}"]
        if row.get("severity"):
            details.append(f"критичность {row['severity']}")
        if row.get("action_count") is not None:
            details.append(f"действий мастера: {format_number(row['action_count'])}")
        if row.get("assigned_to"):
            details.append(f"отв.: {row['assigned_to']}")
        facts.append(
            Fact(
                fact_id=make_unique_fact_id(result_id, f"inc_{inc_id}_{idx}", used_ids),
                label=label,
                value=f"{title} ({'; '.join(details)})",
                unit="",
                source_ids=(f"incidents:{inc_id}",),
            )
        )
    return tuple(facts)


class RecordIncidentActionTool(BaseTool):
    """Record a foreman corrective action card linked to an open incident."""

    name = "record_incident_action"
    description = (
        "Фиксирует карточку действия мастера по открытому инциденту (тип действия, описание, "
        "ответственный, ожидаемый эффект и обновление статуса инцидента)."
    )
    kind: ToolKind = "query"

    def __init__(
        self,
        writer: IncidentActionWritePort,
        *,
        db: DatabasePort | None = None,
        result_store: ResultStorePort | None = None,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._writer = writer
        self._db = db
        self._result_store = result_store

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "incident_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "action_type": {
                    "type": "string",
                    "enum": [
                        "repair",
                        "adjustment",
                        "reallocation",
                        "maintenance",
                        "material_check",
                        "escalation",
                        "other",
                    ],
                },
                "action_description": {"type": "string", "minLength": 3, "maxLength": 500},
                "performed_by": {"type": "string", "minLength": 1, "maxLength": 120},
                "machine_code": {"type": "string", "minLength": 1, "maxLength": 64},
                "expected_effect": {"type": "string", "minLength": 1, "maxLength": 300},
                "new_incident_status": {
                    "type": "string",
                    "enum": ["open", "in_progress", "mitigated", "closed"],
                },
                "applied_at": {"type": "string", "minLength": 1, "maxLength": 64},
            },
            "required": ["incident_id", "action_type", "action_description"],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        incident_id = str(arguments["incident_id"]).strip()
        action_type = str(arguments["action_type"]).strip()
        action_description = str(arguments["action_description"]).strip()
        performed_by = opt_str(arguments.get("performed_by")) or context.principal_id
        requested_machine = opt_str(arguments.get("machine_code"))
        expected_effect = opt_str(arguments.get("expected_effect")) or ""
        new_status = opt_str(arguments.get("new_incident_status"))
        applied_at = opt_str(arguments.get("applied_at"))

        resolved_req = resolve_authorized_scope(
            context,
            ScopeRequest(machine_code=requested_machine),
            db=self._db,
            require_entity_scope=False,
        )

        target_machine = requested_machine
        if self._db is not None:
            snapshot = self._db.get_schema_snapshot()
            if "open_incidents" in snapshot.tables:
                inc_res = _query_incidents_raw(self._db, snapshot, incident_id=incident_id, limit=5)
                if not inc_res.rows:
                    return self.build_result(
                        arguments,
                        context,
                        status="no_data",
                        facts=(),
                        notes=(f"Инцидент '{incident_id}' не найден в БД.",),
                    )
                scoped_inc = filter_rows_for_scope_and_mock(inc_res, resolved_req)
                if not scoped_inc.rows:
                    raise ToolScopeError("Нет доступа к инциденту за пределами разрешённой области.")
                inc_row = scoped_inc.rows[0]
                inc_machine = opt_str(inc_row.get("machine_code"))  # type: ignore[arg-type]
                if requested_machine and inc_machine and requested_machine.casefold() != inc_machine.casefold():
                    raise ToolValidationError(
                        f"Станок '{requested_machine}' не совпадает со станком инцидента '{inc_machine}'."
                    )
                target_machine = requested_machine or inc_machine
                resolve_authorized_scope(
                    context,
                    ScopeRequest(
                        workshop_name=opt_str(inc_row.get("workshop_name")),  # type: ignore[arg-type]
                        line_code=opt_str(inc_row.get("line_code")),  # type: ignore[arg-type]
                        machine_code=target_machine,
                    ),
                    db=self._db,
                    require_entity_scope=False,
                )

        payload = IncidentActionCreate(
            incident_id=incident_id,
            action_type=action_type,  # type: ignore[arg-type]
            action_description=action_description,
            performed_by=performed_by,
            machine_code=target_machine,
            expected_effect=expected_effect,
            new_incident_status=new_status,  # type: ignore[arg-type]
            applied_at=applied_at,
        )
        record = self._writer.record_incident_action(payload, context=context)
        if not isinstance(record, IncidentActionRecord):
            raise ToolDependencyError("Сервис записи действий вернул некорректный формат карточки.")

        if not resolved_req.unrestricted and any((record.machine_code, record.line_code, record.workshop_name)):
            resolve_authorized_scope(
                context,
                ScopeRequest(
                    workshop_name=record.workshop_name,
                    line_code=record.line_code,
                    machine_code=record.machine_code,
                ),
                db=self._db,
                require_entity_scope=False,
            )

        result_id = self.make_result_id(arguments, context, status="ok")
        row: dict[str, JsonValue] = {
            "action_id": record.action_id,
            "incident_id": record.incident_id,
            "machine_code": record.machine_code,
            "line_code": record.line_code,
            "workshop_name": record.workshop_name,
            "action_type": record.action_type,
            "action_description": record.action_description,
            "performed_by": record.performed_by,
            "applied_at": record.applied_at,
            "incident_status": record.incident_status,
            "expected_effect": record.expected_effect,
        }
        persist_stored_table(
            self._result_store,
            StoredResultTable(
                result_id=result_id,
                columns=tuple(row.keys()),
                rows=(row,),
                period=record.applied_at,
                source_tool=self.name,
                metadata={"incident_id": record.incident_id, "action_id": record.action_id},
            ),
            context=context,
        )

        src = (f"incident_actions:{record.action_id}", f"incidents:{record.incident_id}")
        used_ids: set[str] = set()
        facts: list[Fact] = [
            Fact(
                fact_id=make_unique_fact_id(result_id, "action_card", used_ids),
                label=f"Действие мастера {record.action_id} по инциденту {record.incident_id}",
                value=f"{record.action_type}: {record.action_description}",
                unit="",
                source_ids=src,
            ),
            Fact(
                fact_id=make_unique_fact_id(result_id, "performed_by", used_ids),
                label="Ответственный за действие",
                value=record.performed_by,
                unit="",
                source_ids=src,
            ),
            Fact(
                fact_id=make_unique_fact_id(result_id, "applied_at", used_ids),
                label="Время фиксации действия",
                value=record.applied_at,
                unit="",
                source_ids=src,
            ),
        ]
        if record.incident_status:
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, "incident_status", used_ids),
                    label=f"Статус инцидента {record.incident_id}",
                    value=record.incident_status,
                    unit="",
                    source_ids=src,
                )
            )
        if record.expected_effect:
            facts.append(
                Fact(
                    fact_id=make_unique_fact_id(result_id, "expected_effect", used_ids),
                    label="Ожидаемый эффект",
                    value=record.expected_effect,
                    unit="",
                    source_ids=src,
                )
            )

        notes = ("Данные зафиксированы в тестовом хранилище (mock).",) if record.is_mocked else ()
        return ToolResult(
            result_id=result_id,
            status="ok",
            kind=self.kind,
            facts=tuple(facts),
            period=record.applied_at,
            notes=notes,
        )


class EvaluateActionEffectTool(BaseTool):
    """Evaluate quantitative before/after impact of a foreman corrective action."""

    name = "evaluate_action_effect"
    description = (
        "Оценивает фактический эффект выполненного действия мастера (изменение выпуска, брака "
        "и простоев до/после действия) по action_id / incident_id из БД и/или сохранённым выборкам "
        "(result_ids) через модуль аналитики."
    )
    kind: ToolKind = "diagnosis"
    result_refs_field = None

    def __init__(
        self,
        analytics: AnalyticsPort,
        *,
        db: DatabasePort | None = None,
        result_store: ResultStorePort | None = None,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._analytics = analytics
        self._db = db
        self._result_store = result_store

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "incident_id": {"type": "string", "minLength": 1, "maxLength": 64},
                **scope_filter_properties(),
                "baseline_shifts": {"type": "integer", "minimum": 1, "maximum": 20},
                "post_action_shifts": {"type": "integer", "minimum": 1, "maximum": 20},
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
        action_id = opt_str(arguments.get("action_id"))
        incident_id = opt_str(arguments.get("incident_id"))
        raw_ids = arguments.get("result_ids")
        result_ids = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else []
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
                "Укажите result_ids или подключите БД для оценки эффекта действия."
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

        if self._db is not None and (action_id or incident_id or not result_ids):
            snapshot = self._db.get_schema_snapshot()
            if not result_ids:
                require_tables(snapshot, ("incident_actions",))

            if "incident_actions" in snapshot.tables:
                if (action_id or incident_id) and not resolved.unrestricted:
                    raw_actions = _query_actions_raw(
                        self._db, snapshot, action_id=action_id, incident_id=incident_id, limit=10
                    )
                    if raw_actions.rows:
                        scoped_raw = filter_rows_for_scope_and_mock(raw_actions, resolved)
                        if not scoped_raw.rows:
                            raise ToolScopeError(
                                "Нет доступа к карточке действия за пределами разрешённой области."
                            )

                actions_res = _query_actions_filtered(
                    self._db,
                    snapshot,
                    resolved=resolved,
                    scope_req=scope_req,
                    action_id=action_id,
                    incident_id=incident_id,
                    limit=limit,
                )
                if actions_res.rows:
                    act_tag = f"{self.name}:actions"
                    tables.append(
                        StoredResultTable(
                            result_id=act_tag,
                            columns=actions_res.columns or tuple(actions_res.rows[0].keys()),
                            rows=actions_res.rows,
                            period=scope_req.shift_name or "",
                            source_tool=act_tag,
                            metadata={"row_count": len(actions_res.rows)},
                        )
                    )
                    source_ids.append(act_tag)

                    first_action = actions_res.rows[0]
                    target_machine = scope_req.machine_code or opt_str(
                        first_action.get("machine_code")  # type: ignore[arg-type]
                    )
                    target_line = scope_req.line_code or (
                        None
                        if target_machine
                        else opt_str(first_action.get("line_code"))  # type: ignore[arg-type]
                    )
                    target_workshop = scope_req.workshop_name or (
                        None
                        if (target_machine or target_line)
                        else opt_str(first_action.get("workshop_name"))  # type: ignore[arg-type]
                    )
                    context_scope = ScopeRequest(
                        workshop_name=target_workshop,
                        line_code=target_line,
                        machine_code=target_machine,
                        shift_name=scope_req.shift_name,
                        shift_type=scope_req.shift_type,
                    )
                    context_resolved = resolve_authorized_scope(
                        context, context_scope, db=self._db, require_entity_scope=False
                    )
                    if "production_metrics" in snapshot.tables:
                        pm_res = _query_action_production_context(
                            self._db, snapshot, context_resolved, context_scope, limit
                        )
                        if pm_res.rows:
                            pm_tag = f"{self.name}:production"
                            tables.append(
                                StoredResultTable(
                                    result_id=pm_tag,
                                    columns=pm_res.columns or tuple(pm_res.rows[0].keys()),
                                    rows=pm_res.rows,
                                    period="",
                                    source_tool=pm_tag,
                                )
                            )
                            source_ids.append(pm_tag)
                    if "downtime_events" in snapshot.tables:
                        dt_res = _query_action_downtime_context(
                            self._db, snapshot, context_resolved, context_scope, limit
                        )
                        if dt_res.rows:
                            dt_tag = f"{self.name}:downtimes"
                            tables.append(
                                StoredResultTable(
                                    result_id=dt_tag,
                                    columns=dt_res.columns or tuple(dt_res.rows[0].keys()),
                                    rows=dt_res.rows,
                                    period="",
                                    source_tool=dt_tag,
                                )
                            )
                            source_ids.append(dt_tag)

        if not tables or all(not tbl.rows for tbl in tables):
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=scope_req.shift_name or "",
                notes=("Карточки действий мастера и данные для оценки эффекта не найдены.",),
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
        output = self._analytics.evaluate_action_effect(tables, params=params, context=context)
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


def _query_actions_raw(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    *,
    action_id: str | None,
    incident_id: str | None,
    limit: int,
) -> DatabaseQueryResult:
    table_cols = snapshot.tables["incident_actions"]
    table_col_set = set(table_cols)
    allowed, joins, join_cols = build_nullable_entity_joins(
        table_name="incident_actions",
        base_alias="ia",
        base_columns=table_cols,
        available_tables=snapshot.tables,
    )
    select_cols = [f"ia.{col} AS {col}" for col in _ACTION_COLUMNS if col in table_col_set]
    select_cols.extend(join_cols)

    clauses: list[str] = []
    params: dict[str, Any] = {}
    if action_id:
        clauses.append("UPPER(ia.action_id) = :act_id_upper")
        params["act_id_upper"] = action_id.upper()
    if incident_id:
        clauses.append("UPPER(ia.incident_id) = :inc_id_upper")
        params["inc_id_upper"] = incident_id.upper()

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    join_sql = f" {' '.join(joins)}" if joins else ""
    sql = (
        f"SELECT {', '.join(select_cols)} "
        f"FROM incident_actions ia{join_sql}{where_sql} "
        f"LIMIT {int(limit)}"
    )
    return db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)


def _query_actions_filtered(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    *,
    resolved: ResolvedScope,
    scope_req: ScopeRequest,
    action_id: str | None,
    incident_id: str | None,
    limit: int,
) -> DatabaseQueryResult:
    table_cols = snapshot.tables["incident_actions"]
    table_col_set = set(table_cols)
    allowed, joins, join_cols = build_nullable_entity_joins(
        table_name="incident_actions",
        base_alias="ia",
        base_columns=table_cols,
        available_tables=snapshot.tables,
    )
    select_cols = [f"ia.{col} AS {col}" for col in _ACTION_COLUMNS if col in table_col_set]
    select_cols.extend(join_cols)

    if "open_incidents" in snapshot.tables:
        allowed.append("open_incidents")
        joins.append("LEFT JOIN open_incidents oi ON ia.incident_id = oi.incident_id")
        if "status" in snapshot.tables["open_incidents"]:
            select_cols.append("oi.status AS incident_status")
        if "severity" in snapshot.tables["open_incidents"]:
            select_cols.append("oi.severity AS severity")
        if "title" in snapshot.tables["open_incidents"]:
            select_cols.append("oi.title AS incident_title")

    clauses, params = build_nullable_scope_where_clauses(
        resolved,
        base_alias="ia",
        base_columns=table_cols,
        available_tables=snapshot.tables,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        requested_machine=scope_req.machine_code,
        prefix="ia",
    )
    if action_id and "action_id" in table_col_set:
        clauses.append("UPPER(ia.action_id) = :ia_action_id")
        params["ia_action_id"] = action_id.upper()
    if incident_id and "incident_id" in table_col_set:
        clauses.append("UPPER(ia.incident_id) = :ia_incident_id")
        params["ia_incident_id"] = incident_id.upper()

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    join_sql = f" {' '.join(joins)}" if joins else ""
    order_col = "ia.applied_at DESC" if "applied_at" in table_col_set else "ia.action_id ASC"
    sql = (
        f"SELECT {', '.join(select_cols)} "
        f"FROM incident_actions ia{join_sql}{where_sql} "
        f"ORDER BY {order_col} LIMIT {int(limit)}"
    )
    res = db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
    return filter_rows_for_scope_and_mock(
        res,
        resolved,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        requested_machine=scope_req.machine_code,
    )


def _query_action_production_context(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    resolved: ResolvedScope,
    scope_req: ScopeRequest,
    limit: int,
) -> DatabaseQueryResult:
    allowed, joins, join_cols = build_nullable_entity_joins(
        table_name="production_metrics",
        base_alias="pm",
        base_columns=snapshot.tables["production_metrics"],
        available_tables=snapshot.tables,
    )
    select_cols = [
        "pm.recorded_at AS recorded_at",
        "pm.planned_qty AS planned_qty",
        "pm.actual_qty AS actual_qty",
        "pm.defect_qty AS defect_qty",
        "pm.defect_reason AS defect_reason",
        "pm.order_status AS order_status",
        *join_cols,
    ]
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
        f"FROM production_metrics pm{join_sql}{where_sql} "
        f"ORDER BY pm.recorded_at ASC LIMIT {int(limit)}"
    )
    res = db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
    return filter_rows_for_scope_and_mock(
        res,
        resolved,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        requested_machine=scope_req.machine_code,
    )


def _query_action_downtime_context(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    resolved: ResolvedScope,
    scope_req: ScopeRequest,
    limit: int,
) -> DatabaseQueryResult:
    allowed, joins, join_cols = build_nullable_entity_joins(
        table_name="downtime_events",
        base_alias="d",
        base_columns=snapshot.tables["downtime_events"],
        available_tables=snapshot.tables,
    )
    select_cols = [
        "d.started_at AS started_at",
        "d.ended_at AS ended_at",
        "d.duration_min AS duration_min",
        "d.reason AS reason",
        *join_cols,
    ]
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
        f"FROM downtime_events d{join_sql}{where_sql} "
        f"ORDER BY d.started_at ASC LIMIT {int(limit)}"
    )
    res = db.execute_query(sql, params or None, allowed_tables=allowed, limit=limit)
    return filter_rows_for_scope_and_mock(
        res,
        resolved,
        requested_workshop=scope_req.workshop_name,
        requested_line=scope_req.line_code,
        requested_machine=scope_req.machine_code,
    )


__all__ = [
    "EvaluateActionEffectTool",
    "GetOpenIncidentsTool",
    "RecordIncidentActionTool",
]
