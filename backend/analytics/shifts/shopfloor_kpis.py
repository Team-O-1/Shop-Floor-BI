from collections import defaultdict
from datetime import date, timedelta
from uuid import uuid4

from backend.analytics.calculations import percent
from .equipment_time import SCHEDULE_TABLES, add_shift_downtime, intervals_by_shift, schedule_query
from backend.analytics.shifts.time_windows import covered_seconds, local
from backend.demo_data import DEMO_DATE
from backend.llm.contracts import Fact, ToolCall
from backend.tools._query_helpers import require_tables, resolve_authorized_scope
from backend.tools.base import BaseTool, ScopeRequest, ToolDependencyError, ToolError
from backend.tools.ports import StoredResultTable

TITLES = {
    "utilization": "Загрузка станков",
    "quality_rank": "Рейтинг станков по доле брака",
    "weekly": "Сравнение двух полных недель",
    "active_orders": "Активные заказы",
    "shift_summary": "План, выпуск, брак и простои по сменам",
}
QUALITY_METHOD = "Доля брака = 100 × сумма брака / (сумма годных + сумма брака)."
DOWNTIME_METHOD = (
    "Простои по журналу обрезаны по границам смены. Пересечения по одному станку учтены один раз. "
    "Для линии суммируются машино-минуты. План берётся из расписания. "
    "Отклонение = 100 × (годные − план) / план. "
    + QUALITY_METHOD
    + " Заказы показаны по статусу «Активен» на выбранных сменах."
)
STATE_METHOD = (
    "Загрузка = 100 × минуты в состоянии «В работе» / плановые минуты смены. "
    "Переналадка, остановка и ожидание входят в знаменатель. "
    "При пробелах или наложениях состояний загрузка не рассчитывается."
)
DATE_SCHEMA = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}
SCOPE_FIELDS = ("machine_code", "line_code", "workshop_name", "shift_type")
MAX_ROWS = 200
ONE_DAY = timedelta(days=1)


def report_dates(args):
    try:
        anchor = date.fromisoformat(args.get("anchor_date", str(DEMO_DATE)))
        monday = anchor - timedelta(days=anchor.weekday())
        last_monday = monday - timedelta(days=7)
        if args["analysis"] == "weekly":
            return monday - timedelta(days=14), monday, last_monday
        default_start = monday - timedelta(days=14) if args["analysis"] == "quality_rank" else anchor
        start = date.fromisoformat(args.get("from_date", str(default_start)))
        default_end = monday if args["analysis"] == "quality_rank" and "from_date" not in args else start + ONE_DAY
        end = date.fromisoformat(args.get("to_date", str(default_end - ONE_DAY))) + ONE_DAY
    except (ValueError, OverflowError):
        raise ToolError("Укажите допустимую дату в формате ГГГГ-ММ-ДД.", status="no_data") from None
    if not ONE_DAY <= end - start <= timedelta(days=14):
        raise ToolError("Выберите период от одного до 14 календарных дней.", status="no_data")
    return start, end, None


def date_caption(start, end):
    return str(start) if end - start == ONE_DAY else f"{start} — {end - ONE_DAY}"


def coverage_note(count):
    return (f"Не хватает часовых записей для {count} смен станков. "
            "Проверьте план и факт по исходным сменам.") if count else ""


def volume(rows):
    return {key: sum(row[key] for row in rows) for key in ("planned_qty", "actual_qty", "defect_qty")}


def rate(totals):
    return percent(totals["defect_qty"], totals["actual_qty"] + totals["defect_qty"])


def rate_change(previous, current):
    a = previous["actual_qty"] + previous["defect_qty"] if previous else 0
    b = current["actual_qty"] + current["defect_qty"] if current else 0
    if not a or not b:
        return None
    return round(100 * (current["defect_qty"] / b - previous["defect_qty"] / a), 2)


def render_pct(value):
    return "нет оценки" if value is None else f"{value:g}%"


class ShopfloorKPIs(BaseTool):
    name = "shopfloor_metrics"
    kind = "query"
    description = (
        "Загрузка станков с покрытием сигналов (utilization), топ станков по доле брака (quality_rank), "
        "сравнение двух полных календарных недель (weekly), только активные заказы (active_orders), "
        "единая таблица по сменам и линиям с простоями (shift_summary). "
        "Фильтры станка, линии и типа смены. from_date и to_date включительно до 14 дней; "
        "для weekly anchor_date задаёт дату, неделя которой считается текущей и исключается."
    )

    def __init__(self, db, store, gateway, *, max_result_chars):
        super().__init__(max_result_chars=max_result_chars)
        self.db, self.store, self.gateway = db, store, gateway

    def parameters_schema(self, context):
        return {"type": "object", "additionalProperties": False, "required": ["analysis"], "properties": {
            "analysis": {"type": "string", "enum": list(TITLES)},
            "anchor_date": DATE_SCHEMA, "from_date": DATE_SCHEMA, "to_date": DATE_SCHEMA,
            **{key: {"type": "string", "minLength": 1, "maxLength": 128} for key in SCOPE_FIELDS[:-1]},
            "shift_type": {"type": "string", "enum": ["day", "night"]},
            "top": {"type": "integer", "minimum": 1, "maximum": 10},
            "last_n_shifts": {"type": "integer", "minimum": 1, "maximum": 20},
        }}

    def _run(self, args, context):
        mode = args["analysis"]
        filters = {key: args[key] for key in SCOPE_FIELDS if key in args}
        scope = ScopeRequest(**filters)
        resolved = resolve_authorized_scope(context, scope, db=self.db)
        snapshot = self.db.get_schema_snapshot()
        require_tables(snapshot, SCHEDULE_TABLES)
        start, end, split = report_dates(args)
        period = date_caption(start, end)
        if mode == "shift_summary" and args.get("last_n_shifts"):
            start = end - timedelta(days=14)
        schedule, params = schedule_query(resolved, scope, snapshot.tables, start=str(start), end=str(end))
        params["date_from"] = str(start)
        schedule = f"SELECT * FROM ({schedule}) x WHERE x.start_time>=:date_from"
        title = TITLES[mode]
        traces = []
        notes = []
        if mode == "utilization":
            rows, summary, note, source = self.utilization(schedule, params)
            method = STATE_METHOD
            if source:
                traces.append(self.save_source("demo_machine_states", period, source, args, context))
            if note:
                notes.append(note)
        elif mode == "active_orders":
            rows, summary = self.active_orders(schedule, params)
            method = "Показаны заказы со статусом «Активен», привязанные к сменам выбранного периода."
        else:
            schedule_rows = self.read(schedule, params, SCHEDULE_TABLES, limit=MAX_ROWS)
            if args.get("last_n_shifts") and mode == "shift_summary":
                shifts = sorted({(r["start_time"], r["shift_name"]) for r in schedule_rows}, reverse=True)
                selected = {name for _, name in shifts[:args["last_n_shifts"]]}
                schedule_rows = [r for r in schedule_rows if r["shift_name"] in selected]
                if 0 < len(shifts) < args["last_n_shifts"]:
                    notes.append(f"В архиве доступны {len(shifts)} из {args['last_n_shifts']} запрошенных смен.")
                if shifts:
                    first = date.fromisoformat(shifts[min(len(shifts), args["last_n_shifts"]) - 1][0][:10])
                    last = date.fromisoformat(shifts[0][0][:10])
                    period = f"Последние {len(selected)} смен · {date_caption(first, last + ONE_DAY)}"
            per_machine, missing, trace = self.production(schedule_rows, filters, context)
            traces.append(trace)
            if missing:
                notes.append(coverage_note(len(missing)))
            if mode == "weekly":
                prev, last = date_caption(start, split), date_caption(split, end)
                rows, summary, incomplete = self.weekly(schedule_rows, per_machine, missing, split, prev, last)
                if incomplete:
                    notes.append("Сопоставление требует полных календарных недель по одному набору станков и смен.")
                method = ("Сравниваем две завершённые недели с понедельника по воскресенье. "
                          "Доли пересчитываются по суммарному выпуску и браку. "
                          "Разница долей — в процентных пунктах. Неделя даты отсчёта исключена.")
            elif mode == "quality_rank":
                rows, summary, excluded = self.quality_rank(per_machine, missing, args.get("top", 3))
                if excluded:
                    notes.append("Из рейтинга исключены станки с неполным фактом или нулевым выпуском с браком.")
                method = QUALITY_METHOD + " Сортировка по точной доле по убыванию."
            else:
                rows = self.shift_summary(schedule_rows, per_machine)
                rows, note, events = add_shift_downtime(
                    self.db, snapshot.tables, resolved, scope, rows, ["shift", "line"],
                )
                if events:
                    traces.append(self.save_source("downtime_events", period, events, args, context))
                if note:
                    notes.append(note)
                try:
                    orders, _ = self.active_orders(schedule, params)
                except ToolDependencyError:
                    orders = None
                    notes.append("Статусы заказов недоступны для сводки.")
                rows = self.with_orders(rows, orders)
                summary = "В сводке по сменам и линиям есть выпуск, брак, простои и активные заказы."
                if missing:
                    summary += " Выпуск и брак приведены за часы с данными."
                method = DOWNTIME_METHOD
        if not rows:
            raise ToolError("Нет данных для этого показателя в выбранном периоде и области.", status="no_data")
        if scope.shift_type:
            period += " · " + ("ночные смены" if scope.shift_type == "night" else "дневные смены")
        if scope.machine_code or scope.line_code or scope.workshop_name:
            period += " · " + (scope.machine_code or scope.line_code or scope.workshop_name)
        period += " · МСК"
        status = "incomplete" if notes else "ok"
        rid = self.make_result_id(args, context, status=status)
        refs = [trace["result_id"] for trace in traces]
        self.store.save_result(StoredResultTable(
            result_id=rid, source_tool=self.name, period=period, columns=tuple(rows[0]), rows=tuple(rows),
            metadata={"analysis": mode, "title": title, "method": method,
                      "source_result_ids": refs, "trace": traces, "notes": notes},
        ), context=context)
        fact = Fact(fact_id=self.make_fact_id(rid, "finding"), label=title, value=f"{period}. {summary}",
                    source_ids=(rid, *refs))
        return self.build_result(args, context, status=status, period=period, facts=[fact], notes=notes)

    def read(self, sql, params, tables, *, limit):
        result = self.db.execute_query(sql, params, allowed_tables=tables, limit=limit)
        if result.truncated:
            raise ToolDependencyError("Слишком много записей. Сузьте период или выберите линию.")
        return result.rows

    def save_source(self, name, period, rows, args, context):
        rid = "study_source_" + uuid4().hex
        self.store.save_result(StoredResultTable(
            result_id=rid, source_tool=name, period=period, columns=tuple(rows[0]), rows=rows,
        ), context=context)
        return dict(tool=name, arguments=args, status="ok", result_id=rid)

    def utilization(self, schedule, params):
        require_tables(self.db.get_schema_snapshot(), ("demo_machine_states",))
        source = self.read(f"""
            WITH scheduled AS ({schedule})
            SELECT x.*, t.started_at,t.ended_at,t.state FROM scheduled x
            LEFT JOIN demo_machine_states t ON t.machine_id=x.machine_id AND t.shift_id=x.shift_id
            ORDER BY x.start_time,x.machine_code,t.started_at
        """, params, (*SCHEDULE_TABLES, "demo_machine_states"), limit=1000)
        by_machine = defaultdict(list)
        states = ("running", "setup", "stopped", "idle")
        for group in intervals_by_shift(source):
            shift = group[0]
            start, end = local(shift["start_time"]), local(shift["end_time"])
            spans = [(r["state"], max(start, local(r["started_at"])), min(end, local(r["ended_at"])))
                     for r in group if r["state"] in states]
            valid = [(state, left, right) for state, left, right in spans if left < right]
            covered = covered_seconds(start, end, [(left, right) for _, left, right in valid])
            minutes = {s: sum((right - left).total_seconds() for state, left, right in valid if state == s)
                       for s in states}
            duration = (end - start).total_seconds()
            complete = covered == duration == sum(minutes.values()) and duration > 0
            by_machine[(shift["machine_code"], shift["line_code"])].append((duration, covered, complete, minutes))
        rows = []
        for (machine, line), values in sorted(by_machine.items()):
            available = sum(v[0] for v in values)
            complete = all(v[2] for v in values)
            minutes = {s + "_min": round(sum(v[3][s] for v in values) / 60, 2) if complete else None
                       for s in states}
            running = sum(v[3]["running"] for v in values)
            rows.append(dict(machine_code=machine, line_code=line, utilization_pct=percent(running, available)
                             if complete else None, scheduled_min=round(available / 60, 2), **minutes,
                             state_coverage_pct=percent(sum(v[1] for v in values), available)))
        note = ("Для части станков есть пробелы или наложения состояний. "
                "Проверьте интервалы в таблице состояний.") if any(r["utilization_pct"] is None for r in rows) else ""
        summary = "Загрузка за выбранные смены — " + ", ".join(
            f"{r['machine_code']} {render_pct(r['utilization_pct'])}" for r in rows) + "."
        fields = ("shift_name", "machine_code", "line_code", "started_at", "ended_at", "state")
        evidence = tuple({key: r[key] for key in fields} for r in source if r["state"] is not None)
        return rows, summary, note, evidence

    def active_orders(self, schedule, params):
        require_tables(self.db.get_schema_snapshot(), ("demo_commitments",))
        rows = self.read(f"""
            WITH scheduled AS ({schedule})
            SELECT c.order_code,x.shift_name,x.line_code,x.machine_code,c.product_code,c.due_at,
                   c.ordered_qty,c.status AS order_status
            FROM scheduled x JOIN demo_commitments c ON c.machine_id=x.machine_id AND c.shift_id=x.shift_id
            WHERE c.status='active' ORDER BY c.due_at,c.order_code
        """, params, (*SCHEDULE_TABLES, "demo_commitments"), limit=MAX_ROWS)
        return rows, f"Активных заказов {len(rows)}, общий объём {sum(r['ordered_qty'] for r in rows)} шт."

    def production(self, schedule, filters, context):
        shifts = list(dict.fromkeys(r["shift_name"] for r in schedule))
        if not shifts:
            raise ToolError("В выбранном периоде нет запланированных смен.", status="no_data")
        args = dict(filters, shift_names=shifts, group_by=["shift", "line", "machine"], limit=MAX_ROWS,
                    include_downtime=False)
        result = self.gateway.execute(ToolCall(name="get_production_metrics", arguments=args), context)
        if result.status == "no_data":
            raise ToolError("По запланированным сменам нет данных выпуска.", status="no_data")
        table = self.store.get_result(result.result_id, context=context)
        if not table or table.metadata.get("truncated"):
            raise ToolDependencyError("Данные выпуска недоступны. Сузьте выборку и повторите запрос.")
        rows = {(r["shift_name"], r["machine_code"]): r for r in table.rows}
        expected = {(r["shift_name"], r["machine_code"]) for r in schedule}
        missing = {key for key in expected if key not in rows or
                   rows[key]["record_count"] != rows[key]["hours_expected"]}
        trace = dict(tool="get_production_metrics", arguments=filters, status=result.status, result_id=result.result_id)
        return rows, missing, trace

    def quality_rank(self, production, missing, top):
        by_machine = defaultdict(list)
        for (_, machine), row in production.items():
            by_machine[machine].append(row)
        excluded = {code for _, code in missing}
        ranked = []
        for code, rows in by_machine.items():
            totals = volume(rows)
            count = totals["actual_qty"] + totals["defect_qty"]
            if not count:
                excluded.add(code)
            if code not in excluded:
                ranked.append((totals["defect_qty"] / count, code, rows[0]["line_code"], totals, len(rows)))
        ranked.sort(key=lambda r: (-r[0], r[1]))
        rows = [dict(rank=i, machine_code=code, line_code=line, actual_qty=v["actual_qty"],
                     defect_qty=v["defect_qty"], inspected_qty=v["actual_qty"] + v["defect_qty"],
                     defect_rate_pct=rate(v), shift_count=n)
                for i, (_, code, line, v, n) in enumerate(ranked[:top], 1)]
        summary = "По доле брака лидируют " + ", ".join(
            f"{r['machine_code']} ({render_pct(r['defect_rate_pct'])})" for r in rows) + "."
        if len(rows) < top:
            summary += f" Для рейтинга доступны {len(rows)} из {top} запрошенных позиций."
        return rows, summary, excluded

    def weekly(self, schedule, production, missing, split, prev, last):
        grouped = defaultdict(list)
        for r in schedule:
            grouped[(r["machine_code"], r["line_code"])].append(r)
        rows = []
        incomplete = False
        for (code, line), shifts in sorted(grouped.items()):
            slices = [[r for r in shifts if (r["shift_name"][:10] < str(split)) == previous]
                      for previous in (True, False)]
            kinds = {r["shift_type"] for r in shifts}
            totals = []
            for group in slices:
                complete = len({(r["shift_name"][:10], r["shift_type"]) for r in group}) == 7 * len(kinds)
                keys = [(r["shift_name"], code) for r in group]
                ok = bool(group) and complete and not missing.intersection(keys)
                totals.append(volume([production[key] for key in keys]) if ok else None)
            incomplete |= None in totals
            a, b = totals
            before, after = [rate(v) if v else None for v in totals]
            good_a, good_b = [v["actual_qty"] if v else None for v in totals]
            rows.append(dict(machine_code=code, line_code=line, previous_good=good_a, current_good=good_b,
                             good_delta=good_b - good_a if a and b else None,
                             previous_defect_pct=before, current_defect_pct=after,
                             defect_delta_pp=rate_change(a, b), previous_week=prev, current_week=last))
        if incomplete:
            summary = "Для общего итога нужны полные недели. По станкам показаны доступные недельные показатели."
        else:
            before, after = (sum(r[key] for r in rows) for key in ("previous_good", "current_good"))
            summary = f"Годный выпуск вырос с {before} до {after} шт." if after > before else (
                f"Годный выпуск изменился с {before} до {after} шт.")
            summary += f" Разница {after - before:+d} шт."
        return rows, f"{prev} и {last}. {summary}", incomplete

    def shift_summary(self, schedule, production):
        groups = defaultdict(list)
        for r in schedule:
            groups[(r["shift_name"], r["line_code"])].append(r)
        rows = []
        for (shift, line), scheduled in sorted(groups.items(), reverse=True):
            actual = [production[(shift, r["machine_code"])] for r in scheduled
                      if (shift, r["machine_code"]) in production]
            shift_hours = sum((local(r["end_time"]) - local(r["start_time"])).total_seconds()
                              for r in scheduled) / 3600
            totals = volume(actual) if actual else dict(actual_qty=None, defect_qty=None)
            totals["planned_qty"] = sum(r["scheduled_qty"] for r in scheduled)
            count = sum(r["record_count"] for r in actual)
            complete = len(actual) == len(scheduled) and all(r["record_count"] == r["hours_expected"] for r in actual)
            rows.append(dict(shift_name=shift, shift_type=scheduled[0]["shift_type"], line_code=line, **totals,
                             plan_deviation_pct=percent(totals["actual_qty"] - totals["planned_qty"],
                                                        totals["planned_qty"]) if complete else None,
                             defect_rate_pct=rate(totals) if complete else None,
                             hours_expected=shift_hours, record_count=count))
        return rows

    def with_orders(self, rows, orders):
        counts = defaultdict(list)
        for r in orders or ():
            counts[(r["shift_name"], r["line_code"])].append(r["ordered_qty"])
        return [dict(r, active_order_count=len(counts[(r["shift_name"], r["line_code"])]), active_order_qty=sum(
            counts[(r["shift_name"], r["line_code"])])) if orders is not None else
            dict(r, active_order_count=None, active_order_qty=None) for r in rows]
