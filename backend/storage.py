from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path
import sqlite3
from time import monotonic
from typing import Any

from backend.llm.contracts import ToolContext
from backend.tools.base import ToolDependencyError, canonical_json
from backend.tools.ports import DatabaseQueryResult, MetricMetadata, SchemaSnapshot, StoredResultTable
from backend.tools.sql.semantic_layer import SemanticLayer
from backend.tools.sql.sql_executor import SqlExecutor


class SqliteDatabase:
    """Read-only production data adapter, with a separate table allowlist per query."""

    def __init__(self, path: Path, semantic: SemanticLayer) -> None:
        self.path = path.resolve()
        schema = semantic.get_schema_context({})
        self._snapshot = SchemaSnapshot(
            tables={name: tuple(columns) for name, columns in schema["tables"].items()},
            metrics={name: MetricMetadata(name=name, **item) for name, item in semantic.metrics.items()},
            business_rules=tuple(semantic.business_rules),
        )

    def get_schema_snapshot(self) -> SchemaSnapshot:
        return self._snapshot

    def executor(self, allowed_tables: Sequence[str], limit: int = 200) -> SqlExecutor:
        tables = {name.casefold() for name in allowed_tables} & set(self._snapshot.tables)

        def authorize(action: int, arg1: str, arg2: str, schema: str, _source: str) -> int:
            if action == sqlite3.SQLITE_READ:
                # SQLite may omit the schema for reads that do not access a column, such as COUNT(*).
                allowed = schema in ("main", None) and arg1.casefold() in tables
            elif action == sqlite3.SQLITE_FUNCTION:
                allowed = arg2.casefold() not in {"load_extension", "readfile", "writefile"}
            else:
                allowed = action == sqlite3.SQLITE_SELECT
            return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

        def connect() -> sqlite3.Connection:
            conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=1.0)
            conn.execute("PRAGMA query_only = ON")
            deadline = monotonic() + 2.0
            conn.set_progress_handler(lambda: monotonic() >= deadline, 1_000)
            conn.set_authorizer(authorize)
            return conn

        return SqlExecutor(connect, max_rows=limit)

    def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        allowed_tables: Sequence[str] = (),
        limit: int | None = None,
    ) -> DatabaseQueryResult:
        result = self.executor(allowed_tables, limit if limit is not None else 200).execute(sql, dict(params or {}))
        if not result["ok"]:
            raise ToolDependencyError("Не удалось прочитать данные SQLite.")
        return DatabaseQueryResult(
            columns=tuple(result["columns"]),
            rows=tuple(result["rows"]),
            execution_time_ms=result["execution_time_ms"],
            truncated=result["truncated"],
        )


class SqliteResultStore:
    """Stores tables outside the analytical database and binds them to the session owner and scope."""

    def __init__(self, path: Path, dataset: str) -> None:
        self._path = path
        self._dataset = dataset
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS result_tables ("
                "result_id TEXT NOT NULL, owner TEXT NOT NULL, payload TEXT NOT NULL, "
                "PRIMARY KEY (result_id, owner))"
            )

    def _owner(self, context: ToolContext) -> str:
        return canonical_json([
            context.principal_id, context.session_id or context.run_id, sorted(set(context.scope_ids)), self._dataset,
        ])

    def save_result(self, table: StoredResultTable, *, context: ToolContext | None = None) -> None:
        if context is None:
            raise ValueError("A result owner is required")
        metadata = {**table.metadata, "data_origin": "synthetic_demo", "dataset": self._dataset}
        payload = table.model_copy(update={"metadata": metadata}).model_dump_json()
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute(
                "INSERT INTO result_tables VALUES (?, ?, ?) "
                "ON CONFLICT(result_id, owner) DO UPDATE SET payload = excluded.payload",
                (table.result_id, self._owner(context), payload),
            )

    def get_result(self, result_id: str, *, context: ToolContext | None = None) -> StoredResultTable | None:
        if context is None:
            return None
        with closing(sqlite3.connect(self._path)) as conn:
            row = conn.execute(
                "SELECT payload FROM result_tables WHERE result_id = ? AND owner = ?",
                (result_id, self._owner(context)),
            ).fetchone()
        return StoredResultTable.model_validate_json(row[0]) if row else None

    def delete_session(self, context: ToolContext) -> None:
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.execute("DELETE FROM result_tables WHERE owner = ?", (self._owner(context),))
