import re
from datetime import date

from backend.analytics.orders.plan import VIEWS
from backend.analytics.shifts.production_report import RECENT_SHIFTS, SHIFT_FOLLOWUP
from backend.analytics.shifts.shopfloor_kpis import TITLES
from backend.demo_data import DEMO_DATE
from backend.llm.contracts import ToolCall

MACHINE = re.compile(r"\b[sс][ -]?(\d{3})\b")
LINE = re.compile(r"\bl-([a-z0-9]+)\b|\bлини\w*\s+([аaбb])\b")
ACTIVE = re.compile(r"\bактивн\w*\s+(?:производственн\w*\s+)?заказ|\bзаказ\w*\s+со статусом\s+[«\"]?актив")
WEEK = re.compile(r"\b(?:прошл|предыдущ)\w*\s+недел|\bдве\s+(?:полные\s+)?недели")
TOP = re.compile(r"\bтоп\s*[-–—]?\s*(\d{1,2})\b|\b(три)\s+станк")
SUMMARY = re.compile(r"\bпо\s+(?:сменам|линиям|участкам)\b|\b(?:общ|един)\w*\s+таблиц")
LATIN_LINE = {"а": "a", "б": "b"}

RISK = re.compile(
    r"штраф|просроч|риски? (?:по )?заказ|заказ\w* (?:под|в зоне) риск|"
    r"заказ\w*.*(?:срок|опозд|сорв|успе|риску|задерж|вовремя|готов|выполн|срыв)|"
    r"(?:успе|риск|срок|срыв|опозд|задерж|сорв|готовност|прогноз).*заказ|"
    r"(?:какие|сколько) заказ\w*.*(?:не успе|опозда|под угроз)"
)
CHOICES = re.compile(
    r"(?:спасти|спасем|спасать|защитить|закрыть|вытянуть).*заказ|"
    r"(?:сравни|вариант|дешев|затрат|выгод|покрыть|компенсир).*(?:склад|резерв|дефицит)|(?:дешев|затрат|выгод).*заказ|"
    r"склад\w* (?:или|и|плюс) резерв|план спасения|вариант\w* (?:по|для) заказ"
)
DECISION = re.compile(
    r"(?:цена|стоимость|стоит|обойдется) (?:нам )?(?:ожидани|промедлен|задержк)|"
    r"(?:крайни\w* срок|крайн\w* время|дедлайн|последн\w* минут\w*) (?:для )?(?:решени|запуск|старт)|"
    r"(?:до скольки|до какого времени|как долго|сколько (?:еще )?можно|когда).*(?:ждать|решени|решить|резерв|успе)|"
    r"сколько (?:есть )?времени на решение|(?:сколько стоит|во сколько обойдется) (?:подо)?ждать|"
    r"что (?:будет|изменится).*подожд|решение в \d{1,2}:"
)
FOLLOWUP = re.compile(r"без склад|без резерв|без s-103|со склад|с резерв|темп[аеу]?\b|шт\s*/\s*ч|решим|"
                      r"задержк|ждать|подожд|через \d+|сбрось услов|сравни вариант|что (?:выгоднее|дешевле)|"
                      r"(?:верни|исключи|включи|только) (?:склад|резерв)|^а на \d{1,2}:")
WAIT = re.compile(r"(?:через|ждать|подожд\w*|задержк\w*|ожидани\w*|отлож\w*|позже|ждем|ждём|на)\s*(?:на )?"
                  r"([−-]?\d+(?:[.,]\d+)?)\s*мин")
ORDER_ID = re.compile(r"\b[zз]-?(\d+)\b")


def kpi_call(text, session):
    previous = session.study
    followup = SHIFT_FOLLOWUP.fullmatch(text)
    if followup and previous.get("analysis") in TITLES:
        return ToolCall(name="shopfloor_metrics", arguments={
            **previous, "shift_type": "night" if followup[1] == "ночные" else "day",
        })
    top = TOP.search(text)
    if ACTIVE.search(text) and not re.search(r"под риском|опозд|резерв|со склад|к концу", text):
        mode = "active_orders"
    elif top and "брак" in text:
        mode = "quality_rank"
    elif WEEK.search(text) and re.search(r"сравн|сопостав|измен|разниц", text):
        mode = "weekly"
    elif ("загрузк" in text and re.search(r"станк|оборудован|лини|смен|\b[sс]-", text)
          and not re.search(r"загрузк\w*\s+(?:людей|персонал\w*|оператор\w*)", text)):
        mode = "utilization"
    elif "просто" in text and SUMMARY.search(text) and re.search(r"сводк|план|выпуск|брак", text):
        mode = "shift_summary"
    else:
        return None

    args = {"analysis": mode}
    machines = set(MACHINE.findall(text))
    lines = {first or LATIN_LINE.get(second, second) for first, second in LINE.findall(text)}
    if len(machines) > 1 or len(lines) > 1:
        return "Выберите один станок или одну линию. Для сравнения всех станков уберите коды из вопроса."
    if machines:
        args["machine_code"] = "S-" + next(iter(machines))
    if lines:
        args["line_code"] = "L-" + next(iter(lines)).upper()
    if "механическ" in text and "цех" in text:
        args["workshop_name"] = "Механический цех"

    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text)
    if mode == "weekly":
        if len(dates) > 1:
            return "Для сравнения недель укажите одну дату отсчёта. Агент возьмёт две полные недели перед ней."
        inherited = session.production_report.arguments if session.production_report else previous
        if not re.search(r"все\w*\s+(?:станк|лини|цех)|по цеху", text) and not machines and not lines:
            for key in ("machine_code", "line_code", "workshop_name", "shift_type"):
                if key in inherited:
                    args.setdefault(key, inherited[key])
        if dates:
            args["anchor_date"] = dates[0]
    elif dates:
        if len(dates) > 2:
            return "Укажите одну дату или две границы периода."
        args.update(from_date=dates[0], to_date=dates[-1])
    elif mode == "active_orders" and re.match(r"^(?:а )?только", text):
        explicit_scope = machines or lines or "workshop_name" in args
        if previous.get("analysis") in {"active_orders", "shift_summary", "utilization"}:
            fields = ["from_date", "to_date", "anchor_date", "shift_type"]
            if not explicit_scope:
                fields.extend(("machine_code", "line_code", "workshop_name"))
            for key in fields:
                if key in previous:
                    args.setdefault(key, previous[key])
        elif not previous or previous.get("analysis") not in TITLES:
            if not explicit_scope and session.previous.get("machine_code"):
                args["machine_code"] = session.previous["machine_code"]
            args["anchor_date"] = session.previous.get("shift_date", str(DEMO_DATE))

    night, day = bool(re.search(r"\bночн", text)), bool(re.search(r"\bдневн", text))
    if night != day:
        args["shift_type"] = "night" if night else "day"
    if mode == "quality_rank":
        count = int(top[1] or 3)
        if not 1 <= count <= 10:
            return "Для рейтинга укажите от одного до десяти станков."
        args["top"] = count
    if mode == "shift_summary" and not dates and (recent := RECENT_SHIFTS.search(text)):
        count = 5 if recent[1] == "пять" else int(recent[1])
        if not 1 <= count <= 20:
            return "Для сводки укажите от одной до двадцати последних смен."
        args["last_n_shifts"] = count
    return ToolCall(name="shopfloor_metrics", arguments=args)


def order_call(text, session):
    if re.search(r"сложност|состав\w* (?:продукц|заказ)|микс\w* заказ|с поправкой на заказ", text):
        return None
    if re.search(r"\br-\d+\b|(?:эффект|проверь|результат)\w*[^.!?]*ремонт|через\s+\d+\s+смен", text):
        return None
    previous = session.study
    follow = previous.get("analysis") in VIEWS or previous.get("analysis") == "thresholds"
    waiting = WAIT.search(text)
    requested = set(ORDER_ID.findall(text))
    if DECISION.search(text):
        mode = "deadline"
    elif CHOICES.search(text):
        mode = "choices"
    elif follow and (waiting or "полчаса" in text or "решим в" in text):
        mode = "deadline"
    elif requested or RISK.search(text):
        mode = "orders"
    elif follow and FOLLOWUP.search(text):
        mode = "choices"
    else:
        return None

    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", text)
    main_text = re.sub(r"\b(?:без|резерв(?:ный станок)?|отключи|исключи)\s+[sс][ -]?\d{3}\b", "", text)
    codes = set(re.findall(r"\b[sс][ -]?(\d{3})\b", main_text))
    if (len(dates) > 1 or re.search(r"вчера|завтра|сегодня|недел|месяц|\d+\.\d+\.\d+|следующ", text)
            or re.search(r"\bлини|\bцех|последн\w* \d+ смен", text) or "ночн" in text and "дневн" in text):
        return "Выберите одну смену и дату её начала в формате ГГГГ-ММ-ДД."
    if dates:
        try:
            date.fromisoformat(dates[0])
        except ValueError:
            return "Проверьте дату начала смены в формате ГГГГ-ММ-ДД."
    if len(codes) > 1:
        return "Укажите один основной станок для прогноза по заказам."
    if len(requested) > 1 or any(len(code) > 12 for code in requested):
        return "Укажите один номер для разбора или спросите «Какие заказы под риском?»."
    scope = session.previous
    kind = scope.get("shift_type", "day")
    if re.search(r"\bноч", text):
        kind = "night"
    elif re.search(r"\bдневн|\bднем\b|\bдень\b", text):
        kind = "day"
    machine = "S-" + next(iter(codes)) if codes else scope.get("machine_code", "S-102")
    args = dict(analysis=mode, machine_code=machine, shift_type=kind,
                shift_date=dates[0] if dates else scope.get("shift_date", str(DEMO_DATE)))
    same = all(args[k] == previous.get(k) for k in ("machine_code", "shift_type", "shift_date"))
    if same and "сброс" not in text and (follow or previous.get("analysis") == "forecast"):
        for key in ("as_of", "good_units_per_hour", "delay_min", "use_stock", "use_reserve"):
            if key in previous:
                args[key] = previous[key]
        if follow and "order_code" in previous and not RISK.search(text):
            args["order_code"] = previous["order_code"]
    if requested:
        args["order_code"] = "Z-" + requested.pop()

    times = re.findall(r"\b(\d{1,2}:\d{2})\b", text)
    if len(times) > 1 or times and not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", times[0]):
        return "Укажите время среза по МСК и ожидание в минутах, например «Риск заказов на 14:00 через 20 минут»."
    if times:
        if re.search(r"(?:решим|решение|начнем|старт) в \d", text):
            if waiting:
                return "Укажите либо время решения, либо длительность ожидания."
            hour, minute = map(int, times[0].split(":"))
            start = int(args.get("as_of", "14:00" if kind == "day" else "06:00")[:2])
            delay = 60 * (hour - start) + minute
            if delay < 0:
                return "Выберите время решения не раньше среза."
            args["delay_min"] = delay
        elif times[0][-2:] != "00" or re.search(r"\bк \d", text):
            return "Для среза укажите полный час, например «на 14:00». Ожидание можно задать в минутах."
        else:
            args["as_of"] = times[0].zfill(5)
    if waiting:
        if not re.fullmatch(r"\d{1,4}", waiting[1]) or int(waiting[1]) > 1440:
            return "Задайте ожидание целым числом минут в пределах смены."
        args["delay_min"] = int(waiting[1])
    elif "полчаса" in text:
        args["delay_min"] = 30
    elif re.search(r"сразу|без задерж|без ожидани|немедлен", text):
        args["delay_min"] = 0
    elif re.search(r"(?:подожд|через|задержк\w* на) [^?]*час", text):
        return "Укажите задержку решения в минутах."

    speed = re.search(r"(?:темп[аеу]?\b\s*(?:до|в|будет|=)?\s*|(?=[−-]?\d+(?:[.,]\d+)?\s*шт\.?\s*/\s*ч))"
                      r"([−-]?\d+(?:[.,]\d+)?)", text)
    if speed:
        if not re.fullmatch(r"\d{1,6}", speed[1]):
            return "Укажите темп целым неотрицательным числом годных изделий в час."
        args["good_units_per_hour"] = int(speed[1])
    if "по факту" in text or "фактическ" in text:
        args.pop("good_units_per_hour", None)
    if re.search(r"только (?:со? )?(?:склад|резерв)", text):
        args.update(use_stock=False, use_reserve=False)
    for name, pattern in (("use_stock", "склад"), ("use_reserve", "(?:резерв|s-103)")):
        if re.search(rf"(?:без |исключ\w* |отключ\w* ){pattern}|{pattern}\w* (?:закрыт|недоступен|занят)", text):
            args[name] = False
        elif re.search(rf"(?:со? |верни |включ\w* |только ){pattern}", text):
            args[name] = True
    pair = re.search(r"\b(без|со?) (?:склад\w* и резерв|резерв\w* и склад)", text)
    if pair:
        args.update(use_stock=pair[1] != "без", use_reserve=pair[1] != "без")
    return ToolCall(name="analyze_production", arguments=args)
