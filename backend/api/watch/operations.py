from collections import defaultdict
from statistics import mean
from uuid import uuid4

from backend.demo_data import ASSUMPTIONS
from backend.llm.contracts import Fact, TraceEvent
from backend.tools.base import ToolDependencyError
from backend.tools.ports import StoredResultTable
from ..schemas import QueryResponse
from .models import Packet


def source_table(name, period, rows):
    return StoredResultTable(result_id="study_source_" + uuid4().hex, source_tool=name,
                             period=period, rows=tuple(rows), columns=tuple(rows[0]))


def report(case, analysis, title, period, rows, text, method, sources, note="", scope=None):
    ref = "analyze_production_" + uuid4().hex
    source_ids = tuple(t.result_id for t in sources)
    result = StoredResultTable(
        result_id=ref, source_tool="analyze_production", period=period, rows=tuple(rows), columns=tuple(rows[0]),
        metadata={"analysis": analysis, "title": title, "method": method, "source_result_ids": source_ids,
                  "scope": scope or {}},
    )
    trace = [TraceEvent(tool=t.source_tool, status="ok", result_id=t.result_id,
                        arguments={"period": t.period}) for t in sources]
    trace.append(TraceEvent(tool="analyze_production", status="incomplete" if note else "ok",
                            result_id=ref, arguments={"analysis": analysis, "period": period}))
    fact = Fact(fact_id=ref + ":summary", label=title, value=text, source_ids=source_ids)
    response = QueryResponse(status="partial" if note else "ok", text=f"{title} · {period}\n{text}",
                             engine="demo", dataset=case, facts=(fact,), trace=tuple(trace),
                             table_ids=(ref, *source_ids), source_ids=source_ids, notes=(note,) if note else ())
    return Packet(response=response, tables=[result, *sources])


def briefing(case, day, packets):
    margin = ASSUMPTIONS["margin_per_unit"]
    machine = packets[0].get("get_shift_hours").rows[0]["machine_code"]
    period = f"{machine} · {day} · закрытые смены · МСК"
    ledgers = [p.get("reconcile_losses") for p in packets]
    hours = [dict(r, period=t.period) for t in ledgers for r in t.rows]
    known = [r for r in hours if r["gap_qty"] is not None]
    good = sum(r["actual_qty"] for r in known)
    plan = sum(r["planned_qty"] for r in known)
    complete = len(hours) == len(known)
    totals = (f"Смен — {len(ledgers)}, покрытие {len(known)}/{len(hours)} ч. "
              f"За учтённые часы выпуск {good} из {plan} шт.")
    notes = []
    if not complete:
        missing = ", ".join(r["starts_at"][11:16] for r in hours if r["gap_qty"] is None)
        notes.append(f"Сначала восстановите факт за часы с началом {missing} МСК. Итог дня неизвестен.")
    if any(p.response.status == "partial" for p in packets) and complete:
        notes.append("Есть неполные проверки смен. Сверьте источники перед принятием решения.")
    categories = [
        ("residual_qty", "Остаток", "Сверить команды пуска и подачу"),
        ("stop_qty", "Простой", "Проверить журнал остановок"),
        ("quality_qty", "Брак", "Сверить причины брака с ОТК"),
    ]
    rows = []
    for key, label, action in categories:
        available = known and all(r[key] is not None for r in known)
        qty = round(sum(r[key] for r in known), 2) if available else None
        peak = max(known, key=lambda r: r[key]) if qty else None
        window = f"{peak['starts_at'][11:16]}–{peak['ends_at'][11:16]}" if peak else ""
        rows.append(dict(category=label, loss_qty=qty, exposure=round(qty * margin, 2) if available else None,
                         peak_window=window, next_step=action if peak else "", margin_per_unit=margin))
    rows.sort(key=lambda r: r["exposure"] if r["exposure"] is not None else -1, reverse=True)
    if known:
        gap = plan - good
        totals += (f" Дефицит {gap} шт., оценка по марже {gap * margin:g} ₽." if gap > 0 else
                   f" План за учтённые часы выполнен, превышение {abs(gap)} шт.")
    else:
        totals = f"Нет факта за все {len(hours)} ч. Восстановите показания счётчика."
    agenda = [f"{r['category']} · {r['exposure']:g} ₽. {r['next_step']} за {r['peak_window']}."
              for r in rows if r["exposure"]]
    if known and rows[-1]["exposure"] is None:
        notes.append("Проверьте журнал простоев. Разбивка потерь неполная.")
    method = (f"Условная маржа {margin:g} ₽/шт. при наличии спроса. Оценка = дефицит × маржа. "
              "В каждом часе выделяем брак в пределах дефицита, затем простой по темпу плана и остаток. "
              "В общем дефиците учтён перевыпуск, в ранжировании только потери. Показан пиковый час каждой статьи.")
    text = "\n".join([totals, f"Допущение — {margin:g} ₽/шт. при наличии спроса.", *agenda])
    focus = max(packets, key=lambda p: sum(max(0, r["gap_qty"] or 0) for r in p.get("reconcile_losses").rows))
    shift = focus.get("get_shift_hours").rows[0]
    scope = dict(machine_code=shift["machine_code"], shift_date=day, shift_type=shift["shift_type"])
    return report(case, "briefing", "Планёрка", period, rows, text, method,
                  [source_table("shift_ledger", period, hours)], " ".join(notes), scope)


def symptom(packet):
    ledger = packet.get("reconcile_losses")
    rows = [r for r in ledger.rows if (r["gap_qty"] or 0) > 0]
    if any(r["defect_reason"] == "калибровка" and r["quality_qty"] for r in rows):
        return "Калибровка"
    journal = packet.get("get_downtime_events")
    supply = {e["event_id"] for e in journal.rows if "подач" in str(e.get("reason")).lower()} if journal else set()
    if any(r["actual_qty"] == 0 and supply.intersection(r["event_ids"] or []) for r in rows):
        return "Подача"
    return None


def prior_decisions(archive, owner, problem, first, hours):
    for rule in archive.rules(owner):
        config = rule["config"]
        if rule["kind"] != "decision" or rule["since"] >= first["start_time"]:
            continue
        profile = [[first["product_code"], first["operating_mode"]]] * hours
        if (config["machine"] != first["machine_code"] or config["shift"] != first["shift_type"]
                or config.get("profile") != profile):
            continue
        prior = archive.get("", config["after"])
        if not prior or symptom(prior) != problem:
            continue
        for review in archive.summaries(owner, "review", rule["id"]):
            if review["end"] > first["start_time"]:
                continue
            packet = archive.get(owner, review["id"])
            history = packet.get("shift_archive").rows
            if len(history) == review["horizon"] + 3:
                for i, row in enumerate(history):
                    yield dict(case_id=rule["id"][:8], action_description=config["name"], symptom=problem,
                               applied_at=rule["since"], shift_date=row["period"][:10], hours=row["hours"],
                               good_qty=row["good"] if row["received"] == row["hours"] else None,
                               position=i - 3 if i < 3 else i - 2, machine_code=row["machine"],
                               product_code=row["product"], operating_mode=row["mode"])
            break


def compare_action(samples):
    first = samples[0]
    rates = {r["position"]: r["good_qty"] / r["hours"] for r in samples if r["good_qty"] is not None and r["hours"]}
    base = mean(rates[i] for i in (-3, -2, -1)) if {-3, -2, -1} <= rates.keys() else None

    def change(n):
        if base is not None and all(i in rates for i in range(1, n + 1)):
            return round(mean(rates[i] for i in range(n - 2, n + 1)) - base, 2)

    early, late = change(3), change(10)
    if late is None:
        outcome = "Недостаточно данных"
    elif early > 0 and all(rates[i] > base for i in (8, 9, 10)):
        outcome = "Улучшение сохранилось"
    elif early > 0 and late <= 0:
        outcome = "Улучшение исчезло"
    else:
        outcome = "Нет устойчивого улучшения"
    return dict(case_id=first["case_id"], action_description=first["action_description"], outcome=outcome,
                early_gain=early, late_gain=late, base_a=base, applied_at=first["applied_at"])


def similar(case, db, archive, owner, scope, packet):
    ledger = packet.get("reconcile_losses")
    hours = packet.get("get_shift_hours")
    first = hours.rows[0]
    period = f"{scope['machine_code']} · {ledger.period} · МСК"
    sources = [source_table("shift_ledger", period, ledger.rows)]
    journal = packet.get("get_downtime_events")
    if journal and journal.rows:
        sources.append(source_table("incident_log", period, journal.rows))
    profile = {(r["product_code"], r["operating_mode"]) for r in hours.rows}
    problem = symptom(packet) if len(profile) == 1 else None
    notes = []
    if ledger.metadata["summary"]["missing"]:
        notes.append("Часть выпуска отсутствует. До выбора меры восстановите пропущенные часы.")
    elif packet.response.status == "partial":
        notes.append("Проверка выбранной смены неполная. Сверьте журнал и выпуск перед выбором меры.")
    matches = []
    if problem:
        try:
            records = db.execute_query("""
                SELECT h.case_id,h.action_description,h.symptom,h.applied_at,h.shift_date,h.hours,h.good_qty,
                       h.position,m.machine_code,h.product_code,h.operating_mode
                FROM demo_action_history h JOIN machines m USING(machine_id)
                WHERE m.machine_code=:machine AND h.symptom=:symptom AND h.product_code=:product
                    AND h.operating_mode=:mode AND h.shift_type=:kind AND h.hours=:hours
                    AND h.applied_at<:day AND h.shift_date<:day
                ORDER BY h.applied_at DESC,h.case_id,h.position
            """, dict(machine=first["machine_code"], symptom=problem, product=first["product_code"],
                      mode=first["operating_mode"], kind=first["shift_type"], hours=len(hours.rows),
                      day=first["start_time"][:10]), allowed_tables=("machines", "demo_action_history"), limit=260)
            matches.extend(records.rows)
            if records.truncated:
                notes.append("История ограничена последними 260 наблюдениями.")
        except ToolDependencyError:
            notes.append("История мер недоступна. Сохранены наблюдения текущей смены.")
        matches.extend(prior_decisions(archive, owner, problem, first, len(hours.rows)))
    groups = defaultdict(list)
    for row in matches:
        groups[row["case_id"]].append(row)
    rows = [compare_action(group) for group in groups.values()]
    rows.sort(key=lambda r: (r["outcome"] == "Улучшение сохранилось", r["late_gain"] is not None,
                             r["late_gain"] or 0), reverse=True)
    if matches:
        sources.append(source_table("action_history", "Сопоставимые смены до и после мер", matches))
    descriptions = {
        "Калибровка": "В окне дефицита отмечен брак из-за калибровки.",
        "Подача": "Нулевой выпуск совпал с остановкой подачи.",
    }
    text = descriptions.get(problem, "Нет совпадения с признаками известных проблем.")
    if not rows:
        notes.append("Подходящих случаев с измерениями не найдено.")
        rows = [dict(case_id="Текущая смена", outcome="Нет сопоставимых мер")]
        text += " " + ledger.metadata["summary"]["next_step"]
    else:
        text += f" Похожих случаев — {len(rows)}."
        for row in rows[:5]:
            gains = [f"{row[k]:+g} шт/ч" if row[k] is not None else "нет данных"
                     for k in ("early_gain", "late_gain")]
            text += (f"\n{row['case_id']} · {row['action_description']}. {row['outcome']}. "
                     f"Смены 1–3 и 8–10 относительно базы — {gains[0]} и {gains[1]}.")
        text += "\nПеред повторением меры проверьте " + (
            "протокол ОТК и калибровку." if problem == "Калибровка" else "журнал подачи и команды запуска.")
    method = ("Совпадают станок, тип и длительность смены, изделие, режим и признак потери. "
              "Годные за час сравниваются со средним трёх смен до меры. Для устойчивого улучшения нужны "
              "рост за первые три и превышение базы в каждой из смен 8–10. Причинность не установлена.")
    return report(case, "similar", "Похожие случаи", period, rows, text, method, sources, " ".join(notes), scope)
