from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations
from math import ceil, floor

from backend.analytics.calculations import Row
from backend.analytics.orders.forecast import forecast_basis
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import ScopeRequest, ToolDependencyError, ToolError, ToolScopeError

VIEWS = {"orders": "Заказы под риском", "choices": "Стоимость вариантов", "deadline": "Цена ожидания"}
METHOD = (
    "Демопрогноз, МСК. К накопленному выпуску прибавляем темп × оставшееся до срока время в часах, "
    "округляя вниз. Темп задан или усреднён по последним двум закрытым часам (одному в начале смены). "
    "Годные изделия распределяются по срокам, затем по номеру заказа. "
    "Предыдущие обязательства сохраняют приоритет и при опоздании. Штраф начисляется один раз за каждую "
    "опоздавшую единицу. Сравниваем сумму штрафов и разовых затрат. Операции независимы, стартуют параллельно. "
    "Склад передаёт партию целиком после доставки, резерв выпускает целые изделия после наладки в пределах "
    "окна и запаса заготовок. Цена ожидания — разница минимальных затрат при задержке и сейчас. "
    "Срок решения определяется по возможности выполнить все заказы. Внешняя перевозка не учитывается."
)


@dataclass
class OrderResult:
    period: str
    tables: dict[str, list[Row]]
    controls: Row
    text: str
    note: str = ""


def minutes(start, end):
    return int((end - start).total_seconds() // 60)


@dataclass(frozen=True)
class Supply:
    name: str
    earliest: int
    until: int
    lead: int
    limit: int
    hourly: int
    cost: int

    def ready(self, delay):
        return max(delay, self.earliest) + self.lead

    def quantity(self, delay, due):
        available = min(due, self.until) - self.ready(delay)
        if available < 0:
            return 0
        if self.name == "Склад":
            return self.limit
        return min(self.limit, available * self.hourly // 60)


def support(db, context, args, slot, product, cutoff):
    notes = []
    try:
        result = db.execute_query("""
            SELECT r.resource,m.machine_code,r.product_code,r.available_at,r.available_until,r.lead_min,
                   r.supply_limit,r.rate_per_hour,m.max_capacity_per_hour,r.activation_cost,r.clearance
            FROM demo_support r JOIN machines m USING(machine_id)
            WHERE r.shift_id=:shift AND r.product_code=:product AND r.base_machine_id=:base
            ORDER BY r.resource DESC
        """, {"shift": slot["shift_id"], "product": product, "base": slot["machine_id"]},
            allowed_tables=("machines", "demo_support"), limit=4)
    except ToolDependencyError:
        return [], [], ["Данные о ресурсах недоступны. Рассчитан только исходный риск."]
    supplies, records = [], []
    if result.truncated:
        return [], [], ["Реестр ресурсов неполный. Рассчитан только исходный риск."]
    for row in result.rows:
        name = row["resource"]
        if name not in ("Склад", "Резерв"):
            continue
        try:
            resolve_authorized_scope(context, ScopeRequest(machine_code=row["machine_code"]), db=db)
        except ToolScopeError:
            notes.append("Сравнение ограничено доступными ресурсами.")
            continue
        enabled = args.get("use_stock" if name == "Склад" else "use_reserve", True)
        try:
            window = [datetime.fromisoformat(row[k]) for k in ("available_at", "available_until")]
            if any(t.second or t.microsecond for t in window):
                raise ValueError
            start, stop = (minutes(cutoff, t) for t in window)
        except (ValueError, TypeError):
            notes.append(f"{name} исключён. Проверьте время доступности с точностью до минуты.")
            continue
        state = row["clearance"] if enabled else "Исключён из сценария"
        if (not row["max_capacity_per_hour"] or row["rate_per_hour"] > row["max_capacity_per_hour"]
                or start >= stop or name == "Резерв" and row["rate_per_hour"] <= 0):
            state = "Проверьте мощность и окно"
            notes.append(f"{name} исключён из-за противоречия в данных.")
        records.append(dict(row, state=state))
        if state == "Доступен":
            supplies.append(Supply(name, start, stop, row["lead_min"], row["supply_limit"],
                                   row["rate_per_hour"], row["activation_cost"]))
    if len(result.rows) != 2:
        notes.append("Реестр ресурсов неполный. Сравнение ограничено подтверждёнными вариантами.")
    return supplies, records, notes


def commitments(db, slot, product, cutoff):
    data = db.execute_query("""
        SELECT c.order_code,m.machine_code,c.product_code,c.due_at,c.ordered_qty,c.penalty_rate
        FROM demo_commitments c JOIN machines m USING(machine_id)
        WHERE c.shift_id=:shift AND c.machine_id=:machine AND c.status='active' ORDER BY c.due_at,c.order_code
    """, {"shift": slot["shift_id"], "machine": slot["machine_id"]},
        allowed_tables=("demo_commitments", "machines"), limit=30)
    if not data.rows or data.truncated:
        raise ToolError("Для выбранного станка и смены нет открытых заказов в пригодном реестре.", status="no_data")
    result = []
    for row in data.rows:
        try:
            due = datetime.fromisoformat(row["due_at"])
        except ValueError:
            raise ToolError("Проверьте сроки готовности заказов.", status="no_data") from None
        if (row["product_code"] != product or due.tzinfo != cutoff.tzinfo
                or not cutoff <= due <= datetime.fromisoformat(slot["end_time"])
                or due.second or due.microsecond):
            raise ToolError("Для расчёта нужны заказы одного изделия со сроками от среза до конца смены.",
                            status="no_data")
        result.append(dict(row, due_min=minutes(cutoff, due)))
    return result


@dataclass
class Dispatch:
    orders: list[Row]
    cutoff: datetime
    horizon: int
    good: int
    pace: float

    def clock(self, delay):
        return (self.cutoff + timedelta(minutes=delay)).strftime("%H:%M")

    def main_qty(self, elapsed):
        return self.good + floor(self.pace * elapsed / 60)

    def simulate(self, resources, delay):
        name = " + ".join(r.name for r in resources) or "Текущий план"
        previous = 0
        rows = []
        stock = next((r for r in resources if r.name == "Склад"), None)
        reserve = next((r for r in resources if r.name == "Резерв"), None)
        stock_qty = stock.quantity(delay, self.horizon) if stock else 0
        end_main = self.main_qty(self.horizon) + stock_qty
        needed = 0
        if reserve:
            total = 0
            for order in self.orders:
                total += order["ordered_qty"]
                due = order["due_min"]
                gap = total - self.main_qty(due) - (stock.quantity(delay, due) if stock else 0)
                needed = max(needed, min(gap, reserve.quantity(delay, due)))
            needed = max(needed, min(total - end_main, reserve.quantity(delay, self.horizon)))
        end_qty = end_main + needed
        for order in self.orders:
            due = order["due_min"]
            main = self.main_qty(due)
            extra = stock.quantity(delay, due) if stock else 0
            if reserve:
                extra += min(needed, reserve.quantity(delay, due))
            ordered = order["ordered_qty"]
            on_time = min(ordered, max(0, main + extra - previous))
            late = ordered - on_time
            rows.append(dict(scenario=name, order_code=order["order_code"], due_at=order["due_at"],
                             ordered_qty=ordered, on_time=on_time, late_qty=late,
                             unfinished=min(ordered, max(0, previous + ordered - end_qty)),
                             penalty=late * order["penalty_rate"], penalty_rate=order["penalty_rate"],
                             main_qty=main, extra_qty=extra, prior_qty=previous))
            previous += ordered
        penalty = sum(row["penalty"] for row in rows)
        cost = sum(r.cost for r in resources)
        plan = dict(scenario=name, total_cost=cost + penalty, activation_cost=cost, penalty=penalty,
                    late_qty=sum(row["late_qty"] for row in rows), unfinished=max(0, previous - end_qty),
                    stock_qty=stock_qty, reserve_qty=needed,
                    stock_at=self.clock(stock.ready(delay)) if stock_qty else None,
                    reserve_at=self.clock(reserve.ready(delay)) if needed else None,
                    reserve_end=self.clock(reserve.ready(delay) + ceil(needed * 60 / reserve.hourly))
                    if needed else None)
        return plan, rows


def cost_order(plan):
    return plan["total_cost"], plan["late_qty"], plan["activation_cost"]


def decision_curve(dispatch, bundles, selected_delay):
    curve = []
    last_safe = None
    for wait in range(dispatch.horizon + 1):
        choices = [dispatch.simulate(bundle, wait)[0] for bundle in bundles]
        best = min(choices, key=cost_order)
        service = min(choices, key=lambda p: (p["late_qty"], p["total_cost"]))
        if service["late_qty"] == 0:
            last_safe = wait
        curve.append(dict(decide_at=dispatch.clock(wait), delay_min=wait, scenario=best["scenario"],
                          total_cost=best["total_cost"], late_qty=best["late_qty"], min_late=service["late_qty"],
                          service_plan=service["scenario"], service_cost=service["total_cost"],
                          wait_cost=best["total_cost"] - (curve[0]["total_cost"] if curve else best["total_cost"])))
    step = max(15, (dispatch.horizon + 29) // 30)
    selected = {0, selected_delay, dispatch.horizon, *range(step, dispatch.horizon, step)}
    if last_safe is not None:
        selected.update((last_safe, last_safe + 1))
    return curve, [row for i, row in enumerate(curve) if i in selected], last_safe


def uncertain(orders, known, missing, capacity, cutoff, horizon, period, inputs, controls):
    rate = controls["rate"]
    low = Dispatch(orders, cutoff, horizon, known, rate or 0).simulate((), 0)[1]
    high = Dispatch(orders, cutoff, horizon, known + missing * floor(capacity),
                    capacity if rate is None else rate).simulate((), 0)[1]
    rows = [dict(order_code=a["order_code"], due_at=a["due_at"], ordered_qty=a["ordered_qty"],
                 late_min=b["late_qty"], late_max=a["late_qty"], penalty_min=b["penalty"], penalty_max=a["penalty"])
            for a, b in zip(low, high)]
    future = f"от 0 до {capacity:g}" if rate is None else f"{rate:g} по условию"
    text = (f"При текущем плане опоздают от {sum(r['late_min'] for r in rows)} до "
            f"{sum(r['late_max'] for r in rows)} шт. За пропущенный час принято от 0 до {capacity:g} шт. "
            f"Темп до конца смены без дополнительных ресурсов — {future} шт/ч.")
    closed = [r for r in inputs if r["state"] != "Будущий час"]
    if rate is None and len(closed) >= 2 and all(r["actual_qty"] is not None for r in closed[-2:]):
        pace = sum(r["actual_qty"] for r in closed[-2:]) / 2
        limits = []
        for extra in (0, missing * floor(capacity)):
            plan, _ = Dispatch(orders, cutoff, horizon, known + extra, pace).simulate((), 0)
            limits.append(plan["late_qty"])
        text += (f" Если после среза сохранить измеренный темп {pace:g} шт/ч, пропуск даёт "
                 f"от {limits[1]} до {limits[0]} опоздавших шт.")
    if controls["order_code"]:
        focus = next(r for r in rows if r["order_code"] == controls["order_code"])
        text = (f"По {focus['order_code']} могут опоздать от {focus['late_min']} до {focus['late_max']} шт. "
                f"По всем заказам за смену. {text}")
    gaps = ", ".join(f"{r['starts_at'][11:16]}–{r['ends_at'][11:16]}" for r in inputs if r["state"] == "Пропуск")
    note = f"Восстановите запись о годном выпуске за {gaps} МСК для сравнения затрат и срока решения."
    return OrderResult(period, {"orders": rows, "demo_commitments": orders, "forecast_inputs": inputs},
                       controls, text, note)


def plan_orders(db, context, args):
    machine, day, kind = (args[key] for key in ("machine_code", "shift_date", "shift_type"))
    rate = args.get("good_units_per_hour")
    slot, inputs, elapsed, good, missing, pace = forecast_basis(db, machine, day, kind, args.get("as_of"), rate)
    cutoff = datetime.fromisoformat(inputs[elapsed - 1]["ends_at"])
    horizon = minutes(cutoff, datetime.fromisoformat(slot["end_time"]))
    delay = args.get("delay_min", 0)
    if delay > horizon:
        raise ToolError(f"До конца смены {horizon} мин. Уменьшите ожидание.", status="no_data")
    product = inputs[0]["product_code"]
    if any(row["product_code"] != product for row in inputs):
        raise ToolError("Для смешанной смены нужна привязка выпуска к каждому заказу.", status="no_data")
    try:
        orders = commitments(db, slot, product, cutoff)
    except ToolDependencyError:
        raise ToolError("Не удалось прочитать реестр заказов. Доступен прогноз выпуска до конца смены.",
                        status="no_data") from None
    order_code = args.get("order_code")
    if order_code and not any(o["order_code"] == order_code for o in orders):
        raise ToolError(f"Заказ {order_code} отсутствует в реестре выбранной смены.", status="no_data")
    period = f"{machine} · {slot['shift_name']} · срез {cutoff:%H:%M} МСК"
    controls = dict(as_of=cutoff.strftime("%H:%M"), shift_date=day, order_code=order_code,
                    machine_code=machine, shift_type=kind, delay_min=delay, max_delay=horizon, rate=rate,
                    use_stock=args.get("use_stock", True), use_reserve=args.get("use_reserve", True))
    if missing:
        return uncertain(orders, good, missing, slot["max_capacity_per_hour"], cutoff, horizon,
                         period, inputs, controls)

    resources, records, notes = support(db, context, args, slot, product, cutoff)
    dispatch = Dispatch(orders, cutoff, horizon, good, pace if rate is None else rate)
    bundles = [group for n in range(len(resources) + 1) for group in combinations(resources, n)]
    plans, allocations = [], []
    for bundle in bundles:
        plan, rows = dispatch.simulate(bundle, delay)
        if any(not r.quantity(delay, horizon) for r in bundle):
            continue
        plans.append(plan)
        allocations.extend(rows)
    base = plans[0]
    risk = [dict(r) for r in allocations[:len(orders)]]
    plans.sort(key=cost_order)
    best = plans[0]
    curve, points, last_safe = decision_curve(dispatch, bundles, delay)
    timeline = curve[delay]
    cost = best["total_cost"]
    base_cost = base["total_cost"]
    names = ", ".join(f"{r['order_code']} ({r['late_qty']} шт.)" for r in risk if r["late_qty"])
    risks = (f"При текущем плане опоздают {base['late_qty']} шт. — {names}. "
             f"К концу смены останется {base['unfinished']} шт. Штраф {base_cost} ₽." if names else
             "При текущем плане все заказы готовы к сроку, штраф 0 ₽.")
    if order_code:
        r = next(r for r in risk if r["order_code"] == order_code)
        risks = (f"{order_code} к {r['due_at'][11:16]}. Ожидается {r['main_qty']} шт., "
                 f"предыдущим заказам требуется {r['prior_qty']} шт. В срок готовы {r['on_time']} "
                 f"из {r['ordered_qty']} шт. Штраф {r['late_qty']} × {r['penalty_rate']} = {r['penalty']} ₽. "
                 f"Всего по смене при текущем плане опоздают {base['late_qty']} шт. на {base_cost} ₽ штрафов.")
    pace_source = "по условию" if rate is not None else "по последним закрытым часам"
    summary = f"Учтено {good} шт., темп {dispatch.pace:g} шт/ч ({pace_source})."
    if not records and notes:
        tables = {"orders": risk, "demo_commitments": orders, "forecast_inputs": inputs}
        return OrderResult(period, tables, controls, f"{risks}\n{summary}", " ".join(notes))
    actions = (f"Решение в {dispatch.clock(delay)}. Минимум затрат — {best['scenario']}, {cost} ₽ "
               f"с учётом штрафов. Экономия {base_cost-cost} ₽. Опоздают {best['late_qty']} шт.")
    if best["stock_qty"]:
        actions += f" Со склада {best['stock_qty']} шт. к {best['stock_at']}."
    if best["reserve_qty"]:
        actions += f" Резерв — {best['reserve_qty']} шт. с {best['reserve_at']} до {best['reserve_end']}."
    if order_code:
        row = next(r for r in allocations if r["scenario"] == best["scenario"] and r["order_code"] == order_code)
        actions += f" Для {order_code} в срок готовы {row['on_time']} из {row['ordered_qty']} шт."
    if not base["late_qty"]:
        boundary = "Дополнительные ресурсы не требуются."
    elif last_safe is None:
        boundary = f"Даже при немедленном решении опоздают минимум {curve[0]['min_late']} шт."
    else:
        limit = curve[last_safe]
        boundary = (f"Чтобы успеть по всем заказам, примите решение до {limit['decide_at']} включительно "
                    f"({limit['service_plan']}, {limit['service_cost']} ₽).")
        if last_safe < horizon:
            boundary += f" В {dispatch.clock(last_safe+1)} опоздают минимум {curve[last_safe+1]['min_late']} шт."
    boundary += f" Цена ожидания {delay} мин — {timeline['wait_cost']} ₽."
    now_plans = []
    if delay:
        boundary += f" При решении в {timeline['decide_at']} опоздают минимум {timeline['min_late']} шт."
        now_plans = sorted((dispatch.simulate(bundle, 0)[0] for bundle in bundles
                            if all(r.quantity(0, horizon) for r in bundle)), key=cost_order)
        costs = ", ".join(f"{p['scenario']} — {p['total_cost']} ₽" for p in now_plans)
        actions = f"Затраты при решении в {dispatch.clock(0)}. {costs}.\n{actions}"
        if on_time := next((p for p in now_plans if not p["late_qty"]), None):
            actions += (f" При решении сейчас самый дешёвый вариант без опозданий — {on_time['scenario']}, "
                        f"{on_time['total_cost']} ₽. Со склада {on_time['stock_qty']} шт., "
                        f"с резерва {on_time['reserve_qty']} шт.")
    parts = {"orders": risks, "choices": actions, "deadline": boundary}
    lines = [parts[args["analysis"]], summary, *(v for k, v in parts.items() if k != args["analysis"])]
    for record in records:
        if record["state"] != "Доступен":
            lines.append(f"{record['resource']} — {record['state'].lower()}.")
    latest = dispatch.clock(last_safe) if last_safe is not None and base["late_qty"] else None
    available = [r["resource"] for r in records if r["clearance"] == "Доступен"
                 and r["state"] in {"Доступен", "Исключён из сценария"}]
    controls.update(baseline=base_cost, best_cost=cost, latest=latest, savings=base_cost - cost,
                    at_risk=base["late_qty"], recommended=best["scenario"], available=available,
                    wait_cost=timeline["wait_cost"], pace=pace, capacity=slot["max_capacity_per_hour"],
                    summaries=parts)
    tables = {"orders": risk, "choices": plans, "deadline": points, "order_allocation": allocations,
              "demo_commitments": orders, "forecast_inputs": inputs}
    if records:
        tables["demo_support"] = records
    if now_plans:
        tables["choices_now"] = now_plans
    return OrderResult(period, tables, controls, "\n".join(lines), " ".join(notes))
