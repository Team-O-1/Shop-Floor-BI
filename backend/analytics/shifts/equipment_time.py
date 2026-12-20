from collections import defaultdict

from backend.analytics.shifts.time_windows import covered_seconds, local
from backend.tools._query_helpers import add_in_clause, build_scope_where_clauses
from backend.tools.base import ToolDependencyError

SCHEDULE_TABLES = ("demo_hourly_plan", "shifts", "machines", "lines", "workshops")
DIMENSIONS = {
    "shift": "shift_name", "machine": "machine_code", "line": "line_code", "workshop": "workshop_name",
}

SCHEDULE = """
    SELECT s.shift_id,s.shift_name,s.shift_type,s.start_time,s.end_time,
           m.machine_id,m.machine_code,l.line_code,w.workshop_name,SUM(h.planned_qty) AS scheduled_qty
    FROM demo_hourly_plan h JOIN shifts s USING(shift_id) JOIN machines m USING(machine_id)
    JOIN lines l ON l.line_id=m.line_id JOIN workshops w ON w.workshop_id=m.workshop_id
"""


def schedule_query(resolved, request, schema, *, shifts=(), start=None, end=None):
    clauses, params = build_scope_where_clauses(
        resolved, requested_workshop=request.workshop_name, requested_line=request.line_code, available_tables=schema,
    )
    if shifts:
        add_in_clause(clauses, params, "s.shift_name", shifts, "report_shift")
    if start:
        clauses.append("s.end_time > :report_start")
        params["report_start"] = start
    if end:
        clauses.append("s.start_time < :report_end")
        params["report_end"] = end
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return SCHEDULE + where + " GROUP BY s.shift_id,m.machine_id", params


def intervals_by_shift(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["shift_id"], row["machine_id"])].append(row)
    return list(groups.values())


def clip_shift(row, start, end):
    return (max(local(row["start_time"]), local(start)) if start else local(row["start_time"]),
            min(local(row["end_time"]), local(end)) if end else local(row["end_time"]))


def add_shift_downtime(db, schema, resolved, request, rows, group_by, *, start=None, end=None):
    if not rows or "shift" not in group_by or any(dim not in DIMENSIONS for dim in group_by):
        return rows, "", ()
    if not set(SCHEDULE_TABLES) <= schema.keys():
        return rows, "", ()
    schedule, params = schedule_query(resolved, request, schema,
                                      shifts=tuple(dict.fromkeys(r["shift_name"] for r in rows)), start=start, end=end)
    query = f"""
        WITH scheduled AS ({schedule})
        SELECT x.*,d.id AS event_id,d.started_at,d.ended_at FROM scheduled x
        LEFT JOIN downtime_events d ON d.machine_id=x.machine_id AND d.started_at<x.end_time
          AND (d.ended_at>x.start_time OR (d.ended_at IS NULL AND d.shift_id=x.shift_id))
        ORDER BY x.start_time,x.machine_id,d.started_at
    """
    totals = defaultdict(list)
    dimensions = [DIMENSIONS[dim] for dim in group_by]
    try:
        result = db.execute_query(query, params, allowed_tables=(*SCHEDULE_TABLES, "downtime_events"), limit=3000)
        if result.truncated:
            raise ToolDependencyError("Слишком много интервалов простоя.")
        for group in intervals_by_shift(result.rows):
            row = group[0]
            key = tuple(row[dim] for dim in dimensions)
            left, right = clip_shift(row, start, end)
            events = [entry for entry in group if entry["event_id"] is not None
                      and local(entry["started_at"]) < right]
            spans = [(local(entry["started_at"]), local(entry["ended_at"]))
                     for entry in events if entry["ended_at"]]
            seconds = None if len(spans) != len(events) else covered_seconds(left, right, spans)
            totals[key].append((seconds, max(0, (right - left).total_seconds())))
    except (ToolDependencyError, TypeError, ValueError):
        unavailable = tuple(dict(row, downtime_min=None) for row in rows)
        return unavailable, "Журнал простоев недоступен для этой выборки.", ()

    enriched = []
    for row in rows:
        periods = totals.get(tuple(row[dim] for dim in dimensions), [])
        complete = periods and all(s is not None for s, _ in periods)
        downtime = round(sum(s for s, _ in periods) / 60, 2) if complete else None
        values = {"downtime_min": downtime}
        if periods:
            values["hours_expected"] = sum(duration for _, duration in periods) / 3600
        enriched.append(dict(row, **values))
    note = ("Для части строк время простоя неизвестно. Проверьте незакрытые события и привязку к сменам."
            if any(r["downtime_min"] is None for r in enriched) else "")
    fields = ("shift_name", "line_code", "machine_code", "event_id", "started_at", "ended_at")
    evidence = tuple({key: r[key] for key in fields} for r in result.rows if r["event_id"] is not None)
    return tuple(enriched), note, evidence
