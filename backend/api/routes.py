from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from backend.demo_data import CASE_TITLES, DEMO_CASES, DEMO_DATE, DEMO_TIMEZONE, DEMO_VERSION
from backend.llm.contracts import AgentInput, AgentResult, ToolCall, ToolContext, ToolResult, TraceEvent
from backend.llm.tasks.answer_composer import render_plain
from backend.runtime import Dataset, Engine, Runtime, Session, demo_call, supported_investigation
from backend.tools.ports import StoredResultTable

from .dependencies import ActiveSession
from .schemas import (
    CalculationInput, DatasetResponse, HealthResponse, InvestigationInput, QueryResponse, QuestionInput, SessionInput,
    SessionResponse, SourceResponse,
)

router = APIRouter()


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
    )


@router.get("/health", tags=["Service"])
def health(request: Request) -> HealthResponse:
    runtime: Runtime = request.app.state.runtime
    return HealthResponse(engine=runtime.engine, dataset_version=DEMO_VERSION, timezone=DEMO_TIMEZONE)


@router.get("/api/datasets", tags=["Sessions"])
def list_datasets() -> list[DatasetResponse]:
    return [DatasetResponse(id=case, label=CASE_TITLES[case], shift_date=DEMO_DATE) for case in DEMO_CASES]


@router.post("/api/sessions", status_code=201, tags=["Sessions"])
def create_session(body: SessionInput, request: Request) -> SessionResponse:
    session = request.app.state.runtime.new_session(body.dataset)
    if session is None:
        raise HTTPException(503, "Достигнут лимит активных демосессий.")
    return SessionResponse(session_token=session.token, dataset=session.dataset)


@router.post("/api/investigations", response_model=QueryResponse)
def investigate(body: InvestigationInput, request: Request, session: ActiveSession):
    runtime: Runtime = request.app.state.runtime
    with session.lock:
        context = session.context()
        args = body.tool_arguments()
        shift_keys = ("machine_code", "shift_date", "shift_type")
        name = "investigate_and_simulate" if body.recovery_minutes is not None else "investigate_shift"
        if body.recovery_minutes is None:
            if set(args) - {*shift_keys, "recovery_minutes"}:
                raise HTTPException(422, "Для расчёта с допущениями задайте recovery_minutes.")
            args = {key: args[key] for key in shift_keys}
        call = ToolCall(name=name, arguments=args)
        dataset = runtime.datasets[session.dataset]
        outcome = dataset.gateway.execute(call, context)
        if outcome.status in {"ok", "incomplete"}:
            session.previous = {key: args[key] for key in shift_keys}
            session.dialogue = outcome.period
            session.checkpoint = None
        return query_response(dataset, outcome, context, session, "demo", call)


@router.post("/api/query", response_model=QueryResponse)
def query(body: QuestionInput, request: Request, session: ActiveSession):
    runtime: Runtime = request.app.state.runtime
    dataset = runtime.datasets[session.dataset]
    with session.lock:
        context = session.context()
        if dataset.llm is None:
            call = demo_call(body.question, session.previous)
            if call is None:
                return QueryResponse(
                    status="clarification", text="Уточните станок, смену и производственный показатель.",
                    facts=(), trace=(), source_ids=(), table_ids=(), notes=(),
                    engine="demo", dataset=session.dataset,
                )
            result = dataset.gateway.execute(call, context)
            if result.status in {"ok", "incomplete"}:
                session.previous = {**session.previous, **call.arguments}
            return query_response(dataset, result, context, session, "demo", call)

        checkpoint = session.checkpoint
        if checkpoint is not None:
            context = checkpoint.context
        guide = (
            f"Синтетическая база, локальное время {DEMO_TIMEZONE}, дата последней смены {DEMO_DATE}, "
            "дневная смена 08:00–16:00 и ночная 00:00–08:00, станок S-102. "
            "Для вопросов о причине вызывай investigate_shift, для расследования с расчётом эффекта "
            "вызывай investigate_and_simulate. Проси уточнение при неоднозначном срезе. "
            f"Предыдущий подтверждённый срез: {session.dialogue}"
        )
        recognized = None if checkpoint else supported_investigation(body.question, session.previous)
        if recognized:
            expected_call, intent_hint = recognized
            guide += f" Параметры, извлечённые из текущего вопроса: {expected_call.arguments}."
            allowed_tools = frozenset({expected_call.name})
        else:
            intent_hint = None
            allowed_tools = None
        result = dataset.llm.agent.run(AgentInput(
            question=body.question, context=context, dialogue_context=guide, checkpoint=checkpoint,
        ), intent_hint=intent_hint, allowed_tools=allowed_tools)
        session.checkpoint = result.checkpoint
        if result.status in {"ok", "partial"}:
            for event in reversed(result.trace):
                if event.status in {"ok", "incomplete"}:
                    session.dialogue = str(event.arguments)[:500]
                    if event.tool in {"investigate_shift", "investigate_and_simulate"}:
                        session.previous = {
                            "machine_code": event.arguments.get("machine_code", "S-102"),
                            "shift_date": event.arguments.get("shift_date", str(DEMO_DATE)),
                            "shift_type": event.arguments.get("shift_type", "day"),
                        }
                    break
        incomplete = any(event.status == "incomplete" for event in result.trace)
        if result.status == "clarification" and result.facts and incomplete:
            result = result.model_copy(update={
                "status": "partial", "text": f"{render_plain(result.facts)}\n\n{result.text}",
            })
        return query_response(dataset, result, context, session, runtime.engine)


@router.post("/api/calculations")
def calculate(body: CalculationInput, request: Request, session: ActiveSession) -> ToolResult:
    runtime: Runtime = request.app.state.runtime
    with session.lock:
        dataset = runtime.datasets[session.dataset]
        if body.name == "query_production_metrics" and dataset.llm is None:
            raise HTTPException(409, "Для генерации SQL запустите бекенд с моделью.")
        return dataset.gateway.execute(ToolCall(name=body.name, arguments=body.arguments), session.context())


@router.get("/api/tables/{result_id}")
def get_table(result_id: str, request: Request, session: ActiveSession) -> StoredResultTable:
    runtime: Runtime = request.app.state.runtime
    table = runtime.datasets[session.dataset].store.get_result(result_id, context=session.context())
    if table is None:
        raise HTTPException(404, "Таблица не найдена в этой сессии.")
    return table


@router.get("/api/sources/{source_id}")
def get_source(source_id: str, request: Request, session: ActiveSession) -> SourceResponse:
    runtime: Runtime = request.app.state.runtime
    dataset = runtime.datasets[session.dataset]
    source = dataset.find_source(source_id)
    if source is None:
        raise HTTPException(404, "Документ не найден в этом наборе.")
    relation = (
        "current_event" if source.doc_id == dataset.current_doc_id else
        "historical_analogue" if source.metadata.doc_type == "incidents_log" else "reference"
    )
    return SourceResponse(**source.model_dump(), relation=relation)
