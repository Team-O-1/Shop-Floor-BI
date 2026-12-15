from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from backend.llm.contracts import (
    SqlCandidate,
    SqlRequest,
    ToolContext,
)
from backend.tools.sql.core_db_creation import create_core_tables, seed_core_tables
from backend.tools.sql.extended_db_creation import init_tables, seed_sample_data
from backend.tools.sql.semantic_layer import (
    DEFAULT_BUSINESS_RULES,
    DEFAULT_METRICS,
    SemanticLayer,
)
from backend.tools.sql.sql_executor import SqlExecutor
from backend.tools.sql.sql_validator import SqlValidator
from backend.tools.sql_tool import SqlQueryTool


def prepare_own_db(db_path: Path) -> Path:
    if db_path.exists():
        db_path.unlink()

    with closing(sqlite3.connect(db_path)) as conn:
        create_core_tables(conn)
        seed_core_tables(conn)
        init_tables(conn)
        seed_sample_data(conn)
        conn.commit()
    return db_path


def prepare_external_db(db_path: Path) -> Path:
    if db_path.exists():
        db_path.unlink()

    ddl = """
    CREATE TABLE work_centers (
        wc_id INTEGER PRIMARY KEY AUTOINCREMENT,
        wc_title TEXT NOT NULL,
        area_name TEXT NOT NULL
    );

    CREATE TABLE output_journal (
        entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        wc_id INTEGER REFERENCES work_centers(wc_id),
        shift_label TEXT NOT NULL,
        target_units INTEGER NOT NULL,
        good_units INTEGER NOT NULL,
        scrap_units INTEGER NOT NULL
    );

    CREATE TABLE stop_logs (
        stop_id INTEGER PRIMARY KEY AUTOINCREMENT,
        wc_id INTEGER REFERENCES work_centers(wc_id),
        shift_label TEXT NOT NULL,
        stopped_minutes INTEGER NOT NULL,
        cause_code TEXT NOT NULL
    );
    """

    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(ddl)
        conn.executemany(
            "INSERT INTO work_centers (wc_title, area_name) VALUES (?, ?)",
            [
                ("CNC-Alpha", "Цех №2"),
                ("Press-Beta", "Цех №2"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO output_journal (
                ts, wc_id, shift_label, target_units, good_units, scrap_units
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("2026-12-11T09:00:00", 1, "Day", 300, 285, 15),
                ("2026-12-11T09:00:00", 2, "Day", 250, 210, 25),
            ],
        )
        conn.execute(
            """
            INSERT INTO stop_logs (wc_id, shift_label, stopped_minutes, cause_code)
            VALUES (?, ?, ?, ?)
            """,
            (2, "Day", 40, "tooling"),
        )
        conn.commit()
    return db_path


def introspect_sqlite_schema(
    db_path: Path,
) -> tuple[dict[str, list[str]], list[dict[str, str]]]:
    tables: dict[str, list[str]] = {}
    relations: list[dict[str, str]] = []

    with closing(sqlite3.connect(db_path)) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            ORDER BY name
            """
        )
        table_names = [row[0] for row in cur.fetchall()]

        for tbl in table_names:
            cur.execute(f"PRAGMA table_info({tbl})")
            tables[tbl] = [row[1] for row in cur.fetchall()]

            cur.execute(f"PRAGMA foreign_key_list({tbl})")
            for fk in cur.fetchall():
                ref_table, from_col, to_col = fk[2], fk[3], fk[4]
                relations.append(
                    {
                        "left_table": tbl,
                        "right_table": ref_table,
                        "join_type": "LEFT",
                        "on_condition": f"{tbl}.{from_col} = {ref_table}.{to_col}",
                    }
                )

    return tables, relations


def build_external_semantic(db_path: Path) -> SemanticLayer:
    tables, relations = introspect_sqlite_schema(db_path)
    external_metrics = {
        "external_defect_rate_pct": {
            "formula_sql": (
                "ROUND(100.0 * COALESCE(SUM(scrap_units), 0) / "
                "NULLIF(COALESCE(SUM(good_units), 0) + COALESCE(SUM(scrap_units), 0), 0), 2)"
            ),
            "description": (
                "Доля брака во внешней БД: "
                "scrap_units / (good_units + scrap_units) * 100"
            ),
            "unit": "%",
        },
        "external_stop_minutes": {
            "formula_sql": "COALESCE(SUM(stopped_minutes), 0)",
            "description": "Суммарные простои во внешней БД (мин)",
            "unit": "min",
        },
        **DEFAULT_METRICS,
    }
    external_rules = [
        *DEFAULT_BUSINESS_RULES,
        (
            "Схема выгружена из внешней БД: используй только существующие "
            "таблицы и колонки из TABLES."
        ),
    ]
    return SemanticLayer(
        tables=tables,
        relations=relations,
        metrics=external_metrics,
        business_rules=external_rules,
    )


def _build_sql_tool(
    *,
    semantic: SemanticLayer,
    candidates: dict[str, SqlCandidate],
    executor: SqlExecutor,
    max_retries: int = 1,
) -> SqlQueryTool:
    generator = SimpleNamespace(generate=lambda req: candidates[req.question])
    return SqlQueryTool(
        semantic_layer=semantic,
        sql_generator=generator,
        sql_validator=SqlValidator(allowed_tables=set(semantic.tables.keys())),
        sql_executor=executor,
        sql_request_cls=SqlRequest,
        dialect="sqlite",
        max_retries=max_retries,
    )


def run_own_db_suite(db_path: Path) -> None:
    print("\n================ СЦЕНАРИЙ 1: СВОЯ БД (CORE + EXTENDED) ================")
    prepare_own_db(db_path)
    semantic = SemanticLayer()

    for title, flt in [
        ("Без фильтров", {}),
        ("What-if и экономика", {"what_if": True}),
        ("Узкие места и НЗП", {"bottleneck": True, "wip": True}),
        ("Инциденты", {"incidents": True}),
    ]:
        ctx = semantic.get_schema_context(flt)
        print(f"  SemanticLayer [{title}]: {list(ctx['tables'].keys())}")

    q_valid_metrics = "Выпуск, брак и простои по станкам"
    q_valid_wip = "НЗП и пропускная способность по маршруту RT-A1"
    q_no_data = "Простои за несуществующую смену"
    q_bad_sql = "DROP TABLE production_metrics"
    q_bad_tbl = "SELECT * FROM unknown_table"

    metrics_cols = (
        "shift_name",
        "workshop_name",
        "line_code",
        "machine_code",
        "planned_qty",
        "actual_qty",
        "defect_qty",
        "defect_rate_pct",
        "plan_deviation_pct",
        "downtime_min",
    )
    wip_cols = (
        "machine_id",
        "wip_qty",
        "queue_wait_min",
        "buffer_limit_qty",
        "actual_throughput_per_hour",
        "nominal_capacity_per_hour",
    )
    no_data_cols = ("shift_name", "actual_qty")

    script_map = {
        q_valid_metrics: SqlCandidate(
            sql=(
                "SELECT s.shift_name, w.workshop_name, l.line_code, m.machine_code, "
                "pm.planned_qty, pm.actual_qty, pm.defect_qty, "
                "ROUND(100.0 * pm.defect_qty / NULLIF(pm.actual_qty + pm.defect_qty, 0), 2) AS defect_rate_pct, "
                "ROUND(100.0 * (pm.actual_qty - pm.planned_qty) / NULLIF(pm.planned_qty, 0), 2) AS plan_deviation_pct, "
                "COALESCE(de.duration_min, 0) AS downtime_min "
                "FROM production_metrics pm "
                "LEFT JOIN shifts s ON pm.shift_id = s.shift_id "
                "LEFT JOIN workshops w ON pm.workshop_id = w.workshop_id "
                "LEFT JOIN lines l ON pm.line_id = l.line_id "
                "LEFT JOIN machines m ON pm.machine_id = m.machine_id "
                "LEFT JOIN downtime_events de "
                "ON de.machine_id = pm.machine_id AND de.shift_id = pm.shift_id"
            ),
            parameters=(),
            columns=metrics_cols,
        ),
        q_valid_wip: SqlCandidate(
            sql=(
                "SELECT wi.machine_id, wi.wip_qty, wi.queue_wait_min, "
                "wi.buffer_limit_qty, wi.actual_throughput_per_hour, "
                "pr.nominal_capacity_per_hour "
                "FROM wip_inventory wi "
                "LEFT JOIN production_routes pr "
                "ON wi.route_code = pr.route_code AND wi.step_order = pr.step_order "
                "WHERE wi.route_code = 'RT-A1'"
            ),
            parameters=(),
            columns=wip_cols,
        ),
        q_no_data: SqlCandidate(
            sql=(
                "SELECT s.shift_name, pm.actual_qty "
                "FROM production_metrics pm "
                "JOIN shifts s ON pm.shift_id = s.shift_id "
                "WHERE s.shift_name = 'Смена 99 (несуществующая)'"
            ),
            parameters=(),
            columns=no_data_cols,
        ),
        q_bad_sql: SqlCandidate(
            sql=q_bad_sql,
            parameters=(),
            columns=(),
        ),
        q_bad_tbl: SqlCandidate(
            sql=q_bad_tbl,
            parameters=(),
            columns=(),
        ),
    }

    executor = SqlExecutor(db_connection_factory=lambda: sqlite3.connect(db_path))
    sql_tool = _build_sql_tool(
        semantic=semantic,
        candidates=script_map,
        executor=executor,
        max_retries=1,
    )
    context = ToolContext(run_id=f"own_{uuid4().hex[:8]}", principal_id="qa_own")

    r1 = sql_tool.execute({"question": q_valid_metrics}, context)
    print(f"  [ВАЛИДНЫЙ метрики] status={r1.status}, facts={len(r1.facts)}, notes={r1.notes}")
    assert r1.status == "ok" and r1.facts

    r2 = sql_tool.execute({"question": q_valid_wip, "filters": {"wip": True}}, context)
    print(f"  [ВАЛИДНЫЙ НЗП] status={r2.status}, facts={len(r2.facts)}, notes={r2.notes}")
    assert r2.status == "ok" and r2.facts

    r3 = sql_tool.execute({"question": q_no_data}, context)
    print(f"  [NO_DATA] status={r3.status}, notes={r3.notes}")
    assert r3.status == "no_data"

    r4 = sql_tool.execute({"question": q_bad_sql}, context)
    print(f"  [НЕВАЛИДНЫЙ DROP] status={r4.status}, notes={r4.notes}")
    assert r4.status == "failed"

    r5 = sql_tool.execute({"question": q_bad_tbl}, context)
    print(f"  [НЕВАЛИДНЫЙ таблица] status={r5.status}, notes={r5.notes}")
    assert r5.status == "failed"


def run_external_db_suite(db_path: Path) -> None:
    print("\n================ СЦЕНАРИЙ 2: ВНЕШНЯЯ СЛУЧАЙНАЯ БД ================")
    prepare_external_db(db_path)
    semantic = build_external_semantic(db_path)
    print("  Таблицы внешней БД:", list(semantic.tables.keys()))

    q_valid = "Показатели по участкам и простоям во внешней БД"
    q_no_data = "Показатели за несуществующую смену NightShiftX"
    q_bad_col = "Запрос с несуществующей колонкой во внешней БД"
    q_forbidden = "Попытка удалить строки из внешней БД"

    ext_valid_cols = (
        "wc_title",
        "area_name",
        "shift_label",
        "target_units",
        "good_units",
        "scrap_units",
        "stopped_minutes",
    )
    ext_no_data_cols = ("wc_title", "good_units")

    script_map = {
        q_valid: SqlCandidate(
            sql=(
                "SELECT wc.wc_title, wc.area_name, oj.shift_label, "
                "oj.target_units, oj.good_units, oj.scrap_units, "
                "COALESCE(sl.stopped_minutes, 0) AS stopped_minutes "
                "FROM output_journal oj "
                "LEFT JOIN work_centers wc ON oj.wc_id = wc.wc_id "
                "LEFT JOIN stop_logs sl "
                "ON oj.wc_id = sl.wc_id AND oj.shift_label = sl.shift_label"
            ),
            parameters=(),
            columns=ext_valid_cols,
        ),
        q_no_data: SqlCandidate(
            sql=(
                "SELECT wc.wc_title, oj.good_units "
                "FROM output_journal oj "
                "LEFT JOIN work_centers wc ON oj.wc_id = wc.wc_id "
                "WHERE oj.shift_label = 'NightShiftX'"
            ),
            parameters=(),
            columns=ext_no_data_cols,
        ),
        q_bad_col: SqlCandidate(
            sql="SELECT nonexistent_col FROM output_journal",
            parameters=(),
            columns=("nonexistent_col",),
        ),
        q_forbidden: SqlCandidate(
            sql="DELETE FROM output_journal",
            parameters=(),
            columns=(),
        ),
    }

    executor = SqlExecutor(db_connection_factory=lambda: sqlite3.connect(db_path))
    executor.LABEL_MAP.update(
        {
            "target_units": "План (внеш. БД)",
            "good_units": "Годные изделия (внеш. БД)",
            "scrap_units": "Брак (внеш. БД)",
            "stopped_minutes": "Простои (внеш. БД)",
        }
    )
    executor.UNIT_MAP.update(
        {
            "target_units": "шт",
            "good_units": "шт",
            "scrap_units": "шт",
            "stopped_minutes": "мин",
        }
    )
    sql_tool = _build_sql_tool(
        semantic=semantic,
        candidates=script_map,
        executor=executor,
        max_retries=0,
    )
    context = ToolContext(run_id=f"ext_{uuid4().hex[:8]}", principal_id="qa_ext")

    r1 = sql_tool.execute({"question": q_valid}, context)
    print(f"  [ВАЛИДНЫЙ внеш. БД] status={r1.status}, facts={len(r1.facts)}, notes={r1.notes}")
    assert r1.status == "ok" and r1.facts

    r2 = sql_tool.execute({"question": q_no_data}, context)
    print(f"  [NO_DATA внеш. БД] status={r2.status}, notes={r2.notes}")
    assert r2.status == "no_data"

    r3 = sql_tool.execute({"question": q_forbidden}, context)
    print(f"  [ЗАПРЕЩЁННЫЙ SQL] status={r3.status}, notes={r3.notes}")
    assert r3.status == "failed"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Тест SemanticLayer, SqlQueryTool и IncidentActionTool"
    )
    parser.add_argument(
        "--mode",
        choices=("all", "own", "external"),
        default="all",
        help="Какой сценарий запустить: all, own или external",
    )
    args = parser.parse_args()

    with TemporaryDirectory(prefix="shopfloor-sql-") as directory:
        root = Path(directory)
        if args.mode in ("all", "own"):
            run_own_db_suite(root / "test_own_shop_floor.db")
        if args.mode in ("all", "external"):
            run_external_db_suite(root / "test_external_random.db")

    print("\nВсе выбранные сценарии успешно завершены.")


if __name__ == "__main__":
    main()
