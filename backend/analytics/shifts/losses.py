from __future__ import annotations

from math import floor

from backend.analytics.calculations import Row, percent
from backend.demo_data import DEMO_TIMEZONE
from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.storage import SqliteDatabase, SqliteResultStore
from backend.analytics.shifts.time_windows import covered_seconds, local
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.analytics import load_result_tables
from backend.tools.base import BaseTool, ScopeRequest, ToolDependencyError, ToolValidationError
from backend.tools.ports import StoredResultTable

METHOD = (
    "Для каждого часа берём план минус годные. Из положительного дефицита сначала выделяем брак "
    "(если каждую негодную деталь можно было сделать годной), затем простой по равномерному плановому "
    "темпу (план × секунды остановки / секунды часа), не больше оставшегося дефицита. "
    "Пересечения учитываем один раз. Оценку округляем до сотых за час. "
    "Разница = брак в пределах дефицита + оценка простоя + остаток − перевыпуск. "
    "Пропуски исключены. Это проверка версии при заданных допущениях, причинность не установлена."
)


def reconcile_hour(hour: Row, events: tuple[Row, ...] | None) -> Row:
    start, end = local(hour["starts_at"]), local(hour["ends_at"])
    span = (end - start).total_seconds()
    overlap = None
    ids = []
    if events is not None:
        intervals = []
        for event in events:
            a, b = local(event["started_at"]), local(event["ended_at"])
            if a < end and b > start:
                intervals.append((a, b))
                ids.append(event["event_id"])
        overlap = covered_seconds(start, end, intervals)
    plan, good, defects = hour["planned_qty"], hour["actual_qty"], hour["defect_qty"]
    row = {key: hour[key] for key in ("starts_at", "ends_at", "planned_qty", "actual_qty", "defect_qty")}
    row.update(gap_qty=None, quality_qty=None, stop_qty=None, residual_qty=None, surplus_qty=None,
               stop_only_qty=None,
               stopped_min=None if overlap is None else round(overlap / 60, 2),
               event_ids=ids if events is not None else None, production_id=hour["production_id"],
               defect_reason=hour.get("defect_reason"), capacity_conflict=None)
    if good is None or defects is None:
        return row
    gap = plan - good
    quality = min(max(0, gap), defects)
    row.update(gap_qty=gap, quality_qty=quality, surplus_qty=max(0, -gap))
    if overlap is not None:
        remaining = max(0, gap) - quality
        row["stop_only_qty"] = min(max(0, gap), round(plan * overlap / span, 2))
        stop = min(remaining, row["stop_only_qty"])
        row.update(stop_qty=stop, residual_qty=round(remaining - stop, 2))
        capacity = hour.get("max_capacity_per_hour")
        if capacity is not None:
            row["capacity_conflict"] = good + defects > capacity * (span - overlap) / 3600
    return row


def window(row: Row) -> str:
    return f"{row['starts_at'][11:16]}–{row['ends_at'][11:16]}"


def missing_range(hours: StoredResultTable) -> Row:
    missing = [r for r in hours.rows if r["actual_qty"] is None]
    if not missing:
        return {}
    capacity = hours.rows[0].get("max_capacity_per_hour")
    if not capacity or capacity < 0 or any(r["actual_qty"] is not None and
                                           r["actual_qty"] + r["defect_qty"] > capacity for r in hours.rows):
        return {"bounds": "Для оценки границ нужен проверенный предел часовой производительности."}
    possible = floor(len(missing) * capacity)
    gap = sum(r["planned_qty"] for r in hours.rows) - sum(
        r["actual_qty"] for r in hours.rows if r["actual_qty"] is not None)
    lower = gap - possible
    assumption = (f"Если за пропущенные часы выпущено от 0 до {possible} годных шт. "
                  f"({len(missing)} ч × паспортные {capacity:g} шт/ч), ")
    if lower > 0:
        conclusion = f"план всё равно не выполнен. Дефицит за смену от {lower} до {gap} шт."
    elif gap <= 0:
        conclusion = "план уже выполнен по зарегистрированным строкам."
    else:
        conclusion = f"выполнение плана зависит от пропуска. Для плана нужно ещё {gap} годных шт."
    return {"bounds": assumption + conclusion, "gap_min": lower, "gap_max": gap, "missing_capacity": possible}


def summarize(rows: list[Row], journal: bool) -> Row:
    known = [row for row in rows if row["gap_qty"] is not None]
    missing = [window(row) for row in rows if row["gap_qty"] is None]
    keys = ("planned_qty", "actual_qty", "defect_qty", "gap_qty", "quality_qty", "surplus_qty",
            "stop_qty", "residual_qty", "stopped_min")
    totals = {
        key: round(sum(row[key] for row in known), 2) if known and all(row[key] is not None for row in known) else None
        for key in keys
    }
    totals["shift_gap_qty"] = None if missing else totals["gap_qty"]
    totals["check_window"] = missing[0] if missing else None
    if missing:
        target = ", ".join(missing)
        verdict = "Итог смены неизвестен. Сверены только часы с данными."
        action = f"Восстановите показания счётчика за {target} МСК и повторите расчёт."
    elif not journal:
        verdict = "Вклад простоя неизвестен. Доступны план, выпуск и брак."
        action = "Запросите полный журнал с началом и концом каждой остановки."
    else:
        worst = max(known, key=lambda row: row["residual_qty"])
        peak_quality = max(known, key=lambda row: row["quality_qty"])
        stop_alone = sum(r["stop_only_qty"] for r in known)
        totals["stop_only_qty"] = round(stop_alone, 2)
        if totals["gap_qty"] <= 0:
            verdict = "По итогам смены план выполнен."
        elif not totals["stopped_min"]:
            verdict = "В журнале нет остановок за эту смену. Проверьте полноту журнала."
        elif totals["gap_qty"] > totals["stop_only_qty"]:
            verdict = "По плановому темпу одного простоя недостаточно для объяснения дефицита."
        else:
            verdict = "При плановом темпе простой мог покрыть дефицит. Причина требует проверки."
        if totals["gap_qty"] <= 0 and not worst["residual_qty"]:
            action = "Проверьте, как меняется доля брака по сменам."
        elif worst["residual_qty"] > 0:
            totals["check_window"] = window(worst)
            residual = f"{worst['residual_qty']:g}".replace(".", ",")
            action = (f"Сверьте циклы станка и подачу материала за {window(worst)} МСК. "
                      f"Здесь наибольший остаток — {residual} шт.")
        else:
            action = ("Сверьте начало остановок с поминутным счётчиком циклов." if totals["stopped_min"]
                      else "Сверьте причины брака с записями ОТК.")
        if peak_quality["quality_qty"] and peak_quality["defect_reason"]:
            action += f" Проверьте запись ОТК за {window(peak_quality)} МСК ({peak_quality['defect_reason']})."
        conflicts = [window(row) for row in known if row["capacity_conflict"]]
        if conflicts:
            action += (" Сверьте часы регистрации за " + ", ".join(conflicts) +
                       " МСК. При полной остановке выпуск превысил бы паспортную мощность за оставшееся время.")
    return {**totals, "verdict": verdict, "next_step": action,
            "missing": missing}


class ReconcileLossesTool(BaseTool):
    name = "reconcile_losses"
    kind = "diagnosis"
    description = "Баланс отклонения по часам, проверка версии простоя и сопоставимых смен."
    result_refs_field = "result_ids"

    def __init__(self, database: SqliteDatabase, store: SqliteResultStore, *, max_result_chars: int):
        super().__init__(max_result_chars=max_result_chars)
        self.db, self.store = database, store

    def parameters_schema(self, context):
        return {"type": "object", "additionalProperties": False, "required": ["result_ids"],
                "properties": {"result_ids": {"type": "array", "minItems": 1, "maxItems": 2,
                                              "items": {"type": "string"}}}}

    def _peers(self, hours: StoredResultTable) -> list[Row]:
        first = hours.rows[0]
        if len({(r["product_code"], r["operating_mode"]) for r in hours.rows}) != 1:
            return []
        result = self.db.execute_query("""
            SELECT s.shift_name, m.machine_code, h.product_code, h.operating_mode,
                   s.start_time, s.end_time, COUNT(*) AS hours_received,
                   SUM(h.planned_qty) AS planned_qty, SUM(p.actual_qty) AS actual_qty,
                   SUM(p.defect_qty) AS defect_qty
            FROM demo_hourly_plan h JOIN machines m USING(machine_id) JOIN shifts s USING(shift_id)
            JOIN production_metrics p ON p.machine_id=h.machine_id AND p.shift_id=h.shift_id
                AND p.recorded_at=h.starts_at
            WHERE m.machine_code=:machine AND s.shift_type=:kind AND s.end_time<=:start
                AND h.product_code=:product AND h.operating_mode=:mode
                AND unixepoch(s.end_time)-unixepoch(s.start_time)=:length*3600
                AND unixepoch(h.ends_at)-unixepoch(h.starts_at)=3600
                AND h.starts_at>=s.start_time AND h.ends_at<=s.end_time
                AND (unixepoch(h.starts_at)-unixepoch(s.start_time)) % 3600=0
            GROUP BY s.shift_id
            HAVING COUNT(*)=:length AND SUM(h.planned_qty)=:plan
            ORDER BY s.start_time DESC LIMIT 3
        """, {"machine": first["machine_code"], "kind": first["shift_type"], "start": first["start_time"],
              "length": len(hours.rows), "product": first["product_code"], "mode": first["operating_mode"],
              "plan": sum(r["planned_qty"] for r in hours.rows)},
            allowed_tables=("demo_hourly_plan", "machines", "shifts", "production_metrics"), limit=5)
        return list(result.rows)

    def _run(self, arguments: Row, context: ToolContext) -> ToolResult:
        hours, *others = load_result_tables(self.store, arguments["result_ids"], context=context)
        if hours.source_tool != "get_shift_hours" or not hours.rows:
            raise ToolValidationError("Нужны почасовые записи одной смены.")
        machine = hours.rows[0]["machine_code"]
        resolve_authorized_scope(context, ScopeRequest(machine_code=machine), db=self.db)
        events = others[0] if others else None
        usable = (events is not None and events.source_tool == "get_downtime_events"
                  and events.period == hours.period and events.metadata.get("machine_code") == machine
                  and not events.metadata.get("truncated") and not events.metadata.get("group_by"))
        if usable:
            try:
                usable = all(row["machine_code"] == machine and row["ended_at"]
                             and local(row["ended_at"]) > local(row["started_at"]) for row in events.rows)
            except (KeyError, TypeError, ValueError):
                usable = False
        rows = [reconcile_hour(hour, events.rows if usable else None) for hour in hours.rows]
        summary = {**summarize(rows, usable), **missing_range(hours)}
        if usable:
            summary["journal_min"] = round(sum(row["stopped_min"] for row in rows), 2)
        notes = [] if usable else ["Журнал неполный или недоступен. Остановки и остаток не оценены."]
        try:
            peers = self._peers(hours)
        except ToolDependencyError:
            peers = []
            notes.append("Не удалось прочитать историю смен.")
        baseline = "Нет полных сопоставимых смен для сравнения."
        if peers:
            avg = round(sum(r["actual_qty"] for r in peers) / len(peers), 2)
            baseline = f"Сопоставимых смен — {len(peers)}. Средний годный выпуск — {avg:g} шт."
            if summary["shift_gap_qty"] is not None:
                baseline += f" Разница с базой — {summary['actual_qty'] - avg:+g} шт."
        if summary["actual_qty"] is not None:
            total = summary["defect_qty"] + summary["actual_qty"]
            summary["defect_rate_pct"] = percent(summary["defect_qty"], total)
        status = "incomplete" if notes or summary["missing"] else "ok"
        rid = self.make_result_id(arguments, context, status=status)
        self.store.save_result(StoredResultTable(
            result_id=rid, source_tool=self.name, rows=tuple(rows), columns=tuple(rows[0]), period=hours.period,
            metadata={"source_result_ids": arguments["result_ids"], "timezone": DEMO_TIMEZONE,
                      "summary": summary, "method": METHOD, "peers": peers, "baseline": baseline,
                      "machine_code": machine, "notes": notes},
        ), context=context)
        details = [
            ("scope", "Срез", f"{machine} · {hours.period} · МСК", ""),
            ("verdict", "Проверка версии", summary["verdict"], ""),
            ("gap_qty", "План минус годные за известные часы", summary["gap_qty"], "шт"),
            ("quality_qty", "Из них брак в пределах дефицита", summary["quality_qty"], "шт"),
            ("stop_qty", "Оценка простоя при равномерном плане", summary["stop_qty"], "шт"),
            ("residual_qty", "Не объяснено за известные часы", summary["residual_qty"], "шт"),
            ("surplus_qty", "Перевыпуск за отдельные часы", summary["surplus_qty"], "шт"),
            ("baseline", "База сравнения", baseline, ""),
            ("next_step", "Следующая проверка", summary["next_step"], ""),
        ]
        if "stop_only_qty" in summary:
            details.insert(2, ("stop_only_qty", "Только простой без учёта брака, оценка",
                               summary["stop_only_qty"], "шт"))
        if "bounds" in summary:
            details.insert(2, ("bounds", "Проверка границ", summary["bounds"], ""))
        return self.build_result(arguments, context, period=hours.period, status=status, notes=notes, facts=[
            Fact(fact_id=self.make_fact_id(rid, key), label=label, value=value, unit=unit, source_ids=(rid,))
            for key, label, value, unit in details
        ])
