from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from backend.llm.contracts import ToolCall, ToolContext
from backend.rag import KnowledgeBaseService
from backend.tools.sql.semantic_layer import SemanticLayer
from backend.tools.sql.sql_executor import SqlExecutor
from backend.tools.sql.sql_validator import SqlValidator
from backend.tools import (
    DatabaseQueryResult,
    DescribeMetricTool,
    GetDowntimeEventsTool,
    GetEventTimelineTool,
    GetProductionMetricsTool,
    GetShopFloorReferenceTool,
    MetricMetadata,
    SchemaSnapshot,
    SearchDocsTool,
    StoredResultTable,
    ToolRegistry,
)

KB_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge_base"
UNRESTRICTED_CTX = ToolContext(run_id="run-1", principal_id="lead-1", scope_ids=())
S102_CTX = ToolContext(run_id="run-1", principal_id="op-1", scope_ids=("S-102",))
WSA_CTX = ToolContext(run_id="run-1", principal_id="master-a", scope_ids=("WS-A",))


class _InMemoryResultStore:
    def __init__(self) -> None:
        self.items: dict[str, StoredResultTable] = {}

    def get_result(self, result_id: str, *, context: ToolContext | None = None) -> StoredResultTable | None:
        return self.items.get(result_id)

    def save_result(self, table: StoredResultTable, *, context: ToolContext | None = None) -> None:
        self.items[table.result_id] = table


class _SqliteSemanticDatabase:
    """In-memory SQLite DB with the six core tables and SQL validation."""

    def __init__(self) -> None:
        self._semantic = SemanticLayer()
        self.executed_sql: list[str] = []
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self._seed()
        self._tables = {
            table["name"]: tuple(
                column["name"]
                for column in self._conn.execute("SELECT name FROM pragma_table_info(?) ORDER BY cid", (table["name"],))
            )
            for table in self._conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
        }
        self._validator = SqlValidator(allowed_tables=self._tables)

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
            """
        )
        cur.executemany(
            "INSERT INTO workshops VALUES (?, ?, ?)",
            [
                (1, "WS-A", "Участок А"),
                (2, "WS-B", "Участок Б"),
            ],
        )
        cur.executemany(
            "INSERT INTO lines VALUES (?, ?, ?, ?)",
            [
                (1, "L-A", 1, "Линия А"),
                (2, "L-B", 2, "Линия Б"),
            ],
        )
        cur.executemany(
            "INSERT INTO machines VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "S-101", 1, 1, "Токарный ЧПУ", 130.0),
                (2, "S-102", 1, 1, "Обрабатывающий центр", 125.0),
                (3, "S-103", 1, 1, "Резервный центр", 110.0),
                (4, "S-201", 2, 2, "Финишный модуль", 120.0),
                (5, "S-204", 2, 2, "Фрезерный ЧПУ", 115.0),
            ],
        )
        cur.executemany(
            "INSERT INTO shifts VALUES (?, ?, ?, ?, ?)",
            [
                (1, "Смена 1", "day", "08:00", "20:00"),
                (2, "Смена 2", "night", "20:00", "08:00"),
                (3, "Смена 3", "day", "08:00", "20:00"),
                (4, "Смена 4", "night", "20:00", "08:00"),
                (5, "Смена 5", "day", "08:00", "20:00"),
            ],
        )
        cur.executemany(
            "INSERT INTO production_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "2026-12-08T10:00:00+03:00", 1, 1, 1, 1, 1000, 960, 40, "скол кромки", "active"),
                (2, "2026-12-08T22:00:00+03:00", 2, 1, 1, 2, 1000, 720, 137, "перекос подачи", "delayed"),
                (3, "2026-12-09T10:00:00+03:00", 3, 2, 2, 4, 900, 880, 27, "мелкий брак", "completed"),
                (4, "2026-12-09T22:00:00+03:00", 4, 2, 2, 5, 900, 693, 103, "подача СОЖ", "delayed"),
                (5, "2026-12-10T10:00:00+03:00", 5, 1, 1, 3, 800, 790, 10, None, "active"),
            ],
        )
        cur.executemany(
            "INSERT INTO downtime_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    1,
                    1,
                    1,
                    "2026-12-08T11:00:00+03:00",
                    "2026-12-08T11:15:00+03:00",
                    15,
                    "Микроостанов датчика",
                    "Очистка оптики",
                ),
                (
                    2,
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
                    3,
                    5,
                    2,
                    4,
                    "2026-12-09T23:00:00+03:00",
                    "2026-12-09T23:50:00+03:00",
                    50,
                    "Падение давления СОЖ",
                    "Засорение фильтра насоса",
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
        return DatabaseQueryResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            is_mocked=False,
        )

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(
            tables=self._tables,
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


class _MockedSqlExecutorDatabase:
    """Simulates a mocked SqlExecutor returning unfiltered mock_rows."""

    def __init__(self) -> None:
        self._semantic = SemanticLayer()
        self._executor = SqlExecutor(mock_rows=[
            {
                "machine_code": "S-101",
                "workshop_name": "Участок А",
                "planned_qty": 1000,
                "actual_qty": 960,
                "defect_qty": 40,
            },
            {
                "machine_code": "S-102",
                "workshop_name": "Участок А",
                "planned_qty": 1000,
                "actual_qty": 720,
                "defect_qty": 137,
            },
            {
                "machine_code": "S-204",
                "workshop_name": "Участок Б",
                "planned_qty": 900,
                "actual_qty": 693,
                "defect_qty": 103,
            },
        ])

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        if "FROM machines" in sql:
            return DatabaseQueryResult(
                columns=("machine_code", "line_code", "workshop_code", "workshop_name"),
                rows=[
                    {
                        "machine_code": "S-101",
                        "line_code": "L-A",
                        "workshop_code": "WS-A",
                        "workshop_name": "Участок А",
                    },
                    {
                        "machine_code": "S-102",
                        "line_code": "L-A",
                        "workshop_code": "WS-A",
                        "workshop_name": "Участок А",
                    },
                    {
                        "machine_code": "S-204",
                        "line_code": "L-B",
                        "workshop_code": "WS-B",
                        "workshop_name": "Участок Б",
                    },
                ],
                is_mocked=True,
            )
        raw = self._executor.execute(sql, dict(params or {}))
        return DatabaseQueryResult(
            columns=tuple(raw["columns"]),
            rows=raw["rows"],
            row_count=raw["row_count"],
            execution_time_ms=raw["execution_time_ms"],
            is_mocked=True,
        )

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return SchemaSnapshot(
            tables={name: tuple(cols) for name, cols in self._semantic.tables.items()},
            metrics={},
            business_rules=(),
        )


@pytest.fixture(scope="module")
def kb_service() -> KnowledgeBaseService:
    return KnowledgeBaseService.from_directory(KB_DIR)


def test_search_docs_tool_enforces_scope_and_returns_knowledge_sources(
    kb_service: KnowledgeBaseService,
) -> None:
    db = _SqliteSemanticDatabase()
    tool = SearchDocsTool(kb_service, db=db)
    registry = ToolRegistry([tool])

    res = registry.execute(
        ToolCall(
            name="search_docs",
            arguments={"query": "сбой подачи материала конвейер", "doc_type": "incidents_log", "top_k": 3},
        ),
        WSA_CTX,
    )
    assert res.status == "ok"
    assert res.kind == "knowledge"
    assert len(res.facts) >= 1
    assert all(fact.source_ids for fact in res.facts)
    assert any("INC-2026" in src for fact in res.facts for src in fact.source_ids)

    forbidden = registry.execute(
        ToolCall(name="search_docs", arguments={"query": "простой", "machine_code": "S-204"}),
        S102_CTX,
    )
    assert forbidden.status == "forbidden"

    no_data = registry.execute(
        ToolCall(name="search_docs", arguments={"query": "квантовый термоядерный реактор"}),
        UNRESTRICTED_CTX,
    )
    assert no_data.status == "no_data"


def test_get_production_metrics_kpis_ranking_shifts_and_store() -> None:
    db = _SqliteSemanticDatabase()
    store = _InMemoryResultStore()
    registry = ToolRegistry([GetProductionMetricsTool(db, result_store=store)])

    res_last5 = registry.execute(
        ToolCall(
            name="get_production_metrics",
            arguments={"last_n_shifts": 5, "sort_by": "plan_deviation_pct", "sort_order": "asc"},
        ),
        UNRESTRICTED_CTX,
    )
    assert res_last5.status == "ok"
    assert res_last5.result_id in store.items
    stored = store.items[res_last5.result_id]
    assert len(stored.rows) == 5
    assert stored.rows[0]["machine_code"] == "S-102"
    assert stored.rows[0]["plan_deviation_pct"] == -28.0
    assert any("Отклонение от плана (итого)" in f.label for f in res_last5.facts)

    res_night = registry.execute(
        ToolCall(
            name="get_production_metrics",
            arguments={"shift_type": "night", "group_by": ["machine"], "sort_by": "defect_rate_pct", "limit": 2},
        ),
        UNRESTRICTED_CTX,
    )
    assert res_night.status == "incomplete"  # limit=2 matched 2 rows -> truncated coverage check
    night_rows = store.items[res_night.result_id].rows
    assert [r["machine_code"] for r in night_rows] == ["S-102", "S-204"]

    res_single = registry.execute(
        ToolCall(
            name="get_production_metrics",
            arguments={"machine_code": "S-102", "shift_name": "Смена 2"},
        ),
        S102_CTX,
    )
    assert res_single.status == "ok"
    assert any(f.value == 15.99 and f.unit == "%" for f in res_single.facts)

    res_forbidden = registry.execute(
        ToolCall(name="get_production_metrics", arguments={"machine_code": "S-204"}),
        S102_CTX,
    )
    assert res_forbidden.status == "forbidden"

    res_empty = registry.execute(
        ToolCall(name="get_production_metrics", arguments={"shift_name": "Смена 99"}),
        UNRESTRICTED_CTX,
    )
    assert res_empty.status == "no_data"


def test_get_production_metrics_filters_mocked_sql_executor_by_scope() -> None:
    db = _MockedSqlExecutorDatabase()
    store = _InMemoryResultStore()
    registry = ToolRegistry([GetProductionMetricsTool(db, result_store=store)])

    res = registry.execute(
        ToolCall(name="get_production_metrics", arguments={"group_by": ["workshop"]}),
        WSA_CTX,
    )
    assert res.status == "ok"
    assert any("mock" in note for note in res.notes)
    rows = store.items[res.result_id].rows
    assert len(rows) == 1
    assert rows[0]["workshop_name"] == "Участок А"
    assert rows[0]["planned_qty"] == 2000
    assert rows[0]["actual_qty"] == 1680


def test_get_downtime_events_long_filter_grouping_and_scope() -> None:
    db = _SqliteSemanticDatabase()
    store = _InMemoryResultStore()
    registry = ToolRegistry([GetDowntimeEventsTool(db, result_store=store)])

    long_res = registry.execute(
        ToolCall(name="get_downtime_events", arguments={"only_long_downtimes": True}),
        UNRESTRICTED_CTX,
    )
    assert long_res.status == "ok"
    rows = store.items[long_res.result_id].rows
    assert len(rows) == 2
    assert all(int(r["duration_min"]) > 30 for r in rows)

    grouped_res = registry.execute(
        ToolCall(
            name="get_downtime_events",
            arguments={"group_by": ["machine", "reason"], "reason": "подачи"},
        ),
        WSA_CTX,
    )
    assert grouped_res.status == "ok"
    g_rows = store.items[grouped_res.result_id].rows
    assert len(g_rows) == 1
    assert g_rows[0]["machine_code"] == "S-102"
    assert g_rows[0]["total_downtime_min"] == 65

    forbidden = registry.execute(
        ToolCall(name="get_downtime_events", arguments={"machine_code": "S-204"}),
        S102_CTX,
    )
    assert forbidden.status == "forbidden"


def test_get_shop_floor_reference_sections_and_scope() -> None:
    db = _SqliteSemanticDatabase()
    store = _InMemoryResultStore()
    registry = ToolRegistry([GetShopFloorReferenceTool(db, result_store=store)])

    eq_res = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "equipment"}),
        S102_CTX,
    )
    assert eq_res.status == "ok"
    eq_rows = store.items[eq_res.result_id].rows
    assert [r["machine_code"] for r in eq_rows] == ["S-102"]
    assert eq_rows[0]["max_capacity_per_hour"] == 125.0

    shift_res = registry.execute(
        ToolCall(
            name="get_shop_floor_reference",
            arguments={"reference_type": "shift_calendar", "shift_type": "night"},
        ),
        S102_CTX,
    )
    assert shift_res.status == "ok"
    shift_rows = store.items[shift_res.result_id].rows
    assert [r["shift_name"] for r in shift_rows] == ["Смена 2", "Смена 4"]

    all_res = registry.execute(
        ToolCall(name="get_shop_floor_reference", arguments={"reference_type": "all"}),
        WSA_CTX,
    )
    assert all_res.status == "ok"
    all_rows = store.items[all_res.result_id].rows
    assert {row["ref_type"] for row in all_rows} == {"equipment", "lines", "workshops", "shift_calendar"}
    assert {row["workshop_code"] for row in all_rows if "workshop_code" in row} == {"WS-A"}


def test_get_event_timeline_merges_production_and_downtime_chronologically() -> None:
    db = _SqliteSemanticDatabase()
    store = _InMemoryResultStore()
    registry = ToolRegistry([GetEventTimelineTool(db, result_store=store)])

    res = registry.execute(
        ToolCall(name="get_event_timeline", arguments={"workshop_name": "Участок А"}),
        WSA_CTX,
    )
    assert res.status == "ok"
    rows = store.items[res.result_id].rows
    times = [str(r["event_time"]) for r in rows]
    assert times == sorted(times)
    assert {r["event_type"] for r in rows} == {"production", "downtime"}


def test_describe_metric_exposes_enum_and_returns_semantic_layer_metadata() -> None:
    db = _SqliteSemanticDatabase()
    tool = DescribeMetricTool(db)
    registry = ToolRegistry([tool])

    spec = registry.list_specs(UNRESTRICTED_CTX)[0]
    expected_metrics = [
        "avg_queue_wait_min",
        "defect_rate_pct",
        "plan_deviation_pct",
        "total_downtime_min",
        "total_wip_qty",
    ]
    assert spec.parameters["properties"]["metric_name"]["enum"] == [*expected_metrics, "all"]

    res = registry.execute(
        ToolCall(name="describe_metric", arguments={"metric_name": "defect_rate_pct"}),
        UNRESTRICTED_CTX,
    )
    assert res.status == "ok"
    assert any(f.value == "%" for f in res.facts)
    assert any("NULLIF" in str(f.value) for f in res.facts)

    all_res = registry.execute(
        ToolCall(name="describe_metric", arguments={"metric_name": "all"}),
        UNRESTRICTED_CTX,
    )
    assert all_res.status == "ok"
    metric_sources = {
        source_id
        for fact in all_res.facts
        for source_id in fact.source_ids
        if source_id.startswith("semantic_layer:metrics:")
    }
    assert metric_sources == {f"semantic_layer:metrics:{name}" for name in expected_metrics}
