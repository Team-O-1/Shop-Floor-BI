from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request

from backend.analytics.shifts.production_report import (
    recent_production_call, summarize_recent_production, wants_drilldown, worst_shift,
)
from backend.analytics.shifts.shift_plan import Plan, plan_query, report_caption
from backend.demo_data import CASE_TITLES, DEMO_CASES, DEMO_DATE, DEMO_SHIFT_HOURS, DEMO_TIMEZONE, DEMO_VERSION
from backend.llm.agent.state import AgentRunState
from backend.llm.contracts import AgentInput, Intent, ToolCall, ToolContext
from backend.llm.errors import LLMError, describe_failure
from backend.llm.tasks.answer_composer import render_plain
from backend.rag.retriever import matches_scope
from backend.runtime import Dataset, Runtime, Session, demo_call, supported_investigation
from backend.tools.ports import StoredResultTable

from ..dependencies import ActiveSession
from ..schemas import (
    CalculationInput, CalculationResponse, DatasetResponse, HealthResponse, InvestigationInput, QueryResponse,
    QuestionInput, SessionInput, SessionResponse, SourceResponse,
)
from ..watch.routes import BRIEF, SIMILAR, command
from .audit import research
from .intents import kpi_call
from .publication import GRAPH, METRIC, formats, missing_signals, normalize_dates, publish, reuse, study_call
from .responses import query_response

router = APIRouter()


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
    session.workspace = body.workspace or session.token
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
            session.production_report = None
            session.dialogue = outcome.period
            session.checkpoint = None
        session.study = {}
        session.last_question = ""
        session.pending_question = ""
        response = query_response(dataset, outcome, context, session, "demo", call)
        return publish(response, "", session, dataset, context)


def execute_plan(plan: Plan, dataset: Dataset, session: Session, context: ToolContext) -> QueryResponse:
    if plan.clarification:
        return QueryResponse(status="clarification", text=plan.clarification, facts=(), trace=(),
                             source_ids=(), table_ids=(), notes=(), engine="demo", dataset=session.dataset)
    session.checkpoint = None
    reports = []
    captions = []
    ids = []
    incomplete = False
    durations = set()
    for call in plan.calls:
        result = dataset.gateway.execute(call, context)
        response = query_response(dataset, result, context, session, "demo", call)
        if call.name in {"investigate_shift", "investigate_and_simulate"}:
            if response.status in {"ok", "partial"}:
                session.previous = {key: value for key, value in call.arguments.items()
                                    if key in {"machine_code", "shift_date", "shift_type"}}
                session.dialogue = str(call.arguments)
                session.production_report = None
                if plan.limitation:
                    return response.model_copy(update={
                        "status": "partial", "notes": (*response.notes, plan.limitation),
                        "text": plan.limitation + "\n" + response.text,
                    })
            return response
        reports.append(response)
        table = dataset.store.get_result(result.result_id, context=context)
        if not table or not table.rows:
            captions.append(f"{call.arguments.get('machine_code', '')} {result.period} — {response.text}")
            incomplete = True
            continue
        caption, unknown = report_caption(call, table)
        captions.append(caption)
        incomplete |= unknown or response.status != "ok"
        if call.name == "get_production_metrics":
            counts = {}
            for row in table.rows:
                key = (row["shift_name"], row["machine_code"])
                expected = row.get("hours_expected", DEMO_SHIFT_HOURS)
                durations.add(expected)
                counts[key] = counts.get(key, expected) - row["record_count"]
            if any(counts.values()):
                incomplete = True
                captions.append("Покрытие неполное. Сравнение полных смен недоступно.")
        ids.append(result.result_id)

    if plan.compare and len(ids) == 2 and len(durations) > 1:
        incomplete = True
        captions.append("Смены разной длительности. Для сравнения темпа нужен выпуск в час.")
    if plan.compare and len(ids) == 2 and not incomplete:
        compare = ToolCall(name="compare_periods", arguments={
            "result_ids": ids, "metrics": ["actual_qty", "defect_qty", "defect_rate_pct"],
        })
        result = dataset.gateway.execute(compare, context)
        reports.append(query_response(dataset, result, context, session, "demo", compare))
        compared = dataset.store.get_result(result.result_id, context=context)
        if compared and compared.rows:
            captions.append(f"Годный выпуск второго среза минус первый — {compared.rows[0]['delta']} шт.")
        incomplete |= result.status != "ok"
    status = "partial" if incomplete else "ok"
    if not ids:
        status = "no_data" if all(r.status == "no_data" for r in reports) else "error"
    return reports[0].model_copy(update={
        "text": "\n".join(captions), "status": status,
        **{key: tuple(value for report in reports for value in getattr(report, key))
           for key in ("notes", "facts", "source_ids", "trace")},
        "table_ids": tuple(rid for report in (reversed(reports) if len(reports) == 3 else reports)
                           for rid in report.table_ids),
    })


@router.post("/api/query", response_model=QueryResponse)
def query(body: QuestionInput, request: Request, session: ActiveSession):
    runtime: Runtime = request.app.state.runtime
    watch = request.app.state.watch
    dataset = runtime.datasets[session.dataset]
    with watch.chat_request(), session.lock:
        context = session.context()
        text = body.question.casefold().replace("ё", "е")
        text = normalize_dates(text, DEMO_DATE.year)
        session.progress = []
        if re.search(r"журнал (?:мер|решений|расследований)|мои решения|из базы знаний", text):
            from ..workspace import dashboard
            from .audit import Research
            entries = dashboard(watch, session)["notes"]
            codes = re.findall(r"s-\d{3}", text)
            rows = [r for r in entries if not codes or any(c in r["period"].lower() for c in codes)]
            if not rows:
                return execute_plan(Plan(clarification="В журнале нет таких записей. Добавьте запись в журнале смены."),
                                    dataset, session, context)
            work = Research(dataset, session, context)
            work.period = "Личный журнал • сведения сотрудников"
            main = work.add("journal", "Журнал решений", rows)
            work.finding("Записей в журнале", str(len(rows)), main)
            work.step("Отделены сведения сотрудников от измерений", main)
            return publish_turn(work.response(), body.question, session, dataset, context)
        report = research(text, dataset, session, context)
        if report is not None:
            if dataset.llm is not None and report.facts and not any(
                step.tool in {"Сверка файлов", "Расчёт по стандартному плану"} for step in report.trace
            ):
                report = compose_report(report, body.question, runtime, dataset, context)
            return publish_turn(report, body.question, session, dataset, context)
        kpi = kpi_call(text, session)
        if isinstance(kpi, str):
            return execute_plan(Plan(clarification=kpi), dataset, session, context)
        if kpi:
            session.checkpoint = None
            session.pending_question = ""
            if runtime.agent_first:
                response = answer_with_model(body, runtime, dataset, session, context, expected=kpi)
            else:
                result = dataset.gateway.execute(kpi, context)
                response = query_response(dataset, result, context, session, runtime.engine, kpi)
                if dataset.llm is not None:
                    response = compose_report(response, body.question, runtime, dataset, context)
            if response.table_ids:
                session.study = dict(kpi.arguments)
                session.production_report = None
                session.dialogue = str(kpi.arguments)
            return publish_turn(response, body.question, session, dataset, context)
        automated = command(watch, session, body.question)
        if automated is not None:
            if runtime.agent_first and "шаблон" not in text and (BRIEF.search(text) or SIMILAR.search(text)):
                response = compose_report(automated, body.question, runtime, dataset, context)
                return publish_turn(response, body.question, session, dataset, context)
            return automated
        if runtime.agent_first:
            recent = recent_production_call(text, session.production_report)
            if recent:
                response = answer_question(body.model_copy(update={"question": text}), runtime, dataset, session,
                                           context)
                session.study = {}
                response = compose_report(response, body.question, runtime, dataset, context)
                return publish_turn(response, body.question, session, dataset, context)
            if re.search(r"по порядку событий|проверь\w* (?:его )?версию", text) and re.search(r"разби\w* брак", text):
                response = investigate_with_defects(text, dataset, session, context)
                if response is not None:
                    response = compose_report(response, body.question, runtime, dataset, context)
                    return publish_turn(response, body.question, session, dataset, context)
            plan = study_call(text, session)
            analysis = supported_investigation(text, session.previous)
            if isinstance(plan, str):
                session.checkpoint = None
                session.pending_question = body.question[:1500]
                return execute_plan(Plan(clarification=plan), dataset, session, context)
            if (session.study.get("analysis") == "forecast" and
                    len(re.findall(r"\b(?:\d{4}-\d\d-\d\d|\d\d\.\d\d\.\d{4})\b", text)) > 1):
                session.checkpoint = None
                return execute_plan(Plan(clarification=(
                    "Прогноз до конца смены строится на один день и один час среза. "
                    "Например, «Прогноз S-102 за 2026-12-11 на 14:00»."
                )), dataset, session, context)
            expected = plan or (analysis[0] if analysis else None)
            if expected or re.match(r"\s*(?:почему|сравни|построй|расследуй|покажи|найди|спрогнозируй)\b", text):
                session.checkpoint = None
                session.pending_question = ""
            response = None if session.checkpoint else reuse(text, session, dataset, context)
            if response is None:
                response = answer_with_model(body, runtime, dataset, session, context, expected=expected)
                return publish_turn(response, body.question, session, dataset, context)
            return publish(response, body.question, session, dataset, context)
        missing = missing_signals(text)
        if missing and not METRIC.search(text):
            session.last_report = ""
            return QueryResponse(status="no_data", text=missing, facts=(), trace=(), table_ids=(), source_ids=(),
                                 notes=(), engine="demo", dataset=session.dataset)
        study = study_call(text, session)
        if isinstance(study, str):
            return execute_plan(Plan(clarification=study), dataset, session, context)
        if study:
            result = dataset.gateway.execute(study, context)
            response = query_response(dataset, result, context, session, "demo", study)
            if response.table_ids:
                session.study = study.arguments
                session.production_report = session.checkpoint = None
                session.dialogue = str(study.arguments)
                if {"machine_code", "shift_date", "shift_type"} <= study.arguments.keys():
                    session.previous = {k: study.arguments[k] for k in ("machine_code", "shift_date", "shift_type")}
        else:
            response = reuse(text, session, dataset, context)
            if not response:
                presentation = formats(text) or GRAPH.search(text) or "отчет" in text
                if presentation and "смен" not in text and not METRIC.search(text):
                    return execute_plan(Plan(clarification="Уточните показатель и период для отчёта, "
                                             "например «График выпуска за последние пять смен»."),
                                        dataset, session, context)
                response = answer_question(body, runtime, dataset, session, context)
                if response.table_ids:
                    session.study = {}
        if missing and response.table_ids:
            response = response.model_copy(update={
                "status": "partial", "text": missing + "\n" + response.text, "notes": (*response.notes, missing),
            })
        return publish(response, body.question, session, dataset, context)


def publish_turn(response, question, session, dataset, context):
    if response.status in {"ok", "partial"} and response.table_ids:
        session.last_question = question[:1500]
        session.pending_question = ""
    return publish(response, question, session, dataset, context)


def compose_report(response, question, runtime, dataset, context):
    if not response.facts or response.status not in {"ok", "partial"}:
        return response
    state = AgentRunState(context, question, Intent(mode="report"), remaining_tool_calls=0)
    try:
        summary, _ = dataset.llm.composer.compose(state, response.facts)
    except LLMError as error:
        return response.model_copy(update={"answer_source": "tool", "notes": (
            *response.notes, describe_failure(error),
        )})
    return response.model_copy(update={
        "answer_source": "model", "engine": runtime.engine,
        "text": summary + "\n\n**Расчёт и проверка**\n" + response.text,
    })


def combine_reports(primary, extra):
    if primary.status == "ok" and extra.status != "ok":
        primary.status = "partial"
    primary.text += "\n\n" + extra.text
    for key in ("notes", "facts", "source_ids", "trace", "table_ids"):
        setattr(primary, key, getattr(primary, key) + getattr(extra, key))
    return primary


def investigate_with_defects(text, dataset, session, context):
    plan = plan_query(text, session.previous, None, demo=False)
    if not plan or plan.clarification or len(plan.calls) != 1:
        return None
    breakdown = plan.calls[0]
    label = breakdown.arguments.get("shift_name")
    if breakdown.name != "get_production_metrics" or not label:
        return None
    scope = dict(machine_code=breakdown.arguments["machine_code"], shift_date=label[:10],
                 shift_type="day" if label.endswith("День") else "night")
    result = execute_plan(Plan((ToolCall(name="investigate_shift", arguments=scope),)), dataset, session, context)
    session.study = {}
    return combine_reports(result, execute_plan(plan, dataset, session, context))


def answer_question(body, runtime, dataset, session, context):
    plan = plan_query(body.question, session.previous, session.production_report, demo=dataset.llm is None)
    if plan is not None and (session.checkpoint is None or plan.clarification):
        return execute_plan(plan, dataset, session, context)
    production = recent_production_call(body.question, session.production_report)
    if production is not None:
        outcome = dataset.gateway.execute(production, context)
        response = query_response(dataset, outcome, context, session, "demo", production)
        session.checkpoint = None
        result_table = dataset.store.get_result(outcome.result_id, context=context)
        if result_table is None or not result_table.rows:
            session.production_report = None
            return response
        session.previous = worst_shift(result_table)
        session.production_report = production
        session.dialogue = str(production.arguments)
        text, notes = summarize_recent_production(result_table, production)
        if session.previous and wants_drilldown(body.question):
            call = ToolCall(name="investigate_shift", arguments=session.previous)
            detail = execute_plan(Plan((call,)), dataset, session, context)
            ledger = next((t for rid in detail.table_ids
                           if (t := dataset.store.get_result(rid, context=context))
                           and t.source_tool == "reconcile_losses"), None)
            if ledger:
                scope = ledger.metadata["summary"]
                text += (f"\n{ledger.metadata['baseline']}\n"
                         f"{scope['verdict']} {scope['next_step']}")
            session.production_report = production
            return detail.model_copy(update={
                "status": "partial" if notes or response.status != "ok" else detail.status,
                "text": text + "\n" + detail.text, "notes": (*response.notes, *notes, *detail.notes),
                **{key: getattr(response, key) + getattr(detail, key)
                   for key in ("trace", "table_ids", "source_ids", "facts")},
            })
        return response.model_copy(update={
            "status": "partial" if notes else response.status,
            "text": text,
            "notes": (*response.notes, *notes),
        })

    if dataset.llm is None:
        call = demo_call(body.question, session.previous)
        if call is None:
            return QueryResponse(
                status="clarification", text="Уточните станок, смену и производственный показатель.",
                facts=(), trace=(), source_ids=(), table_ids=(), notes=(),
                engine="demo", dataset=session.dataset,
            )
        if call.name in {"investigate_shift", "investigate_and_simulate"}:
            return execute_plan(Plan((call,)), dataset, session, context)
        result = dataset.gateway.execute(call, context)
        return query_response(dataset, result, context, session, "demo", call)

    return answer_with_model(body, runtime, dataset, session, context)


def answer_with_model(body, runtime, dataset, session, context, *, expected=None):
    checkpoint = session.checkpoint
    if checkpoint is not None:
        context = checkpoint.context
    guide = (
        f"Синтетическая база, локальное время {DEMO_TIMEZONE}, дата последней смены {DEMO_DATE}, "
        "дневная смена 08:00–16:00 и ночная 00:00–08:00, станки S-102 и S-103 на линии L-A, S-104 на линии L-B. "
        "Для вопросов о причине вызывай investigate_shift, для расследования с расчётом эффекта "
        "вызывай investigate_and_simulate. Проси уточнение при неоднозначном срезе. "
        f"Предыдущий подтверждённый срез: {session.dialogue}"
    )
    if runtime.agent_first:
        guide += f" Фильтры предыдущего ответа: {session.previous}. "
        guide += "Сохраняй подходящий контекст уточнения. Параметры из нового вопроса имеют приоритет."
        if session.last_question:
            guide += f" Предыдущий завершённый вопрос пользователя: {session.last_question!r}."
    if expected:
        guide += f" Подтверждённый разбор текущего запроса: {expected.name} {expected.arguments}. "
        guide += "Для ответа используй этот расчёт. Уточняй только параметры, которых действительно не хватает."
    recognized = None if checkpoint or runtime.agent_first else supported_investigation(body.question, session.previous)
    if expected and expected.name == "shopfloor_metrics":
        intent_hint = None
        allowed_tools = frozenset({expected.name})
    elif recognized:
        expected_call, intent_hint = recognized
        guide += f" Параметры, извлечённые из текущего вопроса: {expected_call.arguments}."
        allowed_tools = frozenset({expected_call.name})
    else:
        intent_hint = None
        allowed_tools = None
    result = dataset.llm.agent.run(AgentInput(
        question=body.question, context=context, dialogue_context=guide, checkpoint=checkpoint,
    ), intent_hint=intent_hint, allowed_tools=allowed_tools, complete_with=(expected,) if expected else ())
    session.checkpoint = result.checkpoint
    if expected and result.answer_source is None:
        response = calculate_confirmed(expected, dataset, session, context)
        response.notes = (*response.notes, *result.notes)
        return response
    if runtime.agent_first and result.status == "error" and result.notes and not result.facts and not checkpoint:
        text = normalize_dates(body.question.casefold().replace("ё", "е"), DEMO_DATE.year)
        local_plan = plan_query(text, session.previous, session.production_report, demo=False)
        if local_plan is not None or recent_production_call(text, session.production_report):
            fallback = answer_question(body.model_copy(update={"question": text}), runtime, dataset, session, context)
            if fallback.status in {"ok", "partial"}:
                fallback.answer_source = "tool"
            fallback.notes += result.notes
            return fallback
    if result.status == "error" and recognized and not result.trace:
        return execute_plan(Plan((expected_call,), limitation=(
            "Модель не ответила. Выполнена локальная проверка по распознанным параметрам смены."
        )), dataset, session, context)
    if result.status in {"ok", "partial"}:
        for event in reversed(result.trace):
            if event.status in {"ok", "incomplete"}:
                session.production_report = None
                session.dialogue = str(event.arguments)[:500]
                if runtime.agent_first:
                    session.study = dict(event.arguments) if event.tool == "analyze_production" else {}
                if event.tool in {"investigate_shift", "investigate_and_simulate"} or (
                    runtime.agent_first and event.tool == "analyze_production"
                ):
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


def calculate_confirmed(call, dataset, session, context):
    session.checkpoint = None
    if call.name in {"investigate_shift", "investigate_and_simulate"}:
        response = execute_plan(Plan((call,)), dataset, session, context)
        if response.table_ids:
            session.study = {}
    else:
        outcome = dataset.gateway.execute(call, context)
        response = query_response(dataset, outcome, context, session, "demo", call)
        if response.table_ids:
            session.study = dict(call.arguments)
            session.production_report = None
            session.dialogue = str(call.arguments)
            if {"machine_code", "shift_date", "shift_type"} <= call.arguments.keys():
                session.previous = {k: call.arguments[k] for k in ("machine_code", "shift_date", "shift_type")}
    if response.table_ids:
        response.answer_source = "tool"
        response.notes += ("Модель не завершила ответ. Расчёт выполнен по распознанным условиям запроса.",)
    return response


@router.post("/api/calculations")
def calculate(body: CalculationInput, request: Request, session: ActiveSession) -> CalculationResponse:
    runtime: Runtime = request.app.state.runtime
    with session.lock:
        dataset = runtime.datasets[session.dataset]
        if body.name == "query_production_metrics" and dataset.llm is None:
            raise HTTPException(409, "Для генерации SQL запустите бекенд с моделью.")
        context = session.context()
        call = ToolCall(name=body.name, arguments=body.arguments)
        result = dataset.gateway.execute(call, context)
        response = query_response(dataset, result, context, session, runtime.engine, call)
        published = publish(response, "", session, dataset, context)
        return CalculationResponse(**result.model_dump(), publication=published.publication)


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
    scopes = frozenset(item.casefold() for item in session.context().scope_ids)
    if source is None or not matches_scope(source, scopes):
        raise HTTPException(404, "Документ не найден в этом наборе.")
    relation = (
        "current_event" if source.doc_id == dataset.current_doc_id else
        "historical_analogue" if source.metadata.doc_type == "incidents_log" else "reference"
    )
    return SourceResponse(**source.model_dump(), relation=relation)
