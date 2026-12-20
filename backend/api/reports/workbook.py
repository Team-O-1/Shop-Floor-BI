from xlsxwriter.utility import xl_rowcol_to_cell

BLUE, TEAL, NAVY = "#245BD6", "#008578", "#132E4B"


def dashboard(book, tables, names, charts, report):
    title = book.add_format({"bold": True, "font_size": 16, "font_color": "white", "bg_color": NAVY,
                             "valign": "vcenter", "indent": 1})
    body = book.add_format({"font_color": NAVY, "valign": "vcenter", "text_wrap": True})
    linked = book.add_format({"font_color": BLUE, "num_format": "#,##0.##"})
    editable = book.add_format({"bg_color": "#FFF0C3", "font_color": "#89460A", "bold": True})
    header = book.add_format({"bold": True, "bg_color": TEAL, "font_color": "white", "valign": "vcenter"})

    def page(name, label):
        sheet = book.add_worksheet(name)
        sheet.set_landscape()
        sheet.fit_to_pages(1, 0)
        sheet.hide_gridlines(2)
        sheet.set_column("A:A", 38)
        sheet.set_column("B:H", 17)
        sheet.set_row(0, 36)
        sheet.merge_range("A1:H1", label, title)
        sheet.set_footer("&LShop Floor BI&R&P / &N")
        return sheet

    def cell(t, key, i=0):
        return f"'{names[t.result_id]}'!" + xl_rowcol_to_cell(3+i, t.columns.index(key))

    if charts:
        plots = page("Диаграммы", "Динамика и сравнение   /   данные связаны с листами источников")
        plots.set_column("A:Q", 12)
        for i, v in enumerate(charts):
            t = next(t for t in tables if t.result_id == v.result_id)
            kind = "line" if len(v.points) > 8 else "column"
            graph = book.add_chart({"type": kind})
            top, col = 2+18*(i//2), (i % 2)*8
            x = 20+i*4
            plots.write(0, x, v.title)
            for n, point in enumerate(v.points, 1):
                plots.write_string(n, x, point.label)
                for k, val in enumerate(point.values):
                    if val is not None:
                        plots.write_formula(n, x+k+1, "="+cell(t, v.keys[k], point.row), linked, val)
            for j, label in enumerate(v.series, 1):
                color = (BLUE, TEAL, "#C76820")[j-1]
                graph.add_series({"name": label, "categories": ["Диаграммы", 1, x, len(v.points), x],
                                  "values": ["Диаграммы", 1, x+j, len(v.points), x+j],
                                  "fill": {"color": color}, "line": {"color": color, "width": 2}})
            graph.show_hidden_data()
            graph.show_blanks_as("gap")
            graph.set_title({"name": v.title+" · "+v.unit})
            graph.set_legend({"position": "bottom"})
            graph.set_size({"width": 630, "height": 337})
            plots.insert_chart(top, col, graph)
        plots.set_column(20, 20+4*len(charts), 14, None, {"hidden": True})
        plots.print_area(0, 0, top+17, 15)

    forecast = next((t for t in tables if {"known_qty", "hours_left", "planned_qty", "pace", "projected_qty"}
                     <= set(t.columns) and t.rows and t.rows[0].get("pace") is not None), None)
    if forecast and not any(r.get("scenario") == "Нижняя граница" for r in forecast.rows):
        sim = page("Сценарий", "До конца смены   /   измените жёлтую ячейку")
        row = next((r for r in forecast.rows if r["scenario"] == "Заданный темп"), forecast.rows[0])
        for i, (label, key) in enumerate((("Учтено, шт.", "known_qty"), ("Осталось, ч", "hours_left"),
                                          ("План, шт.", "planned_qty"), ("Темп, шт/ч", "pace")), 2):
            sim.write(i, 0, label, body)
            if key == "pace":
                sim.write_number(i, 1, row[key], editable)
            else:
                sim.write_formula(i, 1, "="+cell(forecast, key), linked, row[key])
        capacity = max(r["pace"] for r in forecast.rows if r["pace"] is not None)
        sim.data_validation("B6", {"validate": "decimal", "criteria": "between", "minimum": 0, "maximum": capacity})
        for i, (label, formula, val) in enumerate((
            ("Прогноз, шт.", "=B3+INT(B4*B6)", row["projected_qty"]),
            ("Дефицит, шт.", "=MAX(0,B5-B7)", max(0, row["planned_qty"]-row["projected_qty"])),
            ("Выполнение, %", '=IF(B5>0,100*B7/B5,"")',
             100*row["projected_qty"]/row["planned_qty"] if row["planned_qty"] else ""),
        ), 6):
            sim.write(i, 0, label, body)
            sim.write_formula(i, 1, formula, linked, val)
        graph = book.add_chart({"type": "column"})
        for pos, color in ((4, BLUE), (6, TEAL)):
            graph.add_series({"name": ["Сценарий", pos, 0], "values": ["Сценарий", pos, 1, pos, 1],
                              "fill": {"color": color}})
        graph.set_title({"name": "План и прогноз, шт."})
        sim.insert_chart("D3", graph)

    audit = next((t for t in tables if t.source_tool == "audit"), None)
    if audit:
        overview = page("Показатели", "Производство   /   только полные смены")
        overview.merge_range("A2:H2", audit.period, body)
        overview.set_row(1, 25)
        overview.write_row("A4", ["Станок", "План, шт.", "Годные, шт.", "Брак, шт.", "Брак, %", "OEE, %",
                                  "Загрузка, %", "Простой, мин"], header)
        keys = ("planned_qty", "actual_qty", "defect_qty", "defect_rate_pct", "oee_pct", "utilization_pct",
                "downtime_min")
        for i, row in enumerate(audit.rows):
            overview.set_row(i+4, 25)
            overview.write_string(i+4, 0, row["machine_code"], body)
            for x, k in enumerate(keys, 1):
                if row[k] is not None:
                    overview.write_formula(i+4, x, "="+cell(audit, k, i), linked, row[k])
        n = len(audit.rows)+5
        overview.write(f"A{n}", "Всего по выборке", header)
        for col, k in zip("BCD", keys):
            overview.write_formula(f"{col}{n}", f"=SUM({col}5:{col}{n-1})", linked, sum(r[k] for r in audit.rows))
        good = sum(r["actual_qty"] for r in audit.rows)
        bad = sum(r["defect_qty"] for r in audit.rows)
        overview.write_formula(f"E{n}", f'=IF(C{n}+D{n}>0,100*D{n}/(C{n}+D{n}),"")',
                               linked, 100*bad/(good+bad) if good+bad else "")
        overview.conditional_format(4, 6, n-2, 6, {"type": "data_bar", "bar_color": "#97D7CD"})
        heat_title = "Тепловая карта недовыпуска, % к плану · пусто при пропуске или нулевом плане"
        overview.merge_range("A11:H11", heat_title, header)
        overview.set_row(10, 25)
        shifts = next(t for t in tables if t.source_tool == "audit_shifts")
        machines = [r["machine_code"] for r in audit.rows]
        lookup = {(r["machine_code"], r["shift_name"]): i for i, r in enumerate(shifts.rows)}
        labels = list(dict.fromkeys(r["shift_name"] for r in shifts.rows))
        overview.write_row("A12", ["Смена", *machines], header)
        for i, label in enumerate(labels, 12):
            overview.write_string(i, 0, label, body)
            for x, machine in enumerate(machines, 1):
                idx = lookup.get((machine, label))
                if idx is not None:
                    r = shifts.rows[idx]
                    if r["planned_qty"] and r["actual_qty"] is not None:
                        plan = cell(shifts, "planned_qty", idx)
                        good_ref = cell(shifts, "actual_qty", idx)
                        overview.write_formula(i, x, f'=IF({plan}>0,MAX(0,100*(1-{good_ref}/{plan})),"")',
                                               linked, max(0, 100*r["gap_qty"]/r["planned_qty"]))
        overview.conditional_format(12, 1, 11+len(labels), len(machines),
                                    {"type": "3_color_scale", "min_type": "num", "min_value": 0,
                                     "mid_type": "num", "mid_value": 10, "max_type": "num", "max_value": 30,
                                     "min_color": "#C1E7DE", "mid_color": "#FFE8AF", "max_color": "#F7AE9B"})
        overview.freeze_panes(12, 1)
        sim = page("Экономика", "Подбор ставок   /   измените жёлтые ячейки")
        for i, (label, k) in enumerate((("Маржа, ₽/шт.", "margin"), ("Брак, ₽/шт.", "scrap")), 2):
            sim.write(i, 0, label, body)
            sim.write_number(i, 1, audit.metadata["prices"][k], editable)
        sim.data_validation("B3:B4", {"validate": "decimal", "criteria": ">=", "value": 0})
        sim.write_row("A6", ["Станок", "План", "Годные", "Брак", "Выполнено, %", "Риск, ₽", "Брак, ₽"], header)
        for i, r in enumerate(audit.rows):
            n = 7+i
            sim.write(n-1, 0, r["machine_code"], body)
            for j, k in enumerate(("planned_qty", "actual_qty", "defect_qty"), 1):
                sim.write_formula(n-1, j, "="+cell(audit, k, i), linked, r[k])
            sim.write_formula(f"E{n}", f'=IF(B{n}>0,C{n}/B{n}*100,"")', linked,
                              100*r["actual_qty"]/r["planned_qty"] if r["planned_qty"] else "")
            sim.write_formula(f"F{n}", f"=MAX(0,B{n}-C{n})*$B$3", linked, r["exposure"])
            sim.write_formula(f"G{n}", f"=D{n}*$B$4", linked, r["scrap_cost"])
        sim.merge_range("A12:H12", "Риск и стоимость брака могут пересекаться. Не суммируйте оценки.", body)
        sim.conditional_format("E7:E10", {"type": "data_bar", "bar_color": "#B7DAF5"})
        program = next((t for t in tables if t.source_tool == "audit_program"), None)
        if program:
            improvement_plan(sim, program, audit.metadata["prices"], cell, header, body, editable, linked)
    overview = book.get_worksheet_by_name("Обзор")
    links = [n for n in ("Показатели", "Диаграммы", "Сценарий", "Экономика") if book.get_worksheet_by_name(n)]
    for x, tab in enumerate([*links, "Методика"]):
        overview.write_url(5, x, f"internal:'{tab}'!A1", string=tab)
    overview.set_row(5, 23)
    index = page("Методика", "Проверка расчётов   /   нажмите на название источника")
    index.write_row("A3", ["Источник", "Строк", "Методика и период"], header)
    for i, t in enumerate(tables, 3):
        index.write_url(i, 0, f"internal:'{names[t.result_id]}'!A1", string=str(t.metadata.get("title", t.source_tool)))
        index.write_number(i, 1, len(t.rows))
        line = t.period+" · "+str(t.metadata.get("method", ""))+" · "+t.result_id
        index.merge_range(i, 2, i, 7, line, body)
        index.set_row(i, min(395, 36+16*(len(line)//80)))
    for i, msg in enumerate(report.publication.checks, len(tables)+4):
        index.merge_range(i, 0, i, 7, msg, body)
    index.freeze_panes(3, 0)
    if audit:
        full = page("Выводы", "Итоги расследования")
        for i, line in enumerate(filter(str.strip, report.text.splitlines()), 2):
            full.merge_range(i, 0, i, 7, line.replace("**", ""), body)
            full.set_row(i, min(398, 31+17*(len(line)//103)))
        overview.write_url(5, 5, "internal:'Выводы'!A1", string="Все выводы")


def improvement_plan(sheet, program, prices, cell, header, body, editable, linked):
    sheet.merge_range("A14:H14", "Программа улучшений   /   оценка при повторении условий периода", header)
    sheet.set_row(13, 26)
    for i, (caption, key) in enumerate((
        ("Бюджет, ₽", "budget"), ("Стоимость меры, ₽", "investment"), ("Возврат резерва, %", "recovery")
    ), 14):
        sheet.write(i, 0, caption, body)
        sheet.write_number(i, 1, prices[key], editable)
    sheet.data_validation("B15:B16", {"validate": "decimal", "criteria": ">=", "value": 0})
    sheet.data_validation("B17", {"validate": "decimal", "criteria": "between", "minimum": 0, "maximum": 100})
    sheet.merge_range("C15:H17", "В расчёт входят меры с положительным эффектом по убыванию резерва. "
                      "Цена меры едина для всех групп. Маржа берётся из B3. Изменения действуют только на этом листе.",
                      body)
    sheet.write_row("A19", ["Станок и смена", "Резерв, шт.", "Выгода, ₽", "Эффект, ₽", "Включить",
                            "Остаток, ₽", "Итог, ₽", "Источник"], header)
    sheet.set_row(18, 27)
    for i, r in enumerate(program.rows):
        n = i+20
        previous = "$B$15" if i == 0 else f"F{n-1}"
        sheet.set_row(n-1, 28)
        sheet.write_string(n-1, 0, f"{r['machine_code']} · {r['shift_name']}", body)
        sheet.write_formula(f"B{n}", "="+cell(program, "loss_qty", i), linked, r["loss_qty"])
        sheet.write_formula(f"C{n}", f"=ROUND(B{n}*$B$3*$B$17/100,2)", linked, r["exposure"])
        sheet.write_formula(f"D{n}", f"=ROUND(C{n}-$B$16,2)", linked, r["profit_delta"])
        sheet.write_formula(f"E{n}", f'=IF(AND(D{n}>0,{previous}>=$B$16),"Да","Нет")',
                            body, "Да" if r["selected"] else "Нет")
        sheet.write_formula(f"F{n}", f'={previous}-IF(E{n}="Да",$B$16,0)', linked, r["budget_left"])
        sheet.write_formula(f"G{n}", f'=IF(E{n}="Да",D{n},0)', linked, r["profit_delta"] if r["selected"] else 0)
        sheet.write_url(f"H{n}", "internal:"+cell(program, "next_step", i), string="Проверить")
    end = 19 + len(program.rows)
    sheet.merge_range(f"A{end+1}:F{end+1}", "Суммарный эффект выбранных мер за вычетом затрат, ₽", header)
    sheet.write_formula(f"G{end+1}", f"=SUM(G20:G{end})", linked,
                        round(sum(r["profit_delta"] for r in program.rows if r["selected"]), 2))
    sheet.set_row(end, 27)
    sheet.freeze_panes(1, 1)
