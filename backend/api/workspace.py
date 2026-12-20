from collections import defaultdict
import json
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, ValidationError

from .dependencies import ActiveSession
from .schemas import InputModel, QueryResponse
from .watch.models import Decision, Packet
from .watch.routes import access, allowed_machines, register

router = APIRouter(prefix="/api/workspace", tags=["Workspace"])


class Entry(InputModel):
    shift: str
    kind: Literal["Комментарий", "Гипотеза", "Решение", "Выполнено"]
    text: str = Field(min_length=1, max_length=500)
    person: str = Field(max_length=80, default="")
    due: str = Field(max_length=10, default="")


class Snapshot(InputModel):
    report: str


def save(archive, owner, kind, value, limit=100):
    uid = uuid4().hex
    with archive.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        count = db.execute("SELECT COUNT(*) FROM notebooks WHERE owner=? AND kind=?", (owner, kind)).fetchone()[0]
        if count >= limit:
            raise HTTPException(422, "Достигнут лимит записей профиля.")
        db.execute("INSERT INTO notebooks(id,owner,kind,content) VALUES(?,?,?,?)",
                   (uid, owner, kind, json.dumps(value, ensure_ascii=False)))
    return {"id": uid}


@router.get("/progress")
def progress(session: ActiveSession):
    return session.progress


def dashboard(watch, session, overview=False):
    archive, owner = access(watch, session)
    codes = allowed_machines(watch, session)
    shifts = [s for s in archive.summaries("", "shift", limit=500) if s["machine"] in codes]
    latest = [s for s in shifts if s["end"] == shifts[0]["end"]]
    fields = ("id", "machine", "period", "day", "shift", "good", "plan", "gap", "alerts", "received", "hours")
    brief = [{key: shift[key] for key in fields} for shift in latest]
    if overview:
        return dict(latest=brief, notes=[], versions=[], shifts=[], issues=[])
    by_id = {s["id"]: s for s in shifts}
    notes, versions = [], []
    with archive.connect() as db:
        for record in db.execute("SELECT id,kind,created,content FROM notebooks WHERE owner=? "
                                 "ORDER BY rowid DESC", (owner,)):
            obj = json.loads(record["content"])
            if record["kind"] == "entry" and obj["shift"] in by_id:
                s = by_id[obj["shift"]]
                checks = archive.summaries(owner, "review", obj["decision"]) if obj.get("decision") else []
                notes.append(dict(**obj, id=record["id"], period=s["machine"]+" · "+s["period"],
                                  created=record["created"],
                                  checks=[dict(id=r["id"], title=r["title"]) for r in checks]))
            if record["kind"] == "version":
                versions.append(dict(id=record["id"], title=obj["title"], created=record["created"],
                                     period=obj["period"], values=obj["values"]))
    batches = defaultdict(list)
    for s in shifts:
        for alert in s["alerts"]:
            label = alert.split(" ")[0] if alert.startswith(("Недовыпуск", "Простой", "Брак")) else alert
            batches[(s["machine"], s["shift"], s["product"], s["mode"], label)].append(s)
    issues = [p for p in watch.patterns[session.dataset] if p["machine"] in codes]
    for (machine, kind, product, mode, label), rows in batches.items():
        worst = max(rows, key=lambda r: r["gap"] or 0)
        issues.append(dict(machine=machine, kind=kind, product=product, mode=mode, label=label, count=len(rows),
                           id=worst["id"], period=worst["period"], next_step=worst["next_step"],
                           gap=worst["gap"], latest=rows[0]["end"]))
    issues.sort(key=lambda i: (i["latest"], i["gap"] or 0, i["count"]), reverse=True)
    return dict(notes=notes, versions=versions, issues=issues, latest=brief,
                shifts=[{k: s[k] for k in ("id", "period", "machine", "day", "shift")} for s in shifts])


@router.get("")
def workspace(request: Request, session: ActiveSession, overview: bool = False):
    return dashboard(request.app.state.watch, session, overview)


@router.post("/entries")
def record(body: Entry, request: Request, session: ActiveSession):
    watch = request.app.state.watch
    archive, owner = access(watch, session)
    info = archive.report_info("", body.shift)
    if not info or info["kind"] != "shift" or info["machine"] not in allowed_machines(watch, session):
        raise HTTPException(422, "Выберите смену из архива.")
    item = body.model_dump()
    if not body.text.strip():
        raise HTTPException(422, "Добавьте описание.")
    if body.kind == "Выполнено":
        if len(body.text) > 60:
            raise HTTPException(422, "Укажите название выполненной меры до 60 символов.")
        try:
            decision = Decision(name=body.text, after=body.shift)
        except ValidationError:
            raise HTTPException(422, "В названии меры допустимы буквы, цифры, пробелы, точки, скобки и тире.") from None
        item["decision"] = register(decision, request, session)["id"]
    return save(archive, owner, "entry", item)


@router.post("/versions")
def snapshot(body: Snapshot, request: Request, session: ActiveSession):
    archive, owner = access(request.app.state.watch, session)
    store = request.app.state.runtime.datasets[session.dataset].store
    ctx = session.context()
    data = store.get_result(body.report, context=ctx)
    if not data or data.source_tool != "report_snapshot":
        raise HTTPException(404)
    response = QueryResponse.model_validate(data.metadata["response"])
    tables = [store.get_result(rid, context=ctx) for rid in response.table_ids]
    if not tables or not all(tables) or tables[0].source_tool == "import_summary":
        raise HTTPException(422, "Для загруженных файлов доступна только выгрузка в текущей сессии.")
    packet = Packet(response=response, tables=tables)
    if len(packet.model_dump_json()) > 4000000:
        raise HTTPException(422, "Сократите период для сохранения версии.")
    metrics = {}
    if tables[0].source_tool == "audit":
        for key in ("planned_qty", "actual_qty", "defect_qty", "exposure"):
            metrics[key] = sum(r[key] for r in tables[0].rows)
    return save(archive, owner, "version", dict(packet=packet.model_dump(mode="json"), period=tables[0].period,
                                                title=response.publication.title, values=metrics), 12)


@router.post("/versions/{uid}/remove")
def remove_version(uid: str, request: Request, session: ActiveSession):
    archive, owner = access(request.app.state.watch, session)
    with archive.connect() as db:
        deleted = db.execute("DELETE FROM notebooks WHERE owner=? AND id=? AND kind='version'",
                             (owner, uid)).rowcount
    if not deleted:
        raise HTTPException(404, "Сохранённый отчёт не найден.")
    return {"id": uid}


def version(archive, owner, uid):
    with archive.connect() as db:
        row = db.execute("SELECT content FROM notebooks WHERE owner=? AND id=? AND kind='version'",
                         (owner, uid)).fetchone()
    if not row:
        raise HTTPException(404)
    return Packet.model_validate(json.loads(row["content"])["packet"])
