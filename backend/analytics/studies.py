from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from math import ceil
from statistics import mean
from uuid import uuid4

from backend.analytics.calculations import Row, ShopFloorCalculations
from backend.analytics.orders.forecast import project
from backend.analytics.investigation import SHIFT_PROPERTIES
from backend.analytics.orders.plan import METHOD as ORDER_METHOD, VIEWS as ORDER_VIEWS, plan_orders
from backend.analytics.repair_history import CONTROLS, hourly_repair, repair_actions
from backend.demo_data import DEMO_DATE
from backend.llm.contracts import Fact, ToolCall, ToolContext, ToolResult
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import BaseTool, ScopeRequest, ToolError
from backend.tools.ports import StoredResultTable

SIGNALS = ["machine_id", "recorded_at", "feed_ready", "speed_pct", "plc_cycles", "sensor_cycles"]
RUNS = ["run_id", "machine_id", "shift_date", "shift_type", "product_code", "hours", "good_qty"]
CLOCK = {"type": "string", "pattern": r"^(?:[01]\d|2[0-3]):[0-5]\d$"}


def signal_window(start, stop, left, right):
    if not left and not right:
        return start, stop
    if left and right:
        a = datetime.combine(start.date(), time.fromisoformat(left), tzinfo=start.tzinfo)
        if a < start:
            a += timedelta(days=1)
        b = datetime.combine(a.date(), time.fromisoformat(right), tzinfo=start.tzinfo)
        if b < a:
            b += timedelta(days=1)
        if start <= a < b <= stop:
            return a, b
    raise ToolError("Укажите обе границы интервала внутри выбранной смены по Москве.", status="no_data")


@dataclass
class Study:
    title: str
    period: str
    rows: list[Row]
    text: str
    method: str
    source: str
    inputs: list[Row]
    note: str = ""
    extras: dict[str, list[Row]] = field(default_factory=dict)
    controls: Row = field(default_factory=dict)


def classify(row: Row | None) -> str:
    if not row or row.get("plc_cycles") is None:
        return "Пробел телеметрии"
    if row["plc_cycles"] > 0 and not row["sensor_cycles"]:
        return "Сбой канала датчика"
    if row["plc_cycles"] == 0 and row.get("planned_state") in {"setup", "idle"}:
        return "Переналадка по плану" if row["planned_state"] == "setup" else "Ожидание по плану"
    if row["plc_cycles"] == 0:
        return "Нет подачи" if row["feed_ready"] == 0 else "Нет циклов, причина неизвестна"
    if row["speed_pct"] is None or row["feed_ready"] is None or row["sensor_cycles"] is None:
        return "Пробел телеметрии"
    if row["speed_pct"] < 80 and row["feed_ready"] and row["plc_cycles"] < 2:
        return "Снижение скорости"
    return "Штатная работа"


def intervals(samples, start, stop):
    by_time = {datetime.fromisoformat(r["recorded_at"]): r for r in samples}
    rows = []
    cursor = start
    while cursor < stop:
        signal = by_time.get(cursor)
        state = classify(signal)
        if not rows or rows[-1]["state"] != state:
            rows.append(dict(started_at=cursor.isoformat(), ended_at=None, state=state, duration_min=0,
                             plc_cycles=0 if signal else None, sensor_cycles=0 if signal else None))
        row = rows[-1]
        for key in ("plc_cycles", "sensor_cycles"):
            if not signal or signal[key] is None:
                row[key] = None
            elif row[key] is not None:
                row[key] += signal[key]
        cursor += timedelta(minutes=1)
        row["ended_at"] = cursor.isoformat()
        row["duration_min"] += 1
    return rows


def performance(rows: list[Row], machine: str) -> tuple[float, float]:
    selected = [r for r in rows if r["machine_code"] == machine]
    products = []
    for product in ("А", "Б"):
        runs = [r for r in selected if r["product_code"] == product]
        products.append(sum(r["good_qty"] for r in runs) / sum(r["hours"] for r in runs))
    actual = sum(r["good_qty"] for r in selected) / sum(r["hours"] for r in selected)
    return actual, mean(products)


MIX_METHOD = ("Берём полные парные восьмичасовые смены с обоими изделиями. "
              "Темп изделия = сумма годных / сумма часов. Для одинакового состава берём по 50% времени "
              "на А и Б. Сложность учитывается через код изделия, различия внутри изделия неизвестны. ")


def comparable_pair(runs):
    if not all(r["hours"] and r["hours"] > 0 and r["good_qty"] is not None for r in runs):
        return False
    for code in ("S-102", "S-103"):
        rows = [r for r in runs if r["machine_code"] == code]
        if {r["product_code"] for r in rows} != {"А", "Б"} or sum(r["hours"] for r in rows) != 8:
            return False
    return True


def mix_study(post, period, raw, note=""):
    machines = ("S-102", "S-103")
    rows = []
    for code in machines:
        observed, adjusted = performance(post, code)
        rows.append(dict(machine_code=code, actual_rate=round(observed, 2),
                         standard_rate=round(adjusted, 2), mix_rate=round(observed - adjusted, 2)))
    diffs = [rows[0][key] - rows[1][key] for key in ("actual_rate", "standard_rate", "mix_rate")]
    text = (f"S-102 относительно S-103 по факту {diffs[0]:+g} шт/ч. При одинаковом составе "
            f"{diffs[1]:+g} шт/ч. Вклад различий в составе заказов {diffs[2]:+g} шт/ч.")
    return Study("Сравнение с учётом заказов", period, rows, text, MIX_METHOD, "demo_runs", raw, note)


def day_orders(db, day):
    return db.execute_query("""
        SELECT r.run_id,c.shift_date,m.machine_code,r.product_code,r.hours,r.good_qty FROM demo_run_calendar c
        JOIN machines m ON m.machine_code IN ('S-102','S-103')
        LEFT JOIN demo_runs r ON r.shift_date=c.shift_date AND r.machine_id=m.machine_id AND r.shift_type='day'
        WHERE c.shift_date=:day ORDER BY m.machine_code,r.product_code
    """, {"day": day}, allowed_tables=("demo_run_calendar", "demo_runs", "machines"), limit=64)


def archive_days(db, pivot, horizon, until="9999-12-31"):
    days = []
    for op, direction, limit in (("<", "DESC", 3), (">", "ASC", horizon)):
        result = db.execute_query(
            f"SELECT shift_date FROM demo_run_calendar WHERE shift_date {op} :pivot AND end_time<=:until "
            f"ORDER BY shift_date {direction} LIMIT :n", {"pivot": pivot, "n": limit, "until": until},
            allowed_tables=("demo_run_calendar",), limit=limit)
        if op == "<" and len(result.rows) < 3:
            return []
        days.extend(r["shift_date"] for r in result.rows)
    return sorted(days)


def effect_change(effects):
    if any(v is None for v in effects):
        return "partial", "Недостаточно сопоставимых смен для проверки устойчивости."
    start, end = mean(effects[:3]), mean(effects[-3:])
    prefix = f"Первые три смены {start:+g} шт/ч, последние три {end:+g} шт/ч. "
    if start > 0 and end <= 0:
        return "lost", prefix + "Улучшение исчезло. Проверьте повторное появление проблемы."
    if min(effects[-3:]) > 0:
        return "positive", prefix + "Преимущество наблюдается во всех трёх последних сменах."
    return "review", prefix + "Устойчивого преимущества нет. Проверьте условия работы."


class ProductionStudy(BaseTool):
    name = "analyze_production"
    kind = "diagnosis"
    description = (
        "orders — срыв сроков заказов, choices — варианты со складом и резервом, deadline — цена ожидания "
        "и крайний срок решения. as_of — срез, delay_min — ожидание после среза. "
        "Для пояснения по одному заказу укажи order_code, например Z-402. "
        "forecast — прогноз годных до конца смены на выбранный закрытый час as_of, возможен good_units_per_hour. "
        "telemetry — проверить подачу, скорость и датчик по минутам одной смены. "
        "economics — порог окупаемости возврата простоя. mix — сравнить S-102 и S-103 с поправкой "
        "на состав заказов. repair — проверить устойчивость эффекта замены привода R-17 с контролем. "
        "Для mix можно указать shift_date в архиве дневных заказов. Для repair доступен архив ремонта."
    )

    def __init__(self, db, store, gateway, *, max_result_chars):
        super().__init__(max_result_chars=max_result_chars)
        self.db, self.store, self.gateway = db, store, gateway

    def parameters_schema(self, context):
        return {"type": "object", "additionalProperties": False, "required": ["analysis"], "properties": {
            "analysis": {"type": "string",
                         "enum": ["telemetry", "mix", "repair", "economics", "forecast", *ORDER_VIEWS]},
            "delay_min": {"type": "integer", "minimum": 0, "maximum": 1440},
            "order_code": {"type": "string", "pattern": "^Z-[0-9]{1,12}$"},
            "use_stock": {"type": "boolean"}, "use_reserve": {"type": "boolean"},
            "horizon": {"type": "integer", "enum": [3, 10]},
            "action_id": {"type": "string", "maxLength": 64},
            **SHIFT_PROPERTIES,
            "as_of": CLOCK, "from_time": CLOCK, "to_time": CLOCK,
            "recovery_minutes": {"type": "integer", "minimum": 0, "maximum": 1440},
            "remaining_demand_qty": {"type": "integer", "minimum": 0, "maximum": 1000000},
            "downstream_capacity_qty": {"type": "integer", "minimum": 0, "maximum": 1000000},
            "implementation_cost": {"type": "number", "minimum": 0, "maximum": 1000000000},
            "margin_per_unit": {"type": "number", "minimum": 0, "maximum": 1000000},
            "good_units_per_hour": {"type": "number", "minimum": 0, "maximum": 1000000},
        }}

    def _run(self, arguments: Row, context: ToolContext) -> ToolResult:
        mode = arguments["analysis"]
        machine = arguments.get("machine_code", "S-102").upper()
        live_action = mode == "repair" and (
            arguments.get("action_id") in CONTROLS or "machine_code" in arguments and "action_id" not in arguments
        )
        for code in (() if live_action else ("S-102", "S-103") if mode in {"mix", "repair"} else (machine,)):
            resolve_authorized_scope(context, ScopeRequest(machine_code=code), db=self.db)
        if mode not in ORDER_VIEWS and {"delay_min", "use_stock", "use_reserve", "order_code"}.intersection(arguments):
            raise ToolError("Для выбора ресурсов задайте расчёт по заказам.", status="no_data")
        if mode == "mix" and set(arguments) == {"analysis", "shift_date"}:
            day = arguments["shift_date"]
            orders = day_orders(self.db, day)
            if orders.truncated or not orders.rows:
                raise ToolError("Нет пригодных записей заказов за этот день.", status="no_data")
            runs = list(orders.rows)
            period = f"{day} · дневная смена"
            if comparable_pair(runs):
                study = mix_study(runs, period, runs)
            else:
                message = "Нет полной пары смен с обоими изделиями. Проверьте часы и выпуск по заказам."
                rows = [dict(machine_code=m, actual_rate=None, standard_rate=None, mix_rate=None)
                        for m in ("S-102", "S-103")]
                study = Study("Сравнение с учётом заказов", period, rows, message, MIX_METHOD,
                              "demo_runs", runs, message)
        elif live_action:
            study = self.production_repair(arguments, context)
        elif mode in {"mix", "repair"}:
            if set(arguments) - {"analysis", "action_id", "horizon"} or mode == "mix" and len(arguments) > 1:
                raise ToolError("Для этой проверки нужен архив ремонта R-17 без фильтра смены.", status="no_data")
            study = self.history(mode, arguments.get("action_id", "R-17"), arguments.get("horizon", 3))
        else:
            day = arguments.get("shift_date", str(DEMO_DATE))
            kind = arguments.get("shift_type", "day")
            if mode in ORDER_VIEWS:
                fields = {*SHIFT_PROPERTIES, "analysis", "as_of", "good_units_per_hour",
                          "delay_min", "use_stock", "use_reserve", "order_code"}
                if set(arguments) - fields:
                    raise ToolError("Уточните время среза, темп и доступные ресурсы.", status="no_data")
                plan = plan_orders(self.db, context, dict(arguments, machine_code=machine,
                                                          shift_date=day, shift_type=kind))
                if mode not in plan.tables:
                    mode = "orders"
                rows = plan.tables.pop(mode)
                source = next(iter(plan.tables))
                study = Study(ORDER_VIEWS[mode], plan.period, rows, plan.text, ORDER_METHOD, source,
                              plan.tables.pop(source), plan.note, plan.tables, plan.controls)
            elif mode == "forecast":
                if set(arguments) - {*SHIFT_PROPERTIES, "analysis", "as_of", "good_units_per_hour"}:
                    raise ToolError("Для прогноза задайте срез и темп выпуска.", status="no_data")
                period, rows, text, method, inputs, note = project(
                    self.db, machine, day, kind, arguments.get("as_of"), arguments.get("good_units_per_hour"))
                study = Study("Прогноз до конца смены", period, rows, text, method, "forecast_inputs", inputs, note)
            elif mode == "telemetry":
                study = self.telemetry(machine, day, kind, arguments.get("from_time"), arguments.get("to_time"))
            else:
                if "from_time" in arguments or "to_time" in arguments:
                    raise ToolError("Экономика доступна по журналу полной смены.", status="no_data")
                study = self.economics(machine, day, kind, arguments, context)
        status = "incomplete" if study.note else "ok"
        rid = self.make_result_id(arguments, context, status=status)
        sources = {study.source: study.inputs, **study.extras}
        source_ids = {name: "study_source_" + uuid4().hex for name in sources}
        trace = []
        for name, rows in sources.items():
            source_id = source_ids[name]
            trace.append(dict(tool=name, arguments=arguments, status="ok", result_id=source_id))
            meta = {}
            if name in ORDER_VIEWS:
                meta = dict(analysis=name, method=study.method,
                            source_result_ids=[v for k, v in source_ids.items() if k not in ORDER_VIEWS])
            self.store.save_result(StoredResultTable(
                result_id=source_id, source_tool=name, period=study.period,
                columns=tuple(rows[0]), rows=tuple(rows), metadata=meta,
            ), context=context)
        self.store.save_result(StoredResultTable(
            result_id=rid, source_tool=self.name, period=study.period, columns=tuple(study.rows[0]),
            rows=tuple(study.rows), metadata={
                "analysis": mode, "title": study.title, "method": study.method,
                "source_result_ids": list(source_ids.values()), "trace": trace,
                "notes": [study.note] if study.note else [],
                **({"order_controls" if mode in ORDER_VIEWS else "repair_machines": study.controls}
                   if study.controls else {}),
            },
        ), context=context)
        fact = Fact(fact_id=self.make_fact_id(rid, "finding"), label=study.title,
                    value=f"{study.period}. {study.text}", source_ids=(rid, *source_ids.values()))
        return self.build_result(arguments, context, status=status, period=study.period, facts=[fact],
                                 notes=[study.note] if study.note else [])

    def telemetry(self, machine, day, kind, left, right):
        shift = self.db.execute_query(
            "SELECT shift_id,shift_name,start_time,end_time FROM shifts "
            "WHERE substr(start_time,1,10)=:day AND shift_type=:kind",
            {"day": day, "kind": kind}, allowed_tables=("shifts",), limit=2)
        if len(shift.rows) != 1:
            raise ToolError("Нужны однозначные границы смены.", status="no_data")
        schedule = shift.rows[0]
        start, stop = (datetime.fromisoformat(schedule[k]) for k in ("start_time", "end_time"))
        if not timedelta() < stop - start <= timedelta(days=1):
            raise ToolError("Допустимая длительность смены до суток.", status="no_data")
        start, stop = signal_window(start, stop, left, right)
        period = f"{machine} · {schedule['shift_name']} · {start:%H:%M}–{stop:%H:%M} МСК"
        data = self.db.execute_query("""
            SELECT s.recorded_at,m.machine_code,s.feed_ready,s.speed_pct,s.plc_cycles,s.sensor_cycles,
                   t.state AS planned_state
            FROM demo_signals s JOIN machines m USING(machine_id)
            LEFT JOIN demo_machine_states t ON t.machine_id=s.machine_id AND t.shift_id=:shift
                AND t.state IN ('setup','idle')
                AND s.recorded_at>=t.started_at AND s.recorded_at<t.ended_at
            WHERE m.machine_code=:machine AND s.recorded_at>=:start AND s.recorded_at<:stop ORDER BY s.recorded_at
        """, {"machine": machine, "shift": schedule["shift_id"], "start": start.isoformat(), "stop": stop.isoformat()},
            allowed_tables=("demo_signals", "machines", "demo_machine_states"), limit=1440)
        if not data.rows or data.truncated:
            raise ToolError(f"{period}. Нет пригодной выгрузки минутных сигналов ПЛК и датчика. "
                            "Проверьте журнал сбора данных. Отсутствие записей не доказывает остановку.",
                            status="no_data")
        rows = intervals(data.rows, start, stop)
        normal = {"Штатная работа", "Переналадка по плану", "Ожидание по плану"}
        issues = [r for r in rows if r["state"] not in normal]
        text = " ".join(f"{r['started_at'][11:16]}–{r['ended_at'][11:16]} — {r['state'].lower()}."
                        for r in issues[:8]) or "Отклонений по заданным правилам нет."
        missing = sum(r["duration_min"] for r in rows if r["state"] == "Пробел телеметрии")
        total = sum(r["duration_min"] for r in rows)
        text += f" Проверено {total - missing} из {total} мин."
        if any(r["state"] == "Нет циклов, причина неизвестна" for r in issues):
            text += " При готовности подачи без циклов проверьте команды пуска и блокировки привода."
        note = "Минуты с пробелами исключены из диагностики." if missing else ""
        method = ("Сигналы за минуту. Ноль циклов ПЛК при отсутствии подачи указывает на остановку подачи. "
                  "При наличии подачи скорость ниже 80% и менее 2 циклов указывают на замедление. "
                  "Циклы ПЛК при пустом или нулевом счётчике датчика указывают на сбой канала. "
                  "Циклы не равны годным изделиям. Сверьте сигналы с журналом и результатами ОТК.")
        return Study("Диагностика по минутам", period, rows, text,
                     method, "demo_signals", list(data.rows), note)

    def production_repair(self, args, context):
        horizon = args.get("horizon", 3)
        until = args.get("shift_date", str(DEMO_DATE)) + "T23:59:59"
        actions = repair_actions(self.db, until, args.get("action_id"), args.get("machine_code"))
        action = next((r for r in actions if r["action_id"] in CONTROLS), None)
        if not action:
            raise ToolError("В выбранном срезе нет записи о ремонте с контрольным станком.", status="no_data")
        machine, control = action["machine_code"], CONTROLS[action["action_id"]]
        for code in (machine, control):
            resolve_authorized_scope(context, ScopeRequest(machine_code=code), db=self.db)
        rows, raw, count = hourly_repair(self.db, action, horizon, until)
        if not rows:
            raise ToolError(f"До среза закрыто {count} сопоставимых смен после ремонта. "
                            f"Нужны три смены базы и {horizon} после меры.", status="no_data")
        changes = [r["effect_rate"] for r in rows]
        note = ("Для части сравнения отсутствует почасовой факт. Проверьте записи двух станков."
                if None in changes else "")
        if note:
            finding = "Доступные изменения приведены в таблице."
        elif horizon == 3:
            finding = f"Среднее изменение относительно {control} за три смены {mean(changes):+g} шт/ч."
        else:
            finding = effect_change(changes)[1]
        period = f"{machine} · {rows[0]['shift_date']} — {rows[-1]['shift_date']} · МСК"
        return Study(
            "Проверка эффекта ремонта", period, rows,
            f"{action['action_description']} {action['action_id']}. {finding}",
            "Пары смен с тем же типом, длительностью и профилем изделий и режима на каждом станке. "
            "Из изменения годных в час к трём сменам базы вычтено изменение на контрольном станке. "
            "Сопутствующие изменения могут влиять на оценку.", "repair_hours", raw, note,
            controls={"machine_code": machine, "control_machine": control},
        )

    def history(self, mode, action_id=None, horizon=3):
        actions = self.db.execute_query("""
            SELECT a.action_id,a.applied_at,a.action_description FROM incident_actions a
            JOIN machines m USING(machine_id) WHERE m.machine_code='S-102'
            AND (a.action_id=:action OR (:action IS NULL AND a.action_type='repair'))
            AND a.status='applied' ORDER BY a.applied_at DESC LIMIT 1
        """, {"action": action_id}, allowed_tables=("incident_actions", "machines"))
        if not actions.rows:
            raise ToolError("Нет записи о выполненной мере.", status="no_data")
        action = actions.rows[0]
        pivot = action["applied_at"][:10]
        days = archive_days(self.db, pivot, horizon)
        if len(days) != 3 + horizon:
            raise ToolError("Недостаточно смен в архиве для выбранной проверки.", status="no_data")
        data = self.db.execute_query("""
            SELECT r.run_id,r.shift_date,m.machine_code,r.product_code,r.hours,r.good_qty FROM demo_runs r
            JOIN machines m USING(machine_id) WHERE m.machine_code IN ('S-102','S-103')
            AND r.shift_type='day' AND r.shift_date BETWEEN :start AND :end AND r.shift_date<>:pivot
            ORDER BY r.shift_date,m.machine_code,r.product_code
        """, {"start": days[0] if mode == "repair" else days[3], "end": days[-1], "pivot": str(pivot)},
            allowed_tables=("demo_runs", "machines"), limit=64)
        if not data.rows or data.truncated:
            raise ToolError("Нет пригодной истории заказов вокруг ремонта.", status="no_data")
        raw = [{**r, **action} for r in data.rows if r["shift_date"] in days]
        machines = ("S-102", "S-103")
        usable = {}
        for day in days:
            runs = [r for r in raw if r["shift_date"] == day]
            if comparable_pair(runs):
                usable[day] = runs
        note = ""
        period = f"{days[0] if mode == 'repair' else days[3]} — {days[-1]} · дневные смены"
        method = MIX_METHOD
        if mode == "mix":
            post = [r for d in days[3:] for r in usable.get(d, [])]
            if not post:
                raise ToolError("Нет общих полных смен двух станков.", status="no_data")
            if len(usable) < 3:
                note = f"Вошло {len(usable)} из 3 пар смен. Неполные пары исключены."
            return mix_study(post, period, raw, note)

        before = [r for d in days[:3] for r in usable.get(d, [])]
        if len(before) != 12:
            raise ToolError("Для базы нужны три полные парные смены до ремонта.", status="no_data")
        base_a, base_b = (performance(before, m)[1] for m in machines)
        rows = []
        for day in days[3:]:
            a = b = effect = None
            if day in usable:
                a, b = (performance(usable[day], m)[1] for m in machines)
                effect = round((a - base_a) - (b - base_b), 2)
            rows.append(dict(shift_date=day, repaired_rate=a, control_rate=b, base_a=base_a,
                             base_b=base_b, effect_rate=effect))
        effects = [r["effect_rate"] for r in rows if r["effect_rate"] is not None]
        if len(effects) < horizon:
            note = f"Полных пар после меры — {len(effects)} из {horizon}. Устойчивость не подтверждена."
        text = f"{action['action_description']} {action['action_id']} от {pivot}. "
        if effects:
            text += f"Средняя разница изменений относительно S-103 {mean(effects):+g} шт/ч. "
        if not note and horizon == 10:
            text += effect_change(effects)[1]
        elif not note:
            text += ("Преимущество сохранялось все три смены." if min(effects) > 0 else
                     "Устойчивого преимущества за три смены нет.")
        text += " Одновременные изменения могли повлиять на результат."
        method += ("Для каждого дня из изменения темпа S-102 относительно трёх смен до ремонта вычитаем "
                   "изменение S-103 относительно его базы. День ремонта исключён. "
                   "Сопутствующие изменения не контролируются. Результат не доказывает причинность.")
        return Study("Проверка эффекта ремонта", period, rows, text, method, "demo_runs", raw, note)

    def economics(self, machine, day, kind, args, context):
        label = f"{day} {'День' if kind == 'day' else 'Ночь'}"
        result = self.gateway.execute(ToolCall(name="get_downtime_events", arguments={
            "machine_code": machine, "shift_name": label,
        }), context)
        events = self.store.get_result(result.result_id, context=context)
        if result.status != "ok" or not events or not events.rows:
            raise ToolError("Для оценки нужен журнал завершённых остановок за эту смену.", status="no_data")
        calc = ShopFloorCalculations()
        params = {**args, "delta_downtime_min": args.get("recovery_minutes", 60), "target_machine": machine}
        base = calc.run_what_if_scenario([events], params=params, context=context)
        if not base.rows:
            raise ToolError("Нет завершённого простоя.", status="no_data")
        main = base.rows[0]
        if main["profit_delta"] is None:
            raise ToolError("Нужны темп, мощность, спрос, маржа и стоимость вмешательства.", status="no_data")
        threshold = main["break_even_qty"]
        limit = min(main["potential_qty"], main["downstream_capacity_qty"])
        demand = main["remaining_demand_qty"]
        points = {0, 30, 40, int(limit), int(demand)}
        if threshold is not None and threshold <= 1_000_000:
            points.update([max(0, threshold - 1), threshold])
        rows = []
        for n in sorted(points):
            output = calc.run_what_if_scenario([events], params={**params, "remaining_demand_qty": n}, context=context)
            rows.append({k: output.rows[0][k] for k in (
                "remaining_demand_qty", "shipped_qty", "profit_delta", "limiting_factor")})
        text = f"По условиям сценария при спросе {demand:g} шт. результат {main['profit_delta']:+g} ₽. "
        if threshold is None:
            text += "При нулевой марже дополнительная отгрузка не покрывает положительные затраты."
        elif threshold > limit:
            text += f"Нужно отгрузить {threshold} шт., доступно максимум {limit:g} шт. Рост спроса не поможет."
        else:
            minutes = ceil(60 * threshold / main["good_units_per_hour"]) if threshold else 0
            text += f"Для окупаемости нужны от {threshold} шт. спроса и от {minutes} целых минут работы."
        method = (f"Возвращаем {main['recovered_minutes']:g} мин при {main['good_units_per_hour']:g} шт/ч. "
                  f"Отгрузка ограничена выпуском, мощностью участка {main['downstream_capacity_qty']:g} шт. и спросом. "
                  f"Эффект = отгрузка × {main['margin_per_unit']:g} ₽/шт − {main['implementation_cost']:g} ₽. "
                  "Порог округляется вверх. Материалы и персонал предполагаются доступными.")
        event = max(events.rows, key=lambda row: row["duration_min"])
        inputs = {**main, **{key: event[key] for key in ("event_id", "started_at", "ended_at", "duration_min")}}
        return Study("Граница окупаемости", f"{machine} · {label} · МСК", rows, text, method,
                     "scenario_inputs", [inputs])
