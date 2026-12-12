from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from backend.llm.contracts import SqlCandidate, SqlRequest, ToolCall, ToolContext, ToolResult, ToolSpec
from backend.tools.base import DEFAULT_MAX_RESULT_CHARS
from backend.tools.factory import build_default_registry
from backend.tools.ports import (
    DatabasePort,
    DatabaseQueryResult,
    IncidentActionCreate,
    IncidentActionRecord,
    IncidentActionWritePort,
    MetricMetadata,
    ResultStoreWriterPort,
    SchemaSnapshot,
    StoredResultTable,
)
from backend.tools.registry import ToolRegistry
from backend.llm.ports import RegistryToolGateway
from backend.tools.sql.core_db_creation import create_core_tables, seed_core_tables
from backend.tools.sql.extended_db_creation import init_tables, seed_sample_data
from backend.tools.sql.semantic_layer import (
    DEFAULT_BUSINESS_RULES,
    DEFAULT_METRICS,
    SemanticLayer,
)
from backend.tools.sql.sql_executor import SqlExecutor
from backend.tools.sql.sql_validator import SqlValidator


class SqliteResultStore(ResultStoreWriterPort):
    """Real ResultStoreWriterPort implementation backed by SQLite."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._ensure_table()

    def _ensure_table(self) -> None:
        with closing(sqlite3.connect(self._db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tool_result_tables (
                    result_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def save_result(self, table: StoredResultTable, *, context: ToolContext | None = None) -> None:
        self._ensure_table()
        payload = table.model_dump_json()
        created_at = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self._db_path)) as conn:
            conn.execute(
                """
                INSERT INTO tool_result_tables (result_id, payload_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(result_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (table.result_id, payload, created_at),
            )
            conn.commit()

    def get_result(self, result_id: str, *, context: ToolContext | None = None) -> StoredResultTable | None:
        self._ensure_table()
        with closing(sqlite3.connect(self._db_path)) as conn:
            row = conn.execute(
                "SELECT payload_json FROM tool_result_tables WHERE result_id = ?",
                (result_id,),
            ).fetchone()
        if row is None:
            return None
        return StoredResultTable.model_validate_json(row[0])


class SqliteDatabasePort(DatabasePort):
    """Real DatabasePort implementation over SQLite + SemanticLayer + SqlExecutor."""

    def __init__(self, db_path: Path, semantic: SemanticLayer, executor: SqlExecutor) -> None:
        self._db_path = db_path
        self._semantic = semantic
        self._executor = executor

    def get_schema_snapshot(self) -> SchemaSnapshot:
        ctx = self._semantic.get_schema_context({})
        raw_tables = ctx.get("tables") if isinstance(ctx, Mapping) else {}
        tables: dict[str, tuple[str, ...]] = {}
        if isinstance(raw_tables, Mapping):
            for tbl_name, cols in raw_tables.items():
                if isinstance(cols, Mapping):
                    tables[str(tbl_name)] = tuple(str(c) for c in cols.keys())
                elif isinstance(cols, (list, tuple)):
                    tables[str(tbl_name)] = tuple(str(c) for c in cols)

        metrics: dict[str, MetricMetadata] = {}
        for m_name, m_data in (self._semantic.metrics or {}).items():
            if isinstance(m_data, Mapping):
                metrics[str(m_name)] = MetricMetadata(
                    name=str(m_name),
                    formula_sql=str(m_data.get("formula_sql") or ""),
                    description=str(m_data.get("description") or ""),
                    unit=str(m_data.get("unit") or ""),
                )

        rules = tuple(str(r) for r in (self._semantic.business_rules or ()))
        return SchemaSnapshot(tables=tables, metrics=metrics, business_rules=rules)

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        final_sql = sql.strip().rstrip(";")
        if limit is not None and " LIMIT " not in final_sql.upper():
            final_sql = f"{final_sql} LIMIT {int(limit)}"
        res = self._executor.execute(final_sql, params=dict(params) if params else {})
        if isinstance(res, Mapping):
            rows = tuple(res.get("rows") or ())
            cols = tuple(str(c) for c in (res.get("columns") or ()))
            exec_ms = float(res.get("execution_time_ms") or 0.0)
            truncated = bool(res.get("truncated") or False)
        else:
            rows = tuple(getattr(res, "rows", ()) or ())
            cols = tuple(str(c) for c in (getattr(res, "columns", ()) or ()))
            exec_ms = float(getattr(res, "execution_time_ms", 0.0) or 0.0)
            truncated = bool(getattr(res, "truncated", False))

        if not cols and rows and isinstance(rows[0], Mapping):
            cols = tuple(str(k) for k in rows[0].keys())

        return DatabaseQueryResult(
            columns=cols,
            rows=rows,
            row_count=len(rows),
            execution_time_ms=exec_ms,
            is_mocked=False,
            truncated=truncated,
        )


class SqliteIncidentActionPort(IncidentActionWritePort):
    """Real IncidentActionWritePort implementation writing to SQLite."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path

    def record_incident_action(
        self,
        action: IncidentActionCreate,
        *,
        context: ToolContext,
    ) -> IncidentActionRecord:
        action_id = f"ACT-{uuid4().hex[:8].upper()}"
        applied_at = action.applied_at or datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self._db_path)) as conn:
            cur = conn.cursor()
            action_cols = [r[1] for r in cur.execute("PRAGMA table_info(incident_actions)").fetchall()]
            if not action_cols:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS incident_actions (
                        action_id TEXT PRIMARY KEY,
                        incident_id TEXT NOT NULL,
                        applied_at TEXT NOT NULL,
                        performed_by TEXT NOT NULL,
                        action_type TEXT NOT NULL,
                        action_description TEXT NOT NULL,
                        expected_effect TEXT,
                        machine_code TEXT,
                        status TEXT
                    )
                    """
                )
                action_cols = [r[1] for r in cur.execute("PRAGMA table_info(incident_actions)").fetchall()]

            insert_map: dict[str, Any] = {
                "action_id": action_id,
                "incident_id": action.incident_id,
                "applied_at": applied_at,
                "performed_by": action.performed_by,
                "action_type": action.action_type,
                "action_description": action.action_description,
                "expected_effect": action.expected_effect,
                "machine_code": action.machine_code,
                "status": action.new_incident_status or "recorded",
            }
            usable = {k: v for k, v in insert_map.items() if k in action_cols}
            placeholders = ", ".join("?" for _ in usable)
            col_sql = ", ".join(usable.keys())
            cur.execute(
                f"INSERT INTO incident_actions ({col_sql}) VALUES ({placeholders})",
                tuple(usable.values()),
            )

            if action.new_incident_status:
                inc_cols = [r[1] for r in cur.execute("PRAGMA table_info(open_incidents)").fetchall()]
                if "status" in inc_cols and "incident_id" in inc_cols:
                    cur.execute(
                        "UPDATE open_incidents SET status = ? WHERE incident_id = ?",
                        (action.new_incident_status, action.incident_id),
                    )
            conn.commit()

        return IncidentActionRecord(
            action_id=action_id,
            incident_id=action.incident_id,
            action_type=action.action_type,
            action_description=action.action_description,
            performed_by=action.performed_by,
            applied_at=applied_at,
            machine_code=action.machine_code,
            incident_status=action.new_incident_status or "",
            expected_effect=action.expected_effect,
            is_mocked=False,
        )


def prepare_db(db_path: Path) -> Path:
    if db_path.exists():
        db_path.unlink()
    with closing(sqlite3.connect(db_path)) as conn:
        create_core_tables(conn)
        seed_core_tables(conn)
        init_tables(conn)
        seed_sample_data(conn)
        conn.commit()
    return db_path


def _build_semantic_sql_tool(
    semantic: SemanticLayer,
    executor: SqlExecutor,
    result_store: ResultStoreWriterPort,
) -> Any:
    from backend.tools.sql_tool import SqlQueryTool

    q_metrics = "Выпуск и брак по станкам"
    candidates = {
        q_metrics: SqlCandidate(
            sql=(
                "SELECT s.shift_name, w.workshop_name, l.line_code, m.machine_code, "
                "pm.planned_qty, pm.actual_qty, pm.defect_qty "
                "FROM production_metrics pm "
                "LEFT JOIN shifts s ON pm.shift_id = s.shift_id "
                "LEFT JOIN workshops w ON pm.workshop_id = w.workshop_id "
                "LEFT JOIN lines l ON pm.line_id = l.line_id "
                "LEFT JOIN machines m ON pm.machine_id = m.machine_id"
            ),
            parameters=(),
            columns=(
                "shift_name",
                "workshop_name",
                "line_code",
                "machine_code",
                "planned_qty",
                "actual_qty",
                "defect_qty",
            ),
        ),
    }
    generator = SimpleNamespace(generate=lambda req: candidates.get(req.question, candidates[q_metrics]))
    return SqlQueryTool(
        semantic_layer=semantic,
        sql_generator=generator,
        sql_validator=SqlValidator(allowed_tables=set(semantic.tables.keys())),
        sql_executor=executor,
        sql_request_cls=SqlRequest,
        result_store=result_store,
        dialect="sqlite",
        max_retries=1,
    )


def run_suite(db_path: Path, gateway_cls: type[Any]) -> None:
    prepare_db(db_path)

    semantic = SemanticLayer(
        metrics={**DEFAULT_METRICS},
        business_rules=DEFAULT_BUSINESS_RULES,
    )
    executor = SqlExecutor(db_connection_factory=lambda: sqlite3.connect(db_path))
    result_store = SqliteResultStore(db_path)
    db_port = SqliteDatabasePort(db_path, semantic, executor)
    incident_writer = SqliteIncidentActionPort(db_path)

    registry: ToolRegistry = build_default_registry(
        db=db_port,
        result_store=result_store,
        incident_writer=incident_writer,
        max_result_chars=DEFAULT_MAX_RESULT_CHARS,
    )

    sql_tool = _build_semantic_sql_tool(semantic, executor, result_store)
    registry.register(sql_tool)

    gateway = gateway_cls(registry, max_result_chars=DEFAULT_MAX_RESULT_CHARS)
    context = ToolContext(run_id=f"suite_{uuid4().hex[:8]}", principal_id="qa_user", scope_ids=())

    specs: tuple[ToolSpec, ...] = gateway.list_tools(context)
    print(f"Зарегистрировано тулов ({len(specs)}): {[s.name for s in specs]}")
    assert len(specs) >= 6

    # 1. Прямой вызов тула Артёма через .execute(...)
    ref_tool = registry.get("get_shop_floor_reference")
    r_ref: ToolResult = ref_tool.execute({"reference_type": "equipment"}, context)
    print(f"[DIRECT get_shop_floor_reference] status={r_ref.status}, facts={len(r_ref.facts)}")
    assert r_ref.status in {"ok", "no_data"}

    # 2. Вызовы тулов через gateway
    for tool_name, args in (
        ("get_production_metrics", {"limit": 10}),
        ("get_downtime_events", {"limit": 10}),
        ("get_event_timeline", {"event_types": "all", "limit": 10}),
        ("describe_metric", {"metric_name": "all"}),
        ("get_open_incidents", {"status": "all", "limit": 10}),
    ):
        if tool_name in registry:
            res: ToolResult = gateway.execute(ToolCall(name=tool_name, arguments=args), context)
            print(f"[GATEWAY {tool_name}] status={res.status}, id={res.result_id}, facts={len(res.facts)}")
            assert res.status in {"ok", "no_data", "incomplete"}

    # 3. Запись действия по инциденту через record_incident_action
    with closing(sqlite3.connect(db_path)) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(open_incidents)").fetchall()]
        existing = conn.execute("SELECT * FROM open_incidents").fetchall()
        target_inc_id = "INC-SUITE-01"
        if existing and "incident_id" in cols:
            target_inc_id = existing[0][cols.index("incident_id")]
        elif "incident_id" in cols:
            conn.execute(
                "INSERT OR IGNORE INTO open_incidents (incident_id, status, title) VALUES (?, ?, ?)",
                (target_inc_id, "open", "Тестовый инцидент"),
            )
            conn.commit()

    r_act: ToolResult = gateway.execute(
        ToolCall(
            name="record_incident_action",
            arguments={
                "incident_id": target_inc_id,
                "action_type": "maintenance",
                "action_description": "Проверка и регулировка узла после теста",
                "performed_by": "foreman_1",
                "expected_effect": "Стабильная работа",
                "new_incident_status": "closed",
            },
        ),
        context,
    )
    print(f"[GATEWAY record_incident_action] status={r_act.status}, notes={r_act.notes}")
    assert r_act.status == "ok"

    # 4. SemanticSqlQueryTool через gateway + проверка сохранения в SqliteResultStore
    try:
        direct_res = sql_tool._run({"question": "Выпуск и брак по станкам"}, context)
        print("DIRECT _run OK:", direct_res)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        raise
    r_sql: ToolResult = gateway.execute(
        ToolCall(name=sql_tool.name, arguments={"question": "Выпуск и брак по станкам"}),
        context,
    )
    print(f"[GATEWAY {sql_tool.name}] status={r_sql.status}, id={r_sql.result_id}, facts={len(r_sql.facts)}")
    assert r_sql.status in {"ok", "no_data"}, f"Unexpected r_sql: {r_sql!r}"
    if r_sql.status == "ok":
        stored: StoredResultTable | None = result_store.get_result(r_sql.result_id, context=context)
        assert stored is not None
        assert stored.result_id == r_sql.result_id
        print(f"[RESULT_STORE] persisted result_id={stored.result_id}, rows={len(stored.rows)}")

    # 5. Неизвестный тул через gateway -> безопасный failed
    r_unknown: ToolResult = gateway.execute(
        ToolCall(name="nonexistent_tool_xyz", arguments={}),
        context,
    )
    print(f"[GATEWAY unknown tool] status={r_unknown.status}, notes={r_unknown.notes}")
    assert r_unknown.status == "failed"


def main() -> None:
    parser = argparse.ArgumentParser(description="Тест набора тулов через ToolRegistry и Gateway")
    parser.add_argument("--db", type=Path, default=Path("test_tools_suite.db"))
    args = parser.parse_args()
    run_suite(args.db, RegistryToolGateway)
    print("\nТестовый прогон завершён.")


if __name__ == "__main__":
    main()
