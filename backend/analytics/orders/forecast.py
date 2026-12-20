from datetime import datetime, time, timedelta
from math import ceil, floor

from backend.tools.base import ToolError


def hourly_snapshot(db, machine, day, kind, clock):
    schedule = db.execute_query("""
        SELECT s.shift_id,s.shift_name,s.start_time,s.end_time,m.machine_id,m.max_capacity_per_hour
        FROM shifts s JOIN demo_hourly_plan h USING(shift_id) JOIN machines m USING(machine_id)
        WHERE m.machine_code=:machine AND substr(s.start_time,1,10)=:day AND s.shift_type=:kind
        GROUP BY s.shift_id,m.machine_id
    """, {"machine": machine, "day": day, "kind": kind},
        allowed_tables=("shifts", "demo_hourly_plan", "machines"), limit=2)
    if len(schedule.rows) != 1:
        raise ToolError("Для прогноза нужна одна смена с почасовым планом.", status="no_data")
    slot = schedule.rows[0]
    start, end = (datetime.fromisoformat(slot[k]) for k in ("start_time", "end_time"))
    cutoff = end - timedelta(hours=2)
    if clock:
        cutoff = datetime.combine(start.date(), time.fromisoformat(clock), tzinfo=start.tzinfo)
        if cutoff < start:
            cutoff += timedelta(days=1)
    if not start < cutoff < end or end - start > timedelta(days=1):
        raise ToolError(f"Укажите время внутри смены {start:%H:%M}–{end:%H:%M} МСК.", status="no_data")
    rows = db.execute_query("""
        SELECT h.starts_at,h.ends_at,h.planned_qty,h.product_code,p.id AS production_id,p.actual_qty,
               m.machine_code,m.max_capacity_per_hour
        FROM demo_hourly_plan h JOIN machines m USING(machine_id)
        LEFT JOIN production_metrics p ON h.ends_at<=:cutoff AND p.machine_id=h.machine_id
            AND p.shift_id=h.shift_id AND p.recorded_at=h.starts_at
        WHERE h.machine_id=:machine AND h.shift_id=:shift ORDER BY h.starts_at
    """, {"machine": slot["machine_id"], "shift": slot["shift_id"], "cutoff": cutoff.isoformat()},
        allowed_tables=("demo_hourly_plan", "production_metrics", "machines"), limit=24)
    cursor = start
    inputs = []
    for row in rows.rows:
        cursor += timedelta(hours=1)
        if row["ends_at"] != cursor.isoformat() or row["starts_at"] != (cursor - timedelta(hours=1)).isoformat():
            raise ToolError("Проверьте границы и дубли часов плана.", status="no_data")
        state = "Будущий час" if cursor > cutoff else "Пропуск" if row["actual_qty"] is None else "Получено"
        inputs.append(dict(row, state=state))
    if cursor != end or rows.truncated:
        raise ToolError("План не покрывает всю смену.", status="no_data")
    elapsed = (cutoff - start) // timedelta(hours=1)
    if not elapsed or inputs[elapsed - 1]["ends_at"] != cutoff.isoformat():
        raise ToolError("Нужен срез на границе полного часа. Укажите время в формате ЧЧ:00.", status="no_data")
    return slot, inputs, elapsed


def forecast_basis(db, machine, day, kind, clock, rate):
    slot, inputs, elapsed = hourly_snapshot(db, machine, day, kind, clock)
    capacity = slot["max_capacity_per_hour"]
    if not capacity or capacity <= 0 or any(not 0 <= (r["actual_qty"] or 0) <= capacity for r in inputs):
        raise ToolError("Нужно проверить паспортную мощность и почасовой выпуск.", status="no_data")
    if rate is not None and rate > capacity:
        raise ToolError(f"Темп превышает паспортный предел {capacity:g} шт/ч.", status="no_data")
    past = inputs[:elapsed]
    known = [r["actual_qty"] for r in past if r["actual_qty"] is not None]
    missing = elapsed - len(known)
    recent = known[-2:]
    pace = sum(recent) / len(recent) if not missing else None
    return slot, inputs, elapsed, sum(known), missing, pace


def project(db, machine, day, kind, clock, rate):
    slot, inputs, elapsed, good, missing, pace = forecast_basis(db, machine, day, kind, clock, rate)
    capacity = slot["max_capacity_per_hour"]
    past = inputs[:elapsed]
    left = len(inputs) - elapsed
    plan = sum(r["planned_qty"] for r in inputs)
    upper = good + floor((missing + left) * capacity)
    cutoff = past[-1]["ends_at"][11:16]
    period = f"{machine} · {slot['shift_name']} · срез {cutoff} МСК"
    horizon = slot["end_time"][11:16]
    rows = []
    method = ("Демоповтор. Прогноз = накопленные годные + темп × оставшиеся часы, округление вниз. "
              "Базовый темп — среднее двух последних закрытых часов или одного, если он единственный. "
              "Предел предполагает непрерывную работу без брака при паспортной мощности.")
    note = ""
    if missing:
        times = ", ".join(r["starts_at"][11:16] for r in past if r["actual_qty"] is None)
        note = f"Восстановите выпуск за часы с началом {times} МСК. Точечный прогноз недоступен."
        text = (f"Получено {elapsed - missing} из {elapsed} ч. К {horizon} возможны от {good} до {upper} шт. "
                f"при плане {plan} шт. Для пропущенных и будущих часов приняты 0–{capacity:g} шт/ч.")
        rows.append(dict(scenario="Нижняя граница", pace=0, projected_qty=good))
        if rate is not None:
            low = good + floor(left * rate)
            high = low + floor(missing * capacity)
            text += f" При темпе {rate:g} шт/ч до конца смены диапазон {low}–{high} шт."
            rows.extend([dict(scenario="При заданном темпе, мин.", pace=rate, projected_qty=low),
                         dict(scenario="При заданном темпе, макс.", pace=rate, projected_qty=high)])
    else:
        estimate = good + floor(left * pace)
        needed = ceil(100 * max(0, plan - good) / left) / 100
        text = (f"К {horizon} ожидается {estimate} из {plan} шт. при темпе {pace:g} шт/ч. "
                f"За {elapsed} ч выпущено {good} шт., осталось {left} ч. "
                f"Для плана нужно {needed:g} шт/ч.")
        rows.append(dict(scenario="Текущий темп", pace=pace, projected_qty=estimate))
        if rate is not None:
            value = good + floor(left * rate)
            rows.append(dict(scenario="Заданный темп", pace=rate, projected_qty=value))
            text += f" При {rate:g} шт/ч итог {value} шт. ({value-estimate:+d} шт. к прогнозу)."
            if value < plan:
                text += f" При заданном темпе дефицит {plan-value} шт."
            else:
                text += f" При заданном темпе план выполнен, сверх плана {value-plan} шт."
        if estimate < plan:
            text += f" При текущем темпе дефицит {plan-estimate} шт."
        if estimate < plan <= upper:
            text += f" Для выполнения плана удерживайте минимум {needed:g} годных шт/ч в среднем."
    rows.append(dict(scenario="Предел", pace=capacity, projected_qty=upper))
    if upper < plan:
        text += (f" Даже при {capacity:g} шт/ч потолок {upper} шт. Согласуйте перенос минимум "
                 f"{plan-upper} шт. или проверьте резерв другого станка.")
    for row in rows:
        row.update(planned_qty=plan, gap_qty=plan - row["projected_qty"], known_qty=good, hours_left=left)
    return period, rows, text, method, inputs, note
