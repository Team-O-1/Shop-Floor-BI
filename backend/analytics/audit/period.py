from collections import Counter, defaultdict
from datetime import timedelta
from math import sqrt
from statistics import mean, median

from backend.analytics.calculations import percent
from backend.analytics.shifts.equipment_time import SCHEDULE_TABLES, schedule_query
from backend.analytics.shifts.losses import reconcile_hour, summarize
from backend.analytics.shifts.time_windows import local
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import ScopeRequest, ToolDependencyError, ToolError

METHOD = (
    "Итоги по полным сменам. Брак = брак / (годные + брак). Загрузка = время работы / время смены. "
    "Для оценки OEE всё время смен с ненулевым планом принято за доступное, паспортная мощность — "
    "за идеальный темп. Доступность × производительность × качество. При противоречии нормативу оценки нет. "
    "MTBF = часы работы / число отказов, MTTR = среднее время восстановления. В демо отказом условно "
    "считается отдельная остановка подачи до возобновления работы. Плановое обслуживание исключено. "
    "Экономические оценки зависят от спроса. Потенциал, затраты и маржу складывать нельзя."
)


def groups(rows, *keys):
    result = defaultdict(list)
    for row in rows:
        result[tuple(row[k] for k in keys)].append(row)
    return result


def total(rows, key):
    return round(sum(r[key] for r in rows), 2) if rows and all(r[key] is not None for r in rows) else None


def load_period(db, context, start, end, filters):
    scope = ScopeRequest(**filters)
    resolved = resolve_authorized_scope(context, scope, db=db)
    schedule, params = schedule_query(resolved, scope, db.get_schema_snapshot().tables, start=str(start),
                                      end=str(end + timedelta(days=1)))
    params["first"] = str(start)
    notes = []

    def read(select, joins, tables, limit, fallback=""):
        try:
            result = db.execute_query(
                f"WITH slots AS ({schedule}) SELECT x.machine_code,x.shift_name,x.shift_type,x.line_code,"
                f"x.start_time,x.end_time,{select} FROM slots x {joins} WHERE x.start_time>=:first "
                "ORDER BY x.start_time,x.machine_code,7", params,
                allowed_tables=(*SCHEDULE_TABLES, *tables), limit=limit)
            if result.truncated:
                raise ToolDependencyError("Слишком много строк. Сократите период.")
            return list(result.rows)
        except ToolDependencyError:
            if not fallback:
                raise
            notes.append(fallback)
            return None

    hours = read("h.starts_at,h.ends_at,h.product_code,h.operating_mode,h.planned_qty,p.id AS production_id,"
                 "p.actual_qty,p.defect_qty,p.defect_reason,m.max_capacity_per_hour",
                 "JOIN demo_hourly_plan h ON h.shift_id=x.shift_id AND h.machine_id=x.machine_id "
                 "JOIN machines m ON m.machine_id=x.machine_id LEFT JOIN production_metrics p "
                 "ON p.shift_id=x.shift_id AND p.machine_id=x.machine_id AND p.recorded_at=h.starts_at",
                 ("production_metrics",), 5000)
    if not hours:
        raise ToolError("Нет смен в выбранном периоде и области доступа.", status="no_data")
    events = read("d.started_at,d.ended_at,d.id AS event_id,d.reason", "JOIN downtime_events d "
                  "ON d.machine_id=x.machine_id AND d.started_at<x.end_time AND (d.ended_at>x.start_time "
                  "OR (d.ended_at IS NULL AND d.shift_id=x.shift_id))", ("downtime_events",), 3000,
                  "Нет журнала простоев. Разложение потерь ограничено.")
    states = read("t.started_at,t.ended_at,t.state", "JOIN demo_machine_states t ON t.shift_id=x.shift_id "
                  "AND t.machine_id=x.machine_id", ("demo_machine_states",), 5000, "Нет журнала состояний.")
    orders = read("o.due_at,o.order_code,o.product_code,o.ordered_qty,o.penalty_rate", "JOIN demo_commitments o "
                  "ON o.shift_id=x.shift_id AND o.machine_id=x.machine_id AND o.status='active'",
                  ("demo_commitments",), 3000, "Нет реестра заказов.")
    return hours, events, states, orders, notes


def duration(rows, start, end):
    cursor, running, setup = start, 0, 0
    for row in rows:
        a, b = local(row["started_at"]), local(row["ended_at"])
        if a != cursor or b <= a or row["state"] not in {"running", "stopped", "setup", "idle"}:
            return None, None
        minutes = (b - a).total_seconds() / 60
        running += minutes if row["state"] == "running" else 0
        setup += minutes if row["state"] == "setup" else 0
        cursor = b
    return (running, setup) if cursor == end else (None, None)


def shifts(hours, events, states):
    keys = ("machine_code", "shift_name")
    incidents = groups(events or [], *keys)
    activity = groups(states or [], *keys)
    summaries, ledger = [], []
    for key, batch in groups(hours, *keys).items():
        head = batch[0]
        dims = {k: head[k] for k in (*keys, "shift_type", "line_code")}
        start, end = local(head["start_time"]), local(head["end_time"])
        expected = (end - start).total_seconds() / 3600
        if len(batch) != expected or any(
            local(h["starts_at"]) != start + timedelta(hours=i)
            or local(h["ends_at"]) != start + timedelta(hours=i + 1) for i, h in enumerate(batch)
        ):
            raise ToolError("Нарушена почасовая сетка плана. Сверьте начало и конец смены.", status="no_data")
        journal = incidents[key]
        valid = events is not None and all(e["ended_at"] and e["ended_at"] > e["started_at"] for e in journal)
        rows = [dict(**dims, **reconcile_hour(h, journal if valid else None)) for h in batch]
        ledger.extend(rows)
        summary = summarize(rows, valid)
        complete = not summary["missing"]
        running, setup = duration(activity[key], start, end)
        plan = sum(h["planned_qty"] for h in batch)
        good = summary["actual_qty"] if complete else None
        failures = [e for e in journal if e["reason"] == "Остановка подачи" and local(e["started_at"]) >= start]
        closed = valid and all(local(e["ended_at"]) <= end for e in failures)
        merged = []
        if closed:
            for event in failures:
                left, right = local(event["started_at"]), local(event["ended_at"])
                if merged and left <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                else:
                    merged.append((left, right))
        totals = {k: summary[k] if complete else None for k in (
            "defect_qty", "quality_qty", "stop_qty", "residual_qty", "surplus_qty", "gap_qty")}
        rate = percent(totals["defect_qty"], good + totals["defect_qty"]) if complete else None
        past = batch[:-2]
        forecast = None
        if len(past) >= 2 and complete:
            forecast = sum(r["actual_qty"] for r in past) + sum(r["actual_qty"] for r in past[-2:])
        summaries.append(dict(
            **dims, **totals, planned_qty=plan, actual_qty=good, defect_rate_pct=rate,
            hours_expected=expected, record_count=expected-len(summary["missing"]),
            scheduled_min=expected*60, running_min=running, setup_min=setup,
            downtime_min=total(rows, "stopped_min"), failure_count=len(merged) if closed else None,
            recovery_min=sum((right-left).total_seconds()/60 for left, right in merged) if closed else None,
            profile=" / ".join(f"{r['product_code']} {r['operating_mode']}" for r in batch),
            max_capacity_per_hour=head["max_capacity_per_hour"], next_step=summary["next_step"],
            outcome=summary["verdict"], projected_qty=forecast,
            abs_error=abs(forecast-good) if forecast is not None else None,
            conflict=any(r["capacity_conflict"] for r in rows)))
    return summaries, ledger


def equipment(records, prices):
    output = []
    for (machine,), batch in groups(records, "machine_code").items():
        full = [r for r in batch if r["actual_qty"] is not None]
        if not full:
            continue
        planned = [r for r in full if r["planned_qty"] > 0]
        good, bad, plan = (total(full, k) for k in ("actual_qty", "defect_qty", "planned_qty"))
        running, scheduled, failures = (total(full, k) for k in ("running_min", "scheduled_min", "failure_count"))
        ideal = full[0]["max_capacity_per_hour"]
        minutes = total(planned, "running_min")
        availability = performance = quality = oee = None
        if minutes and ideal and not any(r["conflict"] for r in planned):
            produced = total(planned, "actual_qty") + total(planned, "defect_qty")
            if 0 < produced <= minutes * ideal / 60:
                availability = percent(minutes, total(planned, "scheduled_min"))
                performance = percent(produced, minutes * ideal / 60)
                quality = percent(total(planned, "actual_qty"), produced)
                oee = percent(total(planned, "actual_qty"), total(planned, "scheduled_min") * ideal / 60)
        errors = [r["abs_error"] for r in planned if r["abs_error"] is not None]
        setup = total(full, "setup_min")
        output.append(dict(
            machine_code=machine, shift_count=len(full), planned_qty=plan, actual_qty=good, defect_qty=bad,
            gap_qty=plan-good, defect_rate_pct=percent(bad, good+bad), downtime_min=total(full, "downtime_min"),
            running_min=running, scheduled_min=scheduled, utilization_pct=percent(running, scheduled)
            if running is not None else None, availability_pct=availability, performance_pct=performance,
            quality_pct=quality, oee_pct=oee, failure_count=failures, max_capacity_per_hour=ideal,
            mtbf_h=round(running/60/failures, 2) if failures and running is not None else None,
            mttr_min=round(total(full, "recovery_min")/failures, 2) if failures else None,
            mae=round(mean(errors), 2) if errors else None, forecast_count=len(errors),
            exposure=round(max(0, plan-good)*prices["margin"], 2), scrap_cost=round(bad*prices["scrap"], 2),
            setup_cost=round(setup*prices["setup"], 2) if setup is not None else None,
            stop_cost=round(total(full, "stop_qty")*prices["margin"], 2)
            if total(full, "stop_qty") is not None else None))
    return sorted(output, key=lambda r: -r["exposure"])


def signals(records):
    points, ideas = [], []
    for key, batch in groups(records, "machine_code", "profile", "shift_type", "hours_expected", "planned_qty").items():
        if not key[-1]:
            continue
        valid = [r for r in batch if r["actual_qty"] is not None and not r["conflict"]]
        for i, r in enumerate(valid):
            base = valid[max(0, i-20):i]
            n = r["actual_qty"] + r["defect_qty"]
            count = sum(x["actual_qty"] + x["defect_qty"] for x in base)
            if len(base) < 5 or not n or not count:
                continue
            p = sum(x["defect_qty"] for x in base)/count
            bound = 3*sqrt(p*(1-p)/n)
            alarm = abs(r["defect_qty"]/n-p) > bound
            points.append(dict(machine_code=key[0], shift_name=r["shift_name"], defect_rate_pct=r["defect_rate_pct"],
                               baseline_pct=round(100*p, 3), lower_pct=round(100*max(0, p-bound), 3),
                               upper_pct=round(100*min(1, p+bound), 3), shift_count=len(base),
                               outcome="Проверить" if alarm else "В пределах"))
        if len(valid) < 4:
            continue
        target = min(key[-1], median(sorted([r["actual_qty"] for r in valid])[-3:]))
        below = [r for r in valid if r["actual_qty"] < target]
        if below:
            ideas.append(dict(machine_code=key[0], shift_type=key[2], profile=key[1], shift_count=len(valid),
                              repeats=len(below), target_qty=target,
                              loss_qty=sum(target-r["actual_qty"] for r in below),
                              shift_name=min(below, key=lambda r: r["actual_qty"])["shift_name"],
                              next_step="Сопоставить минутные сигналы худшей и лучших смен"))
    return points, sorted(ideas, key=lambda r: -r["loss_qty"])


def pareto(rows, key, amount):
    counts = Counter()
    for r in rows:
        if r[amount]:
            counts[r[key] or "Без классификации"] += r[amount]
    cumulative, result = 0, []
    for label, value in counts.most_common():
        before = cumulative/sum(counts.values())
        cumulative += value
        result.append({key: label, amount: value, "cumulative_pct": percent(cumulative, sum(counts.values())),
                       "abc": "A" if before < .8 else "B" if before < .95 else "C"})
    return result
