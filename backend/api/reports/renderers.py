from __future__ import annotations

from io import BytesIO
import json
import re
from textwrap import wrap

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
import xlsxwriter
from xlsxwriter.utility import xl_rowcol_to_cell

from .layouts import TYPES, image, ordered, origin, role_findings
from .workbook import dashboard
MIME = {
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
NAVY = "#172F50"
BLUE = "#255BD2"
TEAL = "#008579"
STATUS = {"ok": "Расчёт выполнен", "partial": "Неполные данные"}
HEADERS = {
    "investment": "Стоимость меры, ₽", "payback_periods": "Периодов окупаемости", "budget_left": "Остаток бюджета, ₽",
    "recovery_pct": "Возврат, %", "selected": "В бюджете", "question": "Вопрос",
    "risk_pct": "Риск отказа, %", "assessed_at": "Срез, МСК", "vibration": "Вибрация, мм/с",
    "alarm_count": "Сигналов", "observed_until": "Проверено до", "failed_next_shift": "Отказ в смене",
    "hour": "Час, МСК", "median_gap": "Медиана потерь, шт.", "stop_matches": "Совпадений с простоем",
    "oee_pct": "OEE, %", "availability_pct": "Доступность, %", "performance_pct": "Производительность, %",
    "quality_pct": "Качество, %", "failure_count": "Условных отказов", "mtbf_h": "MTBF, ч",
    "mttr_min": "MTTR, мин", "mae": "Ошибка прогноза, шт.", "forecast_count": "Прогнозов",
    "scrap_cost": "Затраты брака, ₽", "setup_cost": "Наладка, ₽", "stop_cost": "Простой, ₽",
    "surplus_qty": "Сверх плана, шт.", "profile": "Изделия и режимы", "repeats": "Повторов",
    "target_qty": "Ориентир, шт.", "horizon": "Горизонт, смен", "control_machine": "Контроль",
    "abs_error": "Ошибка, шт.", "lower_pct": "Нижняя, %", "upper_pct": "Верхняя, %",
    "baseline_pct": "Среднее, %", "cumulative_pct": "Накоплено, %", "abc": "Класс",
    "lower": "От", "upper": "До", "cost_at_lower": "Затраты от, ₽", "cost_at_upper": "Затраты до, ₽",
    "batches": "Партий", "file_number": "Файл", "file_row": "Строка", "file_count": "Файлов",
    "staff": "Сотрудники", "material": "Материал, шт.", "repair_cost": "Ремонт, ₽",
    "order_code": "Заказ", "due_at": "Срок, МСК", "ordered_qty": "Заказано, шт.", "on_time": "В срок, шт.",
    "late_qty": "С опозданием, шт.", "unfinished": "Осталось к концу смены, шт.", "penalty": "Штраф, ₽",
    "penalty_rate": "Ставка, ₽/шт.", "main_qty": "Основной выпуск к сроку, шт.",
    "extra_qty": "Дополнительно к сроку, шт.", "prior_qty": "Предыдущие заказы, шт.",
    "late_min": "Мин. опоздает, шт.", "late_max": "Макс. опоздает, шт.", "penalty_min": "Мин. штраф, ₽",
    "penalty_max": "Макс. штраф, ₽", "due_min": "До срока, мин", "total_cost": "Затраты со штрафами, ₽",
    "activation_cost": "Разовые затраты, ₽", "stock_qty": "Со склада, шт.",
    "reserve_qty": "Задание резерву, шт.", "stock_at": "Доставка, МСК",
    "reserve_at": "Пуск после наладки, МСК", "reserve_end": "Остановка резерва, МСК",
    "decide_at": "Решение, МСК", "delay_min": "Ожидание, мин", "min_late": "Мин. опоздает, шт.",
    "service_plan": "Вариант с минимумом опозданий", "service_cost": "Его стоимость, ₽",
    "wait_cost": "Цена ожидания, ₽", "resource": "Ресурс", "available_at": "Доступен с, МСК",
    "available_until": "Доступен до, МСК", "lead_min": "Подготовка, мин", "supply_limit": "Лимит, шт.",
    "rate_per_hour": "Темп ресурса, шт/ч", "clearance": "Допуск",
    "scenario": "Сценарий", "pace": "Темп, шт/ч", "projected_qty": "К концу смены, шт.",
    "known_qty": "Учтено, шт.", "hours_left": "Осталось часов", "category": "Статья", "exposure": "Оценка, ₽",
    "loss_qty": "Потери, шт.", "peak_window": "Пиковый час", "next_step": "Проверка", "case_id": "Случай",
    "outcome": "Результат", "early_gain": "Смены 1–3, шт/ч", "late_gain": "Смены 8–10, шт/ч",
    "position": "Смена относительно меры", "symptom": "Признак", "margin_per_unit": "Маржа, ₽/шт.",
    "max_capacity_per_hour": "Мощность, шт/ч", "period": "Смена", "event_ids": "События",
    "shift_name": "Смена", "shift_type": "Тип смены", "shift_date": "Дата смены", "machine_code": "Станок",
    "planned_qty": "План, шт.", "actual_qty": "Годные, шт.", "defect_qty": "Брак, шт.",
    "defect_rate_pct": "Брак, %", "plan_deviation_pct": "Отклонение, %", "defect_reason": "Причина брака",
    "record_count": "Записей", "hours_expected": "План, ч", "workshop_name": "Цех",
    "starts_at": "Начало часа", "ends_at": "Конец часа", "production_id": "Запись выпуска",
    "started_at": "Начало", "ended_at": "Конец", "duration_min": "Минут", "state": "Состояние",
    "plc_cycles": "Циклы ПЛК", "sensor_cycles": "Циклы датчика", "feed_ready": "Подача", "speed_pct": "Скорость, %",
    "recorded_at": "Время, МСК", "good_qty": "Годные, шт.", "hours": "Часы", "product_code": "Изделие",
    "run_id": "Запись", "action_id": "Ремонт", "applied_at": "Выполнен", "action_description": "Действие",
    "actual_rate": "Факт, шт/ч", "standard_rate": "Состав 50/50, шт/ч", "mix_rate": "Состав, шт/ч",
    "control_rate": "Контрольный станок, шт/ч", "repaired_rate": "После ремонта, шт/ч", "effect_rate": "Эффект, шт/ч",
    "base_a": "База ремонтируемого станка, шт/ч", "base_b": "База контрольного станка, шт/ч",
    "planned_state": "Плановое состояние",
    "quality_qty": "Брак в дефиците, шт.", "residual_qty": "Остаток, шт.", "gap_qty": "Дефицит, шт.",
    "stop_qty": "Остановка, шт.", "stop_only_qty": "Только простой, шт.", "stopped_min": "Остановка, мин",
    "profit_delta": "Эффект, ₽", "remaining_demand_qty": "Спрос, шт.", "shipped_qty": "Отгрузка, шт.",
    "limiting_factor": "Ограничение", "reason": "Причина", "event_id": "Событие", "incident_notes": "Запись",
    "rank": "Место", "inspected_qty": "Годные + брак, шт.", "shift_count": "Смен",
    "utilization_pct": "Загрузка, %", "state_coverage_pct": "Покрытие состояний, %",
    "scheduled_min": "По графику, мин", "running_min": "В работе, мин", "setup_min": "Переналадка, мин",
    "idle_min": "Ожидание, мин", "downtime_min": "Простой по журналу, машино-мин",
    "previous_week": "Предыдущая неделя", "current_week": "Последняя полная неделя",
    "previous_good": "Годные, предыдущая неделя, шт.", "current_good": "Годные, последняя неделя, шт.",
    "good_delta": "Изменение выпуска, шт.", "previous_defect_pct": "Брак, предыдущая неделя, %",
    "current_defect_pct": "Брак, последняя неделя, %", "defect_delta_pp": "Изменение доли брака, п. п.",
    "order_status": "Статус заказа", "line_code": "Линия",
    "active_order_count": "Активных заказов", "active_order_qty": "Объём активных заказов, шт.",
}


def clean(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(value)).strip()


def display(value):
    return "—" if value is None else str(value).replace(".", ",") if isinstance(value, float) else clean(value)


def describe(response, tables, view):
    ledger = next((t for t in tables if t.source_tool == "reconcile_losses"), None)
    if ledger:
        s = ledger.metadata["summary"]
        finding = (f"{s['verdict']} За известные часы план {display(s['planned_qty'])} шт., "
                   f"выпуск {display(s['actual_qty'])} шт., разница {display(s['gap_qty'])} шт. "
                   f"В дефиците учтено брака {display(s['quality_qty'])} шт., оценка простоя "
                   f"{display(s['stop_qty'])} шт., остаток {display(s['residual_qty'])} шт. "
                   f"{s.get('bounds', '')} {s['next_step']} {ledger.metadata['baseline']}")
    else:
        finding = response.text.removeprefix("- ")
    method = next((t.metadata["method"] for t in tables if t.metadata.get("method")), "")
    if not method and any(t.source_tool == "get_production_metrics" for t in tables):
        method = ("Брак, % = 100 × брак / (годные + брак). Отклонение, % = 100 × (годные − план) / план. "
                  "Неполные смены исключены из графика. Пустое значение означает отсутствие данных.")
    table = next((t for t in tables if view and t.result_id == view.result_id), tables[0])
    if tables[0].source_tool in {"audit", "import_summary", "schedule_plans"}:
        return (STATUS[response.status]+" · "+tables[0].period, clean(finding),
                clean(" ".join([*response.notes, method])), table)
    period = table.period
    shifts = sorted({row["shift_name"] for row in table.rows if row.get("shift_name")})
    if len(shifts) > 1:
        period = f"{len(shifts)} смен · {shifts[0][:10]} — {shifts[-1][:10]}"
    machine = table.metadata.get("machine_code") or table.rows[0].get("machine_code")
    if machine and machine not in period and len({r.get("machine_code") for r in table.rows}) <= 1:
        period = f"{machine} · {period}"
    scope = f"{STATUS[response.status]} · {period}" + ("" if "МСК" in period else " · МСК")
    return scope, clean(finding), clean(" ".join([*response.notes, method])), table


def spreadsheet(response, tables, view):
    stream = BytesIO()
    scope, finding, method, selected = describe(response, tables, view)
    with xlsxwriter.Workbook(stream, {"in_memory": True, "strings_to_formulas": False,
                                      "strings_to_urls": False}) as book:
        sheet = book.add_worksheet("Обзор")
        sheet.hide_gridlines(2)
        sheet.set_column("A:A", 38)
        sheet.set_column("B:H", 18)
        title = book.add_format({"font_size": 18, "bold": True, "font_color": "white", "bg_color": NAVY,
                                 "valign": "vcenter", "indent": 1})
        header = book.add_format({"bold": True, "font_color": "white", "bg_color": TEAL, "valign": "vcenter"})
        body = book.add_format({"font_size": 11, "text_wrap": True, "valign": "vcenter", "font_color": NAVY})
        numbers = book.add_format({"num_format": '#,##0.00;[Red](#,##0.00);0', "font_color": BLUE})
        linked = book.add_format({"num_format": '#,##0.00;[Red](#,##0.00);0', "font_color": TEAL})
        if tables[0].source_tool == "audit":
            summary = [f"{f.label} — {f.value}" for f in response.facts
                       if f.label in {"Покрытие", "Максимальный разрыв", "Баланс этой смены"}]
            finding = "\n".join([*summary, "Полный ответ на листе «Выводы»."])
            method = "Методы расчёта, ограничения и исходные строки доступны на листе «Методика»."
        finding = finding.replace("**", "")
        finding_lines = sum(max(1, len(wrap(line, 110))) for line in finding.splitlines())
        for i, (line, fmt, height) in enumerate((
            (response.publication.title, title, 36),
            (scope, body, 28),
            (origin(tables, response.dataset), body, 24),
            (finding, body, 16 * finding_lines + 14),
            (method, body, 20 * (1 + len(method) // 116) + 10),
        )):
            sheet.merge_range(i, 0, i, 7, line, fmt)
            sheet.set_row(i, min(396, height))
        sheet.set_landscape()
        sheet.fit_to_pages(1, 0)
        names = {}
        source_name = ""
        for index, table in enumerate(tables, start=1):
            named_table = table.source_tool.startswith(("audit", "import", "schedule"))
            caption = table.metadata.get("title") if named_table else None
            name = re.sub(r"[\[\]:*?/\\]", " ", f"{index:02} {caption or table.source_tool}")[:31].rstrip(" '")
            names[table.result_id] = name
            if table is selected:
                source_name = name
            tab = book.add_worksheet(name)
            tab.set_landscape()
            tab.fit_to_pages(1, 0)
            tab.repeat_rows(0, 2)
            tab.set_footer("&LShop Floor BI&R&P / &N")
            tab.freeze_panes(3, 1)
            tab.hide_gridlines(2)
            tab.merge_range(0, 0, 0, max(3, len(table.columns) - 1), table.result_id, title)
            tab.set_row(0, 34)
            tab.write_string(1, 0, table.period)
            tab.set_row(2, 24)
            for x, col in enumerate(table.columns):
                label = HEADERS.get(col, col)
                width = max(len(label) + 6, 18, *(len(display(r.get(col))) + 4 for r in table.rows))
                tab.set_column(x, x, min(width, 54))
                tab.write_string(2, x, label, header)
                if col in ("defect_rate_pct", "gap_qty", "residual_qty", "downtime_min") and len(table.rows) > 1:
                    tab.conditional_format(3, x, len(table.rows)+2, x,
                                           {"type": "2_color_scale", "min_color": "#EDF7F2", "max_color": "#FFC6AC"})
                for y, row in enumerate(table.rows, start=3):
                    value = row.get(col)
                    if type(value) in (float, int):
                        tab.write_number(y, x, value, numbers)
                    elif value is not None:
                        tab.write_string(y, x, clean(value), body)
            if table.columns:
                tab.autofilter(2, 0, len(table.rows) + 2, len(table.columns) - 1)
        if view:
            sheet.merge_range("A7:H7", view.title + " · " + view.unit, header)
            sheet.set_row(6, 25)
            for x, label in enumerate(view.series, start=1):
                sheet.set_column(x, x, max(18, len(label) + 5))
            sheet.write_row(7, 0, ["Срез", *view.series], header)
            sheet.set_row(7, 24)
            for y, point in enumerate(view.points, start=8):
                sheet.write_string(y, 0, point.label, body)
                sheet.set_row(y, 30)
                for x, value in enumerate(point.values, start=1):
                    if value is not None:
                        source_cell = xl_rowcol_to_cell(point.row + 3, selected.columns.index(view.keys[x - 1]))
                        sheet.write_formula(y, x, f"='{source_name}'!{source_cell}", linked, value)
            chart = book.add_chart({"type": "column"})
            for x, label in enumerate(view.series, start=1):
                chart.add_series({"name": label, "categories": ["Обзор", 8, 0, 7 + len(view.points), 0],
                                  "values": ["Обзор", 8, x, 7 + len(view.points), x],
                                  "fill": {"color": [BLUE, TEAL, "#D97F28"][x - 1]}, "border": {"none": True}})
            chart.set_y_axis({"name": view.unit, **({"min": 0, "max": 100} if "utilization_pct" in view.keys else {})})
            chart.set_title({"name": view.title})
            chart.set_legend({"position": "bottom"})
            chart.show_blanks_as("gap")
            chart.set_size({"width": 580, "height": 350})
            sheet.insert_chart("E8", chart)
        else:
            sheet.merge_range("A7:H7", "Исходные строки приведены на следующих листах", header)
        sheet.freeze_panes(3, 0)
        dashboard(book, tables, names, ordered(response, view, "daily"), response)
    return stream.getvalue()


def document(response, tables, view, layout="daily", template=None):
    scope, finding, method, selected = describe(response, tables, view)
    finding = role_findings(response, finding, layout)
    views = ordered(response, view, layout)
    doc = Document(BytesIO(template)) if template else Document()
    if template:
        fill_template(doc, {"title": response.publication.title, "period": scope, "summary": finding,
                            "method": method, "origin": origin(tables, response.dataset)})
        section = doc.add_section()
        section.footer.is_linked_to_previous = False
    else:
        section = doc.sections[0]
        style = doc.styles["Normal"]
        style.font.name, style.font.size = "Arial", Pt(10.5)
        style.font.color.rgb = RGBColor.from_string("223857")
        doc.styles["Title"].font.color.rgb = RGBColor(0, 0, 0)
        for border in doc.styles["Title"].element.xpath("./w:pPr/w:pBdr"):
            border.getparent().remove(border)
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2)
    section.top_margin = section.bottom_margin = Cm(2)
    footer = section.footer.paragraphs[0]
    footer.add_run("Shop Floor BI    /    " + origin(tables, response.dataset) + "     ·     ").font.size = Pt(9)
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "PAGE")
    footer._p.append(field)
    doc.add_paragraph(TYPES[layout][0].upper()).runs[0].font.color.rgb = RGBColor.from_string("008579")
    doc.add_paragraph(response.publication.title, "Title")
    doc.add_paragraph(scope).runs[0].bold = True
    doc.add_heading(TYPES[layout][1], level=2)
    if layout == "summary":
        brief = finding.replace("**", "")
        doc.add_paragraph(brief[:560] + ("… Подробности в полном отчёте." if len(brief) > 560 else ""))
        if response.notes:
            doc.add_paragraph("Ограничение · " + response.notes[0])
    else:
        for line in finding.replace("**", "").splitlines():
            if line.strip():
                doc.add_paragraph(line)
    if len(views) > 2:
        doc.add_paragraph("Содержание").runs[0].bold = True
        toc = doc.add_paragraph()
        for kind in ("begin", "separate", "end"):
            run = toc.add_run()
            tag = OxmlElement("w:fldChar")
            tag.set(qn("w:fldCharType"), kind)
            run._r.append(tag)
            if kind == "begin":
                instruction = OxmlElement("w:instrText")
                instruction.set(qn("xml:space"), "preserve")
                instruction.text = r' TOC \o "2-2" \h \z '
                toc.add_run()._r.append(instruction)
            elif kind == "separate":
                toc.add_run("Обновите оглавление в Word для перехода к разделам.")
        settings = doc.settings.element
        update = settings.find(qn("w:updateFields"))
        if update is None:
            update = OxmlElement("w:updateFields")
            settings.append(update)
        update.set(qn("w:val"), "true")
    if views:
        view = views[0]
    if view:
        caption = "Показатели" if view.title == response.publication.title else view.title
        doc.add_heading(caption + " · " + view.unit, level=2)
        matrix = [["Срез", *view.series], *[[p.label, *p.values] for p in view.points]]
    else:
        cols = selected.columns[:4]
        limit = 3 if layout == "summary" else 30
        matrix = [[HEADERS.get(k, k) for k in cols], *[[r.get(k) for k in cols] for r in selected.rows[:limit]]]
        doc.add_heading(f"Выборка · показано {len(matrix)-1} из {len(selected.rows)} строк", level=2)
    if layout == "summary" and view and len(matrix) > 4:
        doc.add_paragraph(f"Первые 3 из {len(matrix)-1} строк · полный ряд в Excel")
        matrix = matrix[:4]
    grid = doc.add_table(rows=0, cols=len(matrix[0]))
    grid.autofit = False
    widths = [Cm(17)] if len(grid.columns) == 1 else [Cm(6.6)] + [Cm(10.4 / (len(grid.columns) - 1))] * (
        len(grid.columns) - 1
    )
    for column, width in zip(grid.columns, widths):
        column.width = width
    for i, values in enumerate(matrix):
        row = grid.add_row()
        props = row._tr.get_or_add_trPr()
        props.append(OxmlElement("w:cantSplit"))
        if i == 0:
            props.append(OxmlElement("w:tblHeader"))
        for j, (cell, value, width) in enumerate(zip(row.cells, values, widths)):
            cell.width = width
            margins = OxmlElement("w:tcMar")
            for side in ("left", "right"):
                margin = OxmlElement("w:" + side)
                margin.set(qn("w:w"), "100")
                margin.set(qn("w:type"), "dxa")
                margins.append(margin)
            cell._tc.get_or_add_tcPr().append(margins)
            bg = OxmlElement("w:shd")
            bg.set(qn("w:fill"), "163557" if not i else "EAF1F8" if i % 2 else "F6F9FC")
            cell._tc.get_or_add_tcPr().append(bg)
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_before = Pt(4)
            paragraph.paragraph_format.space_after = Pt(4)
            paragraph.alignment = 2 if j else 0
            run = paragraph.add_run(display(value))
            run.font.size = Pt(10)
            if not i:
                run.bold = True
                run.font.color.rgb = RGBColor(255, 255, 255)
    for i, chart in enumerate(views):
        if layout != "summary" and (i or not view):
            doc.add_heading(chart.title, level=2)
        doc.add_picture(image(chart), width=Cm(12 if layout == "summary" else 16.8))
        doc.add_paragraph("Источник · " + chart.result_id).runs[0].font.size = Pt(8)
    if layout == "meeting":
        doc.add_heading("Протокол поручений", level=2)
        actions = doc.add_table(rows=1, cols=4)
        for cell, label in zip(actions.rows[0].cells, ("Проверить", "Ответственный", "Срок", "Контроль")):
            cell.text = label
        ideas = next((t.rows for t in tables if t.source_tool == "audit_ideas"), [])
        for idea in ideas[:6] or [{}]:
            cells = actions.add_row().cells
            cells[0].text = idea.get("machine_code", "")+" "+idea.get("next_step", "____________")
            cells[1].text = cells[2].text = "____________"
            cells[3].text = "3 и 10 смен"
    if method and layout != "summary":
        doc.add_heading("Как проверяли", level=2)
        doc.add_paragraph(method)
    if layout != "summary":
        for check in response.publication.checks:
            doc.add_paragraph(check)
        doc.add_heading("Источники", level=2)
        for t in tables:
            doc.add_paragraph(f"{t.metadata.get('title', t.source_tool)} · {len(t.rows)} строк · "
                              f"{t.result_id}").runs[0].font.size = Pt(8)
    doc.add_paragraph("Согласовано ____________________     Дата ______________")
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def fill_template(doc, fields):
    seen = set()
    for part in [doc, *(p for section in doc.sections for p in (section.header, section.footer))]:
        for para in [*part.paragraphs, *(p for grid in part.tables for row in grid.rows
                                         for cell in row.cells for p in cell.paragraphs)]:
            for run in para.runs:
                original = run.text
                rewritten = original
                for field, value in fields.items():
                    tag = "{{"+field+"}}"
                    if tag in original:
                        seen.add(field)
                        rewritten = rewritten.replace(tag, value)
                if rewritten != original:
                    run.text = rewritten
    return sorted(seen)
