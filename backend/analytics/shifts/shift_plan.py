from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re

from backend.demo_data import DEMO_DATE
from backend.llm.contracts import ToolCall
from backend.analytics.shifts.production_report import RECENT_SHIFTS, recent_production_call
from backend.tools.ports import StoredResultTable


@dataclass(frozen=True)
class Plan:
    calls: tuple[ToolCall, ...] = ()
    clarification: str = ""
    limitation: str = ""
    compare: bool = False


def plan_query(question: str, previous: dict, recent: ToolCall | None, *, demo: bool) -> Plan | None:
    text = question.casefold().replace("ё", "е")
    machines = list(dict.fromkeys("S-" + n for n in re.findall(r"\b[sс][ -]?(\d{3})\b", text)))
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", text)
    kinds = list(dict.fromkeys("night" if m == "ночн" else "day"
                               for m in re.findall(r"\b(ночн|дневн)", text)))
    if re.search(r"вчера|сегодня|позавчера|\b\d{1,2}\.\d{1,2}\.\d{4}\b|\d+\s+декабр", text):
        return Plan(clarification=f"Укажите дату начала смены в формате ГГГГ-ММ-ДД по Москве. "
                    f"Последняя дата демонабора — {DEMO_DATE}.")
    try:
        for day in dates:
            date.fromisoformat(day)
    except ValueError:
        return Plan(clarification="Уточните календарную дату начала смены по Москве.")
    recent_match = RECENT_SHIFTS.search(text)
    comparison = re.search("сравни|сопостав|разниц", text)
    breakdown = "брак" in text and re.search("разби|разбей|по причин|по вид|структур|категор", text)
    threshold = re.search(r"(дольше|более|свыше|от|не менее|больше|>)\s*(\d{1,4})\s*мин", text)
    long_stops = "просто" in text and (threshold or re.search("длительн|долги", text))
    loss = re.search(r"потер|недовып|недобор|куда (?:дел|уш)|остаток|необъясн|не объясн|"
                     r"провал|виноват|из-за простоя|все объясн|падени|дефицит|разлож|гипотез|"
                     r"худш|проверить перв|какой час|что провер|проверь верси", text)
    scenario = re.search("верну|восстановить|сократ|полчаса|что,? если|что изменится", text)
    complex_scope = re.search(r"\b(?:цех|линия|линии|участ|l-|недел|месяц|квартал|год\b)|"
                              r"\d{1,2}:\d\d|\b(?:до|после) \d", text)
    if recent_match and not (long_stops or breakdown) and recent_production_call(question, recent):
        return None
    if complex_scope:
        return Plan(clarification="Для деморасчёта укажите станок и смену целиком по дате начала.") if demo else None
    if len(machines) > 2 or len(dates) > 2 or sum(len(a) > 1 for a in (machines, dates, kinds)) > 1:
        return Plan(clarification="Какие два среза сравнить при одинаковых остальных параметрах?")
    if recent_match and dates:
        return Plan(clarification="Выберите последние смены или конкретную дату начала смены.")
    machine = machines[0] if machines else previous.get("machine_code", "S-102")
    day = dates[0] if dates else previous.get("shift_date", str(DEMO_DATE))
    kind = kinds[0] if kinds else previous.get("shift_type", "day")

    def selection(code, when, shift):
        label = "День" if shift == "day" else "Ночь"
        return {"machine_code": code, "shift_name": f"{when} {label}"}

    scope = selection(machine, day, kind)
    if max(map(len, (machines, dates, kinds))) == 2:
        if not comparison or recent_match or long_stops or breakdown or "просто" in text:
            return Plan(clarification="Уточните один срез или сравните выпуск и брак двух смен или станков.")
        other = selection(machines[-1] if machines else machine, dates[-1] if dates else day,
                          kinds[-1] if kinds else kind)
        return Plan(tuple(ToolCall(name="get_production_metrics", arguments={
            **side, "group_by": ["shift", "machine"],
        }) for side in (scope, other)), compare=True)

    if breakdown or long_stops:
        if recent_match:
            count, match_kind = recent_match.groups()
            count = 5 if count == "пять" else int(count)
            if not 1 <= count <= 50:
                return Plan(clarification="Укажите от 1 до 50 последних смен.")
            scope = {"last_n_shifts": count, "machine_code": machine}
            if match_kind or kinds:
                scope["shift_type"] = kind
        elif recent and not dates and not machines and not kinds and not re.search("этой|худш", text):
            scope = {k: v for k, v in recent.arguments.items()
                     if k in {"machine_code", "line_code", "last_n_shifts", "shift_type"}}
        calls = []
        if long_stops:
            options = {"only_long_downtimes": True}
            if threshold:
                options = {"min_duration_min": int(threshold[2]) + (threshold[1] not in ("от", "не менее"))}
            calls.append(ToolCall(name="get_downtime_events", arguments={**scope, **options}))
        if breakdown:
            calls.append(ToolCall(name="get_production_metrics", arguments={
                **scope, "group_by": ["shift", "machine", "defect_reason"], "sort_by": "defect_qty",
            }))
        return Plan(tuple(calls))

    if recent_match:
        return None
    date_followup = dates and re.fullmatch(r"(?:а )?(?:за |на )?\d{4}-\d\d-\d\d[?.!]?", text)
    if (loss or date_followup) and not scenario:
        if "худш" in text and not recent and not dates:
            return Plan(clarification="За сколько последних смен найти наибольшее отставание от плана?")
        if recent and not dates and not kinds and not machines and "shift_date" not in previous:
            return Plan(clarification="Нет полной смены с ненулевым планом. Укажите дату и тип смены.")
        limitation = ""
        if re.search(r"сырь|постав|материал|заказ|ремонт|скорост|переналад|персонал", text):
            limitation = ("Для проверки этой версии нужны привязанные ко времени данные о партиях, "
                          "подаче материалов, операциях и циклах станка. Доступен баланс выпуска.")
        return Plan((ToolCall(name="investigate_shift", arguments={
            "machine_code": machine, "shift_date": day, "shift_type": kind,
        }),), limitation=limitation)
    if demo and re.search(r"прогноз|отгруз|зарплат|выручк|персонал|ресурс|себестоим|постав", text):
        if not scenario and re.search("выпуск|брак|план", text):
            return Plan((ToolCall(name="investigate_shift", arguments={
                "machine_code": machine, "shift_date": day, "shift_type": kind,
            }),), limitation="Могу проверить выпуск и брак. Для остальной части нужны заказы, затраты и ресурсы.")
        if not scenario:
            return Plan(clarification="В демобазе нет истории заказов и ресурсов. Какой выпуск или простой проверить?")
    if demo and comparison and not recent_match:
        return Plan(clarification="Какие два периода или станка сравнить? Укажите даты или дневную и ночную смены.")
    return None


def report_caption(call: ToolCall, table: StoredResultTable) -> tuple[str, bool]:
    args = call.arguments
    scope = f"{args.get('machine_code', 'Все станки')} · {table.period} · МСК."
    if call.name == "get_downtime_events":
        minimum = args.get("min_duration_min", 31)
        return (f"{scope} Остановок от {minimum} мин — {len(table.rows)}. "
                f"Самая длительная — {max(r['duration_min'] for r in table.rows)} мин по журналу."), False
    if "defect_reason" in args["group_by"]:
        counts = {}
        for row in table.rows:
            key = row["defect_reason"] or "причина не указана"
            counts[key] = counts.get(key, 0) + row["defect_qty"]
        parts = ", ".join(f"{key} — {n} шт." for key, n in counts.items() if n)
        total = sum(counts.values())
        return (f"{scope} Зарегистрировано брака за часы с данными — {total} шт. {parts}",
                bool(counts.get("причина не указана")))
    row = table.rows[0]
    return (f"{scope} Годных {row['actual_qty']} шт., план {row['planned_qty']} шт., "
            f"брак {row['defect_qty']} шт."), False
