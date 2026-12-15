from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import sqlite3
from typing import Any

from pydantic import JsonValue

from backend.llm.contracts import ToolCall, ToolContext
from backend.rag import KnowledgeBaseService
from backend.tools.sql.semantic_layer import SemanticLayer
from backend.tools.sql.sql_validator import SqlValidator
from backend.tools import (
    AnalyticsMetricItem,
    AnalyticsOutput,
    DatabaseQueryResult,
    GetProductionMetricsTool,
    GetShopFloorReferenceTool,
    IncidentActionCreate,
    IncidentActionRecord,
    MetricMetadata,
    SchemaSnapshot,
    StoredResultTable,
    ToolRegistry,
    build_default_registry,
)

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"
UNRESTRICTED_CTX = ToolContext(run_id="run-23", principal_id="lead-1", scope_ids=())
S102_CTX = ToolContext(run_id="run-23", principal_id="master-s102", scope_ids=("S-102",))
WSA_CTX = ToolContext(run_id="run-23", principal_id="master-a", scope_ids=("WS-A",))


class _InMemoryResultStore:
    def __init__(self) -> None:
        self.items: dict[str, StoredResultTable] = {}

    def get_result(self, result_id: str, *, context: ToolContext | None = None) -> StoredResultTable | None:
        return self.items.get(result_id)

    def save_result(self, table: StoredResultTable, *, context: ToolContext | None = None) -> None:
        self.items[table.result_id] = table


class _ExtendedSqliteDatabase:
    """In-memory SQLite DB with extended 12-table Block 3 schema, SqlValidator, and IncidentActionWritePort."""

    def __init__(self) -> None:
        base = SemanticLayer()
        tables = {
            **{k: list(v) for k, v in base.tables.items()},
            "unit_economics": [
                "id",
                "workshop_id",
                "line_id",
                "machine_id",
                "product_code",
                "unit_price",
                "variable_cost_per_unit",
                "margin_per_unit",
                "defect_cost_per_unit",
                "fixed_cost_per_shift",
                "downtime_cost_per_hour",
                "currency",
                "effective_from",
            ],
            "capacity_and_demand": [
                "id",
                "workshop_id",
                "line_id",
                "machine_id",
                "shift_id",
                "product_code",
                "line_max_capacity_per_hour",
                "shift_capacity_qty",
                "demand_qty",
                "committed_qty",
                "remaining_demand_qty",
                "changeover_min",
                "startup_defect_rate_pct",
                "period_label",
            ],
            "production_routes": [
                "id",
                "route_code",
                "product_code",
                "step_order",
                "operation_name",
                "workshop_id",
                "line_id",
                "machine_id",
                "std_cycle_time_sec",
                "setup_time_min",
                "nominal_capacity_per_hour",
            ],
            "wip_inventory": [
                "id",
                "recorded_at",
                "shift_id",
                "workshop_id",
                "line_id",
                "machine_id",
                "route_code",
                "step_order",
                "wip_qty",
                "queue_wait_min",
                "buffer_limit_qty",
                "actual_throughput_per_hour",
            ],
            "open_incidents": [
                "incident_id",
                "opened_at",
                "closed_at",
                "shift_id",
                "workshop_id",
                "line_id",
                "machine_id",
                "downtime_event_id",
                "severity",
                "status",
                "category",
                "title",
                "description",
                "assigned_to",
            ],
            "incident_actions": [
                "action_id",
                "incident_id",
                "machine_id",
                "shift_id",
                "applied_at",
                "performed_by",
                "action_type",
                "action_description",
                "expected_effect",
                "status",
            ],
        }
        self._semantic = SemanticLayer(tables=tables)
        self._validator = SqlValidator(allowed_tables=self._semantic.tables.keys())
        self.executed_sql: list[str] = []
        self._action_seq = 101
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self._seed()

    def _seed(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            CREATE TABLE workshops (
                workshop_id INTEGER PRIMARY KEY,
                workshop_code TEXT NOT NULL,
                workshop_name TEXT NOT NULL
            );
            CREATE TABLE lines (
                line_id INTEGER PRIMARY KEY,
                line_code TEXT NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_name TEXT NOT NULL
            );
            CREATE TABLE machines (
                machine_id INTEGER PRIMARY KEY,
                machine_code TEXT NOT NULL,
                line_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                machine_type TEXT NOT NULL,
                max_capacity_per_hour REAL NOT NULL
            );
            CREATE TABLE shifts (
                shift_id INTEGER PRIMARY KEY,
                shift_name TEXT NOT NULL,
                shift_type TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL
            );
            CREATE TABLE production_metrics (
                id INTEGER PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                shift_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                planned_qty INTEGER NOT NULL,
                actual_qty INTEGER NOT NULL,
                defect_qty INTEGER NOT NULL,
                defect_reason TEXT,
                order_status TEXT NOT NULL
            );
            CREATE TABLE downtime_events (
                id INTEGER PRIMARY KEY,
                machine_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                shift_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                duration_min INTEGER NOT NULL,
                reason TEXT NOT NULL,
                incident_notes TEXT
            );
            CREATE TABLE unit_economics (
                id INTEGER PRIMARY KEY,
                workshop_id INTEGER,
                line_id INTEGER,
                machine_id INTEGER,
                product_code TEXT NOT NULL,
                unit_price REAL NOT NULL,
                variable_cost_per_unit REAL NOT NULL,
                margin_per_unit REAL NOT NULL,
                defect_cost_per_unit REAL NOT NULL,
                fixed_cost_per_shift REAL NOT NULL,
                downtime_cost_per_hour REAL NOT NULL,
                currency TEXT NOT NULL,
                effective_from TEXT NOT NULL
            );
            CREATE TABLE capacity_and_demand (
                id INTEGER PRIMARY KEY,
                workshop_id INTEGER,
                line_id INTEGER,
                machine_id INTEGER,
                shift_id INTEGER,
                product_code TEXT NOT NULL,
                line_max_capacity_per_hour REAL NOT NULL,
                shift_capacity_qty INTEGER NOT NULL,
                demand_qty INTEGER NOT NULL,
                committed_qty INTEGER NOT NULL,
                remaining_demand_qty INTEGER NOT NULL,
                changeover_min INTEGER NOT NULL,
                startup_defect_rate_pct REAL NOT NULL,
                period_label TEXT NOT NULL
            );
            CREATE TABLE production_routes (
                id INTEGER PRIMARY KEY,
                route_code TEXT NOT NULL,
                product_code TEXT NOT NULL,
                step_order INTEGER NOT NULL,
                operation_name TEXT NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                std_cycle_time_sec REAL NOT NULL,
                setup_time_min INTEGER NOT NULL,
                nominal_capacity_per_hour REAL NOT NULL
            );
            CREATE TABLE wip_inventory (
                id INTEGER PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                shift_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                route_code TEXT NOT NULL,
                step_order INTEGER NOT NULL,
                wip_qty INTEGER NOT NULL,
                queue_wait_min INTEGER NOT NULL,
                buffer_limit_qty INTEGER NOT NULL,
                actual_throughput_per_hour REAL NOT NULL
            );
            CREATE TABLE open_incidents (
                incident_id TEXT PRIMARY KEY,
                opened_at TEXT NOT NULL,
                closed_at TEXT,
                shift_id INTEGER NOT NULL,
                workshop_id INTEGER NOT NULL,
                line_id INTEGER NOT NULL,
                machine_id INTEGER NOT NULL,
                downtime_event_id INTEGER,
                severity TEXT NOT NULL,
                status TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                assigned_to TEXT NOT NULL
            );
            CREATE TABLE incident_actions (
                action_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                machine_id INTEGER,
                shift_id INTEGER,
                applied_at TEXT NOT NULL,
                performed_by TEXT NOT NULL,
                action_type TEXT NOT NULL,
                action_description TEXT NOT NULL,
                expected_effect TEXT NOT NULL,
                status TEXT NOT NULL
            );
            """
        )
        cur.executemany(
            "INSERT INTO workshops VALUES (?, ?, ?)",
            [(1, "WS-A", "Участок А"), (2, "WS-B", "Участок Б")],
        )
        cur.executemany(
            "INSERT INTO lines VALUES (?, ?, ?, ?)",
            [(1, "L-A", 1, "Линия А"), (2, "L-B", 2, "Линия Б")],
        )
        cur.executemany(
            "INSERT INTO machines VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "S-101", 1, 1, "Токарный ЧПУ", 130.0),
                (2, "S-102", 1, 1, "Обрабатывающий центр", 125.0),
                (3, "S-103", 1, 1, "Резервный центр", 110.0),
                (4, "S-204", 2, 2, "Фрезерный ЧПУ", 115.0),
            ],
        )
        cur.executemany(
            "INSERT INTO shifts VALUES (?, ?, ?, ?, ?)",
            [
                (1, "Смена 1", "day", "08:00", "20:00"),
                (2, "Смена 2", "night", "20:00", "08:00"),
                (3, "Смена 3", "day", "08:00", "20:00"),
            ],
        )
        cur.executemany(
            "INSERT INTO production_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "2026-12-08T10:00:00+03:00", 1, 1, 1, 2, 1000, 950, 30, "скол", "completed"),
                (2, "2026-12-08T22:00:00+03:00", 2, 1, 1, 2, 1000, 720, 137, "перекос подачи", "delayed"),
                (3, "2026-12-09T10:00:00+03:00", 3, 1, 1, 2, 1000, 940, 38, "мелкий брак", "completed"),
                (4, "2026-12-08T22:00:00+03:00", 2, 2, 2, 4, 900, 693, 103, "подача СОЖ", "delayed"),
            ],
        )
        cur.executemany(
            "INSERT INTO downtime_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    2,
                    1,
                    2,
                    "2026-12-08T22:30:00+03:00",
                    "2026-12-08T23:35:00+03:00",
                    65,
                    "Сбой подачи материала",
                    "Перекос заготовки на лотке конвейера",
                ),
                (
                    2,
                    4,
                    2,
                    2,
                    "2026-12-08T23:00:00+03:00",
                    "2026-12-08T23:50:00+03:00",
                    50,
                    "Падение давления СОЖ",
                    "Засорение фильтра насоса",
                ),
            ],
        )
        # Note: row 1 is line-level (machine_id=NULL for L-A), row 2 is S-204 on L-B
        cur.executemany(
            "INSERT INTO unit_economics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, None, "PROD-A", 1500.0, 900.0, 600.0, 450.0, 50000.0, 18000.0, "RUB", "2026-12-01"),
                (2, 2, 2, 4, "PROD-B", 2200.0, 1400.0, 800.0, 600.0, 60000.0, 22000.0, "RUB", "2026-12-01"),
            ],
        )
        cur.executemany(
            "INSERT INTO capacity_and_demand VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, None, 2, "PROD-A", 120.0, 1320, 1500, 1250, 250, 25, 4.5, "2026-12-W50"),
                (2, 2, 2, 4, 2, "PROD-B", 110.0, 1200, 1300, 1100, 200, 20, 3.0, "2026-12-W50"),
            ],
        )
        cur.executemany(
            "INSERT INTO production_routes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "RT-A1", "PROD-A", 1, "Черновая токарная", 1, 1, 1, 27.7, 15, 130.0),
                (2, "RT-A1", "PROD-A", 2, "Фрезерная обработка", 1, 1, 2, 36.0, 25, 100.0),
                (3, "RT-B1", "PROD-B", 1, "Фрезеровка корпуса", 2, 2, 4, 31.3, 20, 115.0),
            ],
        )
        cur.executemany(
            "INSERT INTO wip_inventory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "2026-12-08T23:00:00+03:00", 2, 1, 1, 1, "RT-A1", 1, 45, 10, 150, 122.0),
                (2, "2026-12-08T23:00:00+03:00", 2, 1, 1, 2, "RT-A1", 2, 260, 75, 180, 82.0),
                (3, "2026-12-08T23:00:00+03:00", 2, 2, 2, 4, "RT-B1", 1, 140, 40, 160, 95.0),
            ],
        )
        cur.executemany(
            "INSERT INTO open_incidents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "INC-102",
                    "2026-12-08T22:35:00+03:00",
                    None,
                    2,
                    1,
                    1,
                    2,
                    1,
                    "high",
                    "open",
                    "material_supply",
                    "Перекос лотка подачи на S-102",
                    "Простой 65 мин и рост брака до 15.99% в Смене 2",
                    "Мастер А",
                ),
                (
                    "INC-204",
                    "2026-12-08T23:10:00+03:00",
                    None,
                    2,
                    2,
                    2,
                    4,
                    2,
                    "medium",
                    "in_progress",
                    "equipment_failure",
                    "Падение давления СОЖ на S-204",
                    "Засорение фильтра насоса СОЖ",
                    "Мастер Б",
                ),
            ],
        )
        cur.executemany(
            "INSERT INTO incident_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "ACT-100",
                    "INC-102",
                    2,
                    2,
                    "2026-12-09T01:00:00+03:00",
                    "master-s102",
                    "adjustment",
                    "Очистка и юстировка направляющих лотка подачи S-102",
                    "Снижение доли брака ниже 5% и восстановление выпуска",
                    "applied",
                ),
                (
                    "ACT-200",
                    "INC-204",
                    4,
                    2,
                    "2026-12-09T02:00:00+03:00",
                    "master-b",
                    "maintenance",
                    "Замена фильтрующего элемента насоса СОЖ на S-204",
                    "Стабилизация давления СОЖ",
                    "applied",
                ),
            ],
        )
        self._conn.commit()

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        validation = self._validator.validate(sql, allowed_tables=allowed_tables or None)
        assert validation["is_valid"], f"SqlValidator rejected SQL: {validation['errors']} | SQL={sql}"
        sanitized_sql = validation["sanitized_sql"]
        self.executed_sql.append(sanitized_sql)

        cur = self._conn.cursor()
        cur.execute(sanitized_sql, dict(params or {}))
        raw_rows = cur.fetchall()
        columns = tuple(desc[0] for desc in (cur.description or ()))
        rows = tuple(dict(row) for row in raw_rows)
        return DatabaseQueryResult(columns=columns, rows=rows, row_count=len(rows), is_mocked=False)

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(
            tables={name: tuple(cols) for name, cols in self._semantic.tables.items()},
            metrics={
                name: MetricMetadata(
                    name=name,
                    formula_sql=meta["formula_sql"],
                    description=meta["description"],
                    unit=meta["unit"],
                )
                for name, meta in self._semantic.metrics.items()
            },
            business_rules=tuple(self._semantic.business_rules),
        )

    def record_incident_action(
        self,
        action: IncidentActionCreate,
        *,
        context: ToolContext,
    ) -> IncidentActionRecord:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT oi.incident_id, oi.status, m.machine_id, m.machine_code, l.line_code, w.workshop_name
            FROM open_incidents oi
            LEFT JOIN machines m ON oi.machine_id = m.machine_id
            LEFT JOIN lines l ON COALESCE(oi.line_id, m.line_id) = l.line_id
            LEFT JOIN workshops w ON COALESCE(oi.workshop_id, m.workshop_id, l.workshop_id) = w.workshop_id
            WHERE UPPER(oi.incident_id) = UPPER(?)
            """,
            (action.incident_id,),
        )
        row = cur.fetchone()
        assert row is not None
        action_id = f"ACT-{self._action_seq}"
        self._action_seq += 1
        applied_at = action.applied_at or "2026-12-09T08:30:00+03:00"
        new_status = action.new_incident_status or str(row["status"])
        cur.execute(
            "INSERT INTO incident_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                action_id,
                str(row["incident_id"]),
                row["machine_id"],
                None,
                applied_at,
                action.performed_by,
                action.action_type,
                action.action_description,
                action.expected_effect,
                "applied",
            ),
        )
        if action.new_incident_status:
            cur.execute(
                "UPDATE open_incidents SET status = ? WHERE incident_id = ?",
                (action.new_incident_status, str(row["incident_id"])),
            )
        self._conn.commit()
        return IncidentActionRecord(
            action_id=action_id,
            incident_id=str(row["incident_id"]),
            action_type=action.action_type,
            action_description=action.action_description,
            performed_by=action.performed_by,
            applied_at=applied_at,
            machine_code=action.machine_code or row["machine_code"],
            line_code=row["line_code"],
            workshop_name=row["workshop_name"],
            incident_status=new_status,
            expected_effect=action.expected_effect,
            is_mocked=False,
        )


class _Step23MockAnalytics:
    def _unimplemented(self, *args: Any, **kwargs: Any) -> AnalyticsOutput:
        raise NotImplementedError

    calculate_table = _unimplemented
    compare_periods = _unimplemented
    diagnose_anomalies = _unimplemented
    join_results = _unimplemented
    transform_table = _unimplemented
    detect_anomalies = _unimplemented
    forecast_shift_output = _unimplemented

    def run_what_if_scenario(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        p = dict(params or {})
        econ_rows = [r for t in tables for r in t.rows if "margin_per_unit" in r]
        cap_rows = [r for t in tables for r in t.rows if "remaining_demand_qty" in r]
        margin = float(econ_rows[0]["margin_per_unit"]) if econ_rows else float(p.get("assumed_unit_price", 1500)) - float(p.get("assumed_variable_cost", 900))  # noqa: E501
        cap_limit = float(cap_rows[0]["remaining_demand_qty"]) if cap_rows else float(p.get("assumed_remaining_demand_qty", 200))  # noqa: E501
        delta_min = abs(float(p.get("delta_downtime_min") or 60))
        extra_units = min(cap_limit, round(delta_min / 60.0 * 100.0))
        profit_delta = round(extra_units * margin, 2)
        scenario_name = str(p.get("scenario_name") or "Сценарий what-if")
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="extra_output",
                    label=f"Дополнительный выпуск ({scenario_name})",
                    value=extra_units,
                    unit="шт",
                ),
                AnalyticsMetricItem(
                    key="profit_delta",
                    label=f"Изменение прибыли ({scenario_name})",
                    value=profit_delta,
                    unit="руб",
                ),
            ),
            columns=("scenario_name", "extra_output", "profit_delta"),
            rows=({"scenario_name": scenario_name, "extra_output": extra_units, "profit_delta": profit_delta},),
            period="Смена 2",
        )

    def compare_scenarios(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        best = max(tables, key=lambda t: float(t.rows[0].get("profit_delta") or 0))
        best_name = str(best.rows[0].get("scenario_name") or best.result_id)
        best_profit = best.rows[0].get("profit_delta")
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="recommended_scenario",
                    label="Оптимальный сценарий",
                    value=best_name,
                    unit="",
                ),
                AnalyticsMetricItem(
                    key="best_profit_delta",
                    label="Максимальный прирост прибыли",
                    value=best_profit,
                    unit="руб",
                ),
            ),
            columns=("recommended_scenario", "best_profit_delta"),
            rows=({"recommended_scenario": best_name, "best_profit_delta": best_profit},),
        )

    def find_bottleneck(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        wip_tables = [t for t in tables if t.source_tool == "find_bottleneck:wip"]
        assert wip_tables, "Expected WIP rows from DatabasePort"
        top_wip = max(wip_tables[0].rows, key=lambda r: float(r.get("queue_wait_min") or 0))
        machine = str(top_wip.get("machine_code"))
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="bottleneck_machine",
                    label="Узкое место маршрута",
                    value=machine,
                    unit="",
                ),
                AnalyticsMetricItem(
                    key="queue_wait_min",
                    label=f"Ожидание в очереди перед {machine}",
                    value=top_wip.get("queue_wait_min"),
                    unit="мин",
                ),
            ),
            columns=("machine_code", "wip_qty", "queue_wait_min"),
            rows=(
                {
                    "machine_code": machine,
                    "wip_qty": top_wip.get("wip_qty"),
                    "queue_wait_min": top_wip.get("queue_wait_min"),
                },
            ),
        )

    def evaluate_action_effect(
        self,
        tables: Sequence[StoredResultTable],
        *,
        params: Mapping[str, JsonValue] | None = None,
        context: ToolContext,
    ) -> AnalyticsOutput:
        prod_tables = [t for t in tables if t.source_tool == "evaluate_action_effect:production"]
        act_tables = [t for t in tables if t.source_tool == "evaluate_action_effect:actions"]
        action_id = act_tables[0].rows[0]["action_id"] if act_tables else "manual"
        rows = prod_tables[0].rows if prod_tables else tables[0].rows
        actuals = [int(r["actual_qty"]) for r in rows if "actual_qty" in r]
        delta_qty = (actuals[-1] - actuals[1]) if len(actuals) >= 3 else 0
        return AnalyticsOutput(
            status="ok",
            items=(
                AnalyticsMetricItem(
                    key="action_id",
                    label="Оценённое действие",
                    value=str(action_id),
                    unit="",
                ),
                AnalyticsMetricItem(
                    key="output_recovery_qty",
                    label="Изменение выпуска после действия",
                    value=delta_qty,
                    unit="шт",
                ),
            ),
            columns=("action_id", "output_recovery_qty"),
            rows=({"action_id": str(action_id), "output_recovery_qty": delta_qty},),
        )


def test_extended_shop_floor_reference_unit_economics_and_capacity_demand() -> None:
    db = _ExtendedSqliteDatabase()
    store = _InMemoryResultStore()
    registry = ToolRegistry([GetShopFloorReferenceTool(db, result_store=store)])

    # User scoped to S-102 sees L-A line-level economics (machine_id IS NULL) and NOT S-204
    econ_res = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "unit_economics"}),
        S102_CTX,
    )
    assert econ_res.status == "ok"
    econ_rows = store.items[econ_res.result_id].rows
    assert len(econ_rows) == 1
    assert econ_rows[0]["product_code"] == "PROD-A"
    assert econ_rows[0]["margin_per_unit"] == 600.0
    assert any("цена 1500" in str(f.value) for f in econ_res.facts)

    cap_res = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "capacity_and_demand"}),
        S102_CTX,
    )
    assert cap_res.status == "ok"
    cap_rows = store.items[cap_res.result_id].rows
    assert len(cap_rows) == 1
    assert cap_rows[0]["remaining_demand_qty"] == 250
    assert any("остаточный спрос 250 шт" in str(f.value) for f in cap_res.facts)

    all_res = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "all"}),
        UNRESTRICTED_CTX,
    )
    assert all_res.status == "ok"
    ref_types = {r.get("ref_type") for r in store.items[all_res.result_id].rows}
    assert {"equipment", "lines", "workshops", "shift_calendar", "unit_economics", "capacity_and_demand"} <= ref_types

    # Forbidden machine request
    forbidden = registry.execute(
        ToolCall(
            name="get_shop_floor_reference",
            arguments={"reference_type": "unit_economics", "machine_code": "S-204"},
        ),
        S102_CTX,
    )
    assert forbidden.status == "forbidden"


def test_what_if_scenario_compare_scenarios_and_find_bottleneck() -> None:
    db = _ExtendedSqliteDatabase()
    store = _InMemoryResultStore()
    analytics = _Step23MockAnalytics()
    kb = KnowledgeBaseService.from_directory(KB_DIR)
    registry = build_default_registry(
        kb=kb,
        db=db,
        result_store=store,
        analytics=analytics,
    )
    assert len(registry) == 19  # includes RecordIncidentActionTool via _ExtendedSqliteDatabase

    prod = registry.execute(
        ToolCall(name="get_production_metrics", arguments={"machine_code": "S-102", "shift_name": "Смена 2"}),
        S102_CTX,
    )
    econ = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "unit_economics"}),
        S102_CTX,
    )
    cap = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "capacity_and_demand"}),
        S102_CTX,
    )
    assert prod.status == "ok" and econ.status == "ok" and cap.status == "ok"

    scen1 = registry.execute(
        ToolCall(
            name="run_what_if_scenario",
            arguments={
                "result_ids": [prod.result_id, econ.result_id, cap.result_id],
                "scenario_name": "Сокращение простоя на 1 час",
                "scenario_type": "reduce_downtime",
                "target_machine": "S-102",
                "delta_downtime_min": -60,
            },
        ),
        S102_CTX,
    )
    assert scen1.status == "ok"
    assert scen1.kind == "scenario"
    assert scen1.facts[0].value == 100
    assert scen1.facts[1].value == 60000.0

    scen2 = registry.execute(
        ToolCall(
            name="run_what_if_scenario",
            arguments={
                "result_ids": [prod.result_id, econ.result_id, cap.result_id],
                "scenario_name": "Сокращение простоя на 2 часа",
                "scenario_type": "reduce_downtime",
                "target_machine": "S-102",
                "delta_downtime_min": -120,
            },
        ),
        S102_CTX,
    )
    assert scen2.status == "ok"
    assert scen2.facts[1].value == 120000.0

    comp = registry.execute(
        ToolCall(
            name="compare_scenarios",
            arguments={"result_ids": [scen1.result_id, scen2.result_id], "criterion": "profit"},
        ),
        S102_CTX,
    )
    assert comp.status == "ok"
    assert comp.kind == "scenario"
    assert comp.facts[0].value == "Сокращение простоя на 2 часа"

    bn = registry.execute(
        ToolCall(name="find_bottleneck", arguments={"workshop_name": "Участок А"}),
        WSA_CTX,
    )
    assert bn.status == "ok"
    assert bn.kind == "diagnosis"
    assert bn.facts[0].value == "S-102"
    assert bn.result_id in store.items

    bn_forbidden = registry.execute(
        ToolCall(name="find_bottleneck", arguments={"machine_code": "S-204"}),
        S102_CTX,
    )
    assert bn_forbidden.status == "forbidden"


def test_incidents_workflow_get_record_and_evaluate_effect() -> None:
    db = _ExtendedSqliteDatabase()
    store = _InMemoryResultStore()
    analytics = _Step23MockAnalytics()
    registry = build_default_registry(db=db, result_store=store, analytics=analytics)

    open_res = registry.execute(
        ToolCall(name="get_open_incidents", arguments={"status": "all_active"}),
        WSA_CTX,
    )
    assert open_res.status == "ok"
    inc_rows = store.items[open_res.result_id].rows
    assert [r["incident_id"] for r in inc_rows] == ["INC-102"]
    assert inc_rows[0]["action_count"] == 1

    # Out-of-scope lookup by incident_id must return forbidden
    forbidden_inc = registry.execute(
        ToolCall(name="get_open_incidents", arguments={"incident_id": "INC-204"}),
        S102_CTX,
    )
    assert forbidden_inc.status == "forbidden"

    # Record a new foreman action card
    rec_res = registry.execute(
        ToolCall(
            name="record_incident_action",
            arguments={
                "incident_id": "INC-102",
                "action_type": "reallocation",
                "action_description": "Перераспределение срочной партии на S-103 на время отладки лотка",
                "expected_effect": "Снижение отставания от плана до <5%",
                "new_incident_status": "mitigated",
            },
        ),
        S102_CTX,
    )
    assert rec_res.status == "ok"
    assert rec_res.kind == "query"
    assert any("ACT-101" in f.label for f in rec_res.facts)
    assert any(f.value == "mitigated" for f in rec_res.facts)
    assert rec_res.result_id in store.items

    # Out-of-scope write must be forbidden
    forbidden_rec = registry.execute(
        ToolCall(
            name="record_incident_action",
            arguments={
                "incident_id": "INC-204",
                "action_type": "repair",
                "action_description": "Попытка записи на чужой участок",
            },
        ),
        S102_CTX,
    )
    assert forbidden_rec.status == "forbidden"

    # Missing incident -> no_data
    missing_rec = registry.execute(
        ToolCall(
            name="record_incident_action",
            arguments={
                "incident_id": "INC-999",
                "action_type": "repair",
                "action_description": "Несуществующий инцидент",
            },
        ),
        UNRESTRICTED_CTX,
    )
    assert missing_rec.status == "no_data"

    # Evaluate action effect directly from DB by action_id
    eval_res = registry.execute(
        ToolCall(name="evaluate_action_effect", arguments={"action_id": "ACT-100"}),
        S102_CTX,
    )
    assert eval_res.status == "ok"
    assert eval_res.kind == "diagnosis"
    assert eval_res.facts[0].value == "ACT-100"
    assert eval_res.facts[1].value == 220

    # Evaluate action effect for out-of-scope action_id -> forbidden
    eval_forbidden = registry.execute(
        ToolCall(name="evaluate_action_effect", arguments={"action_id": "ACT-200"}),
        S102_CTX,
    )
    assert eval_forbidden.status == "forbidden"

    # Fallback evaluation using pre-fetched result_ids with Read-only metrics tool
    metrics_res = ToolRegistry([GetProductionMetricsTool(db, result_store=store)]).execute(
        ToolCall(name="get_production_metrics", arguments={"machine_code": "S-102"}),
        S102_CTX,
    )
    eval_by_ref = registry.execute(
        ToolCall(name="evaluate_action_effect", arguments={"result_ids": [metrics_res.result_id]}),
        S102_CTX,
    )
    assert eval_by_ref.status == "ok"


def test_step23_backwards_compat_6table_db_and_what_if_assumptions() -> None:
    class _SixTableDb:
        def execute_query(self, sql, params=None, *, allowed_tables=(), limit=None) -> DatabaseQueryResult:
            return DatabaseQueryResult(columns=(), rows=())

        def get_schema_snapshot(self) -> SchemaSnapshot:
            semantic = SemanticLayer()
            core_tables = ("workshops", "lines", "machines", "shifts", "production_metrics", "downtime_events")
            return SchemaSnapshot(tables={name: tuple(semantic.tables[name]) for name in core_tables})

    store = _InMemoryResultStore()
    store.save_result(
        StoredResultTable(
            result_id="base_m",
            columns=("machine_code", "actual_qty"),
            rows=({"machine_code": "S-102", "actual_qty": 720},),
            period="Смена 2",
        ),
        context=S102_CTX,
    )
    analytics = _Step23MockAnalytics()
    registry = build_default_registry(db=_SixTableDb(), result_store=store, analytics=analytics)

    # Explicit unit_economics on 6-table DB fails cleanly via require_tables
    missing_econ = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "unit_economics"}),
        UNRESTRICTED_CTX,
    )
    assert missing_econ.status == "failed"
    assert any("unit_economics" in note for note in missing_econ.notes)

    # Explicit what-if assumptions work even before unit_economics / capacity_and_demand exist
    scen_assumed = registry.execute(
        ToolCall(
            name="run_what_if_scenario",
            arguments={
                "result_ids": ["base_m"],
                "scenario_name": "Сценарий с допущениями",
                "scenario_type": "reduce_downtime",
                "delta_downtime_min": -90,
                "assumed_unit_price": 2000,
                "assumed_variable_cost": 1200,
                "assumed_remaining_demand_qty": 120,
            },
        ),
        S102_CTX,
    )
    assert scen_assumed.status == "ok"
    assert scen_assumed.kind == "scenario"
    assert scen_assumed.facts[0].value == 120
    assert scen_assumed.facts[1].value == 96000.0
