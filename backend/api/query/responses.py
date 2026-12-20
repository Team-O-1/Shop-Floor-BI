from backend.llm.contracts import AgentResult, ToolCall, ToolContext, ToolResult, TraceEvent
from backend.llm.tasks.answer_composer import render_plain
from backend.runtime import Dataset, Engine, Session
from ..schemas import QueryResponse


def query_response(
    dataset: Dataset, result: AgentResult | ToolResult, context: ToolContext, session: Session, engine: Engine,
    call: ToolCall | None = None,
) -> QueryResponse:
    notes = []
    if isinstance(result, ToolResult):
        status = {"ok": "ok", "incomplete": "partial", "no_data": "no_data"}.get(result.status, "error")
        text = render_plain(result.facts) or "\n".join(result.notes) or "Ответ не найден."
        events = (TraceEvent(
            tool=call.name, arguments=call.arguments, status=result.status, result_id=result.result_id,
        ),)
        notes.extend(result.notes)
    else:
        status, text, events = result.status, result.text, result.trace
        notes.extend(note for note in result.notes if note != text)

    tables = {}
    trace = []
    for event in events:
        trace.append(event)
        if not event.result_id:
            continue
        table = dataset.store.get_result(event.result_id, context=context)
        if table is None:
            continue
        if table.rows:
            tables[table.result_id] = None
        notes.extend(table.metadata.get("notes", []))
        for item in table.metadata.get("trace", []):
            nested = TraceEvent.model_validate(item)
            trace.append(nested)
            source = dataset.store.get_result(nested.result_id, context=context)
            if source is not None and source.rows:
                tables[source.result_id] = None

    source_ids = tuple(dict.fromkeys(source for fact in result.facts for source in fact.source_ids))
    return QueryResponse(
        status=status, text=text, facts=result.facts, trace=tuple(trace), table_ids=tuple(tables),
        source_ids=source_ids, notes=tuple(dict.fromkeys(notes)), engine=engine, dataset=session.dataset,
        answer_source=result.answer_source if isinstance(result, AgentResult) else None,
    )
