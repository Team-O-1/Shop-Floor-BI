from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from pydantic import JsonValue

from backend.analytics.calculations import percent
from backend.demo_data import ASSUMPTIONS, DEMO_DATE, DEMO_TIMEZONE
from backend.llm.contracts import Fact, ToolCall, ToolContext, ToolResult
from backend.llm.ports import RegistryToolGateway
from backend.storage import SqliteDatabase, SqliteResultStore
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import BaseTool, ScopeRequest
from backend.tools.db_queries import GetDowntimeEventsTool
from backend.tools.ports import StoredResultTable

SHIFT_PROPERTIES = {
    "machine_code": {"type": "string", "minLength": 1, "maxLength": 64, "description": "Например, S-102."},
    "shift_date": {
        "type": "string", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", "description": f"Дата, по умолчанию {DEMO_DATE}.",
    },
    "shift_type": {"type": "string", "enum": ["day", "night"]},
}
ASSUMPTION_PROPERTIES = {
    key: {"type": ["number", "null"], "minimum": 0, "maximum": 1_000_000_000}
    for key in ASSUMPTIONS
}


class ShiftHoursTool(BaseTool):
    name = "get_shift_hours"
    description = "Почасовой план, факт и покрытие одной смены. Пропущенные часы видны строками с пустым фактом."
    kind = "query"

    def __init__(self, database: SqliteDatabase, store: SqliteResultStore, *, max_result_chars: int) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._database, self._store = database, store

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {"type": "object", "properties": SHIFT_PROPERTIES, "additionalProperties": False}

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        machine = str(arguments.get("machine_code", "S-102")).upper()
        day = str(arguments.get("shift_date", DEMO_DATE))
        shift_type = arguments.get("shift_type", "day")
        resolve_authorized_scope(context, ScopeRequest(machine_code=machine), db=self._database)
        result = self._database.execute_query(
            """
            SELECT h.starts_at, h.ends_at, h.planned_qty, p.actual_qty, p.defect_qty, p.id AS production_id,
                   p.defect_reason, m.machine_code, m.max_capacity_per_hour, s.shift_name,
                   h.product_code, h.operating_mode, s.start_time, s.end_time, s.shift_type
            FROM demo_hourly_plan h
            JOIN machines m ON m.machine_id = h.machine_id
            JOIN shifts s ON s.shift_id = h.shift_id
            LEFT JOIN production_metrics p ON p.machine_id = h.machine_id AND p.shift_id = h.shift_id
                 AND p.recorded_at = h.starts_at
            WHERE m.machine_code = :machine AND substr(s.start_time, 1, 10) = :day AND s.shift_type = :shift_type
            ORDER BY h.starts_at
            """,
            {"machine": machine, "day": day, "shift_type": shift_type},
            allowed_tables=("demo_hourly_plan", "machines", "shifts", "production_metrics"), limit=24,
        )
        if not result.rows:
            return self.build_result(arguments, context, status="no_data", notes=("План этой смены не найден.",))
        first = result.rows[0]
        cursor = datetime.fromisoformat(first["start_time"])
        for row in result.rows:
            if (datetime.fromisoformat(row["starts_at"]) != cursor
                    or datetime.fromisoformat(row["ends_at"]) != cursor + timedelta(hours=1)):
                return self.build_result(arguments, context, status="no_data",
                                         notes=("Нужен непрерывный почасовой план без дублей.",))
            cursor += timedelta(hours=1)
        if result.truncated or cursor != datetime.fromisoformat(first["end_time"]):
            return self.build_result(arguments, context, status="no_data",
                                     notes=("План не покрывает границы смены или превышает 24 часа.",))
        period = str(first["shift_name"])
        received = sum(row["actual_qty"] is not None for row in result.rows)
        status = "ok" if received == len(result.rows) else "incomplete"
        result_id = self.make_result_id(arguments, context, status=status)
        rows = []
        for row in result.rows:
            good, defects, plan = row["actual_qty"], row["defect_qty"], row["planned_qty"]
            rows.append({
                **row,
                "plan_deviation_pct": percent(good - plan, plan) if good is not None else None,
                "defect_rate_pct": percent(defects, good + defects) if None not in (good, defects) else None,
            })
        self._store.save_result(StoredResultTable(
            result_id=result_id, columns=tuple(rows[0]), rows=tuple(rows), period=period, source_tool=self.name,
            metadata={
                "timezone": DEMO_TIMEZONE,
                "starts_at": result.rows[0]["starts_at"], "ends_at": result.rows[-1]["ends_at"],
                "hours_received": received, "hours_expected": len(result.rows),
                "latest_available_hour": max(
                    (row["starts_at"] for row in result.rows if row["actual_qty"] is not None), default=None,
                ),
            },
        ), context=context)
        return self.build_result(
            arguments, context, status=status, period=period,
            facts=(
                Fact(fact_id=self.make_fact_id(result_id, "scope"), label="Смена",
                     value=period, source_ids=(result_id,)),
                Fact(fact_id=self.make_fact_id(result_id, "coverage"), label="Покрытие часовых данных",
                     value=f"{received}/{len(result.rows)}", source_ids=(result_id,)),
            ),
        )


class DemoDowntimeTool(GetDowntimeEventsTool):
    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        result = super()._run(arguments, context)
        if result.status == "no_data" and self._result_store and result.period:
            self._result_store.save_result(StoredResultTable(
                result_id=result.result_id, source_tool=self.name, period=result.period,
                metadata={"machine_code": str(arguments.get("machine_code") or "").upper()},
            ), context=context)
        if result.status not in {"ok", "incomplete"} or not self._result_store:
            return result
        table = self._result_store.get_result(result.result_id, context=context)
        if table and table.rows and "event_id" in table.columns:
            links = self._db.execute_query(
                "SELECT event_id, doc_id FROM demo_event_sources", allowed_tables=("demo_event_sources",),
            )
            documents = {row["event_id"]: row["doc_id"] for row in links.rows}
            rows = tuple({**row, "inspection_doc_id": documents.get(row["event_id"])} for row in table.rows)
            self._result_store.save_result(table.model_copy(update={
                "columns": (*table.columns, "inspection_doc_id"), "rows": rows,
                "metadata": {
                    **table.metadata, "truncated": result.status == "incomplete", "assumptions": ASSUMPTIONS,
                    "machine_code": str(arguments.get("machine_code") or "").upper(),
                },
            }), context=context)
        return result


class WindowQualityTool(BaseTool):
    name = "get_window_quality"
    description = "Сравнивает долю брака в окне недовыпуска с остальными часами той же смены."
    kind = "query"

    def __init__(self, store: SqliteResultStore, *, max_result_chars: int) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._store = store

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object", "additionalProperties": False,
            "properties": {
                "shift_result_id": {"type": "string", "minLength": 1},
                "loss_window": {"type": "string", "pattern": r"^\d{2}:\d{2}–\d{2}:\d{2}$"},
            },
            "required": ["shift_result_id", "loss_window"],
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        table = self._store.get_result(str(arguments["shift_result_id"]), context=context)
        if table is None or table.source_tool != "get_shift_hours":
            return self.build_result(arguments, context, status="no_data")
        start, stop = str(arguments["loss_window"]).split("–")
        within, outside = [], []
        active = False
        for hour in table.rows:
            active |= str(hour["starts_at"])[11:16] == start
            (within if active else outside).append(hour)
            if str(hour["ends_at"])[11:16] == stop:
                active = False
        if not within or any(row["actual_qty"] is None for row in table.rows):
            return self.build_result(arguments, context, status="no_data", period=table.period)
        defects = sum(row["defect_qty"] for row in within)
        outside_defects = sum(row["defect_qty"] for row in outside)
        row = {
            "defect_qty": defects,
            "defect_rate_pct": percent(defects, defects + sum(r["actual_qty"] for r in within)),
            "outside_defect_rate_pct": percent(
                outside_defects, outside_defects + sum(r["actual_qty"] for r in outside),
            ),
        }
        result_id = self.make_result_id(arguments, context)
        self._store.save_result(StoredResultTable(
            result_id=result_id, rows=(row,), columns=tuple(row), source_tool=self.name, period=table.period,
            metadata={"shift_result_id": table.result_id, "window": arguments["loss_window"]},
        ), context=context)
        return self.build_result(arguments, context, period=table.period)


class InvestigateShiftTool(BaseTool):
    name = "investigate_shift"
    description = (
        "Расследуй недовыпуск конкретной смены. Возвращает план, факт, покрытие по часам, окно падения, "
        "проверку пересечения с простоем и при необходимости долю брака. Используй для вопроса «почему»."
    )
    kind = "diagnosis"

    def __init__(self, gateway: RegistryToolGateway, store: SqliteResultStore, *, max_result_chars: int) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._gateway, self._store = gateway, store

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {"type": "object", "properties": SHIFT_PROPERTIES, "additionalProperties": False}

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        shift = {key: value for key, value in arguments.items() if key in SHIFT_PROPERTIES}
        trace = []

        def observe(name: str, args: Mapping[str, JsonValue]) -> ToolResult:
            result = self._gateway.execute(ToolCall(name=name, arguments=dict(args)), context)
            trace.append({
                "tool": name, "arguments": dict(args), "status": result.status, "result_id": result.result_id,
            })
            return result

        hours = observe("get_shift_hours", shift)
        if hours.status not in {"ok", "incomplete"}:
            return self.build_result(arguments, context, status=hours.status, notes=hours.notes)

        downtime = observe("get_downtime_events", {
            "machine_code": shift.get("machine_code", "S-102"), "shift_name": hours.period, "limit": 200,
        })
        references = [hours.result_id]
        if self._store.get_result(downtime.result_id, context=context):
            references.append(downtime.result_id)
        diagnosis = observe("diagnose_anomalies", {"result_ids": references})
        table = self._store.get_result(diagnosis.result_id, context=context)
        row = table.rows[0] if table and table.rows else {}
        if row.get("overlap_min") == 0 and row.get("loss_window"):
            quality = observe("get_window_quality", {
                "shift_result_id": hours.result_id, "loss_window": row["loss_window"],
            })
            if quality.status == "ok":
                diagnosis = observe("diagnose_anomalies", {"result_ids": [*references, quality.result_id]})

        balance = observe("reconcile_losses", {"result_ids": references})
        facts = [*balance.facts, *diagnosis.facts]
        notes = [*downtime.notes, *diagnosis.notes, *balance.notes]
        status = diagnosis.status
        if status not in {"ok", "incomplete"} and balance.facts:
            status = "incomplete"
            notes.append("Не удалось проверить окно максимальной потери. Сохранён почасовой баланс.")
        if status == "ok" and (downtime.status not in {"ok", "no_data"} or balance.status != "ok"):
            status = "incomplete"
        if "recovery_minutes" in arguments:
            scenario_args = {key: arguments[key] for key in ASSUMPTION_PROPERTIES if key in arguments}
            scenario_args.update(
                delta_downtime_min=arguments["recovery_minutes"], target_machine=shift.get("machine_code", "S-102"),
                result_ids=references,
            )
            scenario = observe("run_what_if_scenario", scenario_args)
            facts += list(scenario.facts)
            notes += list(scenario.notes)
            if scenario.status != "ok" and status == "ok":
                status = "incomplete"

        result_id = self.make_result_id(arguments, context, status=status)
        self._store.save_result(StoredResultTable(
            result_id=result_id, source_tool=self.name, period=hours.period,
            metadata={
                "trace": trace, "notes": notes, "source_result_ids": [item["result_id"] for item in trace],
                "shift": shift,
            },
        ), context=context)
        return ToolResult(
            result_id=result_id, kind=self.kind, status=status, period=hours.period,
            facts=tuple(facts), notes=tuple(dict.fromkeys(notes)),
        )


class InvestigateAndSimulateTool(InvestigateShiftTool):
    name = "investigate_and_simulate"
    description = (
        "Проведи расследование смены и рассчитай эффект сокращения простоя. "
        "Для «вернуть час» задай recovery_minutes=60, для получаса — 30. "
        "Если допущения отсутствуют, используй значения из демобазы."
    )
    kind = "scenario"

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object", "additionalProperties": False, "required": ["recovery_minutes"],
            "properties": {
                **SHIFT_PROPERTIES, **ASSUMPTION_PROPERTIES,
                "recovery_minutes": {"type": "number", "minimum": 0, "maximum": 1_440},
            },
        }
