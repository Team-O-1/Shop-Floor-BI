from __future__ import annotations

from semantic_layer import SemanticLayer
from sql_executor import SqlExecutor
from sql_validator import SqlValidator
from orchestrator import Orchestrator


def create_app_orchestrator(
    db_connection_factory=None,
    intent_parser=None,
    sql_generator=None,
    analytics_module=None,
    rag_module=None,
    answer_composer=None,
    sql_request_cls=None,
) -> Orchestrator:
    return Orchestrator(
        semantic_layer=SemanticLayer(),
        sql_validator=SqlValidator(),
        sql_executor=SqlExecutor(db_connection_factory=db_connection_factory),
        intent_parser=intent_parser,
        sql_generator=sql_generator,
        analytics_module=analytics_module,
        rag_module=rag_module,
        answer_composer=answer_composer,
        sql_request_cls=sql_request_cls,
    )


if __name__ == "__main__":
    orch = create_app_orchestrator()
    res = orch.handle_query("demo_session", "Покажи выпуск и долю брака по сменам")
    print("Статус:", res["status"], "| Строк:", len(res["table_data"]))
