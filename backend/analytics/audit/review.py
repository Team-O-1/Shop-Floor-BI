from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from math import floor, isclose, sqrt
from statistics import median

from ..calculations import percent
from .period import groups


def recurring(hours, ledger):
    rows = []
    for h, row in zip(hours, ledger, strict=True):
        if row["gap_qty"] is None or row["capacity_conflict"] or not h["planned_qty"]:
            continue
        rows.append(dict(h, hour=h["starts_at"][11:16], gap_qty=max(0, row["gap_qty"]),
                         stopped_min=row["stopped_min"]))
    result = []
    for key, batch in groups(rows, "machine_code", "shift_type", "product_code", "operating_mode",
                             "planned_qty", "hour").items():
        if len(batch) < 5:
            continue
        losses = [r for r in batch if r["gap_qty"] >= r["planned_qty"]*.1]
        if len(losses) < max(3, len(batch)*.4):
            continue
        example = max(losses, key=lambda x: x["gap_qty"])
        stopped = sum((h["stopped_min"] or 0) > 0 for h in losses)
        result.append(dict(machine_code=key[0], shift_type=key[1], product_code=key[2],
                           operating_mode=key[3], planned_qty=key[4], hour=key[5], shift_count=len(batch),
                           repeats=len(losses), loss_qty=sum(h["gap_qty"] for h in losses),
                           median_gap=median(h["gap_qty"] for h in losses), stop_matches=stopped,
                           shift_name=example["shift_name"], production_id=example["production_id"],
                           next_step=("Сверить плановое обслуживание и почасовой план" if stopped else
                                      "Сравнить циклы и доступность материала в этот час")))
    return sorted(result, key=lambda r: -r["loss_qty"])


def review(tables):
    counts, errors = Counter(), []
    for table in tables:
        for i, row in enumerate(table.rows):
            def check(label, actual, expected):
                if actual is None and expected is None:
                    return
                if type(actual) in (float, int) and expected is not None and isclose(
                    actual, expected, abs_tol=.021, rel_tol=0
                ):
                    counts[label] += 1
                elif len(errors) < 5:
                    errors.append(f"{label} · {table.source_tool} · строка {i+1}")

            if table.source_tool in {"audit_ledger", "reconcile_losses"} and row.get("stop_qty") is not None:
                balance = row["quality_qty"] + row["stop_qty"] + row["residual_qty"] - row["surplus_qty"]
                check("Баланс", row["gap_qty"], balance)
            if table.source_tool in {"audit", "audit_shifts", "import_summary", "shopfloor_metrics"}:
                good, bad = row.get("actual_qty"), row.get("defect_qty")
                if None not in (good, bad) and row.get("defect_rate_pct") is not None:
                    check("Доля брака", row["defect_rate_pct"], percent(bad, good+bad))
                if good is not None and row.get("gap_qty") is not None:
                    check("План минус факт", row["gap_qty"], row["planned_qty"]-good)
            point_forecast = row.get("scenario") in {"Текущий темп", "Заданный темп"}
            if table.metadata.get("analysis") == "forecast" and point_forecast:
                check("Прогноз", row["projected_qty"], row["known_qty"]+floor(row["pace"]*row["hours_left"]))
            if table.metadata.get("analysis") == "choices" and row.get("activation_cost") is not None:
                check("Затраты", row["total_cost"], row["activation_cost"]+row["penalty"])
            if table.source_tool == "order_allocation":
                check("Очередь заказов", row["ordered_qty"], row["on_time"]+row["late_qty"])
                check("Штраф", row["penalty"], row["late_qty"]*row["penalty_rate"])
            if table.source_tool == "audit" and row["oee_pct"] is not None:
                check("OEE", row["oee_pct"], row["availability_pct"]*row["performance_pct"]*row["quality_pct"]/10000)
    return [f"{label} · {number}" for label, number in counts.items()], errors


def watch_patterns(shifts):
    batches = {}
    for shift in shifts:
        if shift["received"] != shift["hours"] or not shift["plan"]:
            continue
        key = (shift["machine"], shift["shift"], shift["hours"], shift["plan"], str(shift.get("profile")))
        batches.setdefault(key, []).append(shift)
    alerts = []
    for batch in batches.values():
        if len(batch) < 6:
            continue
        latest = batch[0]
        base = median(r["good"] for r in batch[3:13])
        if base and all(r["good"] <= .95*base for r in batch[:3]):
            alerts.append(dict(id=latest["id"], machine=latest["machine"], kind=latest["shift"],
                               product=latest["product"], label="Устойчивое снижение темпа", count=3,
                               period=latest["period"], gap=latest["gap"], latest=latest["end"],
                               next_step=f"Три смены подряд ниже 95% медианы базы {base:g} шт. Проверьте режим."))
        for issue in ("Снижение скорости", "Сбой канала датчика", "Нет подачи", "Нет циклов"):
            repeats = [s for s in batch if any(issue in line for line in s["intervals"])]
            if len(repeats) >= 3 and len(repeats) >= .25*len(batch):
                s = repeats[0]
                alerts.append(dict(id=s["id"], machine=s["machine"], kind=s["shift"], product=s["product"],
                                   label=issue, count=len(repeats), period=s["period"], gap=s["gap"],
                                   latest=s["end"], next_step=f"Из {len(batch)} сопоставимых смен. "
                                   "Проверьте повторяемость интервалов в минутных сигналах."))
    return alerts


def program(ideas, margin, cost, recovery, budget):
    remaining = Decimal(str(budget))
    expense = Decimal(str(cost))
    rows = []
    for idea in ideas:
        gross = Decimal(str(idea["loss_qty"])) * Decimal(str(margin)) * Decimal(str(recovery)) / 100
        benefit = gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        effect = (benefit-expense).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        chosen = effect > 0 and expense <= remaining
        if chosen:
            remaining -= expense
        rows.append(dict(machine_code=idea["machine_code"], shift_name=idea["shift_name"],
                         next_step=idea["next_step"], loss_qty=idea["loss_qty"], recovery_pct=recovery,
                         exposure=float(benefit), investment=cost, profit_delta=float(effect),
                         payback_periods=float(round(expense/benefit, 2)) if benefit else None, selected=chosen,
                         budget_left=float(remaining), outcome="Сверить темп через 3 и 10 сопоставимых смен"))
    return rows


def condition_risk(db, machines, times):
    summaries, evidence = [], []
    for code in machines:
        data = db.execute_query("""
            SELECT m.machine_code,c.assessed_at,c.vibration,c.alarm_count,c.observed_until,c.failed_next_shift
            FROM demo_condition c JOIN machines m USING(machine_id)
            WHERE m.machine_code=:machine AND (c.assessed_at=:now OR c.observed_until<=:now)
            ORDER BY c.assessed_at
        """, {"machine": code, "now": times[code]}, allowed_tables=("demo_condition", "machines"), limit=500)
        if data.truncated or not data.rows or data.rows[-1]["assessed_at"] != times[code]:
            continue

        def elevated(r):
            return r["vibration"] >= 4.5 and r["alarm_count"] >= 2

        current = data.rows[-1]
        similar = [r for r in data.rows[:-1] if r["observed_until"] and r["failed_next_shift"] in (0, 1)
                   and elevated(r) == elevated(current)]
        n = len(similar)
        if n < 30:
            continue
        hits = sum(r["failed_next_shift"] for r in similar)
        rate = hits/n
        z = 1.96
        width = z*sqrt(rate*(1-rate)/n + z*z/(4*n*n))
        mid = rate+z*z/(2*n)
        scale = 1+z*z/n
        summaries.append(dict(machine_code=code, assessed_at=times[code], vibration=current["vibration"],
                              alarm_count=current["alarm_count"], shift_count=n, failure_count=hits,
                              risk_pct=percent(hits, n), lower_pct=percent(max(0, mid-width), scale),
                              upper_pct=percent(min(scale, mid+width), scale),
                              next_step="Сверить вибрацию с журналом осмотров и повторить измерение"))
        evidence.extend([*similar, current])
    return summaries, evidence
