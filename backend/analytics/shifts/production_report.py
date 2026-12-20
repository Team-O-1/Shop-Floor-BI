from __future__ import annotations

import re

from pydantic import JsonValue

from backend.analytics.calculations import percent
from backend.demo_data import DEMO_SHIFT_HOURS
from backend.llm.contracts import ToolCall
from backend.tools._query_helpers import format_number
from backend.tools.ports import StoredResultTable

RECENT_SHIFTS = re.compile(r"\b(?:последн\w*|за)\s+(\d{1,2}|пять)\s+(?:(ночн\w*|дневн\w*)\s+)?смен\w*\b")
SHIFT_FOLLOWUP = re.compile(
    r"(?:а\s+)?(?:теперь\s+)?(?:покажи(?:те)?\s+)?только\s+(ночные|дневные)(?:\s+смены)?[.!?]?"
)
OTHER_REPORTS = re.compile(
    r"почему|причин|просто[йяеию]|сравни|сопостав|прошл|предыдущ|по час|почас|топ|загрузк|заказ|"
    r"вчера|сегодня|\d{4}-\d{2}-\d{2}|\d+\s*%|\bкроме\b|\bесли\b|\bдо\s+\d|\bпосле\s+\d"
)


def recent_production_call(question: str, previous: ToolCall | None) -> ToolCall | None:
    text = question.casefold().replace("ё", "е")
    followup = SHIFT_FOLLOWUP.fullmatch(text)
    if followup and previous is not None:
        shift_type = "night" if followup[1] == "ночные" else "day"
        return ToolCall(name=previous.name, arguments={**previous.arguments, "shift_type": shift_type})

    shifts = RECENT_SHIFTS.findall(text)
    drill = wants_drilldown(text)
    if len(shifts) != 1 or OTHER_REPORTS.search(text) and not drill:
        return None
    if not drill and not any(term in text for term in ("выпуск", "брак", "план", "отклонен", "график", "диаграм")):
        return None

    count_text, shift = shifts[0]
    count = 5 if count_text == "пять" else int(count_text)
    machines = re.findall(r"\b[sс][ -]?(\d{3})\b", text)
    lines = re.findall(r"\bl-([a-z0-9]+)\b", text)
    if not 1 <= count <= 50 or len(machines) > 1 or len(lines) > 1:
        return None
    if not lines and re.search(r"\b(?:в|на|по)\s+(?:цех|участ|лини)", text):
        return None

    variance = drill or any(term in text for term in ("план", "отклонен", "отста"))
    arguments: dict[str, JsonValue] = {
        "last_n_shifts": count, "group_by": ["shift", "workshop", "machine"], "limit": 200,
        "sort_by": "plan_deviation_pct" if variance else "actual_qty",
        "sort_order": "asc" if variance else "desc",
    }
    if machines:
        arguments["machine_code"] = "S-" + machines[0]
    elif not lines and not re.search(r"\bгде\b|\bпо (?:всем )?станкам\b|\bвсе станки\b", text):
        arguments["machine_code"] = "S-102"
    else:
        arguments["group_by"] = ["shift", "workshop", "line", "machine"]
    if lines:
        arguments["line_code"] = "L-" + lines[0].upper()
    shift_types = {kind for kind in ("ночн", "дневн") if re.search(rf"\b{kind}\w*", text)}
    if len(shift_types) > 1:
        return None
    if shift or shift_types:
        arguments["shift_type"] = "night" if "ночн" in shift_types else "day"
    return ToolCall(name="get_production_metrics", arguments=arguments)


def summarize_recent_production(table: StoredResultTable, call: ToolCall) -> tuple[str, tuple[str, ...]]:
    notes = []
    requested = call.arguments["last_n_shifts"]
    shifts = {row["shift_name"] for row in table.rows}
    count = len(shifts)
    if count < requested:
        notes.append(f"В отчёт вошло {count} из {requested} запрошенных смен.")

    comparable = []
    for row in table.rows:
        expected = row.get("hours_expected", DEMO_SHIFT_HOURS)
        if row["record_count"] != expected:
            notes.append(
                f"Для {row['shift_name']} ({row['machine_code']}) есть данные за {row['record_count']} из "
                f"{expected:g} часов. В таблице приведены показатели за часы с данными."
            )
        else:
            comparable.append(row)
    if not comparable:
        return "Нет ни одной смены с полным набором часовых данных. Доступные записи приведены в таблице.", tuple(notes)

    if call.arguments["sort_by"] != "plan_deviation_pct":
        actual = sum(row["actual_qty"] for row in comparable)
        planned = sum(row["planned_qty"] for row in comparable)
        defects = sum(row["defect_qty"] for row in comparable)
        rate = percent(defects, actual + defects)
        deviation = percent(actual - planned, planned)
        text = f"За смены с полными данными выпущено {format_number(actual)} шт. при плане {format_number(planned)} шт."
        if deviation is not None:
            text += f" Отклонение от плана {format_number(deviation).replace('.', ',')} %."
        if rate is not None:
            text += f" Доля брака {format_number(rate).replace('.', ',')} % ({format_number(defects)} шт.)."
        return text, tuple(notes)

    with_plan = [row for row in comparable if row["plan_deviation_pct"] is not None]
    if not with_plan:
        return "В данных полных смен нет ненулевого плана выпуска для расчёта отклонения.", tuple(notes)
    worst = lowest_attainment(with_plan)
    if worst["plan_deviation_pct"] >= 0:
        text = "Среди смен с полными данными отставания от плана нет."
    else:
        date, shift = str(worst["shift_name"]).split(" ", 1)
        shift_label = "дневная смена" if shift == "День" else "ночная смена"
        scope = ", ".join(str(worst[key]) for key in ("workshop_name", "machine_code") if worst.get(key))
        rate = worst["defect_rate_pct"]
        quality = "Доля брака не рассчитана." if rate is None else (
            f"Доля брака составила {format_number(rate).replace('.', ',')} % "
            f"({format_number(worst['defect_qty'])} шт.)."
        )
        text = (
            f"Наибольшее отставание от плана среди смен с полными данными —"
            f" {date}, {shift_label} ({scope}). Выпущено {format_number(worst['actual_qty'])} шт. "
            f"при плане {format_number(worst['planned_qty'])} шт., "
            f"отклонение {format_number(worst['plan_deviation_pct']).replace('.', ',')} %. {quality} "
            "Для проверки причины сопоставьте выпуск с журналом простоев и инцидентов за эту смену."
        )
    return text, tuple(notes)


def wants_drilldown(text: str) -> bool:
    return bool(re.search(r"худш|наибольш\w* отстав|сам\w+ сильн\w+ отстав", text.casefold())
                and re.search(r"разбер|почему|объясни|расслед|разлож|потер|сопоставим|какой час", text.casefold()))


def worst_shift(table: StoredResultTable) -> dict[str, JsonValue]:
    rows = [r for r in table.rows if r["record_count"] == r.get("hours_expected", DEMO_SHIFT_HOURS)
            and r["plan_deviation_pct"] is not None]
    if not rows or table.metadata.get("truncated"):
        return {}
    worst = lowest_attainment(rows)
    return {"machine_code": worst["machine_code"], "shift_date": worst["shift_name"][:10],
            "shift_type": worst["shift_type"]}


def lowest_attainment(rows: list[dict]) -> dict:
    return max(rows, key=lambda r: (-r["plan_deviation_pct"], r["shift_name"][:10], r["shift_type"] == "day"))
