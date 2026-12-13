from __future__ import annotations

from typing import Any

from pydantic import JsonValue, ValidationError

from backend.llm.contracts import Fact, ToolContext, ToolResult
from backend.rag.models import RagDocumentChunk, RagFilters, RagSearchResult
from backend.tools._query_helpers import make_unique_fact_id
from backend.tools.base import (
    DEFAULT_MAX_RESULT_CHARS,
    BaseTool,
    ScopeHierarchyEntry,
    ScopeRequest,
    ToolDependencyError,
    ToolScopeError,
    ToolValidationError,
    load_scope_hierarchy,
    resolve_scope,
)
from backend.tools.ports import DatabasePort, KnowledgeBasePort


class SearchDocsTool(BaseTool):
    """Search the shop-floor knowledge base via Block 2 KnowledgeBasePort."""

    name = "search_docs"
    description = (
        "Поиск по цеховой базе знаний: журналы закрытых инцидентов, паспорта и регламенты "
        "оборудования, диагностические и сценарные плейбуки. Используй для поиска причин "
        "сбоев и проверяемых рекомендаций со ссылками на документы."
    )
    kind = "knowledge"

    def __init__(
        self,
        kb: KnowledgeBasePort,
        *,
        db: DatabasePort | None = None,
        max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
    ) -> None:
        super().__init__(max_result_chars=max_result_chars)
        self._kb = kb
        self._db = db

    def parameters_schema(self, context: ToolContext) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": "Поисковый запрос на естественном языке.",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "Максимальное количество возвращаемых фрагментов (по умолчанию 5).",
                },
                "doc_type": {
                    "type": "string",
                    "enum": ["incidents_log", "equipment_manuals", "shop_floor_playbooks"],
                    "description": "Опциональный тип документа в базе знаний.",
                },
                "machine_code": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Код станка (например, S-102).",
                },
                "line_code": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Код линии (например, L-A).",
                },
                "workshop_name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Название участка (например, Участок А).",
                },
                "shift_name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Название смены (например, Смена 3).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        }

    def _run(self, arguments: dict[str, JsonValue], context: ToolContext) -> ToolResult:
        query = str(arguments["query"]).strip()
        if not query:
            raise ToolValidationError("Поисковый запрос не может быть пустым.")

        top_k = int(arguments["top_k"]) if "top_k" in arguments else 5
        scope_req = ScopeRequest(
            workshop_name=_opt_str(arguments.get("workshop_name")),
            line_code=_opt_str(arguments.get("line_code")),
            machine_code=_opt_str(arguments.get("machine_code")),
            shift_name=_opt_str(arguments.get("shift_name")),
        )

        hierarchy: tuple[ScopeHierarchyEntry, ...] = ()
        if context.scope_ids and self._db is not None:
            hierarchy = load_scope_hierarchy(self._db)

        resolved = resolve_scope(
            context,
            scope_req,
            hierarchy=hierarchy if hierarchy else None,
        )
        if not resolved.allowed:
            msg = (
                resolved.notes[0]
                if resolved.notes
                else "Запрошенные документы выходят за пределы разрешённой области доступа."
            )
            raise ToolScopeError(msg)

        kb_scope_ids = _expand_workshop_codes_for_kb(context.scope_ids, hierarchy)
        doc_type = _opt_str(arguments.get("doc_type"))
        try:
            filters = RagFilters(
                machine_code=scope_req.machine_code,
                line_code=scope_req.line_code,
                workshop_name=scope_req.workshop_name,
                shift_name=scope_req.shift_name,
                doc_type=doc_type,  # type: ignore[arg-type]
            )
        except ValidationError:
            raise ToolValidationError("Некорректные фильтры поиска в базе знаний.") from None

        try:
            search_result = self._kb.search_docs(
                query=query,
                top_k=top_k,
                filters=filters,
                scope_ids=kb_scope_ids,
            )
        except Exception as exc:
            raise ToolDependencyError("Сервис поиска по базе знаний временно недоступен.") from exc

        if not isinstance(search_result, RagSearchResult):
            raise ToolDependencyError("Сервис базы знаний вернул некорректный формат ответа.")

        period = scope_req.shift_name or ""
        if not search_result.chunks:
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=period,
                notes=("Релевантные документы в базе знаний не найдены.",),
            )

        result_id = self.make_result_id(arguments, context, status="ok")
        facts = _chunks_to_facts(result_id, search_result.chunks)
        if not facts:
            return self.build_result(
                arguments,
                context,
                status="no_data",
                facts=(),
                period=period,
                notes=("Релевантные документы в базе знаний не найдены.",),
            )

        return ToolResult(
            result_id=result_id,
            status="ok",
            kind=self.kind,
            facts=facts,
            period=period,
            notes=(),
        )


def _opt_str(value: JsonValue | None) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _expand_workshop_codes_for_kb(
    scope_ids: tuple[str, ...],
    hierarchy: tuple[ScopeHierarchyEntry, ...],
) -> tuple[str, ...]:
    if not scope_ids or not hierarchy:
        return scope_ids
    expanded: list[str] = []
    seen_cf: set[str] = set()
    for token in scope_ids:
        cleaned = token.strip()
        if not cleaned:
            continue
        cf = cleaned.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            expanded.append(cleaned)
        for entry in hierarchy:
            if (
                entry.workshop_code
                and entry.workshop_code.casefold() == cf
                and entry.workshop_name
                and entry.workshop_name.casefold() not in seen_cf
            ):
                seen_cf.add(entry.workshop_name.casefold())
                expanded.append(entry.workshop_name)
    return tuple(expanded)


def _format_chunk_label(chunk: RagDocumentChunk) -> str:
    title = chunk.title.strip()
    section = chunk.section_title.strip()
    if title and section:
        base = f"{title} — {section}"
    else:
        base = title or section or chunk.doc_id

    tags = [
        item
        for item in (chunk.metadata.machine_code, chunk.metadata.shift_name)
        if item
    ]
    if tags:
        return f"{base} ({', '.join(tags)})"
    return base


def _chunks_to_facts(
    result_id: str,
    chunks: tuple[RagDocumentChunk, ...],
) -> tuple[Fact, ...]:
    used_ids: set[str] = set()
    facts: list[Fact] = []
    for chunk in chunks:
        content = chunk.content.strip()
        if not content:
            continue
        fact_id = make_unique_fact_id(result_id, chunk.chunk_id, used_ids)
        facts.append(
            Fact(
                fact_id=fact_id,
                label=_format_chunk_label(chunk),
                value=content,
                unit="",
                source_ids=(chunk.doc_id,),
            )
        )
    return tuple(facts)
