from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import re
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import Fact, ToolContext
from backend.tools.base import (
    ResolvedScope,
    ScopeRequest,
    ToolDependencyError,
    ToolScopeError,
    make_fact_id,
    resolve_scope,
)
from backend.tools.ports import (
    DatabasePort,
    DatabaseQueryResult,
    ResultStorePort,
    SchemaSnapshot,
    StoredResultTable,
)

_ASCII_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def require_tables(snapshot: SchemaSnapshot, required: Sequence[str]) -> None:
    """Ensure required tables exist in the database schema snapshot."""
    missing = [table for table in required if table not in snapshot.tables]
    if missing:
        raise ToolDependencyError(
            f"В схеме БД отсутствуют необходимые таблицы: {', '.join(missing)}."
        )


def resolve_authorized_scope(
    context: ToolContext,
    request: ScopeRequest | Mapping[str, Any] | None,
    *,
    db: DatabasePort | None,
    require_entity_scope: bool = True,
) -> ResolvedScope:
    """Resolve user scope_ids with DB hierarchy and enforce access boundaries."""
    resolved = resolve_scope(
        context,
        request,
        db=db,
        fetch_hierarchy=db is not None,
    )
    if not resolved.allowed:
        message = (
            resolved.notes[0]
            if resolved.notes
            else "Запрошенные объекты выходят за пределы разрешённой области доступа."
        )
        raise ToolScopeError(message)

    if (
        require_entity_scope
        and not resolved.unrestricted
        and not (
            resolved.machine_codes
            or resolved.line_codes
            or resolved.workshop_names
        )
    ):
        raise ToolScopeError(
            "В области доступа не найдены разрешённые объекты оборудования."
        )
    return resolved


def add_in_clause(
    clauses: list[str],
    params: dict[str, Any],
    column_sql: str,
    values: Sequence[str],
    prefix: str,
    *,
    ascii_upper: bool = False,
) -> None:
    """Append a parameterized IN clause compatible with both PostgreSQL and SQLite."""
    cleaned = [val.strip() for val in values if val and val.strip()]
    if not cleaned:
        return

    placeholders: list[str] = []
    for idx, val in enumerate(cleaned):
        key = f"{prefix}_{idx}"
        if ascii_upper and _ASCII_TOKEN_RE.match(val):
            params[key] = val.upper()
        else:
            params[key] = val
        placeholders.append(f":{key}")

    use_upper = ascii_upper and all(_ASCII_TOKEN_RE.match(val) for val in cleaned)
    lhs = f"UPPER({column_sql})" if use_upper else column_sql
    clauses.append(f"{lhs} IN ({', '.join(placeholders)})")


def build_scope_where_clauses(
    resolved: ResolvedScope,
    *,
    requested_workshop: str | None = None,
    requested_line: str | None = None,
    available_tables: Mapping[str, Sequence[str]],
    machine_alias: str = "m",
    line_alias: str = "l",
    workshop_alias: str = "w",
    shift_alias: str = "s",
) -> tuple[list[str], dict[str, Any]]:
    """Build parameterized SQL WHERE clauses from a ResolvedScope."""
    clauses: list[str] = []
    params: dict[str, Any] = {}

    if resolved.machine_codes and "machines" in available_tables:
        add_in_clause(
            clauses,
            params,
            f"{machine_alias}.machine_code",
            resolved.machine_codes,
            "scope_machine",
            ascii_upper=True,
        )
    elif resolved.line_codes and "lines" in available_tables:
        add_in_clause(
            clauses,
            params,
            f"{line_alias}.line_code",
            resolved.line_codes,
            "scope_line",
            ascii_upper=True,
        )
    elif resolved.workshop_names and "workshops" in available_tables:
        add_in_clause(
            clauses,
            params,
            f"{workshop_alias}.workshop_name",
            resolved.workshop_names,
            "scope_ws",
        )

    if requested_line and "lines" in available_tables:
        add_in_clause(
            clauses,
            params,
            f"{line_alias}.line_code",
            (requested_line,),
            "req_line",
            ascii_upper=True,
        )
    if requested_workshop and "workshops" in available_tables:
        add_in_clause(
            clauses,
            params,
            f"{workshop_alias}.workshop_name",
            (requested_workshop,),
            "req_ws",
        )
    if resolved.shift_name and "shifts" in available_tables:
        add_in_clause(
            clauses,
            params,
            f"{shift_alias}.shift_name",
            (resolved.shift_name,),
            "req_shift",
        )
    if resolved.shift_type and "shifts" in available_tables:
        clauses.append(f"{shift_alias}.shift_type = :shift_type")
        params["shift_type"] = resolved.shift_type

    return clauses, params


def resolve_last_n_shifts(
    db: DatabasePort,
    snapshot: SchemaSnapshot,
    last_n_shifts: int,
    *,
    shift_type: str | None = None,
) -> tuple[tuple[str, ...], str | None]:
    """Fetch the most recent N shift_name values ordered by activity and shift time."""
    if "shifts" not in snapshot.tables:
        return (), "Таблица shifts недоступна для отбора последних смен."

    allowed = ["shifts"]
    params: dict[str, Any] = {}
    where_sql = ""
    if shift_type is not None:
        where_sql = " WHERE s.shift_type = :shift_type"
        params["shift_type"] = shift_type

    if "production_metrics" in snapshot.tables:
        allowed.append("production_metrics")
        sql = (
            "SELECT s.shift_name "
            "FROM shifts s "
            "LEFT JOIN production_metrics pm ON pm.shift_id = s.shift_id"
            f"{where_sql} "
            "GROUP BY s.shift_id, s.shift_name, s.start_time "
            "ORDER BY CASE WHEN MAX(pm.recorded_at) IS NULL THEN 1 ELSE 0 END ASC, "
            "MAX(pm.recorded_at) DESC, s.start_time DESC, s.shift_id DESC "
            f"LIMIT {int(last_n_shifts)}"
        )
    else:
        sql = (
            "SELECT s.shift_name "
            "FROM shifts s"
            f"{where_sql} "
            "ORDER BY s.start_time DESC, s.shift_id DESC "
            f"LIMIT {int(last_n_shifts)}"
        )

    res = db.execute_query(sql, params or None, allowed_tables=allowed, limit=int(last_n_shifts))
    if res.is_mocked:
        seen: list[str] = []
        seen_cf: set[str] = set()
        for row in res.rows:
            name = row.get("shift_name")
            if isinstance(name, str) and name.strip():
                cf = name.strip().casefold()
                if cf not in seen_cf:
                    seen_cf.add(cf)
                    seen.append(name.strip())
        if not seen:
            return (), None
        selected = tuple(seen[-last_n_shifts:])
        note = (
            f"В выборке доступны данные только по {len(selected)} сменам из запрошенных {last_n_shifts}."
            if len(selected) < last_n_shifts
            else None
        )
        return selected, note

    shift_names = tuple(
        str(row["shift_name"]).strip()
        for row in res.rows
        if row.get("shift_name") not in (None, "")
    )
    note: str | None = None
    if 0 < len(shift_names) < last_n_shifts:
        note = (
            f"В справочнике смен найдено {len(shift_names)} смен из запрошенных {last_n_shifts}."
        )
    return shift_names, note


def opt_str(value: JsonValue | None) -> str | None:
    """Return stripped non-empty string or None."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def opt_str_list(value: JsonValue | None) -> tuple[str, ...]:
    """Normalize an optional list of strings into a case-insensitively deduped tuple."""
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


def scope_filter_properties() -> dict[str, Any]:
    """Return common flat JSON Schema properties for shop-floor scope filters."""
    return {
        "workshop_name": {"type": "string", "minLength": 1, "maxLength": 128},
        "line_code": {"type": "string", "minLength": 1, "maxLength": 64},
        "machine_code": {"type": "string", "minLength": 1, "maxLength": 64},
        "shift_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "shift_type": {"type": "string", "enum": ["day", "night"]},
    }


def _row_matches_allowed_field(
    row: Mapping[str, JsonValue],
    field: str,
    allowed_values: Sequence[str],
) -> bool:
    if not allowed_values or field not in row or row[field] is None:
        return True
    allowed_cf = {val.strip().casefold() for val in allowed_values if val.strip()}
    return str(row[field]).strip().casefold() in allowed_cf


def filter_rows_for_scope_and_mock(
    query_result: DatabaseQueryResult,
    resolved: ResolvedScope,
    *,
    shift_names: Sequence[str] = (),
    requested_workshop: str | None = None,
    requested_line: str | None = None,
    requested_machine: str | None = None,
) -> DatabaseQueryResult:
    """Enforce scope on returned rows and apply Python-side filters when DatabasePort is mocked."""
    rows = query_result.rows
    if not rows:
        return query_result

    filtered: list[dict[str, JsonValue]] = []
    for row in rows:
        if not resolved.unrestricted:
            if not _row_matches_allowed_field(row, "machine_code", resolved.machine_codes):
                continue
            if (not resolved.machine_codes or row.get("machine_code") is None) and not _row_matches_allowed_field(
                row, "line_code", resolved.line_codes
            ):
                continue
            if (
                (not resolved.machine_codes or row.get("machine_code") is None)
                and (not resolved.line_codes or row.get("line_code") is None)
                and not _row_matches_allowed_field(row, "workshop_name", resolved.workshop_names)
            ):
                continue

        if query_result.is_mocked:
            if requested_machine and not _row_matches_allowed_field(
                row, "machine_code", (requested_machine,)
            ):
                continue
            if requested_line and not _row_matches_allowed_field(row, "line_code", (requested_line,)):
                continue
            if requested_workshop and not _row_matches_allowed_field(
                row, "workshop_name", (requested_workshop,)
            ):
                continue
            if resolved.shift_name and not _row_matches_allowed_field(
                row, "shift_name", (resolved.shift_name,)
            ):
                continue
            if shift_names and not _row_matches_allowed_field(row, "shift_name", shift_names):
                continue
            if resolved.shift_type and not _row_matches_allowed_field(
                row, "shift_type", (resolved.shift_type,)
            ):
                continue

        filtered.append(dict(row))

    if len(filtered) == len(rows):
        return query_result
    return query_result.model_copy(update={"rows": tuple(filtered), "row_count": len(filtered)})


def build_nullable_scope_where_clauses(
    resolved: ResolvedScope,
    *,
    base_alias: str,
    base_columns: Sequence[str],
    available_tables: Mapping[str, Sequence[str]],
    requested_workshop: str | None = None,
    requested_line: str | None = None,
    requested_machine: str | None = None,
    machine_alias: str = "m",
    line_alias: str = "l",
    workshop_alias: str = "w",
    shift_alias: str = "s",
    prefix: str = "nscope",
) -> tuple[list[str], dict[str, Any]]:
    """Build scope WHERE clauses for tables whose machine_id/line_id/workshop_id may be NULL."""
    cols = set(base_columns)
    clauses: list[str] = []
    params: dict[str, Any] = {}

    if not resolved.unrestricted:
        or_branches: list[str] = []
        if resolved.machine_codes and "machines" in available_tables and "machine_id" in cols:
            m_clauses: list[str] = []
            add_in_clause(
                m_clauses, params, f"{machine_alias}.machine_code",
                resolved.machine_codes, f"{prefix}_m", ascii_upper=True,
            )
            or_branches.extend(m_clauses)
        if resolved.line_codes and "lines" in available_tables and "line_id" in cols:
            l_clauses: list[str] = []
            add_in_clause(
                l_clauses, params, f"{line_alias}.line_code",
                resolved.line_codes, f"{prefix}_l", ascii_upper=True,
            )
            null_guard = f"{base_alias}.machine_id IS NULL AND " if "machine_id" in cols else ""
            or_branches.append(f"({null_guard}{l_clauses[0]})")
        if resolved.workshop_names and "workshops" in available_tables and "workshop_id" in cols:
            w_clauses: list[str] = []
            add_in_clause(
                w_clauses, params, f"{workshop_alias}.workshop_name",
                resolved.workshop_names, f"{prefix}_w",
            )
            guards: list[str] = []
            if "machine_id" in cols:
                guards.append(f"{base_alias}.machine_id IS NULL")
            if "line_id" in cols:
                guards.append(f"{base_alias}.line_id IS NULL")
            guard_sql = f"{' AND '.join(guards)} AND " if guards else ""
            or_branches.append(f"({guard_sql}{w_clauses[0]})")
        if or_branches:
            clauses.append(f"({' OR '.join(or_branches)})")

    if requested_machine and "machines" in available_tables and "machine_id" in cols:
        add_in_clause(
            clauses, params, f"{machine_alias}.machine_code",
            (requested_machine,), f"{prefix}_req_m", ascii_upper=True,
        )
    if requested_line and "lines" in available_tables and "line_id" in cols:
        add_in_clause(
            clauses, params, f"{line_alias}.line_code",
            (requested_line,), f"{prefix}_req_l", ascii_upper=True,
        )
    if requested_workshop and "workshops" in available_tables and "workshop_id" in cols:
        add_in_clause(
            clauses, params, f"{workshop_alias}.workshop_name",
            (requested_workshop,), f"{prefix}_req_w",
        )
    if resolved.shift_name and "shifts" in available_tables and "shift_id" in cols:
        add_in_clause(
            clauses, params, f"{shift_alias}.shift_name",
            (resolved.shift_name,), f"{prefix}_req_s",
        )
    if resolved.shift_type and "shifts" in available_tables and "shift_id" in cols:
        clauses.append(f"{shift_alias}.shift_type = :{prefix}_shift_type")
        params[f"{prefix}_shift_type"] = resolved.shift_type

    return clauses, params


def build_nullable_entity_joins(
    *,
    table_name: str,
    base_alias: str,
    base_columns: Sequence[str],
    available_tables: Mapping[str, Sequence[str]],
    include_shift: bool = True,
    extra_machine_cols: Sequence[str] = (),
) -> tuple[list[str], list[str], list[str]]:
    """Build LEFT JOINs to machines/lines/workshops/shifts using COALESCE for nullable FKs."""
    table_col_set = set(base_columns)
    allowed: list[str] = [table_name]
    joins: list[str] = []
    select_cols: list[str] = []

    has_machines = "machine_id" in table_col_set and "machines" in available_tables
    if has_machines:
        allowed.append("machines")
        joins.append(f"LEFT JOIN machines m ON {base_alias}.machine_id = m.machine_id")
        select_cols.append("m.machine_code AS machine_code")
        for col in extra_machine_cols:
            if col in available_tables["machines"]:
                select_cols.append(f"m.{col} AS {col}")

    has_lines = "lines" in available_tables and ("line_id" in table_col_set or has_machines)
    if has_lines:
        allowed.append("lines")
        if "line_id" in table_col_set and has_machines:
            joins.append(f"LEFT JOIN lines l ON COALESCE({base_alias}.line_id, m.line_id) = l.line_id")
        elif "line_id" in table_col_set:
            joins.append(f"LEFT JOIN lines l ON {base_alias}.line_id = l.line_id")
        else:
            joins.append("LEFT JOIN lines l ON m.line_id = l.line_id")
        select_cols.append("l.line_code AS line_code")

    has_workshops = "workshops" in available_tables and (
        "workshop_id" in table_col_set or has_machines or has_lines
    )
    if has_workshops:
        allowed.append("workshops")
        ws_sources: list[str] = []
        if "workshop_id" in table_col_set:
            ws_sources.append(f"{base_alias}.workshop_id")
        if has_machines:
            ws_sources.append("m.workshop_id")
        if has_lines:
            ws_sources.append("l.workshop_id")
        ws_expr = ws_sources[0] if len(ws_sources) == 1 else f"COALESCE({', '.join(ws_sources)})"
        joins.append(f"LEFT JOIN workshops w ON {ws_expr} = w.workshop_id")
        select_cols.append("w.workshop_name AS workshop_name")
        if "workshop_code" in available_tables["workshops"]:
            select_cols.append("w.workshop_code AS workshop_code")

    if include_shift and "shift_id" in table_col_set and "shifts" in available_tables:
        allowed.append("shifts")
        joins.append(f"LEFT JOIN shifts s ON {base_alias}.shift_id = s.shift_id")
        select_cols.extend(["s.shift_name AS shift_name", "s.shift_type AS shift_type"])

    return allowed, joins, select_cols


def persist_stored_table(
    result_store: ResultStorePort | None,
    table: StoredResultTable,
    *,
    context: ToolContext,
) -> None:
    """Persist tabular rows if the configured result store implements ResultStoreWriterPort."""
    if result_store is None:
        return
    save_fn = getattr(result_store, "save_result", None)
    if callable(save_fn):
        save_fn(table, context=context)


def make_unique_fact_id(
    result_id: str,
    raw_key: str,
    used_ids: set[str],
) -> str:
    """Create a deterministic, collision-free fact_id within a single ToolResult."""
    candidate = make_fact_id(result_id, raw_key)
    if candidate not in used_ids:
        used_ids.add(candidate)
        return candidate
    suffix = 2
    while True:
        indexed = make_fact_id(result_id, f"{raw_key}__{suffix}")
        if indexed not in used_ids:
            used_ids.add(indexed)
            return indexed
        suffix += 1


def format_number(value: JsonValue) -> str:
    """Format numeric scalar compactly for readable Russian Fact text."""
    if isinstance(value, bool) or value is None:
        return "нет данных" if value is None else ("да" if value else "нет")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def infer_period_label(
    rows: Sequence[Mapping[str, JsonValue]],
    *,
    explicit_period: str = "",
    shift_names: Sequence[str] = (),
    start_at: str | None = None,
    end_at: str | None = None,
) -> str:
    """Build a concise human-readable period description for ToolResult.period."""
    if explicit_period.strip():
        return explicit_period.strip()
    if shift_names:
        if len(shift_names) == 1:
            return shift_names[0]
        return f"{len(shift_names)} смен ({', '.join(shift_names[:3])}{'...' if len(shift_names) > 3 else ''})"
    if start_at or end_at:
        return f"{start_at or '...'} — {end_at or '...'}"
    unique_shifts = _dedupe_row_values(rows, "shift_name")
    if unique_shifts:
        if len(unique_shifts) == 1:
            return unique_shifts[0]
        return f"смены: {', '.join(unique_shifts[:4])}{'...' if len(unique_shifts) > 4 else ''}"
    return ""


def _dedupe_row_values(rows: Sequence[Mapping[str, JsonValue]], key: str) -> tuple[str, ...]:
    seen: dict[str, str] = {}
    for row in rows:
        raw = row.get(key)
        if raw in (None, ""):
            continue
        text = str(raw).strip()
        if text and text.casefold() not in seen:
            seen[text.casefold()] = text
    return tuple(seen.values())


def build_compact_row_facts(
    result_id: str,
    rows: Sequence[Mapping[str, JsonValue]],
    *,
    max_rows: int = 25,
    source_prefix: str = "row",
    default_source_ids: Sequence[str] = (),
    label_keys: Iterable[str] = (
        "shift_name",
        "workshop_name",
        "line_code",
        "machine_code",
        "reason",
        "defect_reason",
    ),
) -> tuple[Fact, ...]:
    """Synthesize compact, deterministic Fact items from arbitrary tabular rows."""
    used_ids: set[str] = set()
    facts: list[Fact] = []
    label_key_tuple = tuple(label_keys)
    label_key_set = set(label_key_tuple)

    for idx, row in enumerate(rows[:max_rows], start=1):
        scope_parts = [
            str(row[key]).strip()
            for key in label_key_tuple
            if row.get(key) not in (None, "")
        ]
        label = ", ".join(scope_parts) if scope_parts else f"Запись {idx}"
        metric_parts = [
            f"{col}={format_number(val)}"
            for col, val in row.items()
            if col not in label_key_set and val not in (None, "")
        ]
        value = "; ".join(metric_parts) if metric_parts else label
        fact_id = make_unique_fact_id(result_id, f"{source_prefix}_{idx}", used_ids)
        src = tuple(default_source_ids) if default_source_ids else (f"{source_prefix}_{idx}",)
        facts.append(
            Fact(
                fact_id=fact_id,
                label=label,
                value=value,
                unit="",
                source_ids=src,
            )
        )
    return tuple(facts)
