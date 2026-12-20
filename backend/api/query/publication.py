from __future__ import annotations

import re
from datetime import date
from uuid import uuid4

from backend.demo_data import DEMO_DATE
from backend.llm.contracts import ToolCall
from backend.analytics.audit.review import review
from backend.analytics.shifts.production_report import SHIFT_FOLLOWUP
from backend.tools.ports import StoredResultTable

from ..schemas import ChartPoint, ChartView, Publication, QueryResponse
from .intents import order_call

GRAPH = re.compile(r"график|диаграм|визуализ|динамик|нарисуй")
EXCEL = re.compile(r"excel|xlsx|эксел|эксэл|ексел|иксел")
WORD = re.compile(r"word|docx|ворд")
METRIC = re.compile(r"брак|выпуск|план|потер|недовып|просто|отклонен|эффект|выработк|годны")
UNAVAILABLE_SIGNALS = {
    "температур": "температуры", "давлени": "давления", "энергопотреб": "энергопотребления",
    "вибрац": "вибрации", "влажност": "влажности",
}
PRESENTATION_WORDS = re.compile(
    r"(?:(?:нарис|постро|покаж|подготов|сдела|вывед|скача|выгруз|экспортир|сохран|сформир|оформ|"
    r"визуализ|график|диаграм|отчет|файл|таблиц|результат|ответ|данны|предыдущ|формат|эт|его|ее|"
    r"теперь|пожалуйста|давай|брак|штук|дол[яюи]|процент|количеств|план|факт|выпуск|отклонен|"
    r"потер|просто|эффект)\w*|в|а|и|с|по|мне|на|для|из|от|шт)\b"
)
STUDY = {
    "forecast": r"прогноз|до конца смен|к концу смен|успеем.*план|выполним.*план|успеем.*выпуст",
    "telemetry": r"телеметр|поминут|по минутам|датчик|проверь циклы|скорость и подач",
    "economics": r"окуп|безубыт|выгод|порог спроса|чувствительност|границ\w* прибыл|при каком спросе",
    "repair": r"после ремонт|эффект\w* (?:от )?ремонт|ремонт\w* помог|помог\w* ремонт|"
              r"после замен|результат ремонт|\br-\d+\b|провер\w* ремонт",
    "mix": r"сложност\w* заказ|состав\w* (?:продукц|заказ|издел)|одинаков\w+ (?:заказ|набора)|"
           r"с поправкой на (?:заказ|издел)|с учетом (?:заказ|издел)|микс\w* заказ",
}
DRIVERS = {
    "remaining_demand_qty": "спрос",
    "downstream_capacity_qty": "мощност",
    "margin_per_unit": "марж",
    "implementation_cost": "затрат|стоимост",
    "good_units_per_hour": "темп",
}
MONTHS = tuple("января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split())
CHAT_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b|\b(\d{1,2}) ("
                       + "|".join(MONTHS) + r")(?: (\d{4})(?: года)?)?\b")


def normalize_dates(text, demo_year):
    def replace(match):
        if match[1]:
            day, month, year = map(int, match.group(1, 2, 3))
        else:
            day, month, year = int(match[4]), MONTHS.index(match[5]) + 1, int(match[6] or demo_year)
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return f"{year:04d}-{month:02d}-{day:02d}"

    return CHAT_DATE.sub(replace, text)


def formats(text):
    return [name for name, pattern in (("xlsx", EXCEL), ("docx", WORD), ("pdf", re.compile("pdf|пдф")),
                                       ("pptx", re.compile("pptx|powerpoint|презентаци"))) if pattern.search(text)]


def missing_signals(text):
    names = [name for stem, name in UNAVAILABLE_SIGNALS.items() if stem in text]
    if not names:
        return ""
    hint = (" В отдельной учебной симуляции есть замеры вибрации на конец смены. "
            "Спросите «Оцени риск отказа за 2026-12-11».") if "вибрац" in text else ""
    return "В производственном журнале нет измерений " + ", ".join(names) + " по времени и станку." + hint


def study_call(text, session):
    orders = order_call(text, session)
    if orders:
        return orders
    mode = next((name for name, pattern in STUDY.items() if re.search(pattern, text)), None)
    previous_forecast = session.study.get("analysis") == "forecast"
    previous_repair = session.study.get("analysis") == "repair"
    pending = (session.checkpoint.original_question if session.checkpoint else session.pending_question).casefold()
    if not mode and previous_forecast and re.search(r"темп|шт\s*/\s*ч|^а (?:на|в) \d{1,2}:\d\d", text):
        mode = "forecast"
    if not mode and (previous_repair or re.search(r"ремонт|r-17", pending)) and re.search(
        r"(?:3|10|тр[еи]|десят\w*)\s+смен|без фильтра", text
    ):
        mode = "repair"
    if mode == "forecast" and re.search(r"погод|завтра|следующ|за неделю|отгруз|прогноз (?:брака|просто|спроса)", text):
        return "В демо доступен прогноз годного выпуска до конца выбранной смены."
    if not mode and session.study.get("analysis") == "economics" and re.search(
            r"спрос|мощност|марж|затрат|стоимост|темп|верну\w* \d+\s*мин", text):
        mode = "economics"
    if not mode:
        return None
    codes = list(dict.fromkeys("S-" + x for x in re.findall(r"\b[sс][ -]?(\d{3})\b", text)))
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", text)
    times = re.findall(r"\b(\d{1,2}:\d\d)\b", text)
    if mode == "forecast" and re.search(r"\bк \d{1,2}:\d\d", text):
        return "Укажите время среза через «на», например «Прогноз до конца смены на 14:00»."
    if mode == "forecast" and (len(times) > 1 or any(not re.fullmatch(r"(?:[01]?\d|2[0-3]):00", t) for t in times)):
        return "Укажите одно время среза в МСК, например «Прогноз на 14:00»."
    if times and mode != "forecast" and (mode != "telemetry" or len(times) != 2 or not re.search(
            r"\d:\d\d\s*(?:до|по|[-–—])\s*\d{1,2}:\d\d", text)):
        return "Для поминутного анализа задайте интервал внутри смены, например «По минутам с 11:00 до 12:00»."
    if re.search(r"вчера|сегодня|недел|(?:последн\w*|за) (?:\d+|пять) смен|\bлини|\bцех|\d+\.\d+\.\d+", text):
        return "Укажите одну полную смену по дате начала или выберите архив ремонта без фильтра периода."
    args = {"analysis": mode}
    if times and mode == "telemetry":
        args.update(from_time=times[0].zfill(5), to_time=times[1].zfill(5))
    if mode == "repair":
        if re.search(r"\b(?:10|десять|десятую|десяти)\s+смен", text):
            args["horizon"] = 10
        actions = set(re.findall(r"\br-\d+\b", text))
        if len(actions) > 1 or len(codes) > 1 or len(dates) > 1:
            return "Для проверки ремонта укажите одну меру или один станок и дату среза."
        if actions:
            args["action_id"] = next(iter(actions)).upper()
        elif previous_repair and not codes:
            for key in ("action_id", "machine_code", "shift_date"):
                if key in session.study:
                    args[key] = session.study[key]
        if codes:
            args["machine_code"] = codes[0]
        if dates:
            args["shift_date"] = dates[0]
        if (previous_repair and "horizon" in session.study and "horizon" not in args
                and not re.search(r"\b(?:3|три|трех)\s+смен", text)):
            args["horizon"] = session.study["horizon"]
        if ("без фильтра" in text and "horizon" not in args
                and re.search(r"\b(?:10|десять|десяти)\s+смен", pending)):
            args["horizon"] = 10
        if "без фильтра" in text and "action_id" not in args and "r-17" in pending:
            args["action_id"] = "R-17"
    if mode == "mix":
        if dates or set(codes) - {"S-102", "S-103"} or "ночн" in text:
            return "Доступен архив дневных смен S-102 и S-103. Запросите «Эффект ремонта R-17» без фильтра периода."
    elif mode == "repair":
        if args.get("action_id") == "R-17":
            if dates or codes and codes != ["S-102"] or "ночн" in text:
                return "Для исторической проверки R-17 выберите архив дневных смен S-102 без даты среза."
            args.pop("machine_code", None)
            args.pop("shift_date", None)
        elif dates and not codes and "action_id" not in args:
            args["machine_code"] = session.previous.get("machine_code", "S-102")
    else:
        if len(codes) > 1 or len(dates) > 1 or ("ночн" in text and "дневн" in text):
            return "Выберите один станок и одну смену."
        prev = session.previous
        kind = prev.get("shift_type", "day")
        if re.search(r"\bноч", text):
            kind = "night"
        elif re.search(r"дневн|\bдень\b", text):
            kind = "day"
        args.update(machine_code=codes[0] if codes else prev.get("machine_code", "S-102"),
                    shift_date=dates[0] if dates else prev.get("shift_date", str(DEMO_DATE)),
                    shift_type=kind)
    if mode == "forecast":
        if times:
            args["as_of"] = times[0].zfill(5)
        elif previous_forecast and "as_of" in session.study and all(
                session.study.get(k) == v for k, v in args.items()):
            args["as_of"] = session.study["as_of"]
        if re.search(r"[-−]\d+\s*шт|\d+[.,]\d+\s*шт|темп\w*\s*[-−]?\d+[.,]\d", text):
            return "Для сценария задайте целый неотрицательный темп в шт/ч."
        speed = re.search(r"(?:темп\w*\s*(?:до|в|будет|=)?\s*|(?=\d+\s*шт\.?\s*/\s*ч))(-?\d+)", text)
        if speed:
            if len(speed[1]) > 7 or not 0 <= int(speed[1]) <= 1000000:
                return "Укажите неотрицательный темп в годных шт/ч."
            args["good_units_per_hour"] = int(speed[1])
    if mode == "economics":
        if session.study.get("analysis") == mode and all(session.study.get(k) == v for k, v in args.items()):
            args.update(session.study)
        for key, word in DRIVERS.items():
            value = re.search(rf"(?:{word})\w*\s*(?:упадет |вырастет )?(?:в |до |по |равен |на |[=—] *)?"
                              r"(\d+(?:[.,]\d+)?)", text)
            if value:
                if len(value[1]) > 12:
                    return "Уточните величину параметра сценария."
                number = float(value[1].replace(",", "."))
                args[key] = int(number) if number.is_integer() else number
            elif re.search(rf"(?:{word})\w*\s*[-−]\d", text):
                return "Для расчёта задайте неотрицательные параметры сценария."
        minutes = re.search(r"(\d+)\s*мин", text)
        if minutes and len(minutes[1]) > 4:
            return "Укажите время возврата в пределах суток."
        if minutes or "полчаса" in text:
            args["recovery_minutes"] = int(minutes[1]) if minutes else 30
    return ToolCall(name="analyze_production", arguments=args)


def reuse(text, session, dataset, context):
    if not (formats(text) or GRAPH.search(text) or "отчет" in text):
        return None
    format_words = r"(excel|xlsx|эксел|эксэл|ексел|иксел|word|docx|ворд|pdf|пдф|pptx|презентаци|powerpoint)\w*"
    words = re.sub(format_words, "", text)
    if re.search(r"\w", PRESENTATION_WORDS.sub("", words)):
        return None
    saved = dataset.store.get_result(session.last_report, context=context) if session.last_report else None
    if not saved:
        return None
    previous = QueryResponse.model_validate(saved.metadata["response"])
    if METRIC.search(text):
        if not any(k in text and any(k in c.title.lower() for c in previous.publication.charts)
                   for k in ("брак", "план", "выпуск", "отклонен", "потер", "просто", "эффект")):
            return None
    return previous


def make_charts(tables):
    charts = []
    for table in tables:
        rows, cols = table.rows, table.columns
        if not rows or (len(rows) > 60 and table.source_tool != "audit_spc") or table.source_tool == "shift_ledger":
            continue
        order = list(range(len(rows)))
        if "shift_name" in cols:
            order.sort(key=lambda i: (str(rows[i].get("shift_name"))[:10], rows[i].get("shift_type") == "day"))

        def chart(title, unit, metrics, label, *, check_coverage=False, indices=None):
            if not set(metrics) <= set(cols):
                return
            points = []
            for i in order if indices is None else indices:
                row = rows[i]
                gap = (check_coverage and row.get("hours_expected") is not None
                       and row.get("record_count") != row["hours_expected"])
                values = [None if gap else row.get(k) for k in metrics]
                if any(v is not None and type(v) not in (int, float) for v in values):
                    return
                points.append(ChartPoint(label=label(row), values=values, row=i))
            if points:
                charts.append(ChartView(title=title, unit=unit, series=list(metrics.values()), keys=list(metrics),
                                        result_id=table.result_id, points=points))

        def time(row):
            return row["starts_at"][11:16]

        def shift(row):
            keys = ("shift_name", "machine_code", "line_code", "workshop_name", "order_status", "recorded_at")
            return " · ".join(str(row[k]) for k in keys if row.get(k) and (
                k != "workshop_name" or not row.get("machine_code"))) or table.period or "Итого"

        kind = table.metadata.get("analysis")
        if table.source_tool == "audit":
            def code(r):
                return r["machine_code"]

            chart("План и выпуск", "шт.", {"planned_qty": "План", "actual_qty": "Годные"}, code)
            chart("Загрузка и OEE", "%", {"utilization_pct": "Загрузка", "oee_pct": "OEE"}, code)
            chart("Маржа под риском", "₽", {"exposure": "Оценка"}, code)
            chart("Брак по станкам", "%", {"defect_rate_pct": "Брак"}, code)
            chart("Средняя ошибка прогноза", "шт.", {"mae": "MAE"}, code)
        elif table.source_tool == "audit_pareto":
            chart("Парето брака", "шт.", {"defect_qty": "Брак"}, lambda r: r["defect_reason"])
        elif table.source_tool == "schedule_plans":
            chart("Стоимость расписаний", "₽", {"total_cost": "Затраты"}, lambda r: r["scenario"])
        elif table.source_tool == "audit_ideas":
            chart("Резерв относительно лучших смен", "шт.", {"loss_qty": "Резерв"}, shift)
        elif table.source_tool == "audit_risk":
            chart("Учебный риск отказа", "%", {"risk_pct": "Риск"}, lambda r: r["machine_code"])
        elif table.source_tool == "audit_program":
            chart("Эффект мер после затрат", "₽", {"profit_delta": "Потенциал"}, shift)
        elif table.source_tool == "audit_patterns":
            chart("Повторные потери по часам", "шт.", {"loss_qty": "Дефицит"},
                  lambda r: r["machine_code"]+" · "+r["hour"]+" · "+r["shift_type"])
        elif table.source_tool == "audit_spc":
            for machine in sorted({r["machine_code"] for r in rows}):
                chart("Контрольная карта · "+machine, "%", {"lower_pct": "Нижняя", "defect_rate_pct": "Брак",
                                                            "upper_pct": "Верхняя"}, shift,
                      indices=[i for i in order if rows[i]["machine_code"] == machine])
        elif table.source_tool == "import_summary":
            chart("Сводка файлов", "шт.", {"planned_qty": "План", "actual_qty": "Годные"}, shift)
        elif kind == "utilization":
            chart("Загрузка станков", "%", {"utilization_pct": "В работе"}, lambda r: r["machine_code"])
        elif kind == "quality_rank":
            chart("Доля брака по станкам", "%", {"defect_rate_pct": "Доля брака"}, lambda r: r["machine_code"])
        elif kind == "weekly":
            chart("Годный выпуск по неделям", "шт.", {"previous_good": "Предыдущая", "current_good": "Последняя"},
                  lambda r: r["machine_code"])
            chart("Доля брака по неделям", "%",
                  {"previous_defect_pct": "Предыдущая", "current_defect_pct": "Последняя"},
                  lambda r: r["machine_code"])
        elif kind == "active_orders":
            chart("Объём активных заказов", "шт.", {"ordered_qty": "Заказано"}, lambda r: r["order_code"])
        elif kind == "shift_summary":
            chart("План и выпуск по сменам и линиям", "шт.",
                  {"planned_qty": "План", "actual_qty": "Годные"}, shift, check_coverage=True)
            chart("Простои по сменам и линиям", "машино-мин",
                  {"downtime_min": "По журналу"}, shift)
        elif kind == "orders":
            if "late_min" in cols:
                chart("Границы опоздания", "шт.", {"late_min": "Минимум", "late_max": "Максимум"},
                      lambda r: r["order_code"])
            else:
                chart("Готовность заказов", "шт.", {"on_time": "В срок", "late_qty": "С опозданием"},
                      lambda r: r["order_code"] + " · " + r["due_at"][11:16])
        elif kind == "choices":
            chart("Стоимость вариантов", "₽", {"total_cost": "Затраты и штрафы"}, lambda r: r["scenario"])
        elif kind == "deadline":
            chart("Цена ожидания", "₽", {"wait_cost": "Дополнительные затраты"}, lambda r: r["decide_at"])
        elif kind == "forecast":
            chart("Выпуск к концу смены", "шт.", {"projected_qty": "Сценарий", "planned_qty": "План"},
                  lambda r: r["scenario"])
        elif kind == "briefing":
            chart("Приоритеты планёрки", "₽", {"exposure": "Оценка по марже"}, lambda r: r["category"])
        elif kind == "similar":
            chart("Изменение темпа после меры", "шт/ч",
                  {"early_gain": "Смены 1–3", "late_gain": "Смены 8–10"}, lambda r: r["case_id"])
        elif kind == "telemetry":
            chart("Интервалы работы", "мин", {"duration_min": "Длительность"},
                  lambda r: r["started_at"][11:16] + " · " + r["state"])
        elif kind == "economics":
            chart("Прибыль по спросу", "₽", {"profit_delta": "Изменение прибыли"},
                  lambda r: f"{r['remaining_demand_qty']} шт.")
        elif kind == "mix":
            chart("Темп выпуска", "шт/ч", {"actual_rate": "Факт", "standard_rate": "Состав 50/50"},
                  lambda r: r["machine_code"])
        elif kind == "followup":
            chart("Изменение темпа", "шт/ч", {"effect_rate": "К базе из трёх смен"}, lambda r: r["shift_date"])
        elif kind == "repair":
            chart("Эффект ремонта", "шт/ч", {"effect_rate": "С поправкой на контроль"}, lambda r: r["shift_date"])
            pair = table.metadata.get("repair_machines", {})
            labels = {"repaired_rate": pair.get("machine_code", "S-102"),
                      "control_rate": pair.get("control_machine", "S-103")}
            chart("Темп после ремонта", "шт/ч", labels,
                  lambda r: r["shift_date"])
        elif table.source_tool == "compare_periods":
            labels = {"actual_qty": "Годные", "planned_qty": "План", "defect_qty": "Брак",
                      "defect_rate_pct": "Доля брака", "plan_deviation_pct": "Отклонение от плана"}
            for key, name in labels.items():
                indices = [i for i in order if rows[i].get("metric") == key]
                chart("Сравнение · " + name.lower(), "%" if key.endswith("_pct") else "шт.",
                      {"baseline": "Первый срез", "current": "Второй срез"},
                      shift if len(indices) > 1 else lambda r: name, indices=indices)
        elif table.source_tool == "reconcile_losses":
            chart("Потери по часам", "шт.", {"quality_qty": "Брак", "stop_qty": "Простой", "residual_qty": "Остаток"},
                  time)
        elif table.source_tool == "get_downtime_events" and "started_at" in cols:
            chart("Простои", "мин", {"duration_min": "Длительность"}, lambda r: r["started_at"][:16].replace("T", " "))
        elif table.source_tool == "get_shift_hours":
            chart("План и выпуск по часам", "шт.", {"planned_qty": "План", "actual_qty": "Годные"}, time)
            chart("Брак по часам", "шт.", {"defect_qty": "Брак"}, time)
            chart("Доля брака по часам", "%", {"defect_rate_pct": "Доля брака"}, time)
            chart("Отклонение от плана по часам", "%", {"plan_deviation_pct": "Отклонение"}, time)
        elif "defect_reason" in cols:
            chart("Брак по причинам", "шт.", {"defect_qty": "Брак"},
                  lambda r: shift(r) + " · " + str(r.get("defect_reason") or "Без причины"))
        elif table.source_tool in {"get_production_metrics", "query_production_metrics", "calculate_table"}:
            if any(t.source_tool in {"compare_periods", "shopfloor_metrics"} for t in tables):
                continue
            quantities = {k: v for k, v in (("planned_qty", "План"), ("actual_qty", "Годные")) if k in cols}
            if quantities:
                caption = "План и выпуск" if len(quantities) == 2 else "План" if "planned_qty" in cols else "Выпуск"
                chart(caption, "шт.", quantities, shift, check_coverage=True)
            chart("Доля брака", "%", {"defect_rate_pct": "Брак"}, shift, check_coverage=True)
            chart("Брак в штуках", "шт.", {"defect_qty": "Брак"}, shift, check_coverage=True)
            chart("Отклонение от плана", "%", {"plan_deviation_pct": "Отклонение"}, shift, check_coverage=True)
    return charts


def publish(response, question, session, dataset, context):
    if not response.table_ids or response.status not in {"ok", "partial"}:
        session.last_report = ""
        return response
    tables = [dataset.store.get_result(rid, context=context) for rid in response.table_ids]
    if not all(tables):
        return response
    checks, failures = review(tables)
    if failures:
        session.last_report = ""
        return response.model_copy(update={
            "status": "partial", "publication": None, "answer_source": "tool", "facts": (),
            "text": "Расчёт не прошёл арифметическую сверку. Откройте исходные строки для проверки.",
            "notes": (*response.notes, *failures),
        })
    charts = make_charts(tables)
    text = question.casefold().replace("ё", "е")
    previous = response.publication
    if not previous and session.last_report and SHIFT_FOLLOWUP.fullmatch(text):
        last = dataset.store.get_result(session.last_report, context=context)
        if last:
            previous = QueryResponse.model_validate(last.metadata["response"]).publication
    if previous and previous.charts:
        charts.sort(key=lambda c: c.title != previous.charts[0].title)
    if "брак" in text and re.search(r"в шт|количеств|сколько", text):
        text = "брак в штуках " + text
    if "брак" in text and re.search(r"дол[яюи]|процент|%", text):
        text = "доля брака " + text
    for term in ("доля брака", "брак в штуках", "брак", "потер", "отклонен", "просто", "выпуск", "план", "по часам"):
        if term in text:
            charts.sort(key=lambda c: term not in c.title.lower())
            break
    for keyword, name in (("отказ", "audit_risk"), ("полом", "audit_risk"), ("парето", "audit_pareto"),
                          ("spc", "audit_spc"), ("oee", "audit"), ("оее", "audit")):
        if keyword in text:
            focus = {t.result_id for t in tables if t.source_tool == name}
            charts.sort(key=lambda c: (c.result_id not in focus, name == "audit" and "oee_pct" not in c.keys))
            break
    rid = "report_" + uuid4().hex
    title = next((t.metadata["title"] for t in tables if "title" in t.metadata), None)
    ledger = next((t for t in tables if t.source_tool == "reconcile_losses"), None)
    title = title or ("Баланс смены" if ledger else charts[0].title if charts else "Производственный отчёт")
    expanded = GRAPH.search(text) or formats(text) or tables[0].source_tool in {
        "analyze_production", "shopfloor_metrics",
    } or (tables[0].source_tool == "get_production_metrics" and re.search(r"\bгде\b", text))
    view = Publication(id=rid, title=title, charts=charts, formats=formats(text),
                       expanded=bool(expanded or previous and previous.expanded))
    if tables[0].source_tool in {"audit", "schedule_plans", "import_summary"}:
        view.expanded = True
    by_id = {t.result_id: t for t in tables}
    checked = []
    for c in view.charts:
        src = by_id.get(c.result_id)
        if src and all(0 <= p.row < len(src.rows) and len(p.values) == len(c.keys)
                       and all(k in src.columns and (v is None or v == src.rows[p.row].get(k))
                               for k, v in zip(c.keys, p.values)) for p in c.points):
            checked.append(c)
    if len(checked) < len(view.charts):
        response = response.model_copy(update={"status": "partial", "notes": (
            *response.notes, "Несогласованные графики исключены из публикации.")})
    view.charts = checked
    view.checks = [f"Исходных таблиц в сессии — {len(by_id)}"]
    if checks:
        view.checks.append("Проверены формулы — " + ", ".join(checks))
    if checked:
        checked_values = sum(v is not None for chart in checked for point in chart.points for v in point.values)
        view.checks.append(f"Сверено чисел графиков со строками — {checked_values}")
    if response.facts and all(set(f.source_ids).intersection(by_id) for f in response.facts):
        view.checks.append("У всех фактов есть ссылки на доступные таблицы")
    result = response.model_copy(update={"publication": view})
    dataset.store.save_result(StoredResultTable(
        result_id=rid, source_tool="report_snapshot", metadata={"response": result.model_dump(mode="json")},
    ), context=context)
    session.last_report = rid
    return result
