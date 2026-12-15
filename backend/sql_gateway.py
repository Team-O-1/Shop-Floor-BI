"""Composition of the current registry's read-only Text-to-SQL tool for synthetic SQLite."""

from backend.llm.contracts import SqlRequest
from backend.llm.tasks.sql_generator import SqlGenerator
from backend.storage import SqliteDatabase, SqliteResultStore
from backend.tools.sql.semantic_layer import SemanticLayer
from backend.tools.sql.sql_validator import SqlValidator
from backend.tools.sql_tool import SqlQueryTool


def build_sql_tool(
    semantic: SemanticLayer,
    database: SqliteDatabase,
    generator: SqlGenerator,
    store: SqliteResultStore,
    *,
    max_result_chars: int,
) -> SqlQueryTool:
    tables = set(semantic.tables)
    max_rows = 200
    return SqlQueryTool(
        semantic_layer=semantic,
        sql_generator=generator,
        sql_validator=SqlValidator(allowed_tables=tables, default_limit=max_rows + 1, max_limit=max_rows + 1),
        sql_executor=database.executor(tuple(tables), limit=max_rows),
        sql_request_cls=SqlRequest,
        result_store=store,
        max_retries=1,
        max_result_chars=max_result_chars,
    )
