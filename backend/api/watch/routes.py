import re
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import ValidationError

from backend.demo_data import DEMO_DATE
from backend.analytics.studies import archive_days
from backend.analytics.repair_history import CONTROLS, hourly_repair
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import ScopeRequest, ToolDependencyError, ToolScopeError
from backend.tools.ports import StoredResultTable
from ..query.publication import formats, normalize_dates, publish
from .operations import briefing, similar, symptom
from .analysis import collect, export_packet
from ..dependencies import ActiveSession
from ..reports.renderers import MIME
from ..schemas import QueryResponse
from .service import applied_actions, comparable, demo_now, owner_key
from .models import Decision, RunTemplate, Switch, Template

router = APIRouter(prefix="/api/watch", tags=["Shift watch"])


def can_read(watch, session, machine):
    try:
        resolve_authorized_scope(session.context(), ScopeRequest(machine_code=machine),
                                 db=watch.runtime.datasets[session.dataset].database)
        return True
    except ToolScopeError:
        return False


def access(watch, session):
    if not allowed_machines(watch, session):
        raise HTTPException(404, "Архив не найден.")
    return watch.archives[session.dataset], owner_key(session)


def allowed_machines(watch, session):
    return tuple(code for code in ("S-102", "S-103", "S-104") if can_read(watch, session, code))


def public(row):
    return {k: v for k, v in row.items() if k not in {"version", "slot", "retry_review_at"}}


@router.get("")
def inbox(request: Request, session: ActiveSession, machine: str | None = None):
    watch = request.app.state.watch
    archive, owner = access(watch, session)
    machines = allowed_machines(watch, session)
    if machine and machine not in machines:
        raise HTTPException(404, "Станок недоступен.")
    shifts = [s for s in archive.summaries("", "shift", limit=500) if s["machine"] in machines]
    templates, decisions = [], []
    for rule in archive.rules(owner):
        ref = rule["id"]
        config = rule["config"]
        if rule["kind"] == "template":
            reports = archive.summaries(owner, "custom", ref, 20)
            templates.append(dict(id=ref, **config, enabled=rule["enabled"], reports=list(map(public, reports))))
        else:
            count = sum(s["end"] > rule["since"] and comparable(s, config) for s in shifts)
            reviews = archive.summaries(owner, "review", ref)
            decisions.append(dict(id=ref, name=config["name"], date=rule["since"], count=count,
                                  source="personal", reports=list(map(public, reviews))))
    health = watch.health[session.dataset].copy()
    pairs = []
    if {"S-102", "S-103"} <= set(machines):
        pairs = archive.summaries("", "pair", limit=50)
    db = watch.runtime.datasets[session.dataset].database
    until = watch.health[session.dataset]["checked"] or demo_now().isoformat()
    try:
        for action in applied_actions(db, until):
            ref, target = action["action_id"], action["machine_code"]
            control = CONTROLS.get(ref, "S-103")
            if target not in machines or control not in machines:
                continue
            reviews = archive.summaries("", "review", ref)
            if any(r["horizon"] == 10 and r["end"] <= until for r in reviews):
                count = 10
            elif ref in CONTROLS:
                _, _, count = hourly_repair(db, action, 10, until)
            else:
                count = max(0, len(archive_days(db, action["applied_at"][:10], 10, until)) - 3)
            decisions.append(dict(id=ref, name=action["action_description"], date=action["applied_at"],
                                  count=count, source="incident_actions", machine=target, control=control,
                                  reports=[public(r) for r in reviews if r["end"] <= until]))
    except ToolDependencyError:
        health["errors"] += 1
    focus = machine or ("S-102" if "S-102" in machines else machines[0])
    briefs = [r for r in archive.summaries("", "briefing", limit=500) if r.get("machine", "S-102") == focus][:15]
    if machine:
        shifts = [s for s in shifts if s["machine"] == machine]
    return dict(**health, briefings=list(map(public, briefs)), interval=watch.interval,
                model_review_enabled=watch.runtime.agent_first,
                shifts=list(map(public, shifts[:50])), machines=machines,
                pairs=list(map(public, pairs)), templates=templates, decisions=decisions, data_origin="synthetic_demo")


def add_rule(archive, owner, kind, config, since):
    try:
        return archive.add(owner, kind, config, since)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def match_shifts(shifts, template, selection):
    return [s for s in shifts if template.shift in ("all", s["shift"])
            and template.machine == s["machine"]
            and (not selection.day or str(selection.day) == s["day"])
            and (not selection.shift or selection.shift == s["shift"])]


def save_template(watch, session, body):
    archive, owner = access(watch, session)
    if body.machine not in allowed_machines(watch, session):
        raise HTTPException(404, "Станок недоступен.")
    with watch.lock:
        matches = match_shifts(archive.summaries("", "shift", limit=500), body, RunTemplate())
        since = matches[0]["end"] if matches else ""
        blank = session.uploads.get("template") if body.custom else None
        if body.custom and (not blank or "docx" not in body.formats):
            raise HTTPException(422, "Загрузите бланк в настройках отчёта и отметьте формат Word.")
        uid = add_rule(archive, owner, "template", body.model_dump(), since)
        if blank:
            archive.letterhead(owner, uid, blank)
        rule = next(r for r in archive.rules(owner) if r["id"] == uid)
        rid = watch.apply_template(session.dataset, rule, matches, manual=True)
    return dict(id=uid, report_id=rid)


@router.post("/templates", status_code=201)
def create_template(body: Template, request: Request, session: ActiveSession):
    return save_template(request.app.state.watch, session, body)


@router.post("/templates/{uid}/switch")
def switch(uid: str, body: Switch, request: Request, session: ActiveSession):
    watch = request.app.state.watch
    archive, owner = access(watch, session)
    with watch.lock:
        if not archive.switch(owner, uid, body.enabled):
            raise HTTPException(404, "Шаблон не найден.")
    return {"enabled": body.enabled}


def run_template(watch, session, uid, selection):
    archive, owner = access(watch, session)
    with watch.lock:
        rule = next((r for r in archive.rules(owner) if r["kind"] == "template" and r["id"] == uid), None)
        if not rule:
            raise HTTPException(404, "Шаблон не найден.")
        matches = match_shifts(archive.summaries("", "shift", limit=500),
                               Template.model_validate(rule["config"]), selection)
        if selection.day and not selection.shift and len(matches) > 1:
            raise HTTPException(422, "На эту дату есть две смены. Укажите дневную или ночную.")
        if not matches:
            raise HTTPException(422, "Нет завершённой смены с такими параметрами.")
        return watch.apply_template(session.dataset, rule, matches, manual=True)


@router.post("/templates/{uid}/run")
def run(uid: str, body: RunTemplate, request: Request, session: ActiveSession):
    return {"report_id": run_template(request.app.state.watch, session, uid, body)}


@router.post("/decisions", status_code=201)
def register(body: Decision, request: Request, session: ActiveSession):
    watch = request.app.state.watch
    archive, owner = access(watch, session)
    with watch.lock:
        shifts = archive.summaries("", "shift", limit=500)
        shift = next((s for s in shifts if s["id"] == body.after), None)
        if not shift or shift["machine"] not in allowed_machines(watch, session):
            raise HTTPException(422, "Выберите завершённую смену.")
        fields = ("machine", "shift", "hours", "product", "mode", "profile")
        config = {**body.model_dump(), **{k: shift[k] for k in fields}}
        ref = add_rule(archive, owner, "decision", config, shift["end"])
        rule = next(r for r in archive.rules(owner) if r["id"] == ref)
        watch._personal_action(archive, session.dataset, rule, shifts)
    return {"id": ref}


def read_entry(watch, session, uid, field="packet"):
    archive, owner = access(watch, session)
    info = archive.report_info(owner, uid)
    machines = allowed_machines(watch, session)
    if not info or info.get("machine", "S-102") not in machines or (
        info.get("control") and info["control"] not in machines
    ):
        raise HTTPException(404, "Отчёт недоступен.")
    if field in {"pdf", "pptx"}:
        if field not in info["formats"]:
            raise HTTPException(404, "Этот формат не был выбран.")
        packet = read_entry(watch, session, uid)
        return export_packet(packet, (field,), info.get("layout", "daily"))[field]
    data = archive.get(owner, uid, field, include_control=bool(info.get("control")) or "S-103" in machines)
    if data is None and field != "packet" and field in info["formats"]:
        packet = read_entry(watch, session, uid)
        data = export_packet(packet, (field,)).get(field)
    if data is None:
        raise HTTPException(404, "Отчёт недоступен.")
    return data


def restore(watch, session, uid):
    if uid.startswith("version-"):
        from ..workspace import version
        packet = version(*access(watch, session), uid[8:])
        session.previous = {}
        session.dialogue = packet.tables[0].period
    else:
        packet = read_entry(watch, session, uid)
    store = watch.runtime.datasets[session.dataset].store
    context = session.context()
    for table in packet.tables:
        store.save_result(table, context=context)
    result = packet.response
    result.publication.id = "report_" + uuid4().hex
    session.last_report = result.publication.id
    store.save_result(StoredResultTable(result_id=session.last_report, source_tool="report_snapshot",
                                        metadata={"response": result.model_dump(mode="json")}), context=context)
    session.production_report = session.checkpoint = None
    session.study = {}
    hours = packet.get("get_shift_hours")
    if packet.tables[0].metadata.get("study"):
        session.study = packet.tables[0].metadata["study"]
    if packet.tables[0].metadata.get("scope"):
        session.previous = packet.tables[0].metadata["scope"]
        session.dialogue = packet.tables[0].period
    if hours:
        first = hours.rows[0]
        session.previous = dict(machine_code=first["machine_code"], shift_date=first["start_time"][:10],
                                shift_type=first["shift_type"])
        session.dialogue = hours.period
    return result


@router.post("/reports/{uid}/open")
def open_report(uid: str, request: Request, session: ActiveSession) -> QueryResponse:
    with session.lock:
        return restore(request.app.state.watch, session, uid)


@router.get("/files/{uid}.{ext}")
def file(uid: str, ext: Literal["xlsx", "docx", "pdf", "pptx"], request: Request, session: ActiveSession):
    content = read_entry(request.app.state.watch, session, uid, ext)
    return Response(content, media_type=MIME[ext], headers={
        "Content-Disposition": f'attachment; filename="Shift-{uid[:8]}.{ext}"', "X-Content-Type-Options": "nosniff",
    })


BRIEF = re.compile(r"планерк|утренн\w* (?:сводк|отчет)|повестк\w* (?:совещан|на утро)|сводк\w* (?:на утро|за день)")
SIMILAR = re.compile(r"похож\w* (?:случ|проблем|ситуац|авари|инцидент|останов|сбо|мер)|аналогичн\w* "
                     r"(?:случ|проблем|инцидент)|что (?:раньше )?помог(?:ло|ало)|какие меры помогли|"
                     r"было ли такое|память предприятия")


def operations(watch, session, question, text, archive, owner, reply):
    is_brief = BRIEF.search(text)
    dates = re.findall(r"\b\d{4}-\d\d-\d\d\b", text)
    codes = set(re.findall(r"\b[sс][ -]?(\d{3})\b", text))
    machines = allowed_machines(watch, session)
    preferred = session.previous.get("machine_code", "S-102")
    machine = "S-" + next(iter(codes)) if len(codes) == 1 else preferred if preferred in machines else machines[0]
    if (len(dates) > 1 or re.search(r"вчера|сегодня|недел|месяц|\d+\.\d+\.\d+|завтра", text)
            or len(codes) > 1 or machine not in machines):
        return reply("Укажите один доступный станок и дату начала смены в формате ГГГГ-ММ-ДД.")
    case = session.dataset
    dataset = watch.runtime.datasets[case]
    checked = watch.health[case]["checked"] or demo_now().isoformat()
    day = dates[0] if dates else None
    times = re.findall(r"\b(\d{1,2}:\d\d)\b", text)
    if times and is_brief:
        if len(times) != 1 or not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", times[0]):
            return reply("Укажите одно время планёрки в МСК.")
        day = day or str(DEMO_DATE)
        checked = min(checked, day + "T" + times[0].zfill(5) + ":00")
    if is_brief and re.search(r"дневн|ночн", text):
        return reply("Планёрка охватывает все закрытые смены выбранного станка за одну дату. Укажите дату.")
    if not is_brief:
        day = day or session.previous.get("shift_date", str(DEMO_DATE))
    slots = dataset.database.execute_query("""
        SELECT DISTINCT substr(s.start_time,1,10) AS day,s.shift_type,s.end_time FROM shifts s
        JOIN demo_hourly_plan h USING(shift_id) JOIN machines m USING(machine_id)
        WHERE m.machine_code=:machine AND s.end_time<=:checked
            AND (:day IS NULL OR substr(s.start_time,1,10)=:day)
        ORDER BY s.end_time DESC LIMIT 3
    """, {"checked": checked, "day": day, "machine": machine},
        allowed_tables=("shifts", "demo_hourly_plan", "machines"), limit=3)
    if not slots.rows:
        return reply(f"Нет закрытых смен {machine} за выбранную дату.", "no_data")
    day = day or slots.rows[0]["day"]
    scope = dict(machine_code=machine, shift_date=day)
    if is_brief:
        cached = archive.summaries("", "briefing", limit=500)
        found = next((r for r in cached if r.get("machine", "S-102") == machine
                      and r["day"] == day and r["end"] == slots.rows[0]["end_time"]), None)
        if found:
            return restore(watch, session, found["id"])
        packets = [collect(dataset, case, "investigate_shift", dict(scope, shift_type=s["shift_type"]))
                   for s in reversed(slots.rows) if s["day"] == day]
        packet = briefing(case, day, packets)
    else:
        kind = session.previous.get("shift_type", "day")
        if "ночн" in text and "дневн" in text:
            return reply("Выберите дневную или ночную смену для поиска аналогов.")
        scope["shift_type"] = "night" if "ночн" in text else "day" if "дневн" in text else kind
        if not any(s["shift_type"] == scope["shift_type"] for s in slots.rows):
            return reply("Выбранная смена ещё не закрыта или отсутствует в архиве.", "no_data")
        selected = collect(dataset, case, "investigate_shift", scope)
        requested = "Калибровка" if re.search(r"калибров|брак", text) else "Подача" if "подач" in text else None
        if re.search(r"датчик|перегрев|вибрац|замедлен", text) or requested and symptom(selected) != requested:
            return reply("Для такого признака в выбранной смене нет сопоставимых мер с замерами.", "no_data")
        packet = similar(case, dataset.database, archive, owner, scope, selected)
    session.previous = packet.tables[0].metadata["scope"]
    context = session.context()
    for table in packet.tables:
        dataset.store.save_result(table, context=context)
    session.study = {}
    session.production_report = session.checkpoint = None
    session.dialogue = packet.tables[0].period
    return publish(packet.response, question, session, dataset, context)


def command(watch, session, question):
    text = normalize_dates(question.casefold().replace("ё", "е"), DEMO_DATE.year)
    operation = "шаблон" not in text and (BRIEF.search(text) or SIMILAR.search(text))
    if not operation and not re.search(r"\bшаблон|автоотчет|сводк\w* агента|последн\w* расследован", text):
        return None

    def reply(message, status="clarification"):
        return QueryResponse(status=status, text=message, facts=(), trace=(), source_ids=(), table_ids=(),
                             notes=(), engine="demo", dataset=session.dataset)

    try:
        archive, owner = access(watch, session)
        if operation:
            try:
                return operations(watch, session, question, text, archive, owner, reply)
            except (ToolDependencyError, ValueError):
                return reply("Не удалось получить закрытую смену. Проверьте почасовой план и журнал выпуска.",
                             "no_data")
        if "шаблон" not in text:
            machines = allowed_machines(watch, session)
            codes = re.findall(r"\b[sс][ -]?(\d{3})\b", text)
            machine = "S-" + codes[0] if codes else session.previous.get("machine_code", machines[0])
            if machine not in machines:
                return reply("Станок недоступен.", "no_data")
            day = re.search(r"\b\d{4}-\d\d-\d\d\b", text)
            kind = "night" if "ночн" in text else "day" if "дневн" in text else None
            shifts = [s for s in archive.summaries("", "shift", limit=500) if s["machine"] == machine
                      and (not day or s["day"] == day[0]) and (not kind or s["shift"] == kind)]
            return restore(watch, session, shifts[0]["id"]) if shifts else reply("Отчёты ещё готовятся.", "no_data")
        rules = [r for r in archive.rules(owner) if r["kind"] == "template"]
        if "шаблоны" in text or "список шаблон" in text:
            return reply("Мои шаблоны — " + (", ".join(r["config"]["name"] for r in rules) or "пока нет."), "ok")
        title = re.search(r'[«"„“]([^»"”“]+)[»"”“]', question)
        if not title:
            return reply("Укажите название в кавычках. Например, создайте шаблон «Качество» по браку в Excel.")
        name = title[1].strip()
        rest = (question[:title.start()] + question[title.end():]).casefold()
        codes = re.findall(r"\b[sс][ -]?(\d{3})\b", rest)
        if len(set(codes)) > 1 or re.search(r"недел|месяц|последн\w* \d+|\bцех|\bлини", rest):
            return reply("Шаблон формирует отчёт по одному станку и завершённой смене.")
        shift = "night" if "ночн" in rest else "day" if "дневн" in rest else None
        if re.search(r"^(?:создай|сохрани|добавь)\b", text):
            metric = next((k for k, pattern in (("rate", "дол|процент"), ("quality", "брак"),
                                                ("deviation", "отклонен"), ("output", "план|выпуск"),
                                                ("loss", "потер|баланс")) if re.search(pattern, rest)), None)
            if not metric:
                return reply("Укажите показатель шаблона — выпуск, потери, брак, доля брака или отклонение.")
            machine = "S-" + codes[0] if codes else allowed_machines(watch, session)[0]
            body = Template(name=name, machine=machine, metric=metric, shift=shift or "all",
                            formats=formats(text) or ("xlsx", "docx"))
            saved = save_template(watch, session, body)
            if not saved["report_id"]:
                return reply("Шаблон сохранён. Ожидаю завершения смены.", "ok")
            result = restore(watch, session, saved["report_id"])
            result.text = f"Шаблон «{name}» сохранён для следующих смен. " + result.text
            return result
        rule = next((r for r in rules if r["name"] == name.casefold()), None)
        if not rule:
            return reply("Нет шаблона с таким названием.", "no_data")
        date = re.search(r"\b\d{4}-\d\d-\d\d\b", rest)
        selection = RunTemplate(day=date[0] if date else None, shift=shift)
        return restore(watch, session, run_template(watch, session, rule["id"], selection))
    except ValidationError:
        return reply("Проверьте название, дату и параметры шаблона.")
    except HTTPException as exc:
        return reply(exc.detail)
