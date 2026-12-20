from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from math import ceil, floor
from statistics import mean

from pydantic import JsonValue

from backend.llm.contracts import ToolContext
from backend.analytics.shifts.time_windows import covered_seconds, local
from backend.tools.base import ToolValidationError
from backend.tools.ports import AnalyticsMetricItem, AnalyticsOutput, StoredResultTable

Row = dict[str, JsonValue]


def percent(numerator: int | float, denominator: int | float) -> float | None:
    return round(100 * numerator / denominator, 2) if denominator else None


def number(row: Mapping[str, JsonValue], column: str) -> int | float | None:
    value = row.get(column)
    return value if type(value) in (int, float) else None


def sum_column(rows: Sequence[Row], column: str) -> int | float | None:
    values = [number(row, column) for row in rows]
    return sum(value for value in values if value is not None) if all(v is not None for v in values) else None


def aggregate_metric(rows: Sequence[Row], metric: str) -> int | float | None:
    if not rows:
        return None
    if not metric.endswith("_pct") or len(rows) == 1:
        return sum_column(rows, metric)
    actual = sum_column(rows, "actual_qty")
    if actual is None:
        return None
    if metric == "defect_rate_pct":
        defects = sum_column(rows, "defect_qty")
        return percent(defects, actual + defects) if defects is not None else None
    if metric == "plan_deviation_pct":
        plan = sum_column(rows, "planned_qty")
        return percent(actual - plan, plan) if plan is not None else None
    return None


def groups(table: StoredResultTable, columns: Sequence[str]) -> dict[tuple[JsonValue, ...], list[Row]]:
    if set(columns) - set(table.columns):
        raise ToolValidationError("В исходной таблице отсутствуют колонки группировки.")
    buckets: dict[tuple[JsonValue, ...], list[Row]] = defaultdict(list)
    for row in table.rows:
        key = tuple(row.get(col) for col in columns)
        if any(isinstance(v, (list, dict)) for v in key):
            raise ToolValidationError("Группировка возможна по скалярным колонкам.")
        buckets[key].append(row)
    return buckets


def result_rows(rows: list[Row], tables: Sequence[StoredResultTable]) -> AnalyticsOutput:
    truncated = any(table.metadata.get("truncated") for table in tables)
    incomplete = truncated or any(None in row.values() for row in rows)
    return AnalyticsOutput(
        status="incomplete" if incomplete else "ok",
        columns=tuple(rows[0]) if rows else (),
        rows=tuple(rows),
        notes=("Исходная выборка усечена по лимиту строк.",) if truncated else (),
    )


def metrics_output(rows: Row, labels: dict[str, tuple[str, str]], source_ids: tuple[str, ...], **metadata):
    return AnalyticsOutput(
        items=tuple(
            AnalyticsMetricItem(key=key, label=labels[key][0], unit=labels[key][1], value=value, source_ids=source_ids)
            for key, value in rows.items()
        ),
        columns=tuple(rows),
        rows=(rows,),
        **metadata,
    )


class ShopFloorCalculations:
    def calculate_table(self, table: StoredResultTable, *, params=None, context: ToolContext) -> AnalyticsOutput:
        params = params or {}
        operation = params.get("operation", "summary")
        columns = params.get("target_columns") or [
            key for key in ("planned_qty", "actual_qty", "defect_qty") if key in table.columns
        ]
        dimensions = params.get("group_by") or []
        reducers = {"sum": sum, "min": min, "max": max, "avg": mean, "summary": sum}
        if operation not in (*reducers, "ratio", "share", "count"):
            raise ToolValidationError("Выберите поддерживаемую операцию расчёта.")

        if operation in ("ratio", "share"):
            numerator = params.get("numerator_column")
            denominator = params.get("denominator_column")
            if numerator not in table.columns or denominator not in table.columns:
                raise ToolValidationError("Укажите колонки числителя и знаменателя.")
        elif operation not in ("count",) and (not columns or set(columns) - set(table.columns)):
            raise ToolValidationError("Укажите числовые колонки из исходной таблицы.")

        output = []
        for key, rows in groups(table, dimensions).items():
            row = dict(zip(dimensions, key))
            if operation == "count":
                row["row_count"] = len(rows)
            elif operation in ("ratio", "share"):
                a, b = sum_column(rows, numerator), sum_column(rows, denominator)
                row.update(numerator=a, denominator=b)
                row[operation] = None
                if a is not None and b:
                    row[operation] = percent(a, b) if operation == "share" else round(a / b, 6)
            else:
                for column in columns:
                    if column.endswith("_pct") and operation in {"avg", "sum", "summary"}:
                        row[column] = aggregate_metric(rows, column)
                        continue
                    values = [number(item, column) for item in rows]
                    row[column] = reducers[operation](values) if all(v is not None for v in values) else None
                if operation == "summary" and {"planned_qty", "actual_qty"} <= row.keys():
                    planned, actual = row["planned_qty"], row["actual_qty"]
                    row["plan_deviation_pct"] = (
                        percent(actual - planned, planned) if None not in (actual, planned) else None
                    )
            output.append(row)
        return result_rows(output, (table,))

    def compare_periods(
        self, baseline: StoredResultTable, current: StoredResultTable, *, params=None, context: ToolContext
    ) -> AnalyticsOutput:
        params = params or {}
        dimensions = params.get("group_by") or []
        common = set(baseline.columns) & set(current.columns)
        metrics = params.get("metrics") or [
            name for name in ("planned_qty", "actual_qty", "defect_qty") if name in common
        ]
        if not metrics or set(metrics) - common:
            raise ToolValidationError("Укажите метрики, доступные в обеих выборках.")
        before, after = groups(baseline, dimensions), groups(current, dimensions)
        rows = []
        undefined = False
        for key in dict.fromkeys((*before, *after)):
            for metric in metrics:
                previous = aggregate_metric(before.get(key, []), metric)
                value = aggregate_metric(after.get(key, []), metric)
                delta = value - previous if None not in (previous, value) else None
                percentage_metric = metric.endswith("_pct")
                if percentage_metric:
                    delta = round(value - previous, 2) if None not in (value, previous) else None
                relative = None if percentage_metric or delta is None else percent(delta, previous)
                undefined |= delta is None or (not percentage_metric and relative is None)
                unit = "шт" if metric.endswith("_qty") else "мин" if metric.endswith("_min") else "ед. метрики"
                rows.append({
                    **dict(zip(dimensions, key)), "metric": metric,
                    "baseline": previous, "current": value,
                    "delta": delta, "delta_unit": "п.п." if percentage_metric else unit,
                    "relative_change_pct": relative,
                })
        if rows and all(str(row["metric"]).endswith("_pct") for row in rows):
            for row in rows:
                del row["relative_change_pct"]
        truncated = any(table.metadata.get("truncated") for table in (baseline, current))
        labels = (params.get("baseline_label") or baseline.period, params.get("current_label") or current.period)
        return AnalyticsOutput(
            rows=tuple(rows), columns=tuple(rows[0]) if rows else (),
            status="incomplete" if truncated or undefined else "ok",
            period=" → ".join(label for label in labels if label),
            notes=("Исходная выборка усечена по лимиту строк.",) if truncated else (),
        )

    def diagnose_anomalies(
        self, tables: Sequence[StoredResultTable], *, params=None, context: ToolContext
    ) -> AnalyticsOutput:
        evidence = next((table for table in tables if table.source_tool == "get_shift_hours"), None)
        if evidence is None:
            raise ToolValidationError("Для расследования нужен result_id почасовых данных get_shift_hours.")
        rows = evidence.rows
        known = [row for row in rows if row["actual_qty"] is not None]
        actual = sum_column(known, "actual_qty") if known else None
        planned = sum_column(rows, "planned_qty")
        values: Row = {
            "planned_qty": planned, "actual_qty": actual, "hours_received": len(known),
            "hours_expected": len(rows),
            "plan_deviation_pct": percent(actual - planned, planned) if len(known) == len(rows) and rows else None,
        }
        sources = [evidence.result_id]
        status = "ok"
        if len(known) != len(rows):
            status = "incomplete"
            values["finding"] = "Ожидаются записи за " + ", ".join(
                str(row["starts_at"])[11:16] for row in rows if row["actual_qty"] is None
            ) + ". Вывод по смене предварительный."
        else:
            losses = [row for row in rows if row["planned_qty"] > row["actual_qty"]]
            checked = self._check_downtime(losses, evidence, tables, values, sources)
            if not checked or values["plan_deviation_pct"] is None:
                status = "incomplete"
        labels = {
            "planned_qty": ("План смены", "шт"), "actual_qty": ("Зарегистрированный годный выпуск", "шт"),
            "hours_received": ("Часы с фактом", "ч"), "hours_expected": ("Часы по плану", "ч"),
            "plan_deviation_pct": ("Отклонение от плана за полную смену", "%"),
            "finding": ("Проверка гипотезы", ""), "loss_window": ("Окно максимального недовыпуска", ""),
            "event_id": ("Событие простоя", ""), "overlap_min": ("Пересечение с окном недовыпуска", "мин"),
            "inspection": ("Текущая запись осмотра", ""), "defect_qty": ("Брак в окне недовыпуска", "шт"),
            "defect_rate_pct": ("Доля брака в окне недовыпуска", "%"),
            "outside_defect_rate_pct": ("Доля брака в остальные часы смены", "%"),
        }
        return metrics_output(values, labels, tuple(sources), status=status, period=evidence.period)

    @staticmethod
    def _check_downtime(
        losses: Sequence[Row], evidence: StoredResultTable, tables: Sequence[StoredResultTable],
        values: Row, sources: list[str],
    ) -> bool:
        if not losses:
            values["finding"] = "Недовыпуска в почасовых данных нет."
            return True
        max_loss = max(row["planned_qty"] - row["actual_qty"] for row in losses)
        peak = [row for row in losses if row["planned_qty"] - row["actual_qty"] == max_loss]
        end = next((
            idx for idx in range(1, len(peak)) if peak[idx]["starts_at"] != peak[idx - 1]["ends_at"]
        ), len(peak))
        window = peak[:end]
        start, stop = window[0]["starts_at"], window[-1]["ends_at"]
        values["loss_window"] = f"{start[11:16]}–{stop[11:16]}"
        events = next((table for table in tables if table.source_tool == "get_downtime_events"), None)
        if events is None or events.period != evidence.period or events.metadata.get("truncated"):
            values["finding"] = "Для проверки времени падения нужен журнал простоев за ту же смену."
            return False

        machine = evidence.rows[0]["machine_code"]
        if events.metadata.get("machine_code") != machine:
            values["finding"] = "Для проверки времени падения нужен журнал простоев того же станка."
            return False
        sources.append(events.result_id)
        if not events.rows:
            values["finding"] = "За смену в журнале нет зарегистрированных простоев."
            return True

        try:
            intervals = [(local(row["started_at"]), local(row["ended_at"])) for row in events.rows]
            if any(end <= begin for begin, end in intervals):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            values["finding"] = "Уточните начало и конец незакрытых или противоречивых остановок."
            return False
        left, right = local(start), local(stop)
        best = max(range(len(intervals)), key=lambda i: covered_seconds(left, right, [intervals[i]]))
        event = events.rows[best]
        minutes = round(covered_seconds(left, right, intervals) / 60, 2)
        values.update(event_id=event["event_id"], overlap_min=minutes)
        sources.append(f"downtime_events:{event['event_id']}")
        if minutes:
            values["finding"] = "Простой пересекается с окном максимального недовыпуска."
            if min(a for a, _ in intervals) > left:
                values["finding"] += (" Окно начинается раньше первой остановки. "
                                      "Для точного порядка внутри часа нужны отметки циклов.")
            if event.get("inspection_doc_id"):
                sources.append(str(event["inspection_doc_id"]))
                values["inspection"] = event["incident_notes"]
            return True

        values["finding"] = (
            "Зарегистрированный простой начался после окна недовыпуска." if all(a >= right for a, _ in intervals) else
            "Для этого события нет подтверждённого пересечения с окном недовыпуска."
        )
        quality = next((table for table in tables if table.source_tool == "get_window_quality"), None)
        if quality and quality.rows and quality.metadata.get("shift_result_id") == evidence.result_id:
            values.update(quality.rows[0])
            sources.append(quality.result_id)
            if values["defect_rate_pct"] is not None and values["outside_defect_rate_pct"] is not None:
                if values["defect_rate_pct"] > values["outside_defect_rate_pct"]:
                    values["finding"] += " В окне выше доля брака. Проверьте зарегистрированную причину брака."
        return bool(event.get("ended_at"))

    def run_what_if_scenario(
        self, tables: Sequence[StoredResultTable], *, params=None, context: ToolContext
    ) -> AnalyticsOutput:
        params = params or {}
        if params.get("scenario_type", "reduce_downtime") != "reduce_downtime":
            raise ToolValidationError("Доступен сценарий сокращения простоя.")
        events = next((table for table in tables if table.source_tool == "get_downtime_events"), None)
        if events is None or not events.rows or events.metadata.get("truncated"):
            return AnalyticsOutput(status="no_data", notes=("Нужен подтверждённый простой за выбранную смену.",))
        target = params.get("target_machine")
        matching = [row for row in events.rows if row.get("ended_at") and (
            target is None or str(row.get("machine_code")).casefold() == target.casefold()
        )]
        if not matching:
            return AnalyticsOutput(status="no_data", notes=("Для выбранного станка нет завершённого простоя.",))
        event = max(matching, key=lambda row: row["duration_min"])
        available = event["duration_min"]
        requested = abs(params.get("delta_downtime_min", 60))
        minutes = min(requested, available)
        assumptions = events.metadata.get("assumptions", {})
        inputs = {key: params.get(key, assumptions.get(key)) for key in (
            "good_units_per_hour", "downstream_capacity_qty", "remaining_demand_qty",
            "margin_per_unit", "implementation_cost",
        )}
        capacity, demand = inputs["downstream_capacity_qty"], inputs["remaining_demand_qty"]
        if "assumed_remaining_demand_qty" in params:
            demand = inputs["remaining_demand_qty"] = params["assumed_remaining_demand_qty"]
        if "assumed_unit_price" in params or "assumed_variable_cost" in params:
            price, cost = params.get("assumed_unit_price"), params.get("assumed_variable_cost")
            inputs["margin_per_unit"] = price - cost if None not in (price, cost) else None

        rate = inputs["good_units_per_hour"]
        potential = floor(Decimal(str(minutes)) * Decimal(str(rate)) / 60) if rate is not None else None
        constraints = {"станок": potential, "следующий участок": capacity, "спрос": demand}
        shipped = limiting = None
        if None not in constraints.values():
            upper_bound = min(constraints.values())
            shipped = floor(upper_bound)
            limiting = ", ".join(name for name, value in constraints.items() if value == upper_bound)
        margin, cost = inputs["margin_per_unit"], inputs["implementation_cost"]
        profit = round(shipped * margin - cost, 2) if None not in (shipped, margin, cost) else None
        break_even = (
            ceil(Decimal(str(cost)) / Decimal(str(margin)))
            if margin is not None and margin > 0 and cost is not None else None
        )
        if cost == 0 and margin == 0:
            break_even = 0
        values = {
            "requested_minutes": requested, "available_minutes": available, "recovered_minutes": minutes,
            **inputs, "potential_qty": potential, "shipped_qty": shipped, "limiting_factor": limiting,
            "profit_delta": profit, "break_even_qty": break_even,
        }
        labels = {
            "requested_minutes": ("Запрошено вернуть", "мин"), "available_minutes": ("Подтверждённый простой", "мин"),
            "recovered_minutes": ("В расчёте возвращено", "мин"), "good_units_per_hour": ("Годный выпуск", "шт/ч"),
            "downstream_capacity_qty": ("Свободная мощность следующего участка", "шт"),
            "remaining_demand_qty": ("Дополнительный спрос", "шт"), "margin_per_unit": ("Маржа на изделие", "₽/шт"),
            "implementation_cost": ("Разовые затраты", "₽"), "potential_qty": ("Потенциал станка", "шт"),
            "shipped_qty": ("Дополнительная отгрузка", "шт"), "limiting_factor": ("Ограничение", ""),
            "profit_delta": ("Оценка изменения операционной прибыли", "₽"),
            "break_even_qty": ("Точка безубыточности", "шт"),
        }
        missing = [labels[key][0] for key, value in inputs.items() if value is None]
        notes = ["Оценка условна при наличии персонала и материалов в выбранном периоде."]
        if minutes < requested:
            notes.append("Восстановленное время ограничено длительностью одного подтверждённого простоя.")
        if missing:
            notes.append("Для полного расчёта нужны значения: " + ", ".join(missing) + ".")
        return metrics_output(
            values, labels, (events.result_id, f"downtime_events:{event['event_id']}"),
            status="incomplete" if missing else "ok", period=events.period, notes=tuple(notes),
        )
