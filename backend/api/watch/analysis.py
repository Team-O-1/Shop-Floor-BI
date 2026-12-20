from statistics import mean
from uuid import uuid4

from backend.analytics.audit.review import review
from backend.analytics.calculations import percent
from backend.analytics.studies import effect_change
from backend.llm.contracts import AgentInput, ToolCall, TraceEvent
from backend.runtime import Session
from backend.tools.ports import StoredResultTable

from ..query.publication import make_charts
from ..query.responses import query_response
from ..reports.layouts import ordered, pdf, slides
from ..reports.renderers import describe, document, spreadsheet
from ..schemas import Publication, QueryResponse
from .models import CHART_KEYS, Packet, Template


def collect(dataset, case, name, args):
    worker = Session(token=uuid4().hex, dataset=case)
    context = worker.context()
    try:
        call = ToolCall(name=name, arguments=args)
        result = dataset.gateway.execute(call, context)
        response = query_response(dataset, result, context, worker, "demo", call)
        if response.status not in {"ok", "partial"} or not response.table_ids:
            raise ValueError(f"{name} returned {response.status}")
        tables = [dataset.store.get_result(rid, context=context) for rid in response.table_ids]
        return Packet(response=response, tables=tables)
    finally:
        dataset.store.delete_session(context)


def investigate(dataset, case, scope, check_signals):
    packet = collect(dataset, case, "investigate_shift", scope)
    ledger = packet.get("reconcile_losses")
    if not ledger:
        raise ValueError("Missing balance")
    if not check_signals:
        packet.response.notes += ("Минутные сигналы для этой смены не предусмотрены в демоархиве.",)
        return packet
    try:
        signals = collect(dataset, case, "analyze_production", {"analysis": "telemetry", **scope})
    except ValueError:
        packet.response.notes += ("Нет пригодной записи сигналов. Проверьте выгрузку телеметрии.",)
        packet.response.status = "partial"
    else:
        packet.tables.extend(signals.tables)
        for key in ("table_ids", "facts", "source_ids", "trace", "notes"):
            setattr(packet.response, key, getattr(packet.response, key) + getattr(signals.response, key))
        if signals.response.status != "ok":
            packet.response.status = "partial"
        packet.response.notes += (signals.response.text.removeprefix("- "),)
    return packet


def model_review(dataset, case, engine, scope, alerts, has_signals, check_priority):
    worker = Session(token=uuid4().hex, dataset=case, scope_ids=(scope["machine_code"],))
    context = worker.context()
    options = [ToolCall(name="investigate_shift", arguments=scope)]
    if has_signals:
        options.append(ToolCall(name="analyze_production", arguments={"analysis": "telemetry", **scope}))
    try:
        result = dataset.llm.agent.run(AgentInput(
            question="Расследуй отклонения закрытой смены. Выбери проверку, которая поможет установить причину.",
            dialogue_context=f"Срез смены {scope}. Сработали сигналы: {', '.join(alerts)}. "
                             f"Доступные проверки и параметры: {options}. Используй данные одного среза.",
            context=context,
        ), allowed_tools=frozenset(call.name for call in options), complete_with=tuple(options),
            check_priority=check_priority)
        if result.answer_source is None or not result.facts:
            return None
        response = query_response(dataset, result, context, worker, engine)
        if not response.table_ids:
            return None
        tables = [dataset.store.get_result(rid, context=context) for rid in response.table_ids]
        return Packet(response=response, tables=tables)
    finally:
        dataset.store.delete_session(context)


def shift_info(packet, template: Template):
    ledger, hours = packet.get("reconcile_losses"), packet.get("get_shift_hours")
    s, first = ledger.metadata["summary"], hours.rows[0]
    complete = not s["missing"] and s["gap_qty"] is not None
    gap = percent(s["gap_qty"], s["planned_qty"]) if complete else None
    defects, stopped = s.get("defect_rate_pct"), s.get("journal_min")
    alerts = []
    if not complete:
        alerts.append("Нет данных за " + ", ".join(s["missing"]))
    elif gap is None:
        alerts.append("Нет ненулевого плана")
    elif gap > template.gap_pct:
        alerts.append(f"Недовыпуск {gap:g}%")
    if defects is not None and defects > template.defects_pct:
        alerts.append(f"Брак {defects:g}%")
    if stopped is not None and stopped > template.stop_min:
        alerts.append(f"Простой {stopped:g} мин")
    if any(row["capacity_conflict"] for row in ledger.rows):
        alerts.append("Выпуск противоречит журналу")
    partial = packet.response.status == "partial"
    if partial and complete:
        alerts.append("Проверка неполная")
    signals = packet.get("analyze_production")
    issues = []
    if signals:
        issues = [f"{r['started_at'][11:16]}–{r['ended_at'][11:16]} · {r['state']}"
                  for r in signals.rows if r["state"] not in {
                      "Штатная работа", "Переналадка по плану", "Ожидание по плану",
                  }]
        if issues and not alerts:
            alerts.append("Отклонения в телеметрии")
    profile = [[r["product_code"], r["operating_mode"]] for r in hours.rows]
    return dict(intervals=issues[:8], profile=profile, period=ledger.period, shift=first["shift_type"],
                machine=first["machine_code"],
                day=first["start_time"][:10], end=first["end_time"], product=first["product_code"],
                mode=first["operating_mode"], hours=len(hours.rows), received=hours.metadata["hours_received"],
                good=s["actual_qty"], plan=s["planned_qty"], gap=gap, defects=defects, stopped=stopped,
                alerts=alerts, state="partial" if partial else "alert" if alerts else "ok",
                summary=s["verdict"], next_step=s["next_step"])


def render(packet, title, formats, template=None, *, eager=True, letterhead=None):
    checks, failures = review(packet.tables)
    if failures:
        raise ValueError("Ошибка проверки формул в отчёте")
    charts = make_charts(packet.tables)
    if template:
        key = CHART_KEYS[template.metric]
        charts.sort(key=lambda c: key not in c.keys)
        info = shift_info(packet, template)
        alert = ", ".join(info["alerts"]) or "Пороговые значения не превышены"
        note = (f"{alert}. Пороги для проверки смены — недовыпуск выше {template.gap_pct:g}%, "
                f"брак выше {template.defects_pct:g}%, простой дольше {template.stop_min} мин.")
        packet.response.notes = (note, *packet.response.notes)
        packet.response.text = f"{title}. {info['period']}. {note}\n" + packet.response.text
    packet.response.publication = Publication(id="report_" + uuid4().hex, title=title, charts=charts,
                                              formats=list(formats), expanded=True, checks=checks)
    if not eager:
        return {}
    persisted = [ext for ext in formats if ext in ("xlsx", "docx")]
    return export_packet(packet, persisted, template.layout if template else "daily", letterhead)


def export_packet(packet, formats, layout="daily", letterhead=None):
    charts = packet.response.publication.charts
    view = charts[0] if charts else None
    files = {}
    if "xlsx" in formats:
        files["xlsx"] = spreadsheet(packet.response, packet.tables, view)
    if "docx" in formats:
        files["docx"] = document(packet.response, packet.tables, view, layout, letterhead)
    for ext, builder in (("pdf", pdf), ("pptx", slides)):
        if ext in formats:
            scope, finding, method, _ = describe(packet.response, packet.tables, view)
            files[ext] = builder(packet.response, packet.tables, scope, finding, method,
                                 ordered(packet.response, view, layout), layout)
    return files


def personal_review(case, name, before, after):
    def rate(row):
        if row["received"] == row["hours"] and row["good"] is not None and row["hours"]:
            return row["good"] / row["hours"]

    rates = [rate(row) for row in before]
    base = mean(rates) if len(rates) == 3 and None not in rates else None
    values = []
    for row in after:
        current = rate(row)
        effect = round(current - base, 2) if None not in (base, current) else None
        values.append(dict(shift_date=row["day"], repaired_rate=current, base_a=base, effect_rate=effect))
    state, summary = effect_change([r["effect_rate"] for r in values])
    if len(after) == 3 and state != "partial":
        summary = f"Изменение среднего темпа за три смены {mean(r['effect_rate'] for r in values):+g} шт/ч."
    period = f"{after[0]['machine']} · {after[0]['period']} — {after[-1]['period']}"
    method = ("Сравнение с тремя сменами до меры по станку, типу смены, изделию, режиму и длительности. "
              "Темп = годные / часы, изменение = темп смены − средний темп базы. "
              "Нет контрольного станка. Причинность не установлена.")
    inputs = [{k: row[k] for k in ("period", "machine", "product", "mode", "good", "received", "hours", "id")}
              for row in [*before, *after]]
    source, result = "study_source_" + uuid4().hex, "analyze_production_" + uuid4().hex
    tables = [
        StoredResultTable(result_id=result, source_tool="analyze_production", period=period,
                          metadata={"analysis": "followup", "method": method, "source_result_ids": [source]},
                          rows=tuple(values), columns=tuple(values[0])),
        StoredResultTable(result_id=source, source_tool="shift_archive", period="Смены до и после меры",
                          rows=tuple(inputs), columns=tuple(inputs[0])),
    ]
    trace = tuple(TraceEvent(tool=t.source_tool, arguments={"decision": name}, result_id=t.result_id,
                             status="incomplete" if state == "partial" else "ok") for t in reversed(tables))
    response = QueryResponse(status="partial" if state == "partial" else "ok", text=f"{name}. {period}. {summary}",
                             trace=trace, table_ids=(result, source), notes=(), facts=(), source_ids=(source,),
                             engine="demo", dataset=case)
    return Packet(response=response, tables=tables), state, summary
