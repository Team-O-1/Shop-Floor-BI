from datetime import datetime, timedelta
from itertools import combinations
from math import floor

from backend.analytics.orders.forecast import forecast_basis
from backend.analytics.orders.plan import Dispatch, commitments, cost_order, minutes, support
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import ScopeRequest, ToolError


def thresholds(db, context, args):
    code = args["machine_code"]
    resolve_authorized_scope(context, ScopeRequest(machine_code=code), db=db)
    rate = args.get("good_units_per_hour")
    slot, inputs, elapsed, good, missing, pace = forecast_basis(
        db, code, args["shift_date"], args["shift_type"], args.get("as_of"), rate)
    if args.get("order_code"):
        raise ToolError("Для границ решения нужна вся очередь. Сбросьте условия и выберите станок и смену.",
                        status="no_data")
    if len({r["product_code"] for r in inputs}) != 1:
        raise ToolError("Нужна привязка выпуска к изделию.", status="no_data")
    cutoff = datetime.fromisoformat(inputs[elapsed-1]["ends_at"])
    horizon = minutes(cutoff, datetime.fromisoformat(slot["end_time"]))
    if args.get("delay_min", 0) > horizon:
        raise ToolError("Задержка выходит за смену.", status="no_data")
    product = inputs[0]["product_code"]
    orders = commitments(db, slot, product, cutoff)
    resources, records, notes = support(db, context, args, slot, product, cutoff)
    options = [b for i in range(len(resources)+1) for b in combinations(resources, i)]
    if rate is None and missing:
        past = [r["actual_qty"] for r in inputs[:elapsed][-2:]]
        if None in past or len(past) < 2:
            raise ToolError("Для расчёта задайте темп после среза в шт/ч.", status="no_data")
        pace = sum(past)/2
    pace = pace if rate is None else rate
    capacity = floor(slot["max_capacity_per_hour"])
    bound = capacity * max(1, missing)
    if bound > 3000:
        raise ToolError("Слишком широкий диапазон. Уточните выпуск.", status="no_data")
    bands = []
    for value in range(bound+1):
        dispatch = Dispatch(orders, cutoff, horizon, good + (value if missing else 0), pace if missing else value)
        delay = args.get("delay_min", 0)
        choices = [dispatch.simulate(bundle, delay)[0] for bundle in options
                   if all(s.quantity(delay, horizon) for s in bundle)]
        cheapest = min(choices, key=cost_order)
        safe = min(choices, key=lambda x: (x["late_qty"], x["total_cost"]))
        plan = safe["scenario"] if not safe["late_qty"] else "Все сроки недостижимы"
        if bands and (bands[-1]["service_plan"], bands[-1]["scenario"]) == (plan, cheapest["scenario"]):
            bands[-1].update(upper=value, cost_at_upper=cheapest["total_cost"])
        else:
            bands.append(dict(lower=value, upper=value, service_plan=plan, scenario=cheapest["scenario"],
                              service_cost=safe["total_cost"] if not safe["late_qty"] else None,
                              cost_at_lower=cheapest["total_cost"], cost_at_upper=cheapest["total_cost"]))
    unit = "шт. за пропуск" if missing else "шт/ч после среза"
    gaps = ", ".join(r["starts_at"][11:16] for r in inputs if r["state"] == "Пропуск")
    intro = f"{code} · {slot['shift_name']} · {cutoff:%H:%M} МСК. Учтено {good} шт. "
    if missing:
        intro += f"Пропуск с {gaps}. При темпе {pace:g} шт/ч это условный расчёт. "
    if not missing and rate is not None:
        selected = next(b for b in bands if b["lower"] <= rate <= b["upper"])
        intro += (f"При темпе {rate:g} шт/ч для всех сроков — {selected['service_plan']}. "
                  f"Минимум затрат — {selected['scenario']}. ")
    text = [intro + f"Задержка решения {delay} мин. Первый вариант в строке соблюдает все сроки, если это возможно."]
    for b in bands:
        text.append(f"{b['lower']}–{b['upper']} {unit} → {b['service_plan']}. Минимум затрат — {b['scenario']}.")
    if missing:
        without = next((b for b in bands if b["service_plan"] in ("Резерв", "Текущий план")), None)
        if without:
            text.insert(1, f"Проверьте, достигал ли выпуск за пропуск {without['lower']} шт. "
                        "С этого значения можно обойтись без склада при заданных условиях.")
    return "\n".join(text), {
        "thresholds": bands, "demo_commitments": orders, "forecast_inputs": inputs, "demo_support": records,
    }, notes + (["Восстановите выпуск за пропуск до принятия решения."] if missing else [])


def optimize(hours, orders, blocked, downtime, setup, operators, stock, overtime, overtime_cost):
    from ortools.sat.python import cp_model

    if not orders or len(orders) > 24:
        raise ToolError("Выберите смену с 1–24 активными заказами.", status="no_data")
    machines = {}
    for h in hours:
        code = h["machine_code"]
        if code not in machines:
            machines[code] = dict(capacity=int(h["max_capacity_per_hour"]), products=set())
        machines[code]["products"].add(h["product_code"])
    start = datetime.fromisoformat(hours[0]["start_time"])
    end = datetime.fromisoformat(hours[0]["end_time"])
    span = minutes(start, end)
    if any(h["start_time"] != hours[0]["start_time"] or h["end_time"] != hours[0]["end_time"]
           for h in hours) or blocked and blocked not in machines:
        raise ToolError("Нужна одна смена с доступным оборудованием.", status="no_data")
    if downtime > span:
        raise ToolError("Недоступность превышает длительность смены.", status="no_data")
    schedules, summaries = [], []
    for label, transfer, extra in (("Свои заказы", False, 0), ("Перенос", True, 0), ("Сверхурочно", True, overtime)):
        if label == "Сверхурочно" and not extra:
            continue
        model = cp_model.CpModel()
        intervals = {m: [] for m in machines}
        costs, terms, cells, setups = [], [], [], []
        horizon = span + extra
        for index, order in enumerate(orders):
            due = minutes(start, datetime.fromisoformat(order["due_at"]))
            if not 0 < due <= span:
                raise ToolError("Проверьте сроки внутри смены.", status="no_data")
            quantities, delivered = [], []
            for code, machine in machines.items():
                if order["product_code"] not in machine["products"] or not transfer and order["machine_code"] != code:
                    continue
                speed = machine["capacity"]
                if speed <= 0:
                    continue
                active = model.new_bool_var("run")
                qty = model.new_int_var(0, order["ordered_qty"], "quantity")
                model.add(qty >= active)
                model.add(qty <= order["ordered_qty"]*active)
                left = model.new_int_var(downtime if code == blocked else 0, horizon, "start")
                duration = model.new_int_var(0, horizon, "duration")
                model.add_division_equality(duration, 60*qty + speed-1, speed)
                right = model.new_int_var(0, horizon, "end")
                model.add(right == left + duration + setup*active)
                interval = model.new_optional_interval_var(left, duration+setup, right, active, "batch")
                intervals[code].append(interval)
                completed = model.new_int_var(0, order["ordered_qty"], "on_time")
                early = model.new_bool_var("early")
                model.add(right <= due).only_enforce_if(early)
                model.add(right > due).only_enforce_if(early.Not())
                model.add(completed == qty).only_enforce_if(early)
                model.add(completed == 0).only_enforce_if(early.Not())
                ot = model.new_int_var(0, extra, "overtime")
                from_start = model.new_int_var(0, extra, "overtime_before_batch")
                to_end = model.new_int_var(0, extra, "overtime_at_end")
                model.add_max_equality(from_start, [0, left-span])
                model.add_max_equality(to_end, [0, right-span])
                model.add(ot == to_end-from_start)
                costs.append(ot*overtime_cost)
                quantities.append(qty)
                delivered.append(completed)
                setups.append(active)
                cells.append((index, code, left, right, qty, completed))
                terms.append(completed)
            model.add(sum(quantities) <= order["ordered_qty"])
            costs.append((order["ordered_qty"] - sum(delivered))
                         * order["penalty_rate"])
        for group in intervals.values():
            model.add_no_overlap(group)
        all_tasks = sum(intervals.values(), [])
        if all_tasks:
            model.add_cumulative(all_tasks, [1]*len(all_tasks), operators)
        model.add(sum(c[4] for c in cells) <= stock)
        target = sum(r["ordered_qty"] for r in orders)
        unmet = target - sum(c[4] for c in cells)
        upper_penalty = sum(order["ordered_qty"] * order["penalty_rate"] for order in orders)
        upper_overtime_cost = extra * overtime_cost * len(machines)
        unmet_weight = upper_penalty + upper_overtime_cost + 1
        model.minimize((unmet * unmet_weight + sum(costs)) * (len(cells) + 1) + sum(setups))
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 1.5
        solver.parameters.num_search_workers = 1
        status = solver.solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            continue
        value = solver.value
        summaries.append(dict(scenario=label, total_cost=value(sum(costs)), late_qty=target-value(sum(terms)),
                              unfinished=value(unmet), batches=value(sum(setups)),
                              outcome="Оптимум" if status == cp_model.OPTIMAL else "Допустимый план"))
        for index, code, left, right, qty, early in cells:
            if value(qty):
                schedules.append(dict(scenario=label, machine_code=code, order_code=orders[index]["order_code"],
                                      started_at=(start+timedelta(minutes=value(left))).isoformat(),
                                      ended_at=(start+timedelta(minutes=value(right))).isoformat(),
                                      ordered_qty=value(qty), on_time=value(early), due_at=orders[index]["due_at"]))
        current = [job for job in schedules if job["scenario"] == label]
        if not verify_schedule(summaries[-1], current, orders, machines, blocked, downtime, setup, operators,
                               stock, start, end, extra, overtime_cost):
            raise ToolError("Не сошлась проверка расписания. Результат исключён.")
    if not summaries:
        raise ToolError("За отведённое время план не найден.", status="no_data")
    return sorted(summaries, key=lambda r: (r["unfinished"], r["total_cost"], r["batches"])), schedules


def verify_schedule(summary, jobs, orders, machines, blocked, downtime, setup, operators, stock, start, end,
                    extra, overtime_cost):
    by_order = {order["order_code"]: order for order in orders}
    counts = {code: 0 for code in by_order}
    events = []
    last = {}
    finished = 0
    penalty = sum(order["ordered_qty"]*order["penalty_rate"] for order in orders)
    for job in sorted(jobs, key=lambda x: x["started_at"]):
        code = job["machine_code"]
        order = by_order[job["order_code"]]
        left, right = (datetime.fromisoformat(job[k]) for k in ("started_at", "ended_at"))
        qty = job["ordered_qty"]
        counts[job["order_code"]] += qty
        if (left < last.get(code, start) or right > end+timedelta(minutes=extra)
                or code == blocked and minutes(start, left) < downtime
                or order["product_code"] not in machines[code]["products"]
                or (minutes(left, right)-setup)*machines[code]["capacity"] < 60*qty
                or counts[job["order_code"]] > order["ordered_qty"]
                or summary["scenario"] == "Свои заказы" and code != order["machine_code"]):
            return False
        last[code] = right
        early = qty if right <= datetime.fromisoformat(job["due_at"]) else 0
        if early != job["on_time"]:
            return False
        penalty -= early*order["penalty_rate"]
        penalty += max(0, minutes(max(left, end), right))*overtime_cost
        events.extend([(left, 1), (right, -1)])
        finished += early
    staff = 0
    for _, delta in sorted(events):
        staff += delta
        if staff > operators:
            return False
    target = sum(r["ordered_qty"] for r in orders)
    return (sum(counts.values()) <= stock and target-sum(counts.values()) == summary["unfinished"]
            and target-finished == summary["late_qty"] and penalty == summary["total_cost"])
