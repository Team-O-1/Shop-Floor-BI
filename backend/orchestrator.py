from __future__ import annotations

from typing import Any
from uuid import uuid4

from semantic_layer import SemanticLayer
from sql_executor import SqlExecutor
from sql_validator import SqlValidator


class Orchestrator:
    def __init__(
        self,
        semantic_layer: SemanticLayer,
        sql_validator: SqlValidator,
        sql_executor: SqlExecutor,
        intent_parser: Any = None,
        sql_generator: Any = None,
        answer_composer: Any = None,
        analytics_module: Any = None,
        rag_module: Any = None,
        sql_request_cls: Any = None,
        max_sql_retries: int = 1,
    ) -> None:
        self.semantic_layer = semantic_layer
        self.sql_validator = sql_validator
        self.sql_executor = sql_executor
        self.intent_parser = intent_parser
        self.sql_generator = sql_generator
        self.answer_composer = answer_composer
        self.analytics_module = analytics_module
        self.rag_module = rag_module
        self.sql_request_cls = sql_request_cls
        self.max_sql_retries = max_sql_retries
        self._sessions: dict[str, list[dict[str, str]]] = {}

    def get_dialogue_context(self, session_id: str) -> str:
        turns = self._sessions.get(session_id, [])
        return "\n".join(f"{t['role']}: {t['content']}" for t in turns[-6:])

    def run_sql_pipeline(
        self,
        question: str,
        filters: dict[str, Any] | None = None,
        allowed_parameters: tuple[str, ...] = (),
        expected_columns: tuple[str, ...] = (),
        period: str = "",
    ) -> dict[str, Any]:
        schema = self.semantic_layer.get_schema_context(filters)
        feedback = ""
        validation: dict[str, Any] = {"is_valid": False, "errors": []}

        for _ in range(self.max_sql_retries + 1):
            req_data = {
                "question": question,
                "schema_context": schema["schema_context"],
                "allowed_parameters": allowed_parameters,
                "expected_columns": expected_columns,
                "dialect": "postgres",
                "feedback": feedback,
            }
            req = (
                self.sql_request_cls(**req_data)
                if self.sql_request_cls is not None
                else req_data
            )
            candidate = self.sql_generator.generate(req)

            sql_text = (
                candidate.sql
                if hasattr(candidate, "sql")
                else candidate["sql"]
            )
            cand_params = (
                candidate.parameters
                if hasattr(candidate, "parameters")
                else candidate.get("parameters", ())
            )
            cand_cols = (
                candidate.columns
                if hasattr(candidate, "columns")
                else candidate.get("columns", ())
            )

            validation = self.sql_validator.validate(
                sql=sql_text,
                allowed_tables=schema["tables"].keys(),
                allowed_parameters=allowed_parameters,
                expected_columns=expected_columns,
                candidate_parameters=cand_params,
                candidate_columns=cand_cols,
            )
            if validation["is_valid"]:
                break
            feedback = "; ".join(validation["errors"])

        if not validation["is_valid"] or not validation["sanitized_sql"]:
            return {
                "exec_result": None,
                "tool_result": {
                    "result_id": f"sql_err_{uuid4().hex[:8]}",
                    "status": "failed",
                    "kind": "query",
                    "facts": (),
                    "period": period,
                    "notes": tuple(validation["errors"]),
                },
            }

        exec_res = self.sql_executor.execute(
            validation["sanitized_sql"], params=filters
        )
        return {
            "exec_result": exec_res,
            "tool_result": self.sql_executor.build_tool_result(
                exec_res, f"sql_{uuid4().hex[:8]}", period=period
            ),
        }

    def handle_query(
        self, session_id: str, question: str
    ) -> dict[str, Any]:
        history = self._sessions.setdefault(session_id, [])
        dialogue_context = self.get_dialogue_context(session_id)
        history.append({"role": "user", "content": question})

        intent = (
            self.intent_parser.parse(
                question=question, dialogue_context=dialogue_context
            )
            if self.intent_parser
            else None
        )
        mode = (
            getattr(intent, "mode", "report")
            if intent is not None
            else "report"
        )
        period = getattr(intent, "period", "") if intent is not None else ""
        filters = (
            dict(getattr(intent, "filters", {}) or {})
            if intent is not None
            else {}
        )

        sql_bundle = self.run_sql_pipeline(
            question=question, filters=filters, period=period
        )
        exec_res = sql_bundle["exec_result"]
        tool_results: list[dict[str, Any]] = [sql_bundle["tool_result"]]

        analytics_out: dict[str, Any] = {}
        if exec_res is not None and self.analytics_module is not None:
            analytics_out = self.analytics_module.run_analytics(
                exec_res, intent=intent, question=question
            )
            if "tool_result" in analytics_out:
                tool_results.append(analytics_out["tool_result"])

        rag_out: dict[str, Any] = {}
        if mode in ("diagnose", "what_if") and self.rag_module is not None:
            rag_out = self.rag_module.search_docs(
                query=question, filters=filters, top_k=5
            )
            if "tool_result" in rag_out:
                tool_results.append(rag_out["tool_result"])

        all_facts = tuple(
            f for tr in tool_results for f in tr.get("facts", ())
        )
        row_cnt = exec_res["row_count"] if exec_res else 0
        fallback_text = (
            analytics_out.get("summary") or f"Получено строк: {row_cnt}."
        )

        if self.answer_composer is not None:
            state = {
                "original_question": question,
                "intent": intent,
                "clarifications": [],
                "observations": [],
            }
            composed = self.answer_composer.compose(state, all_facts)
            final_text = (
                str(composed[0])
                if isinstance(composed, tuple) and composed
                else str(composed)
            )
        else:
            final_text = fallback_text

        history.append({"role": "assistant", "content": final_text})
        return {
            "session_id": session_id,
            "status": "ok" if exec_res else "error",
            "text_report": final_text,
            "table_data": exec_res["rows"] if exec_res else [],
            "charts": analytics_out.get("chart_specs", []),
            "recommendations": rag_out.get("recommendations", []),
            "tool_results": tool_results,
            "facts": all_facts,
        }
